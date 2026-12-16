"""Issue #6889：仓库自声明 E2E env 的注入链路、白名单与 webServer 超时上界。"""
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
    """声明变量必须落到 agent 进程 env 且进放行清单——webServer 子进程只继承后者。

    hermes 等 ACP 后端给子进程收窄 env（仅 GRAPE_*/REPO_* 与清单键），自定义名不进清单
    就停在父进程，playwright 的 webServer 命令读不到 → 仍卡在 mock 登录。
    """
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
    # 放行清单是内部载体（name→value），不得整包下发给子进程
    assert "GRAPE_CUSTOM_ENV_ALLOW" not in child_env


def test_platform_value_wins_over_repo_declaration(tmp_path):
    """同一任务里平台/场景下发的值不能被仓库内文件覆盖。"""
    workdir = str(tmp_path)
    _write_declaration(workdir, {"env": {"PRACTICEHUB_ENABLE_MOCK_AUTH": "0",
                                        "PLAYWRIGHT_WEBSERVER_TIMEOUT_MS": "180000"}})

    env = {"PRACTICEHUB_ENABLE_MOCK_AUTH": "1"}
    summary = ted.apply_declared_env(env, workdir)

    assert env["PRACTICEHUB_ENABLE_MOCK_AUTH"] == "1"
    assert env["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "180000"
    assert summary["applied"] == ["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"]


def test_credential_and_runtime_control_names_are_rejected(tmp_path):
    """仓库文件只准声明非密业务变量：凭据形状与执行环境控制面键一概拒收。"""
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
    """git 重定向面与依赖源/TLS 控制面键必须拒收（arch-gate F3：补 CA 信任面三键）。"""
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
    """总量上界回归: 超预算声明必须整批拒绝——不 raise 半路异常,
    且任何业务键都不得已写入 env(静默半生效 = 静默全失效)。"""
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
    """未声明、未配置时与引入本通道前一致（120s）。"""
    monkeypatch.delenv(ted.WEB_SERVER_TIMEOUT_SETTING, raising=False)
    env: dict = {}
    ted.apply_declared_env(env, str(tmp_path))
    assert env["PLAYWRIGHT_WEBSERVER_TIMEOUT_MS"] == "120000"


def test_web_server_timeout_is_configurable_within_ceiling(tmp_path, monkeypatch):
    """部署配置可改默认值；仓库可声明更大值，但不得超过上界。"""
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
    """云沙箱的仓在箱内：声明只能经沙箱文件接口读，缺文件按无声明处理。"""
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
    """CS1-14：dict/list 两种放行清单形态经同一解析函数；预检试算与登记序列化同源。"""
    import json as _json
    # dict 形态：既有映射保留，新键并入
    env = {ted.CUSTOM_ENV_ALLOW_KEY: _json.dumps({"A": "1"}), "A": "1", "B": "2"}
    ted._register_allow(env, ["B"])
    assert _json.loads(env[ted.CUSTOM_ENV_ALLOW_KEY]) == {"A": "1", "B": "2"}
    # list 形态：仅键名，值回落 env（历史兼容格式）
    env2 = {ted.CUSTOM_ENV_ALLOW_KEY: _json.dumps(["A"]), "A": "a", "B": "b"}
    ted._register_allow(env2, ["B"])
    assert _json.loads(env2[ted.CUSTOM_ENV_ALLOW_KEY]) == {"A": "a", "B": "b"}
    # 预检与登记同源：试算长度 == 登记后的序列化长度
    env3 = {ted.CUSTOM_ENV_ALLOW_KEY: _json.dumps({"A": "1"}), "B": "2"}
    size = ted._project_allow_size(env3, ["B"])
    ted._register_allow(env3, ["B"])
    assert size == len(env3[ted.CUSTOM_ENV_ALLOW_KEY])
    # 非法形态回落空清单，不抛
    env4 = {ted.CUSTOM_ENV_ALLOW_KEY: "not-json", "B": "2"}
    ted._register_allow(env4, ["B"])
    assert _json.loads(env4[ted.CUSTOM_ENV_ALLOW_KEY]) == {"B": "2"}
