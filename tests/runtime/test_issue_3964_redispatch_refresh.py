"""Issue #3964：A2A 重复派发在派发前刷新 PR head 与最新审查结论。

回归现场：PR 修复已推送（head 8e33e570）、QA 复审通过后，重新派发的 coding
任务仍携带第三轮旧摘要（head=dadb2905，并称其后无新提交），下游须自行重查。

覆盖：
- 首次派发不带 redispatch 标记，context 原样；
- 重复派发按实时 head 与最新 QA 结论重写 context，落 previous_event_seq /
  previous_head_sha / dispatched_at；
- 读取失败降级为 stale=true + snapshot_at，保留快照但显式标注；
- 契约允许新增可选字段。
"""
from __future__ import annotations

import json
import os

import pytest

from src.kernel.session_manager import db, db_lock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_KEY = "gitcode:owner/repo"
ISSUE = "3964"
PR = "42"
OLD_SHA = "dadb2905" + "b" * 32
NEW_SHA = "8e33e570" + "c" * 32
PASS_TEXT = "结论：通过，0 项需修复"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _seed(agent, status, payload, result="", summary=""):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"A2A: {agent}",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent,
        summary=summary or f"A2A: → {agent}", payload=payload,
        status=status, result=result)


def _base_payload(context, head_sha=""):
    payload = {"repository": "owner/repo", "issue_number": ISSUE,
               "pr_number": PR, "context": context}
    if head_sha:
        payload["delivery_sha"] = head_sha
    return payload


