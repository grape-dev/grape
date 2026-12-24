"""追加：失败对账审计必须真正落库（复审 ③ 的实证）。"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def test_failure_reconcile_audit_row_is_written():
    """``webhook.failure_reconcile`` 走 insight 域审计（audit_track_event），
    与 ``webhook.rebuild``/``webhook.stale_clear`` 同一通道；mgmt 的 EVENT_TYPES 白名单
    不作用于这条通道。这里直接断言目标表有一行，防止「以为留痕、实际零行」。
    """
    from src.domains.mgmt.user import webhook_alignment as wa
    from src.kernel.db_registry import cursor_for

    marker = "audit-probe-7632"
    wa._audit_webhook_event("webhook.failure_reconcile", {
        "repo_key": f"gitcode:{marker}/repo", "provider": "gitcode",
        "action": "missing", "probe": marker,
    })
    with cursor_for("insight") as c:
        c.execute(
            "SELECT COUNT(*) FROM grape_t_obs_track_audit "
            "WHERE event_type=? AND detail_json LIKE ?",
            ("webhook.failure_reconcile", f"%{marker}%"))
        assert c.fetchone()[0] >= 1, "对账审计未落库（声称留痕但库里 0 行）"

def test_skipped_reconcile_is_audited():
    """skipped_no_token 也要留痕：复盘要能区分「上游确认无」与「压根没查成」。"""
    from src.domains.mgmt.user import webhook_alignment as wa
    from src.kernel.db_registry import cursor_for

    marker = "audit-probe-7632-skip"
    r = wa.reconcile_after_host_failure(f"gitcode:{marker}/repo", token="")
    assert r["action"] == "skipped_no_token"
    with cursor_for("insight") as c:
        c.execute(
            "SELECT COUNT(*) FROM grape_t_obs_track_audit "
            "WHERE event_type=? AND detail_json LIKE ?",
            ("webhook.failure_reconcile", f"%{marker}%"))
        assert c.fetchone()[0] >= 1, "skipped 对账未落审计"
