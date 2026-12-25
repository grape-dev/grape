import json

import pytest

from src.domains.mgmt.user import repo_manager as rm
from src.domains.runtime.engine import repogit
from src.kernel import vcs_gitlab_hooks as hooks


def test_gitlab_webhook_secret_required(monkeypatch):
    seen = {}

    def fake_req(method, url, token="", body=None, timeout=30):
        seen["body"] = body
        return {"id": 11}

    monkeypatch.setattr(hooks, "_request", fake_req)

    with pytest.raises(RuntimeError, match="secret required"):
        rm.setup_gitlab_webhook("PAT-must-not-leak", "g", "r",
                                "https://gw/webhook/gitlab-corp",
                                webhook_password="",
                                api_base="https://gl.corp/api/v4")

    rid = rm.setup_gitlab_webhook("PAT-must-not-leak", "g", "r",
                                  "https://gw/webhook/gitlab-corp",
                                  webhook_password="shared-secret",
                                  api_base="https://gl.corp/api/v4")
    assert rid == 11
    assert seen["body"]["token"] == "shared-secret"
    assert seen["body"]["token"] != "PAT-must-not-leak"


def test_gitlab_family_forces_secret_path(monkeypatch):
    import src.domains.mgmt.user.db as _udb
    monkeypatch.setattr(_udb, "get_global_bot_token_for", lambda provider: "global-bot-token")
    cfg = rm.get_hosting_provider_config("gitlab")
    assert cfg["webhook_path_b"] is True
    assert cfg["bot_token"] == "global-bot-token"


def test_remove_gitlab_webhook_404_idempotent(monkeypatch):
    def not_found(method, url, token="", body=None, timeout=30):
        raise hooks.GitLabHookError(method, url, 404, "404 Not Found")

    monkeypatch.setattr(hooks, "_request", not_found)
    assert rm.remove_gitlab_webhook("tok", "g", "r", 9, api_base="https://gl.corp/api/v4") is True

    def forbidden(method, url, token="", body=None, timeout=30):
        raise hooks.GitLabHookError(method, url, 403, "403 Forbidden")

    monkeypatch.setattr(hooks, "_request", forbidden)
    with pytest.raises(hooks.GitLabHookError):
        rm.remove_gitlab_webhook("tok", "g", "r", 9, api_base="https://gl.corp/api/v4")


def test_run_git_accumulates_git_config(monkeypatch):
    captured = {}

    class _R:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, env=None, **kw):
        captured["cmd"] = cmd
        captured["env"] = env
        return _R()

    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "grape")
    monkeypatch.setattr(repogit.subprocess, "run", fake_run)

    repogit._run_git(["--version"], token="t0ken", timeout=5, ca_bundle="/etc/ca.pem")

    env = captured["env"]
    assert env["GIT_CONFIG_KEY_0"] == "user.name"
    assert env["GIT_CONFIG_COUNT"] == "4"
    pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
             for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert pairs["http.sslCAInfo"] == "/etc/ca.pem"
    assert pairs["http.followRedirects"] == "false"
    assert any(k.lower() == "http.extraheader" for k in pairs)
    assert "t0ken" not in " ".join(captured["cmd"])


def test_webhook_inbox_ddl_last_error_nullable():
    from src.domains.runtime import schema_ddl

    ddl = schema_ddl._WEBHOOK_INBOX_DDL
    assert "last_error MEDIUMTEXT DEFAULT NULL" in ddl
    assert "last_error TEXT NOT NULL DEFAULT ''" not in ddl


def test_webhook_enqueue_writes_last_error_explicitly():
    import inspect

    from src.domains.runtime import webhook_inbox

    src = inspect.getsource(webhook_inbox.enqueue_webhook)
    insert = src.split("INSERT INTO grape_t_webhook_inbox", 1)[1]
    assert "last_error" in insert, "入队 INSERT 必须显式写 last_error（MySQL 无列默认）"


def test_webhook_inbox_last_error_migration_registered():
    import src.api.db_setup as ds

    by_version = {m.version: m.name for m in ds._MIGRATIONS}
    assert by_version.get("202611200004") == "webhook-inbox-last-error-nullable"
    assert by_version.get("202611200002") != "webhook-inbox-last-error-nullable"
    assert by_version.get("202611200003") != "webhook-inbox-last-error-nullable"
    names = [m.name for m in ds._MIGRATIONS]
    assert names.count("webhook-inbox-last-error-nullable") == 1


def test_webhook_inbox_last_error_migration_sqlite_idempotent(monkeypatch):
    import sqlite3

    import src.api.db_setup as ds
    from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_DDL

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_WEBHOOK_INBOX_DDL)

    monkeypatch.setattr(ds, "_mysql_backend", lambda: False)
    monkeypatch.setattr(ds, "_migration_conn",
                        lambda domain, default=None: conn)
    monkeypatch.setattr("src.kernel.session_manager.db", conn, raising=False)

    ds._fn_webhook_inbox_last_error_nullable()
    ds._fn_webhook_inbox_last_error_nullable()

    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(grape_t_webhook_inbox)")}
    assert "last_error" in cols