def _stored_payload(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def _apply(seq, payload, *, live_head=NEW_SHA, live_error=""):
    from src.domains.runtime.engine.a2a_dispatch_refresh import (
        apply_a2a_dispatch_refresh)
    evt = {"type": "a2a_event", "payload": payload}
    return apply_a2a_dispatch_refresh(
        REPO_KEY, seq, "coding", evt, payload,
        head_reader=lambda repo_key, pr: (live_head, live_error))


def test_first_dispatch_leaves_context_and_payload_untouched():
    _clean()
    case = "请实现 Issue #3964：刷新派发上下文"
    seq = _seed("coding", "running", _base_payload(case))

    fields = _apply(seq, {"repository": "owner/repo", "issue_number": ISSUE,
                          "pr_number": PR, "context": case})

    assert fields == {}
    assert _stored_payload(seq)["context"] == case


def test_redispatch_rewrites_context_with_live_head_and_latest_verdict():
    _clean()
    old_case = f"第三轮旧摘要：以 {OLD_SHA} 为基准，其后无新提交"
    prev_seq = _seed("coding", "completed", _base_payload(old_case, OLD_SHA),
                     result="已按上一轮意见修改")
    qa_seq = _seed("qa", "completed", _base_payload("QA 复审", NEW_SHA),
                   result=PASS_TEXT)
    seq = _seed("coding", "running", _base_payload(old_case, OLD_SHA))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["stale"] is False
    assert fields["refresh_head_sha"] == NEW_SHA
    assert fields["redispatch"]["previous_event_seq"] == prev_seq
    assert fields["redispatch"]["previous_head_sha"] == OLD_SHA
    assert fields["redispatch"]["dispatched_at"]
    assert fields["redispatch"]["request_context"] == old_case

    context = fields["context"]
    assert NEW_SHA in context
    assert PASS_TEXT in context
    assert f"seq={qa_seq}" in context
    assert "重复派发" in context
    assert f"上一轮派发 seq={prev_seq}" in context
    assert OLD_SHA not in context, "不得夹带上一轮旧摘要/旧 head"

    stored = _stored_payload(seq)
    assert stored["context"] == context
    assert stored["redispatch"]["previous_event_seq"] == prev_seq


def test_read_failure_marks_stale_and_keeps_snapshot():
    _clean()
    old_case = f"旧快照 head={OLD_SHA}"
    snapshot_time = "2026-12-18T19:30:00+00:00"
    frozen = _base_payload(old_case, OLD_SHA)
    frozen["context_generated_at"] = snapshot_time
    _seed("coding", "completed", frozen, result="上一轮结论")
    seq = _seed("coding", "running", frozen)

    fields = _apply(seq, dict(_stored_payload(seq)),
                    live_head="", live_error="pr_query_failed: timeout")

    assert fields["stale"] is True
    assert fields["refresh_head_sha"] == ""
    assert fields["snapshot_at"] == snapshot_time
    assert fields["context"].startswith("[stale]")
    assert old_case in fields["context"], "读取失败必须保留可用快照"
    assert snapshot_time in fields["context"]
    assert "pr_query_failed" in fields["context"]
    stored = _stored_payload(seq)
    assert stored["stale"] is True
    assert stored["snapshot_at"] == snapshot_time


def test_previous_dispatch_read_failure_marks_stale_and_keeps_snapshot():
    _clean()
    old_case = f"历史读取失败旧快照 head={OLD_SHA}"
    snapshot_time = "2026-12-18T19:30:00+00:00"
    frozen = _base_payload(old_case, OLD_SHA)
    frozen["context_generated_at"] = snapshot_time
    seq = _seed("coding", "running", frozen)

    from src.domains.runtime.engine.a2a_dispatch_refresh import (
        apply_a2a_dispatch_refresh)

    def _boom(*args, **kwargs):
        raise RuntimeError("history db locked")

    evt = {"type": "a2a_event", "payload": dict(_stored_payload(seq))}
    fields = apply_a2a_dispatch_refresh(
        REPO_KEY, seq, "coding", evt, evt["payload"], rows_reader=_boom)

    assert fields["stale"] is True
    assert fields["refresh_head_sha"] == ""
    assert fields["snapshot_at"] == snapshot_time
    assert fields["context"].startswith("[stale]")
    assert old_case in fields["context"]
    assert "history db locked" in fields["context"]
    stored = _stored_payload(seq)
    assert stored["stale"] is True
    assert stored["snapshot_at"] == snapshot_time


def test_repeat_after_failed_dispatch_is_marked():
    """上一轮 failed/timeout 后的重派同样刷新并打标（#3861 同 run 重派口径）。"""
    _clean()
    old_case = f"失败轮 head={OLD_SHA}"
    prev_seq = _seed("coding", "failed", _base_payload(old_case, OLD_SHA),
                     result="任务超时")
    _seed("qa", "completed", _base_payload("QA 复审", NEW_SHA), result=PASS_TEXT)
    seq = _seed("coding", "running", _base_payload(old_case, OLD_SHA))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["redispatch"]["previous_event_seq"] == prev_seq
    assert fields["stale"] is False
    assert NEW_SHA in fields["context"]
    assert OLD_SHA not in fields["context"]


def test_contract_accepts_redispatch_fields():
    jsonschema = pytest.importorskip("jsonschema")
    with open(os.path.join(ROOT, "contracts", "a2a_handoff.schema.json"),
              encoding="utf-8") as f:
        schema = json.load(f)

    jsonschema.validate({
        "agent": "coding",
        "payload": {
            "repository": "owner/repo", "issue_number": ISSUE, "pr_number": PR,
            "redispatch": {"previous_event_seq": 7, "previous_head_sha": OLD_SHA,
                           "dispatched_at": "2026-12-18T19:39:03+00:00",
                           "request_context": "old"},
            "stale": False, "snapshot_at": "2026-12-18T19:39:03+00:00",
            "refresh_head_sha": NEW_SHA,
        },
    }, schema)

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({
            "agent": "coding",
            "payload": {"repository": "owner/repo", "issue_number": ISSUE,
                        "redispatch": {"previous_event_seq": "seven"}},
        }, schema)


def test_redispatch_without_verdict_does_not_reuse_previous_conclusion():
    _clean()
    old_case = f"旧摘要 head={OLD_SHA}"
    _seed("coding", "completed", _base_payload(old_case, OLD_SHA),
          result=f"上一轮失败结论 head={OLD_SHA}")
    seq = _seed("coding", "running", _base_payload(old_case, OLD_SHA))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert NEW_SHA in fields["context"]
    assert "暂无审查结论" in fields["context"]
    assert OLD_SHA not in fields["context"]
    assert "上一轮失败结论" not in fields["context"]
    assert fields["redispatch"]["request_context"] == old_case


def test_previous_dispatch_only_uses_earlier_seq():
    _clean()
    prev_seq = _seed("coding", "completed",
                     _base_payload(f"首轮 {OLD_SHA}", OLD_SHA), result="done")
    seq = _seed("coding", "running",
                _base_payload(f"本轮 {OLD_SHA}", OLD_SHA))
    _seed("coding", "running", _base_payload(f"未来 {NEW_SHA}", NEW_SHA))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["redispatch"]["previous_event_seq"] == prev_seq


def test_same_head_redispatch_merges_latest_verdict():
    _clean()
    old_conclusion = "结论：通过，旧结论仍有效"
    new_conclusion = "结论：不通过，需修复 Required 项"
    old_case = f"当前 head={NEW_SHA}，{old_conclusion}"
    _seed("coding", "completed", _base_payload(old_case, NEW_SHA),
          result="上一轮已处理")
    _seed("qa", "completed", _base_payload("QA 复审", NEW_SHA),
          result=old_conclusion)
    qa_seq = _seed("qa", "completed", _base_payload("QA 复审", NEW_SHA),
                   result=new_conclusion)
    seq = _seed("coding", "running", _base_payload(old_case, NEW_SHA))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["stale"] is False
    assert fields["refresh_head_sha"] == NEW_SHA
    context = fields["context"]
    assert new_conclusion in context
    assert old_conclusion not in context
    assert f"seq={qa_seq}" in context


def test_previous_dispatch_survives_more_than_twenty_later_events():
    _clean()
    prev_seq = _seed("coding", "completed",
                     _base_payload(f"首轮 {OLD_SHA}", OLD_SHA), result="done")
    seq = _seed("coding", "running",
                _base_payload(f"本轮 {OLD_SHA}", OLD_SHA))
    for i in range(25):
        _seed("coding", "queued", _base_payload(f"未来 {i} {NEW_SHA}", NEW_SHA))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["redispatch"]["previous_event_seq"] == prev_seq


def test_conclusion_read_failure_marks_stale_and_keeps_snapshot(monkeypatch):
    _clean()
    old_case = f"保留快照 head={OLD_SHA}"
    snapshot_time = "2026-12-18T19:30:00+00:00"
    frozen = _base_payload(old_case, OLD_SHA)
    frozen["context_generated_at"] = snapshot_time
    _seed("coding", "completed", frozen, result="上一轮结论")
    seq = _seed("coding", "running", frozen)
    payload = dict(_stored_payload(seq))
    evt = {"type": "a2a_event", "payload": payload}
    monkeypatch.setattr(
        "src.domains.runtime.event_store.find_latest_qa_event_by_pr",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))

    from src.domains.runtime.engine.a2a_dispatch_refresh import (
        apply_a2a_dispatch_refresh)
    fields = apply_a2a_dispatch_refresh(
        REPO_KEY, seq, "coding", evt, payload, live_head=NEW_SHA)

    assert fields["stale"] is True
    assert fields["refresh_head_sha"] == ""
    assert fields["snapshot_at"] == snapshot_time
    assert fields["context"].startswith("[stale]")
    assert old_case in fields["context"]
    assert "db locked" in fields["context"]
    assert "暂无审查结论" not in fields["context"]


