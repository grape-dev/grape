"""Issue #7735：npm registry 覆盖/预检、按锁文件离线 seed 缓存与失败归类。"""
import hashlib
import json
import os
import sqlite3

import pytest

from src.domains.runtime.engine import dependency_check as dep
from src.domains.runtime.engine import workspace_cache_env as wce
from src.domains.runtime.agents.executor import _build_acp_envs


def _npm_project(tmp_path, registry="http://192.0.2.10:8081/repository/npm-group/"):
    work = tmp_path / "app"
    work.mkdir()
    (work / "package.json").write_text('{"name":"app"}', encoding="utf-8")
    npmrc = work / ".npmrc"
    npmrc.write_text(f"registry={registry}\n", encoding="utf-8")
    (work / "package-lock.json").write_text(
        '{"name":"app","lockfileVersion":3}', encoding="utf-8")
    return work, npmrc


class TestRegistryPriority:
    def test_explicit_overrides_map_and_fallback(self, tmp_path):
        env = {
            wce.ENV_NPM_REGISTRY: "https://explicit.example/npm",
            wce.ENV_NPM_REGISTRY_MAP: "http://192.0.2.10:8081/https://proxy.example",
            wce.ENV_NPM_REGISTRY_FALLBACK: "https://fallback.example",
        }
        registry, source = wce.resolve_npm_registry(
            "http://192.0.2.10:8081/", env)
        assert registry == "https://explicit.example/npm"
        assert source == "explicit"

    def test_map_overrides_fallback(self):
        env = {
            wce.ENV_NPM_REGISTRY_MAP:
                "http://192.0.2.10:8081=https://proxy.example/npm",
            wce.ENV_NPM_REGISTRY_FALLBACK: "https://fallback.example",
        }
        registry, source = wce.resolve_npm_registry(
            "http://192.0.2.10:8081/", env)
        assert registry == "https://proxy.example/npm"
        assert source == "mapped"

    def test_fallback_overrides_repo_and_keeps_npmrc_untouched(self, tmp_path):
        work, npmrc = _npm_project(tmp_path)
        before = npmrc.read_text(encoding="utf-8")
        env = {wce.ENV_NPM_REGISTRY_FALLBACK: "https://fallback.example"}
        out = wce.maybe_inject_npm_env(env, str(work))

        assert out["applicable"] is True
        assert out["effective_registry"] == "https://fallback.example"
        assert out["registry_source"] == "fallback"
        assert env["npm_config_registry"] == "https://fallback.example"
        assert env["YARN_NPM_REGISTRY_SERVER"] == "https://fallback.example"
        assert npmrc.read_text(encoding="utf-8") == before

    def test_repo_registry_is_last_resort(self, tmp_path):
        work, _ = _npm_project(tmp_path)
        env = {}
        out = wce.maybe_inject_npm_env(env, str(work))
        assert out["effective_registry"].startswith("http://192.0.2.10:8081")
        assert out["registry_source"] == "repo"

    def test_non_npm_project_untouched(self, tmp_path):
        work = tmp_path / "plain"
        work.mkdir()
        (work / "README.md").write_text("x", encoding="utf-8")
        env = {}
        out = wce.maybe_inject_npm_env(env, str(work))
        assert out["applicable"] is False
        assert env == {}


class TestCacheSeed:
    def test_writable_cache_and_lock_seed_hit(self, tmp_path):
        work, _ = _npm_project(tmp_path)
        lock = work / "package-lock.json"
        digest = hashlib.sha256(lock.read_bytes()).hexdigest()[:16]
        key = f"package-lock.json-{digest}"
        seed = tmp_path / "seed"
        (seed / key / "_cacache" / "content-v2").mkdir(parents=True)
        (seed / key / "_cacache" / "content-v2" / "blob").write_text(
            "cached", encoding="utf-8")
        env = {wce.ENV_NPM_SEED_HOME: str(seed)}

        out = wce.maybe_inject_npm_env(env, str(work))

        assert env["npm_config_cache"] == str(work / ".npm-cache")
        assert out["readonly"] is False
        assert out["preseed"]["seeded"] is True
        assert out["preseed"]["copied"] == [key]
        assert (work / ".npm-cache" / "_cacache" / "content-v2" / "blob").read_text(
            encoding="utf-8") == "cached"
        # 幂等：第二次不再重新复制
        again = wce.preseed_npm_cache(env, str(work))
        assert again["seeded"] is False

    def test_missing_seed_is_recorded_without_raising(self, tmp_path):
        work, _ = _npm_project(tmp_path)
        env = {wce.ENV_NPM_SEED_HOME: str(tmp_path / "absent")}
        out = wce.maybe_inject_npm_env(env, str(work))
        assert out["preseed"]["seeded"] is False
        assert out["preseed"]["missing"] == ["package-lock.json"]
        assert out["preseed"]["locks"][0]["missing"] is True


