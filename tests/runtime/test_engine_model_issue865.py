import json
import os

import pytest
from fastapi.testclient import TestClient

import shutil as _shutil


def _zstd_cli_missing() -> bool:
    return _shutil.which("zstd") is None


from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine.engine_model import detect_engine_model

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
ZH_PATH = os.path.join(ROOT, "src", "api", "frontend", "shell", "locales", "zh", "runtimes.json")
EN_PATH = os.path.join(ROOT, "src", "api", "frontend", "shell", "locales", "en", "runtimes.json")


def _make_token(name="test865-worker"):
    import hashlib
    import secrets
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), name, "global"))
        db.commit()
    return token


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%'")
        db.cursor().execute("DELETE FROM obs_llm_usage WHERE engine_id IN "
                            "(SELECT id FROM agent_runtimes WHERE name LIKE 'test_%')")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test865-%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM obs_llm_usage WHERE engine_id IN "
                            "(SELECT id FROM agent_runtimes WHERE name LIKE 'test_%')")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test865-%'")
        db.commit()


@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


class TestDetectEngineModel:
    def _stub_expanduser(self, monkeypatch, home):
        import src.domains.runtime.engine.engine_model as em
        monkeypatch.setattr(em.os.path, "expanduser", lambda p: {
            "~/.hermes/config.yaml": str(home / ".hermes/config.yaml"),
            "~/.config/opencode/opencode.json": str(home / ".config/opencode/opencode.json"),
            "~/.codeartsdoer/codearts_cli.json": str(home / ".codeartsdoer/codearts_cli.json"),
        }.get(p, p))

    def test_hermes_yaml(self, tmp_path, monkeypatch):
        home = tmp_path / "h"
        home.mkdir()
        her = home / ".hermes"
        her.mkdir()
        (her / "config.yaml").write_text(
            "model:\n  default: glm-5.3\n  provider: custom\n  base_url: https://x/v1\n  api_key: ${K}\n",
            encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(her))
        monkeypatch.delenv("CODEARTS_MODEL", raising=False)
        self._stub_expanduser(monkeypatch, home)
        assert detect_engine_model("hermes") == "glm-5.3"

    def test_opencode_json(self, tmp_path, monkeypatch):
        home = tmp_path / "h"
        (home / ".config/opencode").mkdir(parents=True)
        (home / ".config/opencode/opencode.json").write_text(
            json.dumps({"provider": {"deepseek": {"options": {"apiKey": "sk-secret"}}},
                        "model": "deepseek/glm-5.3"}), encoding="utf-8")
        monkeypatch.delenv("HERMES_HOME", raising=False)
        monkeypatch.delenv("CODEARTS_MODEL", raising=False)
        self._stub_expanduser(monkeypatch, home)
        assert detect_engine_model("opencode") == "deepseek/glm-5.3"
        assert "sk-" not in detect_engine_model("opencode")

    def test_codearts_env_priority_and_json(self, tmp_path, monkeypatch):
        home = tmp_path / "h"
        (home / ".codeartsdoer").mkdir(parents=True)
        (home / ".codeartsdoer/codearts_cli.json").write_text(
            json.dumps({"model": "opengw/glm-5.2"}), encoding="utf-8")
        self._stub_expanduser(monkeypatch, home)
        monkeypatch.setenv("CODEARTS_MODEL", "modelarts/env-model")
        assert detect_engine_model("codearts") == "modelarts/env-model"
        monkeypatch.delenv("CODEARTS_MODEL")
        assert detect_engine_model("codearts") == "opengw/glm-5.2"

    def test_missing_files_and_unknown_degrade_to_empty(self, tmp_path, monkeypatch):
        home = tmp_path / "empty"
        home.mkdir()
        self._stub_expanduser(monkeypatch, home)
        monkeypatch.delenv("HERMES_HOME", raising=False)
        monkeypatch.delenv("CODEARTS_MODEL", raising=False)
        for name in ("hermes", "opencode", "codearts"):
            assert detect_engine_model(name) == "", f"{name} 缺文件应降级为空串"
        assert detect_engine_model("codex") == ""
        assert detect_engine_model("") == ""

    def test_hermes_no_yaml_dependency(self, tmp_path, monkeypatch):
        home = tmp_path / "h"
        her = home / ".hermes"
        her.mkdir(parents=True)
        (her / "config.yaml").write_text(
            "database:\n  journal_mode: wal\nmodel:\n  default: deepseek-v4-flash\n  provider: custom\n",
            encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(her))
        import builtins
        real_import = builtins.__import__

        def _no_yaml(name, *a, **kw):
            if name == "yaml":
                raise ImportError("no yaml in worker env")
            return real_import(name, *a, **kw)
        monkeypatch.setattr(builtins, "__import__", _no_yaml)
        try:
            assert detect_engine_model("hermes") == "deepseek-v4-flash"
        finally:
            monkeypatch.undo()
            monkeypatch.setenv("HERMES_HOME", str(her))


