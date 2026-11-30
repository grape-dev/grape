"""Issue #5108：A2A 派发 context 基准 sha 与 GRAPE_DELIVERY_SHA 对齐。

回归现场：PR #39 在 A2A 排队期间 head 前进（477b9aa → 93e2800），context 文本仍写
「以 477b9aa 为基准」，而交付 sha 已是 93e2800，QA 按 context 锚点连轮空跑。

覆盖：
- 派发时按最新 PR head 重写 context 基准 sha；
- PR 查询失败时保留历史 context 并写「以 GRAPE_DELIVERY_SHA 为准」权威标注；
- context_sha / delivery_sha（来源 + 生成/解析时点）落库并可在事件详情回显。
"""
from __future__ import annotations

import json

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/repo"
OLD_SHA = "477b9aa"
NEW_SHA = "93e2800" + "a" * 33  # 40 位交付 sha，与旧基准不同提交


def _resolver_stub(sha=NEW_SHA, ref="feat/issue-39", reason=""):
    def _resolve(repo_key, pr_number):
        return {"sha": sha, "ref": ref, "reason": reason}
    return _resolve


def test_extract_reference_sha_prefers_basis_hint():
    from src.domains.runtime.engine.a2a_sha_authority import extract_reference_sha

    ctx = "PR #39 排队期间 head 前进，本次以 477b9aa 为基准；历史提交 1234abc 仅供参考"
    assert extract_reference_sha(ctx) == OLD_SHA


def test_reconcile_rewrites_context_to_latest_head():
    from src.domains.runtime.engine.a2a_sha_authority import reconcile_context_sha

    ctx = "请以 477b9aa 为基准审查 PR #39"
    out = reconcile_context_sha(ctx, NEW_SHA)
    assert out["rewritten"] is True
    assert out["context_sha_original"] == OLD_SHA
    assert out["context_sha"] == NEW_SHA
    assert NEW_SHA in out["context"]
    assert OLD_SHA not in out["context"]


def test_build_payload_aligns_context_and_records_echo_fields():
    from src.domains.runtime.engine.a2a_sha_authority import build_sha_authority_payload

    info = build_sha_authority_payload(
        "PR #39 以 477b9aa 为基准", "39", REPO_KEY, "qa",
        context_generated_at="2026-11-30T01:00:00+00:00",
        resolved_at="2026-11-30T02:00:00+00:00",
        resolver=_resolver_stub())
    assert NEW_SHA in info["context"]
    assert info["context_sha"] == NEW_SHA
    assert info["context_sha_original"] == OLD_SHA
    assert info["delivery_sha"] == NEW_SHA
    assert info["delivery_sha_source"] == "pulls.get:head.sha"
    assert info["delivery_sha_resolved_at"] == "2026-11-30T02:00:00+00:00"
    assert info["context_sha_generated_at"] == "2026-11-30T01:00:00+00:00"
    assert info["sha_authority"] == "delivery_sha"
    assert "以 GRAPE_DELIVERY_SHA 为准" in info["sha_authority_note"]


def test_build_payload_keeps_history_context_and_annotates_when_pr_query_failed():
    from src.domains.runtime.engine.a2a_sha_authority import build_sha_authority_payload

    info = build_sha_authority_payload(
        "PR #39 以 477b9aa 为基准", "39", REPO_KEY, "qa",
        resolver=_resolver_stub(sha="", ref="", reason="pr_query_failed: timeout"))
    assert OLD_SHA in info["context"], "解析失败必须保留历史 context"
    assert info["context_sha"] == OLD_SHA
    assert info["delivery_sha"] == ""
    assert info["delivery_sha_source"] == "unresolved"
    assert "pr_query_failed" in info["delivery_sha_error"]
    assert "context_sha 仅供参考、以 GRAPE_DELIVERY_SHA 为准" in info["sha_authority_note"]


def test_non_inspector_without_sha_is_untouched():
    from src.domains.runtime.engine.a2a_sha_authority import build_sha_authority_payload

    assert build_sha_authority_payload(
        "普通交办上下文，无提交锚点", "39", REPO_KEY, "coding") == {}


def _seed_event(context="PR #39 以 477b9aa 为基准", pr_number="39"):
    from src.api.event_store import append_event
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id="#39", source="a2a", agent_type="qa", summary="A2A: → qa",
        payload={"repository": "owner/repo", "issue_number": "39",
                 "pr_number": pr_number, "context": context},
        status="running")


def _event_payload(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def test_dispatch_applies_authority_and_persists_echo(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.api.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": NEW_SHA, "ref": "feat/issue-39", "reason": ""})
    seq = _seed_event()
    evt = {"type": "a2a_event", "payload": {"pr_number": "39",
                                             "context": "PR #39 以 477b9aa 为基准"}}
    fields = apply_a2a_sha_authority(REPO_KEY, seq, "qa", evt, evt["payload"])

    assert fields["delivery_sha"] == NEW_SHA
    assert fields["context_sha_original"] == OLD_SHA
    assert NEW_SHA in evt["payload"]["context"]
    assert evt["_a2a_context"] == evt["payload"]["context"]
    assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA

    stored = _event_payload(seq)
    assert stored["delivery_sha"] == NEW_SHA
    assert stored["context_sha"] == NEW_SHA
    assert stored["context_sha_original"] == OLD_SHA
    assert stored["context_sha_generated_at"], "事件落库需记录 context 生成时点"
    assert "477b9aa" not in stored["context"]

    from src.domains.runtime.engine.a2a_sha_authority import build_event_sha_echo
    echo = build_event_sha_echo(stored)
    assert echo["authoritative_sha"] == "delivery_sha"
    assert echo["delivery_sha"] == NEW_SHA
    assert echo["context_sha_generated_at"] == stored["context_sha_generated_at"]


def test_dispatch_annotation_survives_unreachable_pr(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.api.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": "", "ref": "",
                                         "reason": "pr_query_failed: timeout"})
    seq = _seed_event()
    evt = {"type": "a2a_event", "payload": {"pr_number": "39",
                                             "context": "PR #39 以 477b9aa 为基准"}}
    fields = apply_a2a_sha_authority(REPO_KEY, seq, "qa", evt, evt["payload"])

    assert fields["delivery_sha"] == ""
    stored = _event_payload(seq)
    assert OLD_SHA in stored["context"], "解析失败不得丢掉历史 context"
    assert "以 GRAPE_DELIVERY_SHA 为准" in stored["sha_authority_note"]