"""Issue #4965：受控清除审计类型登记与真实落库守卫（QA 第 7 轮 Standards）。

- ``event_self_loop_cleared`` 必须登记进 ``EVENT_TYPES``，否则 ``log_audit`` 命中
  ``Unknown audit event type`` 直接 return，调用成功但审计链没有任何行（写了等于没写）。
- 断言必须验证真实落库，不能只用 monkeypatch 捕获调用掩盖 no-op。
"""
from src.domains.mgmt.auth.audit import EVENT_TYPES

RK = "gitcode:test/i4965"


def test_audit_event_type_registered():
    assert "event_self_loop_cleared" in EVENT_TYPES, \
        "未登记 EVENT_TYPES 的 log_audit 会被静默丢弃"


def test_audit_self_loop_cleared_really_persists():
    import src.domains.mgmt.auth.audit as audit_mod

    with audit_mod.db_lock:
        row = audit_mod.db.cursor().execute(
            "SELECT COALESCE(MAX(seq), 0) FROM audit_logs").fetchone()
    before = int((row or (0,))[0] or 0)
    audit_mod.log_audit(
        "event_self_loop_cleared", operator_id="u-owner",
        detail={"actor": "owner", "repo_key": RK, "event_seq": 4965001,
                "reason": "persist-check", "cleared_skipped": 1})
    with audit_mod.db_lock:
        row = audit_mod.db.cursor().execute(
            "SELECT event_type, detail FROM audit_logs "
            "WHERE event_type='event_self_loop_cleared' AND seq > ? "
            "ORDER BY seq DESC LIMIT 1", (before,)).fetchone()
    assert row is not None, "log_audit 未落库（审计类型未登记会被静默丢弃）"
    assert row[0] == "event_self_loop_cleared"
    assert "persist-check" in (row[1] or "")