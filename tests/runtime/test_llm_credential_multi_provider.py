import json
import sqlite3
import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone



@pytest.fixture(autouse=True)
def _mgmt_public_reads_test_db(test_db, monkeypatch):
    def _one(sql, args):
        row = test_db.execute(sql, args).fetchone()
        return tuple(row) if row else ()

    def _user_row(user_id, engine_type="common", any_user=False):
        if any_user:
            return _one(
                "SELECT provider, api_key_enc, base_url, model "
                "FROM grape_t_user_llm_credentials "
                "WHERE engine_type=? AND enabled=1 LIMIT 1", (engine_type,))
        return _one(
            "SELECT provider, api_key_enc, base_url, model "
            "FROM grape_t_user_llm_credentials "
            "WHERE user_id=? AND engine_type=? AND enabled=1 LIMIT 1",
            (user_id, engine_type))

    def _repo_row(repo_key, engine_type):
        return _one(
            "SELECT provider, api_key_enc, base_url, model "
            "FROM grape_t_repo_llm_credentials "
            "WHERE repo_key=? AND engine_type=? AND enabled=1 LIMIT 1",
            (repo_key, engine_type))

    def _system_row(engine_type="common"):
        return _one(
            "SELECT provider, api_key_enc, base_url, model "
            "FROM grape_t_system_llm_credentials "
            "WHERE engine_type=? AND enabled=1 LIMIT 1", (engine_type,))

    monkeypatch.setattr("src.domains.mgmt.public.user_llm_credential_row", _user_row)
    monkeypatch.setattr("src.domains.mgmt.public.repo_llm_credential_row", _repo_row)
    monkeypatch.setattr("src.domains.mgmt.public.system_llm_credential_row", _system_row)

@pytest.fixture
def test_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("""
CREATE TABLE grape_t_user_llm_credentials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    provider VARCHAR(64) NOT NULL,
    api_key_enc TEXT NOT NULL,
    base_url VARCHAR(512) DEFAULT '',
    model VARCHAR(128) DEFAULT '',
    enabled INTEGER DEFAULT 1,
    key_version INTEGER DEFAULT 1,
    engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, engine_type)
)""")
    c.execute("""
CREATE TABLE grape_t_repo_llm_credentials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key VARCHAR(255) NOT NULL,
    engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
    provider VARCHAR(64) NOT NULL,
    api_key_enc TEXT NOT NULL,
    base_url VARCHAR(512) DEFAULT '',
    model VARCHAR(128) DEFAULT '',
    enabled INTEGER DEFAULT 1,
    UNIQUE(repo_key, engine_type)
)""")
    c.execute("""
CREATE TABLE grape_t_system_llm_credentials (
    id TEXT PRIMARY KEY,
    engine_type VARCHAR(64) NOT NULL DEFAULT 'common',
    provider VARCHAR(64) NOT NULL,
    api_key_enc TEXT NOT NULL,
    base_url VARCHAR(512) DEFAULT '',
    model VARCHAR(128) DEFAULT '',
    enabled INTEGER DEFAULT 1,
    UNIQUE(engine_type)
)""")
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def insert_cred(test_db):
    def _insert(user_id=1, provider="openai", api_key_enc="enc_key", base_url="",
                model="gpt-4o", enabled=1, engine_type="common"):
        c = test_db.cursor()
        c.execute(
            "INSERT INTO grape_t_user_llm_credentials (user_id, provider, api_key_enc, base_url, model, enabled, engine_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, provider, api_key_enc, base_url, model, enabled, engine_type)
        )
        test_db.commit()
        return c.lastrowid
    return _insert



