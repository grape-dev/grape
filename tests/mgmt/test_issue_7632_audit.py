
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def test_failure_reconcile_audit_row_is_written():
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
