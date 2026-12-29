import threading
import time


def test_repo_token_requires_bot_when_global_bot_configured(monkeypatch):
    import pytest as _p
    from fastapi import HTTPException
    import src.api.git_repo_api as m
    import src.kernel.token_resolver as tr
    from src.domains.runtime.vcs.providers import gitee as gmod

    called = {"owner": 0}
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", lambda rk: "")
    monkeypatch.setattr(tr, "global_bot_identity_required", lambda rk: True)
    monkeypatch.setattr(
        gmod, "bot_token",
        lambda rk: called.__setitem__("owner", called["owner"] + 1) or "OWNER_TOKEN")
    monkeypatch.setattr(gmod, "user_token", lambda username, uid: "OWNER_TOKEN")
    user = {"auth_type": "session_token", "agent_type": "vod", "user_id": 0,
            "session_key": "t_x", "repo_key": "gitee:owner/r"}
    with _p.raises(HTTPException):
        m._repo_token("gitee:owner", "r", user, "gitee")
    assert called["owner"] == 0


def test_get_task_token_fail_closed_on_identity_probe_exception(monkeypatch):
    import src.kernel.token_resolver as tr
    import src.domains.mgmt.user.db as udb

    calls = {"fallback": 0}
    monkeypatch.setattr(tr, "global_bot_identity_required", lambda repo_key: True)
    monkeypatch.setattr(
        tr, "resolve_exec_token",
        lambda repo_key: (_ for _ in ()).throw(RuntimeError("db down")))
    monkeypatch.setattr(
        udb, "get_repo_token_with_refresh",
        lambda repo_key: calls.__setitem__("fallback", calls["fallback"] + 1) or "OWNER")
    assert udb.get_task_token({
        "repo_key": "gitcode:owner/repo",
        "repo_gitcode_token": "TASK_ROW_OWNER",
    }) == ""
    assert calls["fallback"] == 0


def test_get_github_token_fail_closed_on_identity_probe_exception(monkeypatch):
    import src.kernel.token_resolver as tr
    import src.domains.mgmt.user.db as udb
    from src.domains.mgmt.auth import grape_account_db as gdb

    monkeypatch.setattr(tr.TokenResolver, "get_token", lambda self, repo_key: "")
    monkeypatch.setattr(
        tr, "global_bot_identity_required",
        lambda repo_key: (_ for _ in ()).throw(RuntimeError("config unreadable")))
    monkeypatch.setattr(
        gdb, "get_grape_account_by_username",
        lambda name: (_ for _ in ()).throw(AssertionError("owner lookup must not run")))
    assert udb.get_github_token("github:owner/repo") == ""


def test_global_bot_source_unreadable_is_fail_closed(monkeypatch):
    import src.kernel.token_resolver as tr
    import src.domains.mgmt.user.db as udb

    tr.clear_global_bot_config_cache()
    monkeypatch.setattr(
        udb, "_platform_bot_token",
        lambda provider: (_ for _ in ()).throw(RuntimeError("db failed")))
    assert udb.global_bot_token_source("gitlab") == "source_unreadable"

    class _Port:
        @staticmethod
        def global_bot_token_source(provider):
            return "source_unreadable"

    monkeypatch.setattr(tr, "_tokens", _Port)
    monkeypatch.setattr(tr, "_tokens_port_identity", lambda: 1)
    assert tr.global_bot_configured("gitlab") is True
    tr.clear_global_bot_config_cache()


def test_global_bot_config_cache_invalidated_by_db_invalidate(monkeypatch):
    import src.kernel.token_resolver as tr
    import src.domains.mgmt.user.db as udb

    state = {"source": "none"}

    class _Port:
        @staticmethod
        def global_bot_token_source(provider):
            return state["source"]

        @staticmethod
        def get_meta_value(key):
            return ""

    monkeypatch.setattr(tr, "_tokens", _Port)
    monkeypatch.setattr(tr, "_tokens_port_identity", lambda: 2)
    tr.clear_global_bot_config_cache()
    assert tr.global_bot_configured("gitlab") is False
    state["source"] = "platform_row"
    assert tr.global_bot_configured("gitlab") is False
    udb._invalidate_global_bot_cache()
    assert tr.global_bot_configured("gitlab") is True
    tr.clear_global_bot_config_cache()