def test_repeat_dispatch_without_pr_marks_redispatch_and_stale():
    _clean()
    old_case = f"无 PR 任务旧摘要 head={OLD_SHA}"
    first = {"repository": "owner/repo", "issue_number": ISSUE,
             "context": old_case, "delivery_sha": OLD_SHA}
    first_seq = _seed("coding", "completed", first, result="上一轮结论")
    second = {"repository": "owner/repo", "issue_number": ISSUE,
              "context": old_case, "delivery_sha": OLD_SHA}
    seq = _seed("coding", "running", second)

    from src.domains.runtime.engine.a2a_dispatch_refresh import (
        apply_a2a_dispatch_refresh)
    first_evt = {"type": "a2a_event", "payload": first}
    assert apply_a2a_dispatch_refresh(
        REPO_KEY, first_seq, "coding", first_evt, dict(first)) == {}

    evt = {"type": "a2a_event", "payload": second}
    fields = apply_a2a_dispatch_refresh(
        REPO_KEY, seq, "coding", evt, second)

    assert fields["redispatch"]["previous_event_seq"] == first_seq
    assert fields["redispatch"]["previous_head_sha"] == OLD_SHA
    assert fields["redispatch"]["dispatched_at"]
    assert fields["redispatch"]["request_context"] == old_case
    assert fields["stale"] is True
    assert fields["refresh_head_sha"] == ""
    assert fields["context"].startswith("[stale]")
    assert "缺少 PR 编号" in fields["context"]
    assert old_case in fields["context"]
    stored = _stored_payload(seq)
    assert stored["redispatch"]["previous_event_seq"] == first_seq
    assert stored["stale"] is True


