"""Issue #865：引擎模型展示（配置模型 + 最近实际使用模型）。

覆盖：
- detect_engine_model 三引擎本机配置解析（tmp HOME 隔离）+ 失败降级（返回空串）
- /api/runtime/register 带 model 上报：落 model_name/model_source；空 model 不覆盖既有值
- _recent_models_by_runtime：批量聚合无 N+1（execute 调用计数 = 1）、top3 排序、空 ids
- i18n zh/en key 一致（runtimes.label.model*）
"""
import json
import os

import pytest
from fastapi.testclient import TestClient

import shutil as _shutil


def _zstd_cli_missing() -> bool:
    """N1（QA #1230）：zstd fixture 依赖系统 zstd CLI，仅装 zstandard 包的环境无它。"""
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
        """把三引擎配置路径指到 tmp home（隔离真实本机配置）。"""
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
        # 解析结果不含任何敏感值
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
        """无 pyyaml 时正则兜底仍可解析 default 模型。"""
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
    """aishell-dsh 的 acp profile（patch 列表）解析（Issue #865 覆盖缺口）。"""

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
        # 安全约束：apiKeyEnv / baseUrl 绝不进入返回值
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
        # 未升级 worker：注册不带 model → 不覆盖既有值
        body2 = {"device_name": "ci-865b", "runtimes": [{"name": "test_hermes", "healthy": True}]}
        r2 = client.post("/api/runtime/register", json=body2, headers=headers)
        assert r2.status_code == 200
        with db_lock:
            row = db.cursor().execute(
                "SELECT model_name FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
        assert row[0] == "glm-5.3"

    def test_update_combines_role_tags_and_model(self, client):
        """role_tags 与 model 同时上报（UPDATE 分支）时参数不得错位（#865 基线缺陷）。"""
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
    """CLI 同名防误识别（2026-11-10）：非 dsh 版 aishell 不得注册为 aishell-dsh。"""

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
        """同名假 CLI：find_cli 命中但无 ACP 能力 → installed=False 且不携带 cli_path。"""
        import src.domains.runtime.engine.os_adapter as osa
        import src.domains.runtime.agents.executor as ex
        # PR #2272 F1：discover 走候选序（find_cli_candidates），monkeypatch seam 随迁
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
        # PR #2272 F1：同上，seam 随 find_cli_candidates 迁移
        monkeypatch.setattr(osa, "find_cli_candidates",
                            lambda cli: ["/real/aishell"] if cli == "aishell" else [])
        from src.domains.runtime.agents import aishell_acp
        monkeypatch.setattr(aishell_acp, "aishell_dsh_capable", lambda p: True)
        found = {e["name"]: e for e in ex.discover_backends()}
        assert found["aishell-dsh"]["installed"] is True
        assert found["aishell-dsh"]["cli_path"] == "/real/aishell"

    def test_register_skips_not_installed(self, client):
        """服务端守卫：installed=False 的引擎上报不建行（假行点亮路径掐死）。"""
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
        """Issue #6456：哨兵行不进引擎面板 Top N——后端不直出 unknown 展示文案，
        空面板交前端 recent_models_empty i18n 占位；model_key 无效时仍回落 model_raw。"""
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime
        rid2 = -1
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes (credential_id, name, scope, installed, status) "
                      "VALUES (0, 'test_agg_unknown', 'global', 1, 'online')")
            rid = c.lastrowid
            rows = [
                # (model_key, model_raw, cnt)：未知/空键但 raw 有真名的行应回落 raw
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
            # raw 回落 + 真实模型进 Top N；unknown/空键行被哨兵过滤剔除
            assert models == ["deepseek-v4-flash", "glm-5.3"]
            assert out[rid][0]["count"] == 8

            # 只有哨兵行时返回空列表——前端渲染 recent_models_empty 占位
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
    """二期 #5：usage_update（{used,size} 上下文占用）消费为 usage 事件。"""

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
        assert got == []  # 缺字段静默（fail-open，不炸不误报）


class TestEventEngineModelState:
    """详情页模型段状态：区分「还没采集」与「真的没有」（Issue #6456）。"""

    def test_running_task_is_pending_not_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("running", "t_1", [], "hwcloud") == "pending"

    def test_pending_self_report_task_is_pending_not_missing(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        # 主控停机等 worker 自报：任务没收尾，不是「未采集（用量缺失）」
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
        # worker 失联被回收 → timeout_failed，没用量是正常后果，不是「该查」
        assert engine_model_state("timeout_failed", "t_1", [], "hwcloud") == "interrupted"
        assert engine_model_state("failed", "t_1", [], "hwcloud") == "interrupted"

    def test_completed_without_rows_stays_missing(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("completed", "t_1", [], "hwcloud") == "missing"

    def test_engine_without_usage_collector_is_unsupported(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("completed", "t_1", [], "codearts") == "unsupported"

    def test_instance_names_resolve_to_engine_key_not_unknown(self):
        """云模板四段名 / 带设备后缀实例名先归一再查（PR #3582 F1）——
        云任务跑完缺行显示 missing、失败显示 interrupted，不能恒 unknown。"""
        from src.domains.runtime.engine.model_state import engine_model_state
        for name in ("dsh:template:openai:42", "aishell-worker-b9046cf4f8f44ab-0",
                     "atomcode:template:x:1"):
            assert engine_model_state("completed", "t_1", [], name) != "unknown", name
            assert engine_model_state("failed", "t_1", [], name) != "unknown", name

    def test_default_and_ghost_engines_not_unknown(self):
        """默认引擎 opencode 与 ghost 引擎 cursor 不在实例名前缀表
        （prefix_map 按设计排除 is_default/ghost），状态机仍须认出它们：
        默认引擎跑完缺行是 missing（缺陷可查），ghost 引擎声明 usage.mode=none
        是 unsupported。"""
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("completed", "t_1", [], "opencode") == "missing"
        assert engine_model_state("failed", "t_1", [], "opencode") == "interrupted"
        assert engine_model_state("completed", "t_1", [], "opencode-worker-x") == "missing"
        assert engine_model_state("completed", "t_1", [], "cursor") == "unsupported"

    def test_unmatched_instance_name_stays_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        # 前缀表未命中的名字查不到引擎声明：保持 unknown，不能兜底成任何已知引擎
        # （也不能像 instances.canonical_engine 那样兜底 opencode）
        assert engine_model_state("completed", "t_1", [], "zzz-worker-999") == "unknown"

    def test_no_task_is_unknown(self):
        from src.domains.runtime.engine.model_state import engine_model_state as _engine_model_state
        assert _engine_model_state("", "", [], "") == "unknown"


class TestHwcloudLogFallback:
    """hwcloud 日志落点在两种配置链下不同：隔离 home（有 provider 配置）或
    `~/.hwcloud/logs/hwcloud.log`（默认链）。只认前者会整条漏采。"""

    def test_host_log_fallback_and_watermark(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setenv("HOME", str(tmp_path))
        host = tmp_path / ".hwcloud" / "logs" / "hwcloud.log"
        host.parent.mkdir(parents=True)
        host.write_text('{"msg": "agent end", "model": "old-model", "cwd": "/tmp/ws", '
                        '"prompt_tokens": 1, "completion_tokens": 1}\n', encoding="utf-8")
        col = uc.UsageCollector("hwcloud", cwd="/tmp/ws", session_id="s1")
        col.start()  # 基线=当前字节数 → 历史行不重复计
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
    """二期 #1：session.v4.jsonl.zstd token 解析轨（zstd CLI 级，fail-open）。"""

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
            "{'type': 'broken-line",  # 非 JSON 漂移行跳过
        ]
        raw = "\n".join(_json.dumps(l, ensure_ascii=False) if isinstance(l, dict) else l for l in lines)
        f = d / "session.v4.jsonl.zstd"
        p = _sp.run(["zstd", "-o", str(f)], input=raw.encode(), capture_output=True)
        assert p.returncode == 0
        recs = parse_aishell_session_usage("/tmp/fake/task", "sid-1", sessions_root=str(home))
        assert [(r["input"], r["output"], r["total"], r["cache_read"]) for r in recs] == \
               [(100, 20, 120, 30), (50, 10, 60, 0)]

    def test_parse_extracts_model_and_turn(self, tmp_path):
        """Issue #6456：含模型字段的样本解析出真实模型名 + 递增 turn（幂等键成分）。"""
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
        """Issue #6456 口径调整：缺模型字段的事件归一 unknown 字面量（空串在页面上
        不显示内容、感知不到缺数据），turn 仍递增。"""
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
        """同事件多分支各带模型时按各自 usage 祖先链归因，
        不被迭代序在前、无关分支的首个 model 键串号套给全部记录；祖先链无
        声明的记录回落事件级首见值（模型名层级有版本漂移、可能不在链上），
        无任何声明才归一哨兵。"""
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
        """新会话：start 时无既有记录（水位 0）→ finish 全量。"""
        from src.domains.runtime.engine import usage_collect as uc
        calls = []
        def _fake(c, s, sessions_root="", session_file=""):
            calls.append(1)
            # start 探水位时（第 1 次）会话为空；finish 解析时（第 2 次）有记录
            return [{"input": 1, "output": 2}] if len(calls) > 1 else []
        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake)
        col = uc.UsageCollector("aishell-dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col.finish() == [{"input": 1, "output": 2, "_tier": "ledger"}]

    def test_collector_resume_watermark_incremental(self, monkeypatch):
        """M1（QA #1230）：resume 复用 session_id——start 水位截断历史轮次，只计新增。"""
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc, "parse_aishell_session_usage",
                            lambda c, s, sessions_root="", session_file="":
                            [{"input": 1, "output": 2}, {"input": 3, "output": 4}])
        col = uc.UsageCollector("aishell-dsh", cwd="/tmp/x", session_id="s1")
        col.start()  # 水位 = 2（既有历史）
        assert col.finish() == []  # 无新增轮次 → 不重复计账
        # resume 后新增一轮的形态：start 已有 2 条，finish 时文件新增 1 条
        def _grown(c, s, sessions_root="", session_file=""):
            return [{"input": 1, "output": 2}, {"input": 3, "output": 4}, {"input": 5, "output": 6}]
        monkeypatch.setattr(uc, "parse_aishell_session_usage", _grown)
        assert col.finish() == [{"input": 5, "output": 6, "_tier": "ledger"}]


class TestAtomcodeSessionUsageParse:
    """Issue #6456：atomcode 会话 .events 账本——usage 与 request_header 按 (turn,round)
    连接补模型名；按 header.cwd 认领会话文件；token 拆分同 _split_usage 口径。"""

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
        """幂等键的 turn 成分须按「会话文件标识 + 文件内序号」派生：跨会话文件的全局
        排名（enumerate(out,1)）与按文件记的水位不一致——resume 新建会话文件排序在
        旧文件之前时，新文件的新记录拿到全局 turn=1，与旧文件已落库记录的幂等键
        （stable_seq(source, model, turn)）相撞，台账 UPSERT 覆盖旧行丢 token。
        新文件出现在任何排序位置都不得占用旧记录的键位。"""
        from src.domains.runtime.engine import usage_collect as uc
        from src.domains.insight.observability import llm_usage as lu

        def _usage(turn, prompt, completion):
            return {"type": "usage", "turn": turn, "round": 0,
                    "prompt_tokens": prompt, "completion_tokens": completion}

        def _header(turn, model):
            return {"type": "request_header", "turn": turn, "round": 0,
                    "header": {"cwd": "/tmp/wk", "model": model}}

        def _ledger_key(rec, source):
            # source 组成与 agent._usage_payload 同口径：引擎名 + _source_suffix
            # （atomcode 会话轨的 suffix = 会话文件名，即幂等键的文件标识成分）
            suffix = str(rec.get("_source_suffix") or "").strip()
            eff_source = f"{source}:{suffix}" if (source and suffix) else source
            return lu.stable_seq(eff_source,
                                  lu.normalize_model(rec["model"]) or lu.MODEL_UNKNOWN,
                                  int(rec["turn"]))

        # 先前任务：会话文件 b 一条记录（已按其键位落库）
        self._write_events(tmp_path, "b", [_header(1, "glm-5.3"), _usage(1, 10, 2)],
                           cwd_key="wk-1")
        monkeypatch_root = str(tmp_path)
        col = uc.UsageCollector("atomcode", cwd="/tmp/wk")
        col._atomcode_sessions_root = lambda: monkeypatch_root    # type: ignore[method-assign]
        round1 = col.finish()
        assert len(round1) == 1 and round1[0]["turn"] == 1
        ledger_keys_round1 = {_ledger_key(r, "atomcode") for r in round1}

        # resume 任务：start 先记水位（此时新会话文件 a 尚不存在，水位 =
        # {b.events: 1}），任务运行中 CLI 落新文件 a——finish 只放行 a 的新增记录。
        col2 = uc.UsageCollector("atomcode", cwd="/tmp/wk")
        col2._atomcode_sessions_root = lambda: monkeypatch_root    # type: ignore[method-assign]
        col2.start()
        self._write_events(tmp_path, "a", [_header(1, "glm-5.3"), _usage(1, 7, 1)],
                           cwd_key="wk-0")
        round2 = col2.finish()
        assert len(round2) == 1, "水位应只放行新会话文件 a 的新增记录"
        # 新记录的幂等键不得占用先前任务任何已落库键位（相撞 = 台账 UPSERT 覆盖旧行）
        key2 = _ledger_key(round2[0], "atomcode")
        assert key2 not in ledger_keys_round1, \
            f"新记录撞已落库幂等键（将覆盖旧行丢 token）：{key2} vs {ledger_keys_round1}"

    def test_claim_by_header_cwd_and_unknown_when_no_header(self, tmp_path):
        """别的 cwd 的会话文件不认领；无 request_header 的 usage 归一 unknown。"""
        from src.domains.runtime.engine.usage_collect import parse_atomcode_session_usage
        self._write_events(tmp_path, "other", [
            {"type": "request_header", "turn": 1, "round": 0,
             "header": {"cwd": "/elsewhere", "model": "x"}},
            {"type": "usage", "turn": 1, "round": 0,
             "prompt_tokens": 1, "completion_tokens": 1},
        ], cwd_key="wk-other")
        self._write_events(tmp_path, "s-2", [
            {"type": "request_header", "turn": 1, "round": 0,
             "header": {"cwd": "/tmp/wk"}},   # 认领成立但缺模型名
            {"type": "usage", "turn": 1, "round": 0,
             "prompt_tokens": 5, "completion_tokens": 3, "cached_tokens": 0},
        ])
        recs = parse_atomcode_session_usage("/tmp/wk", sessions_root=str(tmp_path))
        assert [(r["model"], r["input"], r["output"]) for r in recs] == [("unknown", 5, 3)]
        assert parse_atomcode_session_usage("/tmp/no-such-cwd", sessions_root=str(tmp_path)) == []

    def test_collector_resume_watermark_per_file(self, monkeypatch, tmp_path):
        """resume 续写同一会话文件：start 水位截断历史，finish 只计新增轮次。"""
        from src.domains.runtime.engine import usage_collect as uc
        f = str(tmp_path / "a.events")
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_atomcode_session_usage",
                            lambda c, sessions_root="": [
                                {"input": 1, "output": 2, "_session_file": f},
                                {"input": 3, "output": 4, "_session_file": f}])
        col = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col.start()
        assert col.finish() == []  # 无新增轮次 → 不重复计账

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
        # 无配置时降级空串，不误报
        monkeypatch.setenv("DSH_HOME", str(tmp_path / "empty"))
        engine_model_mod.clear()
        assert detect_engine_model("dsh") == ""



    def test_detect_hwcloud_alias_uses_aishell_profile(self, tmp_path, monkeypatch):
        """hwcloud（canonical）与 aishell（箱内名/别名）都要解析同一份 aishell 配置。"""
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
    """QA #1230 I-3 / I-A：session/close 必须先于 proc.stdin 关闭发出（C2 回归防线）。

    close 块后置曾是双层死代码（请求写不进已关 stdin + request 失败以返回值
    报告，try/except 永不触发）。静态结构断言：close 调用行号 < 收尾 stdin.close
    行号，防未来重构再次后置。
    """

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
    """QA #1230 R1：cwd → sessions 目录键映射（纯字符串，无需 Windows 主机）。"""

    def test_posix_and_windows_dir_key(self):
        from src.domains.runtime.engine.usage_collect import _aishell_sessions_dir_key
        assert _aishell_sessions_dir_key("/tmp") == "--tmp--"
        assert _aishell_sessions_dir_key("/home/dev/project") == "--home-dev-project--"
        # Windows 形态：':\\' 折叠为单个 '-'（QA 实测引擎目录形态）
        assert _aishell_sessions_dir_key("C:\\Users\\dev\\AppData\\Local\\Temp\\task-1") == \
            "--C-Users-dev-AppData-Local-Temp-task-1--"
        # 混合分隔符/首尾分隔符
        assert _aishell_sessions_dir_key("/tmp/") == "--tmp--"

    def test_dir_key_no_colon_residue(self):
        from src.domains.runtime.engine.usage_collect import _aishell_sessions_dir_key
        k = _aishell_sessions_dir_key("C:/mix/sep")
        assert ":" not in k and "\\" not in k and "/" not in k


class TestEngineAwareSessionGateInstanceName:
    """QA #1230 M3：实例名 backend（aishell-dsh-<device>-<cid>）也要走 resume 门。"""

    def test_instance_name_keeps_uuid_session(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        # 全局引擎名
        sid, ok = _engine_aware_session_gate({"backend": "aishell-dsh"}, "abc-uuid-123")
        assert sid == "abc-uuid-123" and ok is True
        # 个人/远端实例名（前端把 instance_name 回填为 backend）
        sid, ok = _engine_aware_session_gate({"backend": "aishell-dsh-worker-laptop-0003"}, "abc-uuid-123")
        assert sid == "abc-uuid-123" and ok is True
        # 其他引擎实例名不受影响（ses_ 门）
        sid, ok = _engine_aware_session_gate({"backend": "opencode-xyz"}, "ses_abc")
        assert sid == "ses_abc" and ok is True
        sid, ok = _engine_aware_session_gate({"backend": "opencode-xyz"}, "abc-uuid-123")
        assert sid == "" and ok is False


class TestEngineAwareSessionGateDsh:
    """Issue #6230：dsh（session_resume=false）不得续接外部 session id，一律返回空。"""

    def test_foreign_opencode_ses_session_dropped(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        # 从 opencode 切换而来残留的 ses_ 形态 id：dsh 会话库无此 id，必须清空
        sid, ok = _engine_aware_session_gate(
            {"backend": "dsh"}, "ses_daf0b5fb1234567890abcdef12345678")
        assert sid == "" and ok is False

    def test_own_session_uuid_dropped(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        # dsh 自身 session-<uuid>（仅存于创建主机）同样不回传
        sid, ok = _engine_aware_session_gate(
            {"backend": "dsh"}, "session-8a73f5fe-1234-5678-9abc-def012345678")
        assert sid == "" and ok is False

    def test_instance_name_with_ses_session_dropped(self):
        from src.domains.runtime.routes.chat import _engine_aware_session_gate
        # 实例名 backend（dsh-worker-…，前端把 instance_name 回填为 backend）仍归 dsh
        sid, ok = _engine_aware_session_gate(
            {"backend": "dsh-worker-ecs-grape-wo-0002"},
            "ses_daf0b5fb1234567890abcdef12345678")
        assert sid == "" and ok is False


@pytest.mark.skipif(_zstd_cli_missing(), reason="zstd CLI not installed (zstandard-pkg-only env)")
class TestV4LedgerSameEventUsageDedup:
    """Issue #6456：v4 账本把一次响应的 usage 同时写两份（data.usage
    与 data.stream[].chunk.usage）——单事件内按 token 元组去重，跨事件不合并。"""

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
        assert len(recs) == 2  # 跨事件的同值开销是两次真实调用，各自入账


class TestModelUnknownSentinelFallback:
    """worker 最小 venv 缺 insight 域依赖（prometheus_client 等）时，哨兵回落
    同值字面量——采集链不因哨兵取值中断。"""

    def test_fallback_when_facade_unimportable(self, monkeypatch):
        import sys
        from src.domains.runtime.engine import usage_collect as uc
        # sys.modules 置 None：import 该模块即 ImportError（halted）
        monkeypatch.setitem(sys.modules, "src.domains.insight.public", None)
        assert uc.model_unknown() == "unknown"

    def test_facade_value_when_importable(self):
        from src.domains.runtime.engine import usage_collect as uc
        assert uc.model_unknown() == "unknown"


class TestDshAtomcodeModelProbe:
    """Issue #6456：注册期模型探测补 dsh（profiles/*/cordis.patch.yml）
    与 atomcode（config.toml 的 default_model / default_provider 两种形态）。"""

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

    def test_dsh_latest_profile_wins(self, tmp_path, monkeypatch):
        import yaml
        from src.domains.runtime.engine import engine_model as em
        monkeypatch.setenv("DSH_HOME", str(tmp_path))
        for name, model in (("a", "old-model"), ("b", "new-model")):
            d = tmp_path / "profiles" / name
            d.mkdir(parents=True)
            (d / "cordis.patch.yml").write_text(yaml.safe_dump(
                [{"id": "agent-default-model", "config": {"model": model}}]), encoding="utf-8")
        assert em._dsh_model() == "new-model"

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
    """注册载荷带顶层 model（agent_runtimes.model_name 的注册期来源）。"""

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
        """云沙箱内引擎的配置不在 worker 主机上：只认任务 env 快照，任何引擎
        （含 dsh/atomcode）都不回落本机配置探测（PR #3582 F2）。"""
        from src.domains.runtime.engine import cloud_worker as cw
        cw._engine_model_snapshot.clear()
        monkeypatch.setattr("src.domains.runtime.engine.engine_model.detect_engine_model",
                            lambda name: (_ for _ in ()).throw(
                                AssertionError("cloud path must not probe host config")))
        for et in ("dsh", "atomcode", "hermes"):
            assert cw._template_model(et) == ""
        # 只有真实任务快照才产出模型
        cw._remember_engine_model("dsh", "deepseek-v4")
        assert cw._template_model("dsh") == "deepseek-v4"
        cw._engine_model_snapshot.clear()
