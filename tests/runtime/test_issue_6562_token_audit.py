"""Issue #6562：会话令牌生命周期审计（issue/extend/revoke/leak）。

两条硬约束：审计表不能成为新泄漏源（明文必脱敏）、审计失败不得反噬业务。
"""
from __future__ import annotations

from src.kernel.auth_sdk import audit as A


class _PortCapture:
    def __init__(self, raise_exc=False):
        self.calls = []
        self.raise_exc = raise_exc

    def session_token_audit_append(self, event, session_key, **kw):
        if self.raise_exc:
            raise RuntimeError("port down")
        self.calls.append((event, session_key, kw))


def test_redact_replaces_plaintext_tokens():
    text = "export GRAPE_SESSION_TOKEN=tk_abcdefghijklmnop1234 and tko_ZZZZZZZZzzzz99"
    out = A.redact_token_plaintext(text)
    assert "tk_abcdefghijklmnop1234" not in out
    assert "tko_ZZZZZZZZzzzz99" not in out
    assert "tk_***" in out and "tko_***" in out


def test_redact_keeps_short_garbage():
    assert A.redact_token_plaintext("tk_short") == "tk_short"


def test_unknown_event_normalized(monkeypatch):
    cap = _PortCapture()
    monkeypatch.setattr(A, "_tokens", cap)
    A.audit_session_token_event("weird-event", "task-1", detail="x")
    assert cap.calls[0][0] == "unknown"


def test_detail_is_sanitized_and_truncated(monkeypatch):
    cap = _PortCapture()
    monkeypatch.setattr(A, "_tokens", cap)
    A.audit_session_token_event("leak", "task-2",
                                detail="got tk_" + "a" * 40 + " " + "x" * 3000)
    detail = cap.calls[0][2]["detail"]
    assert "a" * 40 not in detail
    assert len(detail) <= 2000


def test_mgmt_writer_uses_generic_audit_logs(monkeypatch):
    """令牌事件走通用 audit_logs（event_type 前缀 + detail 结构化），不另建专表。"""
    from src.domains.mgmt import public as mp

    captured = {}
    monkeypatch.setattr(mp, "log_audit",
                        lambda et, **kw: captured.update({"event_type": et, **kw}), raising=False)
    mp.session_token_audit_append("revoke", "task-9", token_sha_prefix="abc123",
                                  actor="worker", detail="rows=1")
    assert captured["event_type"] == "session_token_revoke"
    assert captured["detail"]["session_key"] == "task-9"
    assert captured["detail"]["token_sha_prefix"] == "abc123"
    assert captured["detail"]["actor"] == "worker"


def test_event_lands_in_audit_logs_with_redaction():
    """行为断言：事件真的写进 audit_logs（EVENT_TYPES 未登记时 log_audit 会直接 return）。"""
    import json as _json
    from src.kernel.auth_sdk import audit as A
    from src.kernel.session_manager import db, db_lock

    A.audit_session_token_event("issue", "task-db-1", token_sha_prefix="deadbeef",
                                actor="worker", detail="tk_abcdefghijkl")
    with db_lock:
        row = db.cursor().execute(
            "SELECT event_type, detail FROM audit_logs "
            "WHERE event_type='session_token_issue' ORDER BY seq DESC LIMIT 1").fetchone()
    assert row, "audit_logs 里没有 session_token_issue（EVENT_TYPES 白名单缺项）"
    detail = row[1] if isinstance(row[1], str) else _json.dumps(row[1], ensure_ascii=False)
    assert "tk_abcdefghijkl" not in detail
    assert "tk_***" in detail
    assert "task-db-1" in detail


def test_immediate_revoke_writes_exactly_one_audit_row():
    """QA I-1：立即吊销只留一行审计（delete_by_session 自己写，调用侧不再重复写）。"""
    import uuid
    from src.kernel.auth_sdk import auth_token as at
    from src.kernel.session_manager import db, db_lock

    key = "t6562i1-" + uuid.uuid4().hex[:8]
    with db_lock:
        db.cursor().execute(
            "INSERT INTO session_api_tokens"
            "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind) "
            "VALUES (?,?,?,?,?,?,?)",
            (key, "r", "a", "0", "sha-" + key, int(at._now()) + 600, "session"))
        db.commit()
    try:
        assert at.revoke_session_token_immediate(key) is True
        with db_lock:
            n = db.cursor().execute(
                "SELECT COUNT(*) FROM audit_logs WHERE event_type='session_token_revoke' "
                "AND detail LIKE ?", ("%" + key + "%",)).fetchone()[0]
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key=?", (key,))
            db.commit()
    assert int(n) == 1


def test_revoke_and_rotate_emit_events():
    """吊销/轮换也必须留痕（此前只有 issue/extend/leak 调审计）。"""
    import json as _json
    import uuid
    from src.kernel.auth_sdk import auth_token as at
    from src.kernel.session_manager import db, db_lock

    key = "t6562-" + uuid.uuid4().hex[:8]
    with db_lock:
        db.cursor().execute(
            "INSERT INTO session_api_tokens"
            "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind)"
            " VALUES (?,?,?,?,?,?,?)",
            (key, "r", "a", "0", "sha-" + key, int(at._now()) + 600, "session"))
        db.commit()
    try:
        assert at.revoke_session_token(key) is True
        new_token = at.rotate_session_token(session_key=key, repo_key="r", agent_type="a")
        assert new_token.startswith("tk_")
        with db_lock:
            rows = db.cursor().execute(
                "SELECT event_type, detail FROM audit_logs "
                "WHERE detail LIKE ? ORDER BY seq ASC", ("%" + key + "%",)).fetchall()
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM session_api_tokens WHERE session_key=?", (key,))
            db.commit()

    types = [r[0] for r in rows]
    assert "session_token_revoke" in types
    assert "session_token_rotate" in types
    details = " ".join(r[1] if isinstance(r[1], str) else _json.dumps(r[1]) for r in rows)
    assert new_token not in details   # 明文不得入审计


def test_port_failure_does_not_raise(monkeypatch):
    cap = _PortCapture(raise_exc=True)
    monkeypatch.setattr(A, "_tokens", cap)
    A.audit_session_token_event("revoke", "task-3")  # 不抛即通过