def test_repeat_dispatch_through_run_a2a_dispatch_end_to_end(monkeypatch, patch_dispatch):
    _clean()
    enqueued = []
    patch_dispatch(enqueued=enqueued)
    old_case = f"第三轮旧摘要：以 {OLD_SHA} 为基准，其后无新提交"
    prev_seq = _seed("coding", "completed", _base_payload(old_case, OLD_SHA),
                     result="已按上一轮意见修改")
    qa_seq = _seed("qa", "completed", _base_payload("QA 复审", NEW_SHA),
                   result=PASS_TEXT)
    current_payload = _base_payload(old_case, OLD_SHA)
    seq = _seed("coding", "running", current_payload)
    monkeypatch.setattr(
        "src.domains.runtime.engine.qa_verdict_dispatch_guard.resolve_live_pr_head",
        lambda repo_key, pr: (NEW_SHA, ""))
    monkeypatch.setattr(
        "src.domains.runtime.engine.qa_verdict_dispatch_guard.read_latest_qa_verdict",
        lambda repo_key, pr, issue_number=None: ({
            "seq": qa_seq, "verdict": "pass", "conclusion": PASS_TEXT,
            "head_sha": NEW_SHA, "round": 1}, ""))

    from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
    res = run_a2a_dispatch(REPO_KEY, seq, "coding",
                           {"payload": current_payload},
                           issue_number=ISSUE)

    assert res.get("status") == "ok", res
    assert enqueued == [1]
    stored = _stored_payload(seq)
    assert stored["redispatch"]["previous_event_seq"] == prev_seq
    assert stored["refresh_head_sha"] == NEW_SHA
    assert NEW_SHA in stored["context"]
    assert PASS_TEXT in stored["context"]


def test_previous_dispatch_reads_refresh_head_sha_from_previous_payload():
    _clean()
    old_case = f"上一轮刷新头 {OLD_SHA}"
    previous = _base_payload(old_case)
    previous["refresh_head_sha"] = OLD_SHA
    prev_seq = _seed("coding", "completed", previous, result="上一轮已刷新")
    seq = _seed("coding", "running", _base_payload(old_case))

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["redispatch"]["previous_event_seq"] == prev_seq
    assert fields["redispatch"]["previous_head_sha"] == OLD_SHA


def test_non_stale_redispatch_snapshot_at_uses_dispatch_time():
    _clean()
    old_case = f"旧上下文 head={OLD_SHA}"
    old_snapshot = "2026-12-18T19:30:00+00:00"
    frozen = _base_payload(old_case, OLD_SHA)
    frozen["context_generated_at"] = old_snapshot
    _seed("coding", "completed", frozen, result="上一轮结论")
    _seed("qa", "completed", _base_payload("QA 复审", NEW_SHA), result=PASS_TEXT)
    seq = _seed("coding", "running", frozen)

    fields = _apply(seq, dict(_stored_payload(seq)))

    assert fields["stale"] is False
    assert fields["snapshot_at"] == fields["redispatch"]["dispatched_at"]
    assert fields["snapshot_at"] != old_snapshot


def test_prompt_renders_repeat_dispatch_marker():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    payload = {
        "issue_number": ISSUE, "pr_number": PR, "context": "refreshed",
        "redispatch": {
            "previous_event_seq": 12, "previous_head_sha": OLD_SHA,
            "dispatched_at": "2026-12-18T19:39:03+00:00",
        },
        "stale": True, "snapshot_at": "2026-12-18T19:39:03+00:00",
        "refresh_head_sha": NEW_SHA,
    }
    evt = {"type": "a2a_event", "repository": "owner/repo", "repo_key": REPO_KEY,
           "issue_id": f"#{ISSUE}", "payload": payload,
           "_a2a_context": "refreshed"}
    prompt = build_devops_agent_prompt(evt, [], "", [], agent_type="coding")

    assert "## Repeat dispatch marker (Issue #3964)" in prompt
    assert "previous_event_seq=12" in prompt
    assert OLD_SHA in prompt
    assert "stale=true" in prompt
    assert f"refresh_head_sha={NEW_SHA}" in prompt
