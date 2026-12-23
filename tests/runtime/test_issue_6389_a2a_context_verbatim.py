"""Issue #6389：a2a handoff 的 payload.context 原样透传。

正文里的 40-hex 串可能是评论 id，不是提交 sha。派发组装不得把它改写为被审 PR
head sha；交付 head 只进独立字段 ``delivery_sha``，事件回读与入参逐字一致。
"""
from __future__ import annotations

import json

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/repo"
COMMENT_ID = "eafd5e2b8d9c23a141e965e347304c439e6643f8"
STALE_SHA = "477b9aa"
HEAD_SHA = "d7b86e8e79447502d183e8430f868890991ea73c"


def _seed_event(context: str, pr_number: str = "22") -> int:
    from src.domains.runtime.event_store import append_event
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id="#22", source="a2a", agent_type="qa", summary="A2A: → qa",
        payload={"repository": "owner/repo", "issue_number": "22",
                 "pr_number": pr_number, "context": context},
        status="running")


def _event_payload(seq: int) -> dict:
    with db_lock:
        row = db.cursor().execute(
            "SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def test_bare_comment_id_context_survives_handoff_verbatim(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": HEAD_SHA, "ref": "feat/issue-22", "reason": ""})
    ctx = f"请在评论 id={COMMENT_ID}（note_id=208158090）处补充证据。"
    seq = _seed_event(ctx)
    evt = {"type": "a2a_event", "payload": {"pr_number": "22", "context": ctx}}
    fields = apply_a2a_sha_authority(REPO_KEY, seq, "qa", evt, evt["payload"])

    assert fields["delivery_sha"] == HEAD_SHA
    assert fields["context_sha"] == "", "裸 40-hex 评论 id 不当作基准 sha"
    assert evt["payload"]["context"] == ctx
    assert evt["_a2a_context"] == ctx
    stored = _event_payload(seq)
    assert stored["context"] == ctx
    assert stored["delivery_sha"] == HEAD_SHA
    assert HEAD_SHA not in stored["context"]


def test_head_sha_and_comment_id_are_not_cross_rewritten(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": HEAD_SHA, "ref": "feat/issue-22", "reason": ""})
    ctx = (f"上一轮以 {STALE_SHA} 为基准；评论 id={COMMENT_ID}"
           f"（note_id=208158090）已定位。")
    seq = _seed_event(ctx)
    evt = {"type": "a2a_event", "payload": {"pr_number": "22", "context": ctx}}
    fields = apply_a2a_sha_authority(REPO_KEY, seq, "qa", evt, evt["payload"])

    assert fields["delivery_sha"] == HEAD_SHA
    assert fields["context_sha"] == STALE_SHA
    assert fields["context_sha_original"] == STALE_SHA
    assert evt["payload"]["context"] == ctx
    stored = _event_payload(seq)
    assert stored["context"] == ctx
    assert STALE_SHA in stored["context"], "正文基准 sha 不被改写"
    assert COMMENT_ID in stored["context"], "评论 id 不被改写"
    assert HEAD_SHA not in stored["context"], "交付 sha 不覆盖正文"


def test_verdict_guard_head_reads_delivery_sha_not_stale_context(monkeypatch):
    """context 原样保留后，下游门禁必须读权威 delivery_sha 而非正文旧 head。"""
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import _event_head_sha

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": HEAD_SHA, "ref": "feat/issue-22", "reason": ""})
    ctx = f"上一轮被审 head sha: {STALE_SHA} 已定位，评论 id={COMMENT_ID}。"
    seq = _seed_event(ctx)
    evt = {"type": "a2a_event", "payload": {"pr_number": "22", "context": ctx}}
    apply_a2a_sha_authority(REPO_KEY, seq, "qa", evt, evt["payload"])

    stored = _event_payload(seq)
    assert stored["delivery_sha"] == HEAD_SHA
    assert _event_head_sha(stored) == HEAD_SHA
