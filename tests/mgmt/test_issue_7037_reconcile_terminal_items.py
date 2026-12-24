
import src.domains.mgmt.user.db as user_db
from src.domains.mgmt.user import webhook_alignment as wa

RK = "gitcode:owner/repo"


def _row(repo_key=RK):
    return {"repo_key": repo_key, "provider": "gitcode", "reason": "mismatch"}


def _run(monkeypatch, status):
    monkeypatch.setattr(user_db, "get_host_status", lambda repo_key: status)
    monkeypatch.setattr(wa, "_is_managed", lambda repo_key: True)
    monkeypatch.setattr(wa, "_COOLDOWNS", {}, raising=False)
    calls = []
    out = wa.reconcile_signature_rejects(
        rejects_provider=lambda: [_row()],
        rebuild=lambda repo_key: calls.append(repo_key) or {"ok": True},
        now=0.0)
    return out, calls


def test_reconcile_reports_the_terminal_state_it_found(monkeypatch):
    for status in ("admin_required", "repo_moved", "repo_deleted", "credential_denied"):
        out, calls = _run(monkeypatch, status)
        assert out["skipped"] == 1, status
        assert not calls, f"{status}: 已落终态不应再重建"
        assert out["items"][0]["action"] == status, (
            f"{status}: items 必须回填命中的终态，不能写成 admin_required")


def test_reconcile_still_rebuilds_without_terminal_state(monkeypatch):
    out, calls = _run(monkeypatch, "")
    assert calls == [RK], "未落终态时必须照常重建"
    assert out["rebuilt"] == 1
    assert out["items"][0]["action"] == "rebuilt"
