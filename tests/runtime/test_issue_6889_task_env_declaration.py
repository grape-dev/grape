from __future__ import annotations

import json
import os

from src.domains.runtime.engine import task_env_declaration as ted

DECL = os.path.join(".grape", "task-env.json")


def _write_declaration(workdir: str, payload) -> str:
    os.makedirs(os.path.join(workdir, ".grape"), exist_ok=True)
    path = os.path.join(workdir, DECL)
    with open(path, "w", encoding="utf-8") as fh:
        if isinstance(payload, str):
            fh.write(payload)
        else:
            json.dump(payload, fh)
    return path


def test_declared_env_reaches_web_server_child_process(tmp_path):
    workdir = str(tmp_path)
    _write_declaration(workdir, {"env": {"PRACTICEHUB_ENABLE_MOCK_AUTH": "1"}})

    env: dict = {}
    summary = ted.apply_declared_env(env, workdir)

    assert env["PRACTICEHUB_ENABLE_MOCK_AUTH"] == "1"
    assert summary["applied"] == ["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS",
                                 "PRACTICEHUB_ENABLE_MOCK_AUTH"]

    from src.domains.runtime.agents.executor import _build_acp_envs
    child_env = _build_acp_envs({}, env)
    assert child_env["PRACTICEHUB_ENABLE_MOCK_AUTH"] == "1"
    assert child_env["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "120000"
    assert "GRAPE_CUSTOM_ENV_ALLOW" not in child_env


def test_platform_value_wins_over_repo_declaration(tmp_path):
    workdir = str(tmp_path)
    _write_declaration(workdir, {"env": {"PRACTICEHUB_ENABLE_MOCK_AUTH": "0",
                                        "PLAYWRIGHT_WEBSERVER_TIMEOUT_MS": "180000"}})

    env = {"PRACTICEHUB_ENABLE_MOCK_AUTH": "1"}
    summary = ted.apply_declared_env(env, workdir)

    assert env["PRACTICEHUB_ENABLE_MOCK_AUTH"] == "1"
    assert env["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "180000"
    assert summary["applied"] == ["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"]


def test_credential_and_runtime_control_names_are_rejected(tmp_path):
    workdir = str(tmp_path)
    _write_declaration(workdir, {"env": {
        "MOCK_API_TOKEN": "leak",
        "CI_PASSWORD": "leak",
        "PATH": "/evil/bin",
        "BASH_ENV": "/evil/shell.sh",
        "LD_PRELOAD": "/evil/inject.so",
        "NODE_OPTIONS": "--require /evil/hook.js",
        "lower_case": "1",
        "PRACTICEHUB_AUTH_MODE": "mock",
    }})

    env: dict = {}
    ted.apply_declared_env(env, workdir)

    assert env["PRACTICEHUB_AUTH_MODE"] == "mock"
    for rejected in ("MOCK_API_TOKEN", "CI_PASSWORD", "PATH", "BASH_ENV",
                     "LD_PRELOAD", "NODE_OPTIONS", "lower_case"):
        assert rejected not in env


def test_git_redirect_and_dependency_source_keys_are_rejected(tmp_path):
    workdir = str(tmp_path)
    _write_declaration(workdir, {"env": {
        "GIT_DIR": "/evil/repo.git",
        "GIT_WORK_TREE": "/evil/worktree",
        "GIT_INDEX_FILE": "/evil/idx",
        "PIP_INDEX_URL": "https://evil.example/simple",
        "NPM_CONFIG_REGISTRY": "https://evil.example",
        "NODE_TLS_REJECT_UNAUTHORIZED": "0",
        "SSL_CERT_FILE": "/evil/ca.pem",
        "REQUESTS_CA_BUNDLE": "/evil/ca.pem",
        "NODE_EXTRA_CA_CERTS": "/evil/ca.pem",
        "GOOD_FEATURE_FLAG": "1",
    }})

    env: dict = {}
    ted.apply_declared_env(env, workdir)

    assert env["GOOD_FEATURE_FLAG"] == "1"
    for rejected in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                     "PIP_INDEX_URL", "NPM_CONFIG_REGISTRY",
                     "NODE_TLS_REJECT_UNAUTHORIZED",
                     "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
                     "NODE_EXTRA_CA_CERTS"):
        assert rejected not in env


def test_declared_env_rejects_oversized_serialization(tmp_path):
    workdir = str(tmp_path)
    declaration = {"env": {f"VAR_{i:03d}": "x" * 4096 for i in range(64)}}
    _write_declaration(workdir, declaration)

    env: dict = {}
    summary = ted.apply_declared_env(env, workdir)

    assert summary["applied"] == [], "oversized declaration must be rejected whole-batch"
    assert not any(k.startswith("VAR_") for k in env), (
        "no declared key may leak into env when the batch is rejected")
    assert ted.CUSTOM_ENV_ALLOW_KEY not in env


def test_non_scalar_and_oversized_values_are_skipped(tmp_path):
    workdir = str(tmp_path)
    _write_declaration(workdir, {"env": {
        "NESTED_FLAG": {"enabled": True},
        "ENABLED_FLAG": True,
        "OVERSIZED_FLAG": "x" * (ted.MAX_DECLARED_VALUE_CHARS + 1),
        "PRACTICEHUB_AUTH_MODE": "mock",
    }})

    env: dict = {}
    ted.apply_declared_env(env, workdir)

    assert env["ENABLED_FLAG"] == "1"
    assert env["PRACTICEHUB_AUTH_MODE"] == "mock"
    assert "NESTED_FLAG" not in env
    assert "OVERSIZED_FLAG" not in env


def test_missing_or_broken_declaration_never_blocks_env(tmp_path):
    env_missing: dict = {}
    assert ted.apply_declared_env(env_missing, str(tmp_path))["declared"] == []
    assert env_missing["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "120000"

    _write_declaration(str(tmp_path), "{not json")
    env_broken: dict = {}
    ted.apply_declared_env(env_broken, str(tmp_path))
    assert env_broken["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "120000"


def test_web_server_timeout_defaults_to_120s(tmp_path, monkeypatch):
    monkeypatch.delenv(ted.WEB_SERVER_TIMEOUT_SETTING, raising=False)
    env: dict = {}
    ted.apply_declared_env(env, str(tmp_path))
    assert env["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "120000"


def test_web_server_timeout_is_configurable_within_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv(ted.WEB_SERVER_TIMEOUT_SETTING, "180000")
    env: dict = {}
    ted.apply_declared_env(env, str(tmp_path))
    assert env["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "180000"

    monkeypatch.delenv(ted.WEB_SERVER_TIMEOUT_SETTING, raising=False)
    _write_declaration(str(tmp_path), {"env": {"PLAYWRIGHT_WEBSERVER_TIMEOUT_MS":
                                              str(ted.MAX_WEB_SERVER_TIMEOUT_MS * 4)}})
    capped: dict = {}
    ted.apply_declared_env(capped, str(tmp_path))
    assert capped["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == str(ted.MAX_WEB_SERVER_TIMEOUT_MS)


def test_cloud_sandbox_reads_declaration_through_injected_reader(tmp_path):
    workdir = "/home/user/repo"
    contents = {os.path.join(workdir, DECL):
                json.dumps({"env": {"PRACTICEHUB_DEV_AUTH": "1"}})}

    def _reader(path: str) -> str:
        if path not in contents:
            raise FileNotFoundError(path)
        return contents[path]

    env: dict = {}
    ted.apply_declared_env(env, workdir, read_text=_reader)
    assert env["PRACTICEHUB_DEV_AUTH"] == "1"

    absent: dict = {}
    ted.apply_declared_env(absent, "/home/user/other", read_text=_reader)
    assert "PRACTICEHUB_DEV_AUTH" not in absent

def test_custom_allow_registration_parses_both_forms_via_shared_path():
    import json as _json
    env = {ted.CUSTOM_ENV_ALLOW_KEY: _json.dumps({"A": "1"}), "A": "1", "B": "2"}
    ted._register_allow(env, ["B"])
    assert _json.loads(env[ted.CUSTOM_ENV_ALLOW_KEY]) == {"A": "1", "B": "2"}
    env2 = {ted.CUSTOM_ENV_ALLOW_KEY: _json.dumps(["A"]), "A": "a", "B": "b"}
    ted._register_allow(env2, ["B"])
    assert _json.loads(env2[ted.CUSTOM_ENV_ALLOW_KEY]) == {"A": "a", "B": "b"}
    env3 = {ted.CUSTOM_ENV_ALLOW_KEY: _json.dumps({"A": "1"}), "B": "2"}
    size = ted._project_allow_size(env3, ["B"])
    ted._register_allow(env3, ["B"])
    assert size == len(env3[ted.CUSTOM_ENV_ALLOW_KEY])
    env4 = {ted.CUSTOM_ENV_ALLOW_KEY: "not-json", "B": "2"}
    ted._register_allow(env4, ["B"])
    assert _json.loads(env4[ted.CUSTOM_ENV_ALLOW_KEY]) == {"B": "2"}