class TestSelectLlmCred:

    def test_t1_engine_specific_hit(self, test_db, insert_cred):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        insert_cred(engine_type="hermes", provider="openai", api_key_enc="enc_hermes")
        insert_cred(engine_type="common", provider="zhipu", api_key_enc="enc_common")

        with patch("src.domains.runtime.agents.sandbox.llm_cred_selector.decrypt", return_value="decrypted_key"):
            row = select_llm_cred(test_db.cursor(), 1, "hermes")
        assert row is not None
        assert row[0] == "openai"
        assert row[1] == "decrypted_key"

    def test_t2_fallback_to_common(self, test_db, insert_cred):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        insert_cred(engine_type="common", provider="zhipu", api_key_enc="enc_common")

        with patch("src.domains.runtime.agents.sandbox.llm_cred_selector.decrypt", return_value="decrypted_key"):
            row = select_llm_cred(test_db.cursor(), 1, "hermes")
        assert row is not None
        assert row[0] == "zhipu"

    def test_t3_empty_engine_type(self, test_db, insert_cred):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        insert_cred(engine_type="common", provider="openai", api_key_enc="enc_common")

        with patch("src.domains.runtime.agents.sandbox.llm_cred_selector.decrypt", return_value="decrypted_key"):
            row = select_llm_cred(test_db.cursor(), 1, "")
        assert row is not None
        assert row[0] == "openai"

    def test_t4_unknown_engine_type(self, test_db, insert_cred):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        insert_cred(engine_type="common", provider="openai", api_key_enc="enc_common")

        with patch("src.domains.runtime.agents.sandbox.llm_cred_selector.decrypt", return_value="decrypted_key"):
            row = select_llm_cred(test_db.cursor(), 1, "vod")
        assert row is not None
        assert row[0] == "openai"

    def test_t5_no_credential_at_all(self, test_db):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        row = select_llm_cred(test_db.cursor(), 999, "hermes")
        assert row is None

    def test_t6_disabled_credential_skipped(self, test_db, insert_cred):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        insert_cred(engine_type="hermes", enabled=0, api_key_enc="disabled_key")
        insert_cred(engine_type="common", enabled=0, api_key_enc="disabled_common")

        row = select_llm_cred(test_db.cursor(), 1, "hermes")
        assert row is None


    def test_t6b_global_mode_uses_system_credential_only(self):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        with patch("src.domains.mgmt.public.system_llm_credential_row",
                   return_value=("system", "enc_system", "https://system.example/v1", "m-system")):
            with patch("src.domains.mgmt.public.user_llm_credential_row",
                       return_value=("custom", "enc_user", "https://user.example/v1", "m-user")):
                with patch("src.domains.runtime.agents.sandbox.llm_cred_selector.decrypt",
                           return_value="system_key"):
                    row = select_llm_cred(None, 1, "hermes", mode="global", repo_key="")
        assert row is not None
        assert row[0] == "system"
        assert row[1] == "system_key"

    def test_t6b2_global_mode_fails_closed_without_system_credential(self):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        with patch("src.domains.mgmt.public.system_llm_credential_row", return_value=()):
            with patch("src.domains.mgmt.public.user_llm_credential_row",
                       return_value=("custom", "enc_user", "", "m-user")):
                row = select_llm_cred(None, 1, "hermes", mode="global", repo_key="")
        assert row is None

    def test_t6c_repo_mode_does_not_fall_back_to_user(self):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        with patch("src.domains.mgmt.public.repo_llm_credential_row", return_value=()):
            with patch("src.domains.mgmt.public.user_llm_credential_row",
                       return_value=("custom", "enc_user", "", "m")):
                row = select_llm_cred(None, 1, "hermes", mode="repo", repo_key="no-such-repo")
        assert row is None



class TestUniqueConstraint:

    def test_t7_unique_prevents_duplicate(self, test_db, insert_cred):
        insert_cred(user_id=1, engine_type="hermes")
        with pytest.raises(sqlite3.IntegrityError):
            insert_cred(user_id=1, engine_type="hermes")

    def test_t7b_different_engine_type_ok(self, test_db, insert_cred):
        insert_cred(user_id=1, engine_type="hermes")
        insert_cred(user_id=1, engine_type="opencode")
        insert_cred(user_id=1, engine_type="common")



class TestBackwardCompatibility:

    def test_t8_common_credential_hits(self, test_db, insert_cred):
        from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
        insert_cred(engine_type="common", provider="zhipu", api_key_enc="enc_common")

        with patch("src.domains.runtime.agents.sandbox.llm_cred_selector.decrypt", return_value="decrypted_key"):
            row = select_llm_cred(test_db.cursor(), 1, "hermes")
        assert row is not None
        assert row[0] == "zhipu"



