"""LLM 凭据查询的 SQLite 占位符方言回归测试（2026-12-03 部署事故）。

背景：user_llm_credential_row / repo_llm_credential_row 直写 `%s` 并经
db_registry.cursor("mgmt") 执行。单库 SQLite 拓扑下该游标回落为原生
sqlite3 —— `%s` 原样执行即 `near "%": syntax error`，每个任务第一条 env
assembly 报 stage=select_llm_cred 失败 → llm_cred_missing(source=env_error)。

修法：_exec_llm_cred_row 与 fetch_rows 同口径——own-DSN 路径原样（pymysql
`%s`），本地库路径 SQLite 时翻译为 `?`。

范围约定（用户裁定）：本次只修事故命中的两处；mgmt public 其余 ~78 个
`%s` 直写原语（同病根、SQLite 单库下均会 near "%"）另行立 issue 清单
跟进，不在本分支扩大修复面。
"""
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
    """单库 SQLite 拓扑：无 own DSN，mgmt 域回落本地 sqlite 连接。"""
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda domain: False)
    # F1 整改后本地回退走 cursor_for（local 路由 = 进程主库），不再经 domain_db
    monkeypatch.setattr(db_registry, "route_of", lambda domain: "local")
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", sqconn)
    monkeypatch.setattr(sm, "_is_mysql_backend", lambda: False)


class TestLlmCredentialRowsOnSqlite:
    def test_user_row_no_near_percent(self, sqconn, local_sqlite_topology):
        """SQLite 下不再 near "%"：空表返回 ()，有行能取回。"""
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
        """own-DSN 路径 SQL 原样（pymysql %s）——保住三库拓扑既有行为。"""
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
    """单库 SQLite 拓扑（真实路由形态，QA 复审 F1）。

    与 local_sqlite_topology 的差别：**不** monkeypatch domain_db / route_of——
    守的是生产真实路由。lib 关闭（无 GRAPE_DOMAIN_LIB）、无任何域 DSN，
    route_of("mgmt")=="local"，进程主库 = sqlite 连接。
    """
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
    """QA 复审 F1（REQ-D14 判官同源，Required）：本地回退分支与进程角色无关。

    事故回归形态：单库拓扑下 db_registry.cursor("mgmt") 依赖
    domain_db("mgmt")——仅当 current_domain()=="mgmt" 才返回连接，否则 None
    → RuntimeError，经 runtime.py env assembly 的统一异常出口落成
    llm_cred_missing / llm_cred_source=env_error——与 near "%" 同一出口，
    e2e「0 次 near "%"」根本区分不了「已修好」与「换成 RuntimeError」。
    """

    @pytest.mark.parametrize("role", [None, "server", "runtime", "worker", "event", "insight"])
    def test_local_fallback_role_independent(self, sqconn, single_db_sqlite_topology,
                                             monkeypatch, role):
        """非 mgmt 角色进程里凭据查询正常返回，不再 RuntimeError。"""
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
        """F1 验收补充：env assembly 正向成功断言。

        select_llm_cred（runtime.py env assembly 的 select_llm_cred 阶段核心，
        返回值直接注入 env["_LLM_PROVIDER"/"_LLM_API_KEY"/"_LLM_BASE_URL"/
        "_LLM_MODEL"]）在非 mgmt 角色进程里正向返回四元组——不是
        「不抛 near "%"」的弱断言，而是「凭据真的注入成功」。
        """
        monkeypatch.setenv("GRAPE_PROCESS_ROLE", "runtime")
        # 测试进程内密钥缓存与其它用例隔离：显式给一把有效 32B 密钥并重置缓存。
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
    """QA C-1：含字面 '%' 的 SQL 不得静默 replace 翻译（'%x%' → '?x?' 结果错不报错）。

    守卫在执行前拒绝（ValueError），新增调用点传 LIKE/字面 %% 时必须显式改造，
    而不是被方言翻译静默损坏。
    """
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
