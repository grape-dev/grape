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


def test_port_failure_does_not_raise(monkeypatch):
    cap = _PortCapture(raise_exc=True)
    monkeypatch.setattr(A, "_tokens", cap)
    A.audit_session_token_event("revoke", "task-3")  # 不抛即通过
