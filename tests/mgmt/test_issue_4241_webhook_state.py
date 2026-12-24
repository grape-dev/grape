import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:wh4241/test"
AUTHORITY = "https://grape.example.com"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean_repo():
    from src.domains.mgmt.user.db import set_meta_value
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:wh4241/%'")
            c.execute("DELETE FROM user_repos WHERE repo_key LIKE 'gitcode:wh4241/%'")
        except Exception:
            pass
        db.commit()
    set_meta_value("webhook_url", AUTHORITY)
    yield
    set_meta_value("webhook_url", "")


def _add_row(repo_key=RK, webhook_id=424100, webhook_url=AUTHORITY + "/webhook/gitcode"):
    from src.domains.mgmt.user.db import add_managed_repo
    add_managed_repo(repo_key, "wh4241", "test", webhook_id=webhook_id, webhook_url=webhook_url)


def test_managed_repos_has_webhook_url_column():
    with db_lock:
        c = db.cursor()
        cols = {r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
    assert "webhook_url" in cols


def test_add_managed_repo_persists_and_preserves_registered_url():
    from src.domains.mgmt.user.db import add_managed_repo, get_managed_webhook_url
    _add_row()
    assert get_managed_webhook_url(RK) == AUTHORITY + "/webhook/gitcode"
    add_managed_repo(RK, "wh4241", "test", webhook_id=424101)
    assert get_managed_webhook_url(RK) == AUTHORITY + "/webhook/gitcode"


class TestWebhookState:
    def test_ok_when_registered_address_matches_authority(self):
        from src.domains.mgmt.user.db import webhook_state
        _add_row(webhook_url=AUTHORITY + "/webhook/gitcode")
        assert webhook_state(RK) == "ok"

    def test_ok_for_bare_authority_registered_address(self):
        from src.domains.mgmt.user.db import webhook_state_for_row
        assert webhook_state_for_row(1, AUTHORITY + "/", AUTHORITY) == "ok"

    def test_stale_when_authority_domain_changed(self):
        from src.domains.mgmt.user.db import webhook_state
        _add_row(webhook_url="https://old-tunnel.example.net/webhook/gitcode")
        assert webhook_state(RK) == "stale"

    def test_absent_when_webhook_id_missing(self):
        from src.domains.mgmt.user.db import webhook_state
        _add_row(webhook_id=0, webhook_url="")
        assert webhook_state(RK) == "absent"

    def test_unknown_for_legacy_row_without_registered_url(self):
        from src.domains.mgmt.user.db import webhook_state
        _add_row(webhook_url="")
        assert webhook_state(RK) == "unknown"

    def test_unknown_when_authority_unset(self, monkeypatch):
        from src.domains.mgmt.user.db import set_meta_value, webhook_state
        set_meta_value("webhook_url", "")
        monkeypatch.setattr("src.kernel.config.read_server_config", lambda *a, **k: {})
        _add_row(webhook_url=AUTHORITY + "/webhook/gitcode")
        assert webhook_state(RK) == "unknown"

    def test_normalize_ignores_trailing_slash_default_port_and_case(self):
        from src.domains.mgmt.user.db import normalize_webhook_address
        assert (normalize_webhook_address("HTTPS://Grape.Example.com:443/webhook/gitcode/")
                == "https://grape.example.com/webhook/gitcode")


class TestAuthoritySource:
    def test_meta_wins_over_server_config(self, monkeypatch):
        from src.domains.mgmt.user.db import get_webhook_url
        monkeypatch.setattr(
            "src.kernel.config.read_server_config",
            lambda *a, **k: {"webhook_url": "https://old-tunnel.example.net"})
        assert get_webhook_url() == AUTHORITY

    def test_server_config_seeds_meta_when_meta_empty(self, monkeypatch):
        from src.domains.mgmt.user.db import get_meta_value, get_webhook_url, set_meta_value
        set_meta_value("webhook_url", "")
        monkeypatch.setattr("src.domains.mgmt.user.db._WEBHOOK_URL_SEEDED", False)
        monkeypatch.setattr(
            "src.kernel.config.read_server_config",
            lambda *a, **k: {"webhook_url": "https://seed.example.com"})
        assert get_webhook_url() == "https://seed.example.com"
        assert get_meta_value("webhook_url") == "https://seed.example.com"

    def test_divergence_between_meta_and_server_config_warns_once(self, monkeypatch, caplog):
        import logging
        from src.domains.mgmt.user.db import get_webhook_url
        monkeypatch.setattr("src.domains.mgmt.user.db._WEBHOOK_URL_DIVERGENCE_CHECKED", False)
        monkeypatch.setattr(
            "src.kernel.config.read_server_config",
            lambda *a, **k: {"webhook_url": "https://old-tunnel.example.net"})
        with caplog.at_level(logging.WARNING):
            assert get_webhook_url() == AUTHORITY
            assert get_webhook_url() == AUTHORITY
        _warns = [r for r in caplog.records
                  if r.levelno == logging.WARNING and "server-config.json" in r.getMessage()]
        assert len(_warns) == 1


class TestManagedReposListOutput:
    def test_list_reports_three_state_fields(self):
        from src.domains.mgmt.routes.repos import list_managed_repos
        from src.domains.mgmt.user.db import add_managed_repo, mark_user_repo_join
        uid = 940241
        mark_user_repo_join(uid, RK, is_join=True, is_admin=True)
        add_managed_repo(RK, "wh4241", "test", webhook_id=424100,
                         webhook_url="https://old-tunnel.example.net/webhook/gitcode")
        rows = list_managed_repos(user={"id": uid, "org_id": ""})["repos"]
        row = next(r for r in rows if r["repo_key"] == RK)
        assert row["webhook_ok"] is False
        assert row["webhook_stale"] is True
        assert row["webhook_state"] == "stale"

    def test_list_ok_when_address_matches(self):
        from src.domains.mgmt.routes.repos import list_managed_repos
        from src.domains.mgmt.user.db import add_managed_repo, mark_user_repo_join
        uid = 940242
        mark_user_repo_join(uid, RK, is_join=True, is_admin=True)
        add_managed_repo(RK, "wh4241", "test", webhook_id=424100,
                         webhook_url=AUTHORITY + "/webhook/gitcode")
        rows = list_managed_repos(user={"id": uid, "org_id": ""})["repos"]
        row = next(r for r in rows if r["repo_key"] == RK)
        assert row["webhook_ok"] is True
        assert row["webhook_stale"] is False
        assert row["webhook_state"] == "ok"

    def test_legacy_row_keeps_webhook_ok_true(self):
        from src.domains.mgmt.routes.repos import list_managed_repos
        from src.domains.mgmt.user.db import add_managed_repo, mark_user_repo_join
        uid = 940243
        mark_user_repo_join(uid, RK, is_join=True, is_admin=True)
        add_managed_repo(RK, "wh4241", "test", webhook_id=424100)
        rows = list_managed_repos(user={"id": uid, "org_id": ""})["repos"]
        row = next(r for r in rows if r["repo_key"] == RK)
        assert row["webhook_ok"] is True
        assert row["webhook_stale"] is False
        assert row["webhook_state"] == "unknown"


def test_member_filter_repos_exposes_state_value_domain():
    from src.domains.mgmt.routes.repos import _filter_repos
    from src.domains.mgmt.user.db import add_managed_repo
    ok_rk, stale_rk, legacy_rk, plain_rk = (
        "gitcode:wh4241/ok", "gitcode:wh4241/stale",
        "gitcode:wh4241/legacy", "gitcode:wh4241/plain")
    add_managed_repo(ok_rk, "wh4241", "ok", webhook_id=424101,
                     webhook_url=AUTHORITY + "/webhook/gitcode",
                     host_user_id="wh4241-user", webhook_secret="wh-secret")
    add_managed_repo(stale_rk, "wh4241", "stale", webhook_id=424102,
                     webhook_url="https://old-tunnel.example.net/webhook/gitcode",
                     host_user_id="wh4241-user", webhook_secret="wh-secret")
    add_managed_repo(legacy_rk, "wh4241", "legacy", webhook_id=424103,
                     host_user_id="wh4241-user", webhook_secret="wh-secret")
    repos = [
        {"repo_key": ok_rk, "full_name": "wh4241/ok", "is_admin": True},
        {"repo_key": stale_rk, "full_name": "wh4241/stale", "is_admin": True},
        {"repo_key": legacy_rk, "full_name": "wh4241/legacy", "is_admin": True},
        {"repo_key": plain_rk, "full_name": "wh4241/plain", "is_admin": True},
    ]
    rows = {r["repo_key"]: r for r in _filter_repos(940244, repos)}
    assert rows[ok_rk]["webhook_state"] == "ok"
    assert rows[stale_rk]["webhook_state"] == "stale"
    assert rows[stale_rk]["is_hosted"] is True
    assert rows[legacy_rk]["webhook_state"] == "unknown"
    assert rows[plain_rk]["webhook_state"] == ""
    assert rows[plain_rk]["is_hosted"] is False
    assert {r["webhook_state"] for r in rows.values()} <= {
        "ok", "stale", "absent", "unknown", ""}


def test_repos_view_consumes_bare_stale_literal():
    _root = os.path.join(os.path.dirname(__file__), "..", "..")
    _vue = os.path.join(_root, "src", "api", "frontend", "app", "src",
                        "views", "ReposView.vue")
    with open(_vue, encoding="utf-8") as _f:
        _src = _f.read()
    assert "r.webhook_state === 'stale'" in _src
    assert "r.webhook_state === 'webhook_stale'" not in _src


class TestDashboardHostStatus:
    def test_drift_reports_webhook_stale_and_recovers_after_repair(self):
        from src.domains.insight.routes.dashboard import _check_host_status
        from src.domains.mgmt.user.db import add_managed_repo, get_host_status
        _add_row(webhook_url="https://old-tunnel.example.net/webhook/gitcode")
        assert _check_host_status("wh4241", "test", RK) == "webhook_stale"
        assert get_host_status(RK) == "webhook_stale"
        add_managed_repo(RK, "wh4241", "test", webhook_id=424100,
                         webhook_url=AUTHORITY + "/webhook/gitcode")
        assert _check_host_status("wh4241", "test", RK) == ""
        assert get_host_status(RK) == ""

    def test_partial_diagnostic_is_not_overridden_by_drift(self):
        from src.domains.insight.routes.dashboard import _check_host_status
        from src.domains.mgmt.user.db import get_host_status, set_host_status
        _add_row(webhook_url="https://old-tunnel.example.net/webhook/gitcode")
        set_host_status(RK, "partial", "check_bot", "bot 未确认加入")
        assert _check_host_status("wh4241", "test", RK) == "partial"
        assert get_host_status(RK) == "partial"