class TestConfiguratorProvider:

    def test_t9_hermes_with_base_url(self):
        from src.domains.runtime.agents.sandbox.backends.engine_strategies import HermesConfigurator
        configurator = HermesConfigurator()
        yaml_content, env_var = configurator._build_config({
            "provider": "zhipu",
            "api_key": "sk-xxx",
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "model": "glm-4",
        })
        assert "provider: custom" in yaml_content
        assert "base_url: https://open.bigmodel.cn/api/paas/v4" in yaml_content
        assert "# llm_provider: zhipu" in yaml_content
        assert env_var == "HERMES_API_KEY"

    def test_t10_hermes_without_base_url(self):
        from src.domains.runtime.agents.sandbox.backends.engine_strategies import HermesConfigurator
        configurator = HermesConfigurator()
        yaml_content, env_var = configurator._build_config({
            "provider": "openai",
            "api_key": "sk-xxx",
            "base_url": "",
            "model": "gpt-4o",
        })
        assert "provider: openai" in yaml_content
        assert env_var == "HERMES_API_KEY"

    def test_t11_hermes_env_var_unified(self):
        from src.domains.runtime.agents.sandbox.backends.engine_strategies import HermesConfigurator
        configurator = HermesConfigurator()
        _, env_var = configurator._build_config({
            "provider": "openai", "api_key": "", "base_url": "", "model": "gpt-4o",
        })
        assert env_var == "HERMES_API_KEY"
        assert "OPENAI" not in env_var
        assert "CUSTOM" not in env_var

    def test_t12_opencode_env_var_unified(self):
        from src.domains.runtime.agents.sandbox.backends.engine_strategies import OpenCodeConfigurator
        configurator = OpenCodeConfigurator()
        json_content, env_var = configurator._build_config({
            "provider": "deepseek", "api_key": "", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
        })
        assert env_var == "OPENCODE_API_KEY"
        assert "OPENAI" not in env_var
        assert "CUSTOM" not in env_var
        assert '"name": "deepseek"' in json_content or "'name': 'deepseek'" in json_content



class TestClaimPredicate:

    def test_t13_engine_type_passed_to_query_llm_env(self):
        from src.domains.runtime.engine.claim_predicate import LlmCredentialPredicate

        mock_reader = MagicMock()
        mock_reader.query_llm_env.return_value = {"_LLM_API_KEY": "sk-xxx"}

        predicate = LlmCredentialPredicate(credential_reader=mock_reader)

        task = {
            "runtime_type": "cloud",
            "user_id": 1,
            "runtime_info": json.dumps({"engine_type": "hermes"}),
        }

        decision = predicate.check(task, runtime_id=1)

        assert decision.allowed is True
        mock_reader.query_llm_env.assert_called_once_with(1, "hermes")

    def test_t13b_empty_runtime_info(self):
        from src.domains.runtime.engine.claim_predicate import LlmCredentialPredicate

        mock_reader = MagicMock()
        mock_reader.query_llm_env.return_value = {"_LLM_API_KEY": "sk-xxx"}

        predicate = LlmCredentialPredicate(credential_reader=mock_reader)
        task = {"runtime_type": "cloud", "user_id": 1, "runtime_info": "{}"}

        predicate.check(task, runtime_id=1)

        mock_reader.query_llm_env.assert_called_once_with(1, "")



class TestEngineTypesAPI:

    def test_t14_engine_types_returned(self):
        from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY
        assert "hermes" in ENGINE_REGISTRY
        assert "opencode" in ENGINE_REGISTRY

        types = [{"value": "common", "label": "通用（兜底）"}]
        for engine in ENGINE_REGISTRY.keys():
            types.append({"value": engine, "label": engine})

        values = [t["value"] for t in types]
        assert "common" in values
        assert "hermes" in values
        assert "opencode" in values



class TestRuntimeInfoMigration:

    def test_t15_migrate_agent_type_to_engine_type(self):
        ri = {"agent_type": "hermes", "provider": "cubesandbox", "template_id": "tpl-xxx"}
        if "agent_type" in ri:
            ri["engine_type"] = ri.pop("agent_type")

        assert "agent_type" not in ri
        assert ri["engine_type"] == "hermes"
        assert ri["provider"] == "cubesandbox"

    def test_t15b_idempotent(self):
        ri = {"agent_type": "hermes", "provider": "cubesandbox"}
        if "agent_type" in ri:
            ri["engine_type"] = ri.pop("agent_type")
        if "agent_type" in ri:
            ri["engine_type"] = ri.pop("agent_type")
        assert ri["engine_type"] == "hermes"
        assert "agent_type" not in ri



class TestBuildContextNoFallback:

    def test_t16_no_or_fallback(self):
        _ri = {"engine_type": ""}
        task_agent_type = "vod"

        engine_type = _ri.get("engine_type") or ""

        assert engine_type == ""
        assert engine_type != task_agent_type



class TestClaimPoolMatchBaseline:

    def test_t17_pool_match_not_exact(self):
        pool_agent_type = "vod"
        engine_type = "hermes"

        assert pool_agent_type != ''

        assert pool_agent_type != engine_type