class TestPreflightProbe:
    def test_unreachable_registry_warns_and_records_env_degrade(self, tmp_path, monkeypatch):
        work, _ = _npm_project(tmp_path)
        calls = []

        def _probe(url, timeout):
            calls.append((url, timeout))
            return False, "URLError: timed out"

        env = {dep.NPM_REGISTRY_PROBE_TIMEOUT_ENV: "0.2"}
        task = {"id": "t-7735", "repo_key": "gitcode:owner/repo",
                "worktree_dir": str(work), "agent_type": "coding"}
        rows = {}

        from src.domains.runtime.engine import env_extra_security as ees
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, errors TEXT)")
        conn.execute("INSERT INTO agent_tasks VALUES (?, ?)", ("t-7735", "[]"))

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda: _Ctx())
        monkeypatch.setattr(ees, "_nested_under_process_db_lock", lambda: False)

        out = dep.preflight_npm_registry(task, env, probe=_probe)

        assert out["applicable"] is True and out["ok"] is False
        assert calls and calls[0][1] == 0.2
        assert out["missing"][0]["code"] == dep.NPM_REGISTRY_REASON_UNREACHABLE
        assert "192.0.2.10:8081" in out["report"]
        assert "GRAPE_NPM_REGISTRY" in out["report"]
        assert "env_degrade" in out["report"]
        assert out["record"]["persisted"] is True
        rows = json.loads(conn.execute(
            "SELECT errors FROM agent_tasks WHERE id='t-7735'").fetchone()[0])
        assert rows[-1]["error_code"] == dep.ENV_DEGRADE_ERROR_CODE
        assert rows[-1]["reasons"] == [dep.NPM_REGISTRY_REASON_UNREACHABLE]
        assert rows[-1]["sub_item"] == dep.NPM_REGISTRY_SUB_ITEM
        assert env[dep.NPM_ENV_DEGRADE_ENV] == "true"
        assert dep.annotate_npm_degrade_text(task, "build failed").startswith(
            "[env_degrade] npm_registry_unreachable")

    def test_reachable_registry_no_warning(self, tmp_path):
        work, _ = _npm_project(tmp_path)
        out = dep.preflight_npm_registry(
            {"id": "t", "worktree_dir": str(work)}, {},
            probe=lambda url, timeout: (True, "HTTP 200"))
        assert out["applicable"] is True and out["ok"] is True
        assert out["missing"] == []
        assert "report" not in out

    def test_probe_exception_treated_as_unreachable(self, tmp_path):
        work, _ = _npm_project(tmp_path)
        out = dep.probe_npm_registry_health(
            str(work), {}, probe=lambda url, timeout: (_ for _ in ()).throw(
                RuntimeError("boom")))
        assert out["ok"] is False
        assert out["missing"][0]["code"] == dep.NPM_REGISTRY_REASON_UNREACHABLE
        assert "boom" in out["missing"][0]["detail"]


class TestResultClassification:
    def test_probe_unreachable_and_network_output_is_env(self):
        res = dep.classify_npm_build_failure(
            {"missing": [{"code": dep.NPM_REGISTRY_REASON_UNREACHABLE}]},
            "npm ERR! code ECONNREFUSED npm ERR! network request to "
            "http://192.0.2.10:8081 failed",
            returncode=1)
        assert res["classification"] == dep.NPM_BUILD_ENV_UNAVAILABLE
        assert res["reason"] == dep.NPM_REGISTRY_REASON_UNREACHABLE
        assert res["evidence"] == "probe+output"

    def test_probe_unreachable_and_compile_error_is_code_failure(self):
        res = dep.classify_npm_build_failure(
            {"missing": [{"code": dep.NPM_REGISTRY_REASON_UNREACHABLE}]},
            "src/index.ts(3,1): error TS2322: Type 'string' is not assignable",
            returncode=2)
        assert res["classification"] == dep.NPM_BUILD_CODE_FAILURE
        assert res["env_degrade"] is False

    def test_insufficient_evidence_is_code_failure(self):
        res = dep.classify_npm_build_failure({}, "npm ERR! test failed", returncode=1)
        assert res["classification"] == dep.NPM_BUILD_CODE_FAILURE
        assert res["evidence"] == "insufficient"

    def test_output_network_evidence_alone_is_env(self):
        res = dep.classify_npm_build_failure(
            None, "npm ERR! network request to https://registry.example failed: "
                  "getaddrinfo ENOTFOUND registry.example", returncode=1)
        assert res["classification"] == dep.NPM_BUILD_ENV_UNAVAILABLE
        assert res["evidence"] == "output"


class TestEnvPlumbing:
    def test_acp_child_env_keeps_npm_registry_and_cache(self):
        proc_env = {
            "npm_config_registry": "https://fallback.example",
            "npm_config_cache": "/ws/.npm-cache",
            "NPM_CONFIG_REGISTRY": "https://fallback.example",
        }
        child = _build_acp_envs({}, proc_env)
        assert child["npm_config_registry"] == "https://fallback.example"
        assert child["npm_config_cache"] == "/ws/.npm-cache"

    def test_env_degrade_keeps_prepush_and_npm_records(self, monkeypatch):
        from src.domains.runtime.engine import env_extra_security as ees
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, errors TEXT)")
        conn.execute("INSERT INTO agent_tasks VALUES (?, ?)", ("t-7735", "[]"))

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda: _Ctx())
        monkeypatch.setattr(ees, "_nested_under_process_db_lock", lambda: False)
        dep.record_env_degrade(
            [{"code": dep.PRE_PUSH_REASON_PNPM_MISSING, "detail": "no pnpm"}],
            task_id="t-7735")
        dep.record_env_degrade(
            [{"code": dep.NPM_REGISTRY_REASON_UNREACHABLE, "detail": "npm down"}],
            task_id="t-7735", sub_item=dep.NPM_REGISTRY_SUB_ITEM)
        rows = json.loads(conn.execute(
            "SELECT errors FROM agent_tasks WHERE id='t-7735'").fetchone()[0])
        assert [r["sub_item"] for r in rows] == [
            dep.PRE_PUSH_SUB_ITEM, dep.NPM_REGISTRY_SUB_ITEM]