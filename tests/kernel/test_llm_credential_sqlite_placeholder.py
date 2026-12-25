import base64
import sqlite3
import os

import pytest

from src.kernel import db_registry
from src.domains.mgmt import public as mgmt_public


@pytest.fixture()
def sqconn(tmp_path):
    conn = sqlite3.connect(tmp_path / "mgmt.db")
    conn.execute("CREATE TABLE grape_t_user_llm_credentials "
                 "(user_id INT, engine_type TEXT, provider TEXT, api_key_enc TEXT, "
                 "base_url TEXT, model TEXT, enabled INT)")
    conn.execute("CREATE TABLE grape_t_repo_llm_credentials "
                 "(repo_key TEXT, engine_type TEXT, provider TEXT, api_key_enc TEXT, "
                 "base_url TEXT, model TEXT, enabled INT)")
    conn.commit()
    yield conn
    conn.close()

@pytest.fixture()
def local_sqlite_topology(sqconn, monkeypatch):
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda domain: False)
    monkeypatch.setattr(db_registry, "route_of", lambda domain: "local")
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", sqconn)
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: False)


class TestLlmCredentialRowsOnSqlite:
    def test_user_row_no_near_percent(self, sqconn, local_sqlite_topology):
        assert mgmt_public.user_llm_credential_row(7, "common") == ()
        assert mgmt_public.user_llm_credential_row(7, "common", any_user=True) == ()
        sqconn.execute("INSERT INTO grape_t_user_llm_credentials "
                       "(user_id, engine_type, provider, enabled) VALUES (?, ?, ?, 1)",
                       (7, "codearts-acp", "custom"))
        sqconn.commit()
        assert mgmt_public.user_llm_credential_row(7, "codearts-acp") == (
            "custom", None, None, None)

    def test_repo_row_no_near_percent(self, sqconn, local_sqlite_topology):
        assert mgmt_public.repo_llm_credential_row("gitcode:test/repo", "common") == ()
        sqconn.execute("INSERT INTO grape_t_repo_llm_credentials "
                       "(repo_key, engine_type, provider, enabled) VALUES (?, ?, ?, 1)",
                       ("gitcode:test/repo", "common", "custom"))
        sqconn.commit()
        assert mgmt_public.repo_llm_credential_row("gitcode:test/repo", "common") == (
            "custom", None, None, None)

    def test_own_dsn_path_unchanged(self, sqconn, monkeypatch):
        captured = {}

        class _Cur:
            def execute(self, sql, params):
                captured["sql"], captured["params"] = sql, params
                return self

            def fetchone(self):
                return None

            def close(self):
                pass

        class _Conn:
            def cursor(self, *a, **kw):
                return _Cur()

        monkeypatch.setattr(db_registry, "uses_own_dsn", lambda domain: True)
        monkeypatch.setattr(db_registry, "domain_db", lambda domain: _Conn())
        mgmt_public.user_llm_credential_row(7, "common")
        assert "%s" in captured["sql"] and "?" not in captured["sql"]
        assert captured["params"] == (7, "common")

@pytest.fixture()
def single_db_sqlite_topology(sqconn, monkeypatch):
    monkeypatch.delenv("GRAPE_DOMAIN_LIB", raising=False)
    for _k in list(os.environ):
        if _k.startswith("GRAPE_DSN_"):
            monkeypatch.delenv(_k, raising=False)
    monkeypatch.delenv("GRAPE_PROCESS_ROLE", raising=False)
    monkeypatch.delenv("DEVOPS_DB_NAME", raising=False)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", sqconn)
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: False)


class TestLocalFallbackRoleIndependent:

    @pytest.mark.parametrize("role", [None, "server", "runtime", "worker", "event", "insight"])
    def test_local_fallback_role_independent(self, sqconn, single_db_sqlite_topology,
                                             monkeypatch, role):
        if role is None:
            monkeypatch.delenv("GRAPE_PROCESS_ROLE", raising=False)
        else:
            monkeypatch.setenv("GRAPE_PROCESS_ROLE", role)
        sqconn.execute(
            "INSERT INTO grape_t_user_llm_credentials "
            "(user_id, engine_type, provider, api_key_enc, base_url, model, enabled) "
            "VALUES (7, 'codearts-acp', 'custom', NULL, 'https://gw.example', 'm-x', 1)")
        sqconn.commit()
        assert mgmt_public.user_llm_credential_row(7, "codearts-acp") == (
            "custom", None, "https://gw.example", "m-x")
        assert mgmt_public.user_llm_credential_row(7, "hermes") == ()

    def test_select_llm_cred_positive_injection(self, sqconn, single_db_sqlite_topology,
                                                monkeypatch):
        monkeypatch.setenv("GRAPE_PROCESS_ROLE", "runtime")
        monkeypatch.setenv("GRAPE_DB_ENCRYPTION_KEY",
                           base64.urlsafe_b64encode(b"k" * 32).decode())
        import src.kernel.crypto as _crypto
        monkeypatch.setattr(_crypto, "_aesgcm", None)
        monkeypatch.setattr(_crypto, "_key", None)
        from src.kernel.crypto import encrypt
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        sqconn.execute(
            "INSERT INTO grape_t_user_llm_credentials "
            "(user_id, engine_type, provider, api_key_enc, base_url, model, enabled) "
            "VALUES (7, 'common', 'custom', ?, 'https://gw.example', 'm-x', 1)",
            (encrypt("sk-test-123"),))
        sqconn.commit()
        row = select_llm_cred(sqconn.cursor(), 7, "hermes")
        assert row is not None
        env = {}
        (env["_LLM_PROVIDER"], env["_LLM_API_KEY"],
         env["_LLM_BASE_URL"], env["_LLM_MODEL"]) = row
        assert env == {"_LLM_PROVIDER": "custom", "_LLM_API_KEY": "sk-test-123",
                       "_LLM_BASE_URL": "https://gw.example", "_LLM_MODEL": "m-x"}


def test_literal_percent_sql_rejected_before_translation(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    from src.kernel import db_registry
    from src.kernel import session_manager as _sm

    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda _d: False)
    monkeypatch.setattr(_sm, "_is_mysql_backend", lambda: False)

    with pytest.raises(ValueError):
        mgmt_public._exec_llm_cred_row(
            "SELECT id FROM grape_t_user_llm_credentials WHERE note LIKE '%q%'", ())

    with pytest.raises(ValueError):
        mgmt_public._exec_llm_cred_row(
            "SELECT id FROM grape_t_user_llm_credentials WHERE note='100%%'", ())