def test_comment_identity_audit_records_actual_author_equality(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.mgmt import public as mgmt_public

    events = []
    lookbacks = {"count": 0}
    author = {"issue": "Alice", "host": "alice"}
    monkeypatch.setattr(ep, "_get_issue_creator", lambda rk, num: author["issue"])
    monkeypatch.setattr(mgmt_public, "get_host_vcs_username", lambda rk: author["host"])
    monkeypatch.setattr(
        mgmt_public, "count_recent_events",
        lambda *a, **k: lookbacks.__setitem__("count", lookbacks["count"] + 1) or 2)
    monkeypatch.setattr(
        mgmt_public, "log_audit",
        lambda event_type, **kw: events.append((event_type, kw.get("detail") or {})))

    ep._audit_comment_identity_block("gitcode:o/r", "12", "vod", "owner_allowed")
    assert events[-1][0] == "repo_comment_owner_fallback"
    assert events[-1][1]["author_equals_issue_author"] is True
    assert events[-1][1]["lookback_24h"] == 2
    assert lookbacks["count"] == 1

    author["issue"] = "bob"
    ep._audit_comment_identity_block("gitcode:o/r", "13", "vod", "owner_allowed")
    assert events[-1][1]["author_equals_issue_author"] is False
    assert events[-1][1]["lookback_24h"] == 0
    assert lookbacks["count"] == 1


def test_bare_repository_comment_guard_fails_closed_when_any_platform_has_global_bot(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.kernel.token_resolver as tr

    suppressed = []
    audited = []
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", lambda rk: "")
    monkeypatch.setattr(tr, "global_bot_configured", lambda provider: provider == "github")
    monkeypatch.setattr(
        ep, "_record_post_suppressed",
        lambda *a, **k: suppressed.append((a, k)))
    monkeypatch.setattr(
        ep, "_audit_comment_identity_block",
        lambda repo_key, ident, agent_type="", reason="": audited.append((repo_key, reason)))

    ep._post_result_to_issue("owner/repo", "12", "result", "OWNER_TOKEN", "vod")
    assert len(suppressed) == 1
    assert audited == [("owner/repo", "bot_identity_missing")]


def test_cross_platform_comment_guard_uses_canonical_repo_key(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.kernel.token_resolver as tr

    suppressed = []
    monkeypatch.setattr("src.kernel.token_service.get_bot_identity_token", lambda rk: "")
    monkeypatch.setattr(
        tr, "global_bot_identity_required",
        lambda rk: str(rk).startswith("github:"))
    monkeypatch.setattr(
        ep, "_record_post_suppressed",
        lambda *a, **k: suppressed.append((a, k)))
    monkeypatch.setattr(ep, "_audit_comment_identity_block", lambda *a, **k: None)

    ep._post_result_to_issue(
        "owner/repo", "12", "result", "OWNER_TOKEN", "vod",
        repo_key="github:owner/repo")
    assert len(suppressed) == 1


def test_execute_repair_returns_accepted_and_runs_in_background(monkeypatch):
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_manager as rm

    started = threading.Event()
    release = threading.Event()
    seen = []

    def _fake(provider, *, dry_run=True, host_token_getter=None):
        seen.append((provider, dry_run))
        started.set()
        release.wait(2.0)
        return {"mode": "execute", "provider": provider, "repaired": [], "fallback": []}

    monkeypatch.setattr(rm, "repair_owner_fallback_repos", _fake)
    out = R.run_agent_identity_repair(
        {"provider": "gitcode", "dry_run": False}, user={"id": "admin"})
    assert out["mode"] == "execute" and out["provider"] == "gitcode"
    assert out["accepted"] is True and out["started"] is True
    assert out["batch_id"].startswith("repair-gitcode-")
    assert started.wait(2.0)
    out2 = R.run_agent_identity_repair(
        {"provider": "gitcode", "dry_run": False}, user={"id": "admin"})
    assert out2["started"] is False and out2["batch_id"] == out["batch_id"]
    assert seen == [("gitcode", False)]
    release.set()
    state = {}
    for _ in range(100):
        state = rm.get_repair_batch_state("gitcode")
        if state.get("status") == "completed":
            break
        time.sleep(0.05)
    assert state["status"] == "completed"
    assert state["result"]["mode"] == "execute"