class TestAishellDshModel:

    _PROFILE = (
        "- id: unrelated-patch\n"
        "  config:\n"
        "    model: should-not-be-used\n"
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: internal-gw\n"
        "    model: glm-5.3\n"
        "    apiKeyEnv: INTERNAL_KEY_ENV\n"
        "    baseUrl: https://internal.example/v1\n"
    )

    def _write_profile(self, tmp_path, data):
        home = tmp_path / "aishell"
        acp = home / "profiles" / "acp"
        acp.mkdir(parents=True)
        path = acp / "default.patch.yml"
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")
        return home

    def _block_yaml(self, monkeypatch):
        import builtins
        real_import = builtins.__import__

        def _no_yaml(name, *a, **kw):
            if name == "yaml":
                raise ImportError("no yaml in worker env")
            return real_import(name, *a, **kw)

        monkeypatch.setattr(builtins, "__import__", _no_yaml)

    def test_block_yaml_parses_agent_default_model(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import _aishell_dsh_model

        home = self._write_profile(tmp_path, self._PROFILE)
        monkeypatch.setenv("AISHELL_HOME", str(home))
        got = _aishell_dsh_model()
        assert got == "glm-5.3"
        assert "INTERNAL_KEY" not in got and "internal.example" not in got

    def test_no_pyyaml_regex_fallback(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import _aishell_dsh_model

        home = self._write_profile(tmp_path, self._PROFILE)
        monkeypatch.setenv("AISHELL_HOME", str(home))
        self._block_yaml(monkeypatch)
        assert _aishell_dsh_model() == "glm-5.3"

    def test_gbk_encoded_profile(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import _aishell_dsh_model

        text = "# 中文注释：默认模型配置\n" + self._PROFILE
        home = self._write_profile(tmp_path, text.encode("gbk"))
        monkeypatch.setenv("AISHELL_HOME", str(home))
        assert _aishell_dsh_model() == "glm-5.3"

    def test_crlf_profile_regex_fallback(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import _aishell_dsh_model

        home = self._write_profile(tmp_path, self._PROFILE.replace("\n", "\r\n"))
        monkeypatch.setenv("AISHELL_HOME", str(home))
        self._block_yaml(monkeypatch)
        assert _aishell_dsh_model() == "glm-5.3"

    def test_missing_profile_degrades_to_empty(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import _aishell_dsh_model

        home = tmp_path / "empty"
        home.mkdir()
        monkeypatch.setenv("AISHELL_HOME", str(home))
        assert _aishell_dsh_model() == ""

    def test_multiple_profiles_degrade_to_unknown(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import _aishell_dsh_model

        acp = tmp_path / "aishell" / "profiles" / "acp"
        acp.mkdir(parents=True)
        (acp / "a.patch.yml").write_text(self._PROFILE, encoding="utf-8")
        (acp / "b.patch.yml").write_text(self._PROFILE, encoding="utf-8")
        monkeypatch.setenv("AISHELL_HOME", str(tmp_path / "aishell"))
        assert _aishell_dsh_model() == ""


class TestRegisterWithModel:
    def test_register_persists_model(self, client):
        token = _make_token()
        headers = {"Authorization": f"Bearer {token}"}
        body = {"device_name": "ci-865", "runtimes": [
            {"name": "test_opencode", "version": "v1", "healthy": True, "model": "deepseek/glm-5.3"}]}
        r = client.post("/api/runtime/register", json=body, headers=headers)
        assert r.status_code == 200
        rid = r.json()["runtimes"][0]["id"]
        with db_lock:
            row = db.cursor().execute(
                "SELECT model_name, model_source, model_reported_at FROM agent_runtimes WHERE id=?",
                (rid,)).fetchone()
        assert row[0] == "deepseek/glm-5.3"
        assert row[1] == "worker_report"
        assert row[2]

    def test_empty_model_does_not_overwrite(self, client):
        token = _make_token()
        headers = {"Authorization": f"Bearer {token}"}
        body = {"device_name": "ci-865b", "runtimes": [
            {"name": "test_hermes", "healthy": True, "model": "glm-5.3"}]}
        r = client.post("/api/runtime/register", json=body, headers=headers)
        rid = r.json()["runtimes"][0]["id"]
        body2 = {"device_name": "ci-865b", "runtimes": [{"name": "test_hermes", "healthy": True}]}
        r2 = client.post("/api/runtime/register", json=body2, headers=headers)
        assert r2.status_code == 200
        with db_lock:
            row = db.cursor().execute(
                "SELECT model_name FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        assert row[0] == "glm-5.3"

    def test_update_combines_role_tags_and_model(self, client):
        token = _make_token("test865-combo")
        headers = {"Authorization": f"Bearer {token}"}
        first = {"device_name": "ci-865-combo", "cli_version": "worker-1.0",
                 "runtimes": [{"name": "test_aishell_dsh", "version": "v1", "healthy": True}]}
        r1 = client.post("/api/runtime/register", json=first, headers=headers)
        assert r1.status_code == 200, r1.text
        rid = r1.json()["runtimes"][0]["id"]
        second = {"device_name": "ci-865-combo", "cli_version": "worker-2.0",
                  "runtimes": [{"name": "test_aishell_dsh", "version": "v2", "healthy": True,
                                "role_tags": ["CODING", " Vod ", ""], "model": "glm-5.3"}]}
        r2 = client.post("/api/runtime/register", json=second, headers=headers)
        assert r2.status_code == 200, r2.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT role_tags, model_name, model_source, worker_version, version "
                "FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        assert json.loads(row[0]) == ["coding", "vod"]
        assert row[1] == "glm-5.3"
        assert row[2] == "worker_report"
        assert row[3] == "worker-2.0"
        assert row[4] == "v2"


class TestAishellDshCapabilityGuard:

    def test_capable_empty_path(self):
        from src.domains.runtime.agents import aishell_acp
        assert aishell_acp.aishell_dsh_capable("") is False

    def test_capable_true_on_acp_help(self, monkeypatch):
        import subprocess as sp
        from src.domains.runtime.agents import aishell_acp
        aishell_acp.aishell_dsh_capable._cache.clear()
        class _R:
            returncode = 0
            stdout = "Serve automation clients over Agent Client Protocol stdio."
            stderr = ""
        monkeypatch.setattr(sp, "run", lambda *a, **k: _R())
        assert aishell_acp.aishell_dsh_capable("/fake/aishell-true") is True

    def test_capable_false_on_missing_acp(self, monkeypatch):
        import subprocess as sp
        from src.domains.runtime.agents import aishell_acp
        aishell_acp.aishell_dsh_capable._cache.clear()
        class _R:
            returncode = 1
            stdout = "unknown command"
            stderr = ""
        monkeypatch.setattr(sp, "run", lambda *a, **k: _R())
        assert aishell_acp.aishell_dsh_capable("/fake/aishell-neg") is False

    def test_capable_false_on_timeout_or_error(self, monkeypatch):
        import subprocess as sp
        from src.domains.runtime.agents import aishell_acp
        aishell_acp.aishell_dsh_capable._cache.clear()
        def _boom(*a, **k):
            raise sp.TimeoutExpired(cmd="aishell", timeout=20)
        monkeypatch.setattr(sp, "run", _boom)
        assert aishell_acp.aishell_dsh_capable("/fake/aishell-tmo") is False

    def test_discover_drops_fake_cli(self, monkeypatch):
        import src.domains.runtime.engine.os_adapter as osa
        import src.domains.runtime.agents.executor as ex
        monkeypatch.setattr(osa, "find_cli_candidates",
                            lambda cli: ["/fake/aishell"] if cli == "aishell" else [])
        from src.domains.runtime.agents import aishell_acp
        monkeypatch.setattr(aishell_acp, "aishell_dsh_capable", lambda p: False)
        found = {e["name"]: e for e in ex.discover_backends()}
        assert found["aishell-dsh"]["installed"] is False
        assert found["aishell-dsh"]["cli_path"] == ""

    def test_discover_keeps_real_cli(self, monkeypatch):
        import src.domains.runtime.engine.os_adapter as osa
        import src.domains.runtime.agents.executor as ex
        monkeypatch.setattr(osa, "find_cli_candidates",
                            lambda cli: ["/real/aishell"] if cli == "aishell" else [])
        from src.domains.runtime.agents import aishell_acp
        monkeypatch.setattr(aishell_acp, "aishell_dsh_capable", lambda p: True)
        found = {e["name"]: e for e in ex.discover_backends()}
        assert found["aishell-dsh"]["installed"] is True
        assert found["aishell-dsh"]["cli_path"] == "/real/aishell"

    def test_register_skips_not_installed(self, client):
        token = _make_token("test865-capguard")
        headers = {"Authorization": f"Bearer {token}"}
        payload = {"device_name": "ci-865-capguard", "cli_version": "worker-1.0",
                   "runtimes": [{"name": "test_fake_aishell", "version": "v1",
                                 "healthy": True, "installed": False},
                                {"name": "test_real_engine_cap", "version": "v1",
                                 "healthy": True, "installed": True}]}
        r = client.post("/api/runtime/register", json=payload, headers=headers)
        assert r.status_code == 200, r.text
        names = {rt["name"]: rt["id"] for rt in r.json()["runtimes"]}
        assert "test_real_engine_cap" in names
        assert "test_fake_aishell" not in names
        with db_lock:
            rows = db.cursor().execute(
                "SELECT name FROM agent_runtimes WHERE credential_id="
                "(SELECT id FROM runtime_credentials WHERE device_name='ci-865-capguard')"
            ).fetchall()
        assert [r[0] for r in rows] == ["test_real_engine_cap"]


class TestRecentModelsAggregation:
    def _seed(self):
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes (credential_id, name, scope, installed, status) "
                      "VALUES (0, 'test_agg_engine', 'global', 1, 'online')")
            rid = c.lastrowid
            rows = []
            for i, (mkey, mraw, cnt) in enumerate([
                    ("glm-5.3", "glm-5.3", 5),
                    ("deepseek-v4-flash", "deepseek-v4-flash", 9),
                    ("glm-5.2", "glm-5.2", 3),
                    ("old-model", "old-model", 1)]):
                for j in range(cnt):
                    rows.append((rid, mkey, mraw, f"2026-11-0{i + 1}T10:00:{j:02d}+00:00"))
            c.executemany(
                "INSERT INTO obs_llm_usage (dedup_key, task_id, engine_id, model_key, model_raw, created_at) "
                "VALUES (?,?,?,?,?,?)",
                [(f"test865:{rid}:{i}", f"task865-{rid}-{i}", eng, mk, mr, ts)
                 for i, (eng, mk, mr, ts) in enumerate(rows)])
            db.commit()
        return rid

    def test_batch_group_by_no_n_plus_1(self):
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime, _RECENT_MODELS_TOP_N
        import src.kernel.session_manager as sm
        rid = self._seed()
        calls = {"n": 0}
        real_db = sm.db

        class _CountingCursor:
            def __init__(self, cur):
                self._cur = cur

            def execute(self, *a, **kw):
                calls["n"] += 1
                return self._cur.execute(*a, **kw)

            def __getattr__(self, name):
                return getattr(self._cur, name)

        class _CountingDB:
            def cursor(self):
                return _CountingCursor(real_db.cursor())

            def __getattr__(self, name):
                return getattr(real_db, name)

        monkey_db = _CountingDB()
        sm.db = monkey_db
        try:
            out = _recent_models_by_runtime([rid])
        finally:
            sm.db = real_db
        assert calls["n"] == 1, f"聚合应单条 SQL（实际 {calls['n']} 条）= 无 N+1"
        top = out[rid]
        assert len(top) == _RECENT_MODELS_TOP_N
        assert top[0]["model"] == "deepseek-v4-flash" and top[0]["count"] == 9
        assert top[1]["model"] == "glm-5.3"
        assert all("api_key" not in json.dumps(t) for t in top)

    def test_empty_ids_returns_empty_without_query(self):
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime
        assert _recent_models_by_runtime([]) == {}
        assert _recent_models_by_runtime(None) == {}

    def test_unknown_and_empty_models_normalized(self):
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime
        rid2 = -1
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes (credential_id, name, scope, installed, status) "
                      "VALUES (0, 'test_agg_unknown', 'global', 1, 'online')")
            rid = c.lastrowid
            rows = [
                ("unknown", "unknown", 430),
                ("unknown", "deepseek-v4-flash", 8),
                ("", "", 6),
                ("glm-5.3", "glm-5.3", 5),
            ]
            data = []
            for i, (mk, mr, cnt) in enumerate(rows):
                for j in range(cnt):
                    data.append((f"t6456:{rid}:{i}:{j}", f"task6456-{rid}-{i}-{j}",
                                 rid, mk, mr, f"2026-12-09T10:{i:02d}:{j:02d}+00:00"))
            c.executemany(
                "INSERT INTO obs_llm_usage (dedup_key, task_id, engine_id, model_key, model_raw, created_at) "
                "VALUES (?,?,?,?,?,?)", data)
            db.commit()
        try:
            out = _recent_models_by_runtime([rid])
            models = [r["model"] for r in out.get(rid, [])]
            assert models == ["deepseek-v4-flash", "glm-5.3"]
            assert out[rid][0]["count"] == 8

            with db_lock:
                c = db.cursor()
                c.execute("INSERT INTO agent_runtimes (credential_id, name, scope, installed, status) "
                          "VALUES (0, 'test_agg_only_unknown', 'global', 1, 'online')")
                rid2 = c.lastrowid
                c.executemany(
                    "INSERT INTO obs_llm_usage (dedup_key, task_id, engine_id, model_key, model_raw, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    [(f"t6456:{rid2}:{j}", f"task6456-{rid2}-{j}", rid2, "unknown", "unknown",
                      f"2026-12-09T11:00:{j:02d}+00:00") for j in range(3)])
                db.commit()
            got2 = _recent_models_by_runtime([rid2])
            assert got2.get(rid2, []) == []
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM obs_llm_usage WHERE engine_id IN (?,?)", (rid, rid2))
                c.execute("DELETE FROM agent_runtimes WHERE id IN (?,?)", (rid, rid2))
                db.commit()


class TestI18nKeys:
    def test_zh_en_have_model_keys(self):
        zh = json.load(open(ZH_PATH, encoding="utf-8"))["label"]
        en = json.load(open(EN_PATH, encoding="utf-8"))["label"]
        for k in ("model", "model_configured", "model_last_used", "recent_models",
                  "recent_models_empty", "model_used_count"):
            assert k in zh and k in en, f"i18n key 缺失: {k}"
            assert zh[k] and en[k]
        assert "{{count}}" in zh["model_used_count"] and "{{count}}" in en["model_used_count"]


class TestAishellDshUsageUpdate:

    def test_usage_update_emits_usage_message(self):
        from src.domains.runtime.agents.aishell_acp import _AishellACPClient
        got = []
        cli = _AishellACPClient.__new__(_AishellACPClient)
        cli.on_message = lambda t, c: got.append((t, c))
        cli._handle_notification({"method": "session/update",
                                  "params": {"update": {"sessionUpdate": "usage_update",
                                                        "used": 12000, "size": 100000}}})
        assert got and got[0][0] == "usage"
        assert "12000" in got[0][1].replace(",", "")
        assert "100000" in got[0][1].replace(",", "")
        assert "12%" in got[0][1]

    def test_usage_update_malformed_silent(self):
        from src.domains.runtime.agents.aishell_acp import _AishellACPClient
        got = []
        cli = _AishellACPClient.__new__(_AishellACPClient)
        cli.on_message = lambda t, c: got.append((t, c))
        cli._handle_notification({"method": "session/update",
                                  "params": {"update": {"sessionUpdate": "usage_update"}}})
        assert got == []


class TestEventEngineModelState:

    def test_running_task_is_pending_not_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("running", "t_1", [], "hwcloud") == "pending"

    def test_pending_self_report_task_is_pending_not_missing(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("pending_self_report", "t_1", [], "hwcloud") == "pending"

    def test_collected_wins_over_pending(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("running", "t_1", [{"model": "m"}], "hwcloud") == "collected"

    def test_finished_with_rows_is_collected(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("completed", "t_1", [{"model": "m"}], "hwcloud") == "collected"

    def test_finished_without_rows_on_collecting_engine_is_missing(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("completed", "t_1", [], "hwcloud") == "missing"

    def test_failed_task_without_rows_is_interrupted_not_missing(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("timeout_failed", "t_1", [], "hwcloud") == "interrupted"
        assert engine_model_state("failed", "t_1", [], "hwcloud") == "interrupted"

    def test_completed_without_rows_stays_missing(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("completed", "t_1", [], "hwcloud") == "missing"

    def test_engine_without_usage_collector_is_unsupported(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("completed", "t_1", [], "codearts") == "unsupported"

    def test_instance_names_resolve_to_engine_key_not_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        for name in ("dsh:template:openai:42", "aishell-worker-b9046cf4f8f44ab-0",
                     "atomcode:template:x:1"):
            assert engine_model_state("completed", "t_1", [], name) != "unknown", name
            assert engine_model_state("failed", "t_1", [], name) != "unknown", name

    def test_default_and_ghost_engines_not_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("completed", "t_1", [], "opencode") == "missing"
        assert engine_model_state("failed", "t_1", [], "opencode") == "interrupted"
        assert engine_model_state("completed", "t_1", [], "opencode-worker-x") == "missing"
        assert engine_model_state("completed", "t_1", [], "cursor") == "unsupported"

    def test_unmatched_instance_name_stays_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("completed", "t_1", [], "zzz-worker-999") == "unknown"

    def test_no_task_is_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("", "", [], "") == "unknown"


class TestHwcloudLogFallback:

    def test_host_log_fallback_and_watermark(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setenv("HOME", str(tmp_path))
        host = tmp_path / ".hwcloud" / "logs" / "hwcloud.log"
        host.parent.mkdir(parents=True)
        host.write_text('{"msg": "agent end", "model": "old-model", "cwd": "/tmp/ws", '
                        '"prompt_tokens": 1, "completion_tokens": 1}\n', encoding="utf-8")
        col = uc.UsageCollector("hwcloud", cwd="/tmp/ws", session_id="s1")
        col.start()
        with open(host, "a", encoding="utf-8") as f:
            f.write('{"msg": "agent end", "model": "deepseek-v4.1-flash-1017", '
                    '"cwd": "/tmp/ws", "prompt_tokens": 10, "completion_tokens": 7}\n')
        recs = col.finish()
        assert [(r["model"], r["input"], r["output"]) for r in recs] == \
               [("deepseek-v4.1-flash-1017", 10, 7)]

    def test_host_log_skips_other_cwd_when_field_present(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setenv("HOME", str(tmp_path))
        host = tmp_path / ".hwcloud" / "logs" / "hwcloud.log"
        host.parent.mkdir(parents=True)
        host.write_text("", encoding="utf-8")
        col = uc.UsageCollector("hwcloud", cwd="/tmp/mine", session_id="s1")
        col.start()
        with open(host, "a", encoding="utf-8") as f:
            f.write('{"msg": "agent end", "model": "m-other", "cwd": "/tmp/other", '
                    '"prompt_tokens": 5, "completion_tokens": 5}\n')
            f.write('{"msg": "agent end", "model": "m-mine", "cwd": "/tmp/mine", '
                    '"prompt_tokens": 9, "completion_tokens": 3}\n')
        recs = col.finish()
        assert [(r["model"], r["input"]) for r in recs] == [("m-mine", 9)]


@pytest.mark.skipif(_zstd_cli_missing(), reason="zstd CLI not installed (zstandard-pkg-only env)")
class TestAishellSessionUsageParse:

    def test_parse_real_shaped_fixture(self, tmp_path):
        import json as _json
        import subprocess as _sp
        from src.domains.runtime.engine.usage_collect import parse_aishell_session_usage
        home = tmp_path / "sessions"
        d = home / "--tmp-fake-task--" / "sid-1"
        d.mkdir(parents=True)
        lines = [
            {"type": "system/message", "data": {"x": 1}},
            {"type": "assistant/message", "data": {"message": {"source": {"replayState": {
                "response": {"usage": {"inputTokens": 100, "outputTokens": 20,
                                       "totalTokens": 120, "cacheReadTokens": 30}}}}}}},
            {"type": "assistant/message", "data": {"message": {"source": {"replayState": {
                "response": {"usage": {"inputTokens": 50, "outputTokens": 10,
                                       "totalTokens": 60, "cacheReadTokens": 0}}}}}}},
            "{'type': 'broken-line",
        ]
        raw = "\n".join(_json.dumps(l, ensure_ascii=False) if isinstance(l, dict) else l for l in lines)
        f = d / "session.v4.jsonl.zstd"
        p = _sp.run(["zstd", "-o", str(f)], input=raw.encode(), capture_output=True)
        assert p.returncode == 0
        recs = parse_aishell_session_usage("/tmp/fake/task", "sid-1", sessions_root=str(home))
        assert [(r["input"], r["output"], r["total"], r["cache_read"]) for r in recs] == \
               [(100, 20, 120, 30), (50, 10, 60, 0)]

    def test_parse_extracts_model_and_turn(self, tmp_path):
        import json as _json
        import subprocess as _sp
        from src.domains.runtime.engine.usage_collect import parse_aishell_session_usage
        home = tmp_path / "sessions"
        d = home / "--tmp-fake-task--" / "sid-1"
        d.mkdir(parents=True)

        def _line(model_holder, tokens):
            return _json.dumps({"type": "assistant/message", "data": {"message": {
                "modelID": model_holder, "source": {"replayState": {"response": {
                    "usage": {"inputTokens": tokens, "outputTokens": 2,
                              "totalTokens": tokens + 2}}}}}}})

        raw = "\n".join([
            _line("deepseek-v4-flash", 100),
            _line("glm-5.3", 50),
        ])
        f = d / "session.v4.jsonl.zstd"
        p = _sp.run(["zstd", "-o", str(f)], input=raw.encode(), capture_output=True)
        assert p.returncode == 0
        recs = parse_aishell_session_usage("/tmp/fake/task", "sid-1", sessions_root=str(home))
        assert [(r["model"], r["turn"]) for r in recs] == \
               [("deepseek-v4-flash", 1), ("glm-5.3", 2)]

    def test_parse_missing_model_normalized_to_unknown(self, tmp_path):
        import json as _json
        import subprocess as _sp
        from src.domains.runtime.engine.usage_collect import parse_aishell_session_usage
        home = tmp_path / "sessions"
        d = home / "--tmp-fake-task--" / "sid-1"
        d.mkdir(parents=True)
        raw = "\n".join([
            _json.dumps({"data": {"usage": {"inputTokens": 10, "outputTokens": 2}}}),
            _json.dumps({"nested": {"deep": {"modelId": "x", "usage": {
                "inputTokens": 5, "outputTokens": 1}}}}),
        ])
        f = d / "session.v4.jsonl.zstd"
        p = _sp.run(["zstd", "-o", str(f)], input=raw.encode(), capture_output=True)
        assert p.returncode == 0
        recs = parse_aishell_session_usage("/tmp/fake/task", "sid-1", sessions_root=str(home))
        assert [(r["model"], r["turn"]) for r in recs] == [("unknown", 1), ("x", 2)]

    def test_model_attribution_scoped_to_usage_ancestor_chain(self, tmp_path):
        import json as _json
        import subprocess as _sp
        from src.domains.runtime.engine.usage_collect import parse_aishell_session_usage
        home = tmp_path / "sessions"
        d = home / "--tmp-fake-task--" / "sid-1"
        d.mkdir(parents=True)
        evt = {"type": "assistant/message", "data": {"message": {
            "unrelated": {"model": "decoy-first-seen"},
            "segA": {"model": "model-A", "replayState": {
                "usage": {"inputTokens": 11, "outputTokens": 2, "totalTokens": 13}}},
            "segB": {"modelId": "model-B", "replayState": {
                "usage": {"inputTokens": 7, "outputTokens": 1, "totalTokens": 8}}},
            "segC": {"replayState": {
                "usage": {"inputTokens": 3, "outputTokens": 1, "totalTokens": 4}}},
        }}}
        f = d / "session.v4.jsonl.zstd"
        p = _sp.run(["zstd", "-o", str(f)], input=_json.dumps(evt).encode(),
                    capture_output=True)
        assert p.returncode == 0
        recs = parse_aishell_session_usage("/tmp/fake/task", "sid-1", sessions_root=str(home))
        assert [(r["model"], r["input"]) for r in recs] == \
               [("model-A", 11), ("model-B", 7), ("decoy-first-seen", 3)]

    def test_missing_session_file_empty(self):
        from src.domains.runtime.engine.usage_collect import parse_aishell_session_usage
        assert parse_aishell_session_usage("/nonexistent/cwd", "no-such-sid") == []

    def test_collector_aishell_dsh_returns_records(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        calls = []
        def _fake(c, s, sessions_root="", session_file=""):
            calls.append(1)
            return [{"input": 1, "output": 2}] if len(calls) > 1 else []
        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake)
        col = uc.UsageCollector("aishell-dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col.finish() == [{"input": 1, "output": 2, "_tier": "ledger"}]

    def test_collector_resume_watermark_incremental(self, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc, "parse_aishell_session_usage",
                            lambda c, s, sessions_root="", session_file="":
                            [{"input": 1, "output": 2}, {"input": 3, "output": 4}])
        col = uc.UsageCollector("aishell-dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col.finish() == []
        def _grown(c, s, sessions_root="", session_file=""):
            return [{"input": 1, "output": 2}, {"input": 3, "output": 4}, {"input": 5, "output": 6}]
        monkeypatch.setattr(uc, "parse_aishell_session_usage", _grown)
        assert col.finish() == [{"input": 5, "output": 6, "_tier": "ledger"}]


class TestAtomcodeSessionUsageParse:

    def _write_events(self, root, sid, lines, cwd_key="wk-1"):
        import json as _json
        d = root / cwd_key
        d.mkdir(parents=True)
        (d / f"{sid}.events").write_text(
            "\n".join(_json.dumps(l) for l in lines) + "\n", encoding="utf-8")
        return str(d / f"{sid}.events")

    def test_parse_joins_model_by_turn_round_and_splits(self, tmp_path):
        from src.domains.runtime.engine.usage_collect import parse_atomcode_session_usage
        self._write_events(tmp_path, "s-1", [
            {"type": "request_header", "turn": 1, "round": 0,
             "header": {"cwd": "/tmp/wk", "model": "glm-5.3"}},
            {"type": "usage", "turn": 1, "round": 0,
             "prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 40},
            {"type": "request_header", "turn": 2, "round": 0,
             "header": {"cwd": "/tmp/wk", "model": "deepseek-v4"}},
            {"type": "usage", "turn": 2, "round": 0,
             "prompt_tokens": 10, "completion_tokens": 2, "cached_tokens": 4},
        ])
        recs = parse_atomcode_session_usage("/tmp/wk", sessions_root=str(tmp_path))
        assert [(r["model"], r["input"], r["output"], r["cache_read"], r["turn"]) for r in recs] == \
               [("glm-5.3", 60, 20, 40, 1), ("deepseek-v4", 6, 2, 4, 2)]

    def test_resume_new_file_sorted_before_old_keeps_records_distinguishable(self, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        from src.domains.insight.observability import llm_usage as lu

        def _usage(turn, prompt, completion):
            return {"type": "usage", "turn": turn, "round": 0,
                    "prompt_tokens": prompt, "completion_tokens": completion}

        def _header(turn, model):
            return {"type": "request_header", "turn": turn, "round": 0,
                    "header": {"cwd": "/tmp/wk", "model": model}}

        def _ledger_key(rec, source):
            suffix = str(rec.get("_source_suffix") or "").strip()
            eff_source = f"{source}:{suffix}" if (source and suffix) else source
            return lu.stable_seq(eff_source,
                                  lu.normalize_model(rec["model"]) or lu.MODEL_UNKNOWN,
                                  int(rec["turn"]))

        self._write_events(tmp_path, "b", [_header(1, "glm-5.3"), _usage(1, 10, 2)],
                           cwd_key="wk-1")
        monkeypatch_root = str(tmp_path)
        col = uc.UsageCollector("atomcode", cwd="/tmp/wk")
        col._atomcode_sessions_root = lambda: monkeypatch_root
        round1 = col.finish()
        assert len(round1) == 1 and round1[0]["turn"] == 1
        ledger_keys_round1 = {_ledger_key(r, "atomcode") for r in round1}

        col2 = uc.UsageCollector("atomcode", cwd="/tmp/wk")
        col2._atomcode_sessions_root = lambda: monkeypatch_root
        col2.start()
        self._write_events(tmp_path, "a", [_header(1, "glm-5.3"), _usage(1, 7, 1)],
                           cwd_key="wk-0")
        round2 = col2.finish()
        assert len(round2) == 1, "水位应只放行新会话文件 a 的新增记录"
        key2 = _ledger_key(round2[0], "atomcode")
        assert key2 not in ledger_keys_round1, \
            f"新记录撞已落库幂等键（将覆盖旧行丢 token）：{key2} vs {ledger_keys_round1}"

    def test_claim_by_header_cwd_and_unknown_when_no_header(self, tmp_path):
        from src.domains.runtime.engine.usage_collect import parse_atomcode_session_usage
        self._write_events(tmp_path, "other", [
            {"type": "request_header", "turn": 1, "round": 0,
             "header": {"cwd": "/elsewhere", "model": "x"}},
            {"type": "usage", "turn": 1, "round": 0,
             "prompt_tokens": 1, "completion_tokens": 1},
        ], cwd_key="wk-other")
        self._write_events(tmp_path, "s-2", [
            {"type": "request_header", "turn": 1, "round": 0,
             "header": {"cwd": "/tmp/wk"}},
            {"type": "usage", "turn": 1, "round": 0,
             "prompt_tokens": 5, "completion_tokens": 3, "cached_tokens": 0},
        ])
        recs = parse_atomcode_session_usage("/tmp/wk", sessions_root=str(tmp_path))
        assert [(r["model"], r["input"], r["output"]) for r in recs] == [("unknown", 5, 3)]
        assert parse_atomcode_session_usage("/tmp/no-such-cwd", sessions_root=str(tmp_path)) == []

    def test_collector_resume_watermark_per_file(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        f = str(tmp_path / "a.events")
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_atomcode_session_usage",
                            lambda c, sessions_root="": [
                                {"input": 1, "output": 2, "_session_file": f},
                                {"input": 3, "output": 4, "_session_file": f}])
        col = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col.start()
        assert col.finish() == []

        def _grown(c, sessions_root=""):
            return [{"input": 1, "output": 2, "_session_file": f},
                    {"input": 3, "output": 4, "_session_file": f},
                    {"input": 5, "output": 6, "_session_file": f}]
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", _grown)
        got = col.finish()
        assert [(r["input"], r["output"]) for r in got] == [(5, 6)]
        assert all("_session_file" not in r for r in got)



    def test_descriptor_dispatches_dsh_to_ledger_mode(self):
        from src.domains.runtime.engine.descriptor import get_registry
        assert get_registry().usage_mode("dsh") == "dsh_session"

    def test_detect_dsh_model_from_headless_profile(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import detect_engine_model
        p = tmp_path / ".dsh" / "profiles" / "headless"
        p.mkdir(parents=True)
        (p / "cordis.patch.yml").write_text(
            "- id: agent-default-model\n"
            "  name: \"@deepseek-ai/dsh-agent-default-model\"\n"
            "  config:\n"
            "    provider: demo-gw\n"
            "    model: deepseek-v4.1-flash-1017\n", encoding="utf-8")
        monkeypatch.setenv("DSH_HOME", str(tmp_path / ".dsh"))
        engine_model_mod = __import__("src.domains.runtime.engine.engine_model",
                                      fromlist=["_model_cache"])._model_cache
        engine_model_mod.clear()
        assert detect_engine_model("dsh") == "deepseek-v4.1-flash-1017"
        monkeypatch.setenv("DSH_HOME", str(tmp_path / "empty"))
        engine_model_mod.clear()
        assert detect_engine_model("dsh") == ""



    def test_detect_hwcloud_alias_uses_aishell_profile(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import detect_engine_model
        d = tmp_path / "aishell"
        (d / "profiles" / "acp").mkdir(parents=True)
        (d / "profiles" / "acp" / "cordis.patch.yml").write_text(
            "- id: agent-default-model\n"
            "  config:\n"
            "    provider: demo-gw\n"
            "    model: glm-5.3\n", encoding="utf-8")
        monkeypatch.setenv("AISHELL_HOME", str(d))
        engine_model_mod = __import__("src.domains.runtime.engine.engine_model",
                                      fromlist=["_model_cache"])._model_cache
        engine_model_mod.clear()
        assert detect_engine_model("hwcloud") == "glm-5.3"
        assert detect_engine_model("aishell") == "glm-5.3"
        monkeypatch.setenv("AISHELL_HOME", str(tmp_path / "empty"))
        engine_model_mod.clear()
        assert detect_engine_model("hwcloud") == ""

    def test_detect_codex_model_from_config(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine.engine_model import detect_engine_model
        d = tmp_path / ".codex"
        d.mkdir()
        (d / "config.toml").write_text(
            'model = "glm-5.3"\n'
            'model_provider = "demo-gw"\n'
            'approval_policy = "never"\n'
            '\n[model_providers.demo-gw]\n'
            'name = "Demo GW"\n'
            'base_url = "https://llm.example.com/v1"\n'
            'env_key = "OPENAI_API_KEY"\n', encoding="utf-8")
        monkeypatch.setenv("CODEX_HOME", str(d))
        engine_model_mod = __import__("src.domains.runtime.engine.engine_model",
                                      fromlist=["_model_cache"])._model_cache
        engine_model_mod.clear()
        assert detect_engine_model("codex") == "glm-5.3"
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty"))
        engine_model_mod.clear()
        assert detect_engine_model("codex") == ""



class TestSessionCloseOrderingGuard:

    def test_close_issued_before_stdin_close(self):
        import re as _re
        src_path = os.path.join(os.path.dirname(__file__), "..", "..",
                                "src", "domains", "runtime", "agents", "aishell_acp.py")
        with open(src_path, encoding="utf-8") as fh:
            lines = fh.readlines()
        def _is_code(l):
            t = l.strip()
            return bool(t) and not t.startswith("#")
        close_lines = [i for i, l in enumerate(lines) if 'client.request("session/close"' in l]
        stdin_close_lines = [i for i, l in enumerate(lines) if "proc.stdin.close()" in l and _is_code(l)]
        assert close_lines, "session/close request not found in aishell_acp.py"
        assert stdin_close_lines, "proc.stdin.close() not found in aishell_acp.py"
        first_close = min(close_lines)
        first_stdin_close = min(stdin_close_lines)
        assert first_close < first_stdin_close, (
            "session/close (line %d) must be issued BEFORE proc.stdin.close() (line %d) "
            "- regression of QA #1230 Critical-2 dead-code ordering"
            % (first_close + 1, first_stdin_close + 1))


class TestAishellDirKeyMapping:

    def test_posix_and_windows_dir_key(self):
        from src.domains.runtime.engine.usage_collect import _aishell_sessions_dir_key
        assert _aishell_sessions_dir_key("/tmp") == "--tmp--"
        assert _aishell_sessions_dir_key("/home/dev/project") == "--home-dev-project--"
        assert _aishell_sessions_dir_key("C:\\Users\\dev\\AppData\\Local\\Temp\\task-1") == \
            "--C-Users-dev-AppData-Local-Temp-task-1--"
        assert _aishell_sessions_dir_key("/tmp/") == "--tmp--"

    def test_dir_key_no_colon_residue(self):
        from src.domains.runtime.engine.usage_collect import _aishell_sessions_dir_key
        k = _aishell_sessions_dir_key("C:/mix/sep")
        assert ":" not in k and "\\" not in k and "/" not in k


class TestEngineAwareSessionGateInstanceName:

    def test_instance_name_keeps_uuid_session(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        sid, ok = _engine_aware_session_gate({"backend": "aishell-dsh"}, "abc-uuid-123")
        assert sid == "abc-uuid-123" and ok is True
        sid, ok = _engine_aware_session_gate({"backend": "aishell-dsh-worker-laptop-0003"}, "abc-uuid-123")
        assert sid == "abc-uuid-123" and ok is True
        sid, ok = _engine_aware_session_gate({"backend": "opencode-xyz"}, "ses_abc")
        assert sid == "ses_abc" and ok is True
        sid, ok = _engine_aware_session_gate({"backend": "opencode-xyz"}, "abc-uuid-123")
        assert sid == "" and ok is False


class TestEngineAwareSessionGateDsh:

    def test_foreign_opencode_ses_session_dropped(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        sid, ok = _engine_aware_session_gate(
            {"backend": "dsh"}, "ses_daf0b5fb1234567890abcdef12345678")
        assert sid == "" and ok is False

    def test_own_session_uuid_dropped(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        sid, ok = _engine_aware_session_gate(
            {"backend": "dsh"}, "session-8a73f5fe-1234-5678-9abc-def012345678")
        assert sid == "" and ok is False

    def test_instance_name_with_ses_session_dropped(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        sid, ok = _engine_aware_session_gate(
            {"backend": "dsh-worker-ecs-grape-wo-0002"},
            "ses_daf0b5fb1234567890abcdef12345678")
        assert sid == "" and ok is False


@pytest.mark.skipif(_zstd_cli_missing(), reason="zstd CLI not installed (zstandard-pkg-only env)")
class TestV4LedgerSameEventUsageDedup:

    def _fixture(self, tmp_path, lines):
        import json as _json
        import subprocess as _sp
        from src.domains.runtime.engine.usage_collect import parse_aishell_session_usage
        home = tmp_path / "sessions"
        d = home / "--tmp-fake-task--" / "sid-1"
        d.mkdir(parents=True)
        raw = "\n".join(_json.dumps(l) for l in lines)
        f = d / "session.v4.jsonl.zstd"
        p = _sp.run(["zstd", "-o", str(f)], input=raw.encode(), capture_output=True)
        assert p.returncode == 0
        return parse_aishell_session_usage("/tmp/fake/task", "sid-1", sessions_root=str(home))

    def test_usage_doubled_within_one_event_counted_once(self, tmp_path):
        doubled = {
            "type": "assistant/message",
            "data": {
                "usage": {"inputTokens": 100, "outputTokens": 20,
                          "totalTokens": 120, "cacheReadTokens": 30},
                "stream": [{"chunk": {"usage": {"inputTokens": 100, "outputTokens": 20,
                                                 "totalTokens": 120, "cacheReadTokens": 30}}}],
                "message": {"source": {"model": "glm-5.3"}},
            },
        }
        recs = self._fixture(tmp_path, [doubled])
        assert [(r["input"], r["output"], r["total"]) for r in recs] == [(100, 20, 120)]
        assert recs[0]["model"] == "glm-5.3"

    def test_identical_usage_across_events_not_merged(self, tmp_path):
        usage = {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}
        recs = self._fixture(tmp_path, [
            {"type": "assistant/message", "data": {"usage": dict(usage)}},
            {"type": "assistant/message", "data": {"usage": dict(usage)}},
        ])
        assert len(recs) == 2


class TestModelUnknownSentinelFallback:

    def test_fallback_when_facade_unimportable(self, monkeypatch):
        import sys
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setitem(sys.modules, "src.domains.insight.public", None)
        assert uc.model_unknown() == "unknown"

    def test_facade_value_when_importable(self):
        from src.domains.runtime.engine import usage_collect as uc
        assert uc.model_unknown() == "unknown"


class TestDshAtomcodeModelProbe:

    def test_dsh_profile_patch_yml(self, tmp_path, monkeypatch):
        import yaml
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("DSH_HOME", str(tmp_path))
        d = tmp_path / "profiles" / "p1"
        d.mkdir(parents=True)
        (d / "cordis.patch.yml").write_text(yaml.safe_dump([
            {"id": "other-patch", "config": {"model": "nope"}},
            {"id": "agent-default-model", "config": {"model": "glm-5.3",
                                                     "apiKeyEnv": "SHOULD_NOT_LEAK"}},
        ]), encoding="utf-8")
        assert em._dsh_model() == "glm-5.3"

    def test_dsh_multi_profile_returns_unknown(self, tmp_path, monkeypatch):
        """Issue #7820：多 Profile 并存时目录名不代表本次会话实际使用的 profile，
        按目录名倒序取一份会把另一 Profile 的模型冒充成本次默认（web022 盖过 headless）。"""
        import yaml
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("DSH_HOME", str(tmp_path))
        for name, model in (("headless", "deepseek-v4.1-flash-1214"),
                            ("web022", "deepseek-v4.1-flash-1017")):
            d = tmp_path / "profiles" / name
            d.mkdir(parents=True)
            (d / "cordis.patch.yml").write_text(yaml.safe_dump(
                [{"id": "agent-default-model", "config": {"model": model}}]), encoding="utf-8")
        assert em._dsh_model() == ""

    def test_dsh_without_profile_empty(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("DSH_HOME", str(tmp_path))
        assert em._dsh_model() == ""

    def test_atomcode_config_default_model(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("HOME", str(tmp_path))
        d = tmp_path / ".atomcode"
        d.mkdir()
        (d / "config.toml").write_text(
            'default_model = "glm-5.3"\n', encoding="utf-8")
        assert em._atomcode_model() == "glm-5.3"

    def test_atomcode_config_default_provider_table(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("HOME", str(tmp_path))
        d = tmp_path / ".atomcode"
        d.mkdir()
        (d / "config.toml").write_text(
            '[default_provider]\nmodel = "glm-5.3"\n', encoding="utf-8")
        assert em._atomcode_model() == "glm-5.3"

    def test_atomcode_without_config_empty(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("HOME", str(tmp_path))
        assert em._atomcode_model() == ""

    def test_detect_engine_model_dispatches_dsh_atomcode(self):
        from src.domains.runtime.engine.engine_model import _PARSERS
        assert "dsh" in _PARSERS and "atomcode" in _PARSERS


class TestWorkerRegistrationReportsModel:

    def test_discover_local_runtimes_carries_model(self, monkeypatch):
        import sys
        from src.domains.runtime.engine import agent as agent_mod
        from src.domains.runtime.engine import engine_model
        from src.domains.runtime.engine import registry

        monkeypatch.setattr(registry, "discover_runtimes", lambda: [
            {"name": "dsh", "installed": True, "cli_path": sys.executable},
        ])
        monkeypatch.setattr(engine_model, "detect_engine_model",
                            lambda name: "glm-5.3" if name == "dsh" else "")
        out = {r["name"]: r for r in agent_mod._discover_local_runtimes()}
        assert out["dsh"]["model"] == "glm-5.3"

    def test_discover_local_runtimes_empty_model_when_probe_fails(self, monkeypatch):
        import sys
        from src.domains.runtime.engine import agent as agent_mod
        from src.domains.runtime.engine import registry

        monkeypatch.setattr(registry, "discover_runtimes", lambda: [
            {"name": "dsh", "installed": True, "cli_path": sys.executable},
        ])
        monkeypatch.setattr("src.domains.runtime.engine.engine_model.detect_engine_model",
                            lambda name: (_ for _ in ()).throw(RuntimeError("boom")))
        out = {r["name"]: r for r in agent_mod._discover_local_runtimes()}
        assert out["dsh"]["model"] == ""

    def test_template_model_never_reads_host_config(self, monkeypatch):
        from src.domains.runtime.engine import cloud_worker as cw
        cw._engine_model_snapshot.clear()
        monkeypatch.setattr("src.domains.runtime.engine.engine_model.detect_engine_model",
                            lambda name: (_ for _ in ()).throw(
                                AssertionError("cloud path must not probe host config")))
        for et in ("dsh", "atomcode", "hermes"):
            assert cw._template_model(et) == ""
        cw._remember_engine_model("dsh", "deepseek-v4")
        assert cw._template_model("dsh") == "deepseek-v4"
        cw._engine_model_snapshot.clear()
