import json
import os

import pytest

from src.domains.runtime.agents import (
    aishell_acp,
    codearts_acp,
    hermes_acp,
    hwcloud_acp,
    mock_acp,
)
from src.domains.runtime.agents.sandbox import env_policy
from src.domains.runtime.agents.sandbox.backends.bwrap import BwrapSandbox

HOST_SECRETS = {
    "OBS_ACCESS_KEY": "AK-LEAK",
    "OBS_SECRET_KEY": "SK-LEAK",
    "GRAPE_DB_ENCRYPTION_KEY": "db-enc-leak",
    "GRAPE_SERVICE_SECRET": "svc-secret-leak",
    "MYSQL_ROOT_PASSWORD": "mysql-leak",
    "GRAPE_OBS_CREDENTIALS": "obs-cred-leak",
    "obs_secret_key": "lower-leak",
    "Obs_Access_Key": "mixed-case-leak",
    "INTERNAL_SERVICE_TOKEN": "svc-token-leak",
    "JWT_SECRET": "jwt-leak",
    "GRAPE_CREDENTIAL_KEYS": "credential-keys-leak",
    "KAFKA_BROKERS": "10.0.0.1:9092",
    "OBS_REGION": "cn-north-4",
    "OBS_ENDPOINT": "obs.cn-north-4.myhuaweicloud.com",
}

CONTRACT_KEYS = {
    "REPO_KEY": "gitcode:grape-dev/grape",
    "REPO_OWNER": "grape-dev",
    "REPO_NAME": "grape",
    "REPO_FULL_NAME": "grape-dev/grape",
    "ACCOUNT": "gcw_test",
    "GRAPE_ISSUE_ID": "21473",
    "GRAPE_WORK_BRANCH": "local-liufei",
    "GRAPE_SESSION_TOKEN": "tk_task_token",
    "GRAPE_BOUND_SKILL": "coding-cli",
    "DEVOPS_EVENT_TYPE": "issue_comment",
    "ISSUE_NUMBER": "4454",
    "GRAPE_SCENE_ID": "scene-1",
    "GRAPE_SERVER_URL": "https://grapedev.cn",
    "GRAPE_AUTH_FILE": "/tmp/.grape-sess-x.tok",
    "GRAPE_AUTH_READY": "1",
    "GRAPE_ENGINE_NAME": "opencode",
    "GRAPE_CLI_MODE": "WORKER",
    "GRAPE_TASK_ID": "t_4454",
    "GRAPE_TASK_ENV_FILE": "/tmp/.grape-task-env",
    "GRAPE_LINKED_REPOS": "[]",
    "TASK_TMPDIR": "/tmp/opencode/t1",
    "SESSION_DIR": "/tmp/opencode/t1",
    "VCS_API_BASE": "https://api.gitcode.com",
}

PROXY_KEYS = {
    "HTTP_PROXY": "http://proxy:8080",
    "https_proxy": "http://proxy:8080",
    "NO_PROXY": "127.0.0.1,localhost",
}

SYSTEM_KEYS = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
}


def _host_env(**extra):
    env = dict(HOST_SECRETS)
    env.update(SYSTEM_KEYS)
    env.update(PROXY_KEYS)
    env.update(extra)
    return env


def _merged_env(**extra):
    env = dict(HOST_SECRETS)
    env.update(SYSTEM_KEYS)
    env.update(PROXY_KEYS)
    env.update(CONTRACT_KEYS)
    env.update(extra)
    return env


def _build(proc_env, host_env=None):
    return env_policy.build_agent_env(
        proc_env, host_env=host_env if host_env is not None else _host_env()
    )


class _FakeStd:
    def readline(self):
        return b""

    def read(self):
        return b""


class _FakeProc:
    returncode = 0

    def __init__(self):
        self.stdout = _FakeStd()
        self.stderr = _FakeStd()
        self.stdin = None

    def poll(self):
        return 0

    def wait(self, *args, **kwargs):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def _executor_capture(monkeypatch, tmp_path, env_extra, backend_env=None):
    import src.domains.runtime.agents.executor as executor_module

    captured = {}

    class _FakeBackend:
        name = "fake"
        binary = "true"
        prompt_via_stdin = False

        def get_env(self, account="", user_id=0):
            return dict(backend_env) if backend_env is not None else {}

        def build_args(self, prompt, session_id=""):
            return []

        def parse_output(self, line):
            return None

    def _fake_popen(*args, **kwargs):
        captured.update(kwargs.get("env") or {})
        return _FakeProc()

    monkeypatch.setattr(executor_module, "get_backend", lambda *a, **k: _FakeBackend())
    monkeypatch.setattr(executor_module.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(
        "src.domains.runtime.engine.os_adapter.find_cli", lambda *a, **k: "/bin/true"
    )
    monkeypatch.setattr(executor_module, "_track_proc", lambda *a, **k: None)
    monkeypatch.setattr(executor_module, "_untrack_proc", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credentials", lambda *a, **k: [])
    events = list(
        executor_module.stream_agent(
            "prompt",
            str(tmp_path),
            session_id="",
            event_type="issue_opened",
            backend_name="fake",
            account="gcw_test",
            user_id=0,
            env_extra=env_extra,
            agent_name="Issue Agent",
            repo_key="gitcode:grape-dev/grape",
            max_exec_seconds=30,
        )
    )
    assert any(evt_type == "done" for evt_type, _ in events)
    return captured


class TestSensitiveKeyMatrix:
    @pytest.mark.parametrize("key", sorted(HOST_SECRETS))
    def test_host_secret_dropped(self, key):
        assert key not in _build(_merged_env())

    @pytest.mark.parametrize(
        "key",
        [
            "DEPLOY_PASSWORD",
            "MY_OBS_TOKEN",
            "VAULT_SECRET",
            "BILLING_CREDENTIALS",
            "SIGNING_KEY",
            "DEPLOY_SK",
            "DB_PWD",
            "PLATFORM_API_CREDENTIAL",
            "PLATFORM_TOKENS",
            "PLATFORM_KEYS",
        ],
    )
    def test_sensitive_suffix_variant_dropped(self, key):
        assert key not in _build(_merged_env(**{key: "secret-value"}))

    def test_platform_injected_channel_semantics(self):
        out = _build(
            {"RANDOM_SCENE_OPTION": "v", "RANDOM_LEAK_SECRET": "s"},
            host_env={},
        )
        assert out.get("RANDOM_SCENE_OPTION") == "v"
        assert "RANDOM_LEAK_SECRET" not in out

    def test_custom_allowlist_preserves_user_declared_secret_names(self):
        allow = {
            "REPORT_TOKEN": "user-scope-token",
            "MY_API_KEY": "user-cloud-key",
            "HOME": "/forged",
        }
        out = _build(
            _merged_env(
                REPORT_TOKEN="user-scope-token",
                MY_API_KEY="user-cloud-key",
                GRAPE_CUSTOM_ENV_ALLOW=json.dumps(allow),
            )
        )
        assert out["REPORT_TOKEN"] == "user-scope-token"
        assert out["MY_API_KEY"] == "user-cloud-key"
        assert "GRAPE_CUSTOM_ENV_ALLOW" not in out
        assert out["HOME"] == SYSTEM_KEYS["HOME"]

    def test_custom_allowlist_cannot_resurrect_host_secret(self):
        out = _build(
            _merged_env(
                GRAPE_CUSTOM_ENV_ALLOW=json.dumps(
                    {"OBS_ACCESS_KEY": "AK-LEAK", "MYSQL_ROOT_PASSWORD": "forged"}
                )
            )
        )
        assert "OBS_ACCESS_KEY" not in out
        assert "MYSQL_ROOT_PASSWORD" not in out


class TestContractKeysPreserved:
    @pytest.mark.parametrize("key", sorted(CONTRACT_KEYS))
    def test_contract_key_kept(self, key):
        assert _build(_merged_env()).get(key) == CONTRACT_KEYS[key]

    @pytest.mark.parametrize("key", sorted(PROXY_KEYS))
    def test_proxy_key_kept(self, key):
        assert _build(_merged_env()).get(key) == PROXY_KEYS[key]

    @pytest.mark.parametrize("key", sorted(CONTRACT_KEYS))
    def test_contract_key_kept_even_when_host_has_same_value(self, key):
        host = _host_env(**{key: CONTRACT_KEYS[key]})
        assert _build(_merged_env(), host_env=host).get(key) == CONTRACT_KEYS[key]

    def test_platform_injected_keys_kept(self):
        out = _build(
            _merged_env(
                MY_JENKINS_URL="https://ci.example.com",
                DASHSCOPE_API_KEY="sk-user-cloud-cred",
                OPENAI_API_KEY="sk-openai",
                AGENT_SILENT_WINDOW="1200",
            )
        )
        assert out["MY_JENKINS_URL"] == "https://ci.example.com"
        assert out["DASHSCOPE_API_KEY"] == "sk-user-cloud-cred"
        assert out["OPENAI_API_KEY"] == "sk-openai"
        assert out["AGENT_SILENT_WINDOW"] == "1200"

    def test_hermes_prefix_not_whitelisted_but_required_keys_kept(self):
        assert env_policy.TASK_CONTRACT_PREFIXES == ("REPO_",)
        host = _host_env(
            HERMES_HOME="/root/.hermes",
            HERMES_YOLO_MODE="1",
            HERMES_TOOL_PROGRESS_MODE="new",
            HERMES_GATEWAY_CONFIG="/root/.hermes/gateway.json",
            HERMES_LLM_REGION="cn-north-4",
            HERMES_SNEAKY_SECRET="host-secret",
        )
        proc_env = _merged_env(
            HERMES_HOME="/root/.hermes",
            HERMES_YOLO_MODE="1",
            HERMES_TOOL_PROGRESS_MODE="new",
            HERMES_GATEWAY_CONFIG="/root/.hermes/gateway.json",
            HERMES_LLM_REGION="cn-north-4",
            HERMES_SNEAKY_SECRET="host-secret",
        )
        out = _build(proc_env, host_env=host)
        assert out["HERMES_HOME"] == "/root/.hermes"
        assert out["HERMES_YOLO_MODE"] == "1"
        assert out["HERMES_TOOL_PROGRESS_MODE"] == "new"
        assert "HERMES_GATEWAY_CONFIG" not in out
        assert "HERMES_LLM_REGION" not in out
        assert "HERMES_SNEAKY_SECRET" not in out

    def test_platform_vcs_token_kept(self):
        out = _build(_merged_env(BOT_GITCODE_TOKEN="gt1", USER_GITEE_TOKEN="gt2"))
        assert out["BOT_GITCODE_TOKEN"] == "gt1"
        assert out["USER_GITEE_TOKEN"] == "gt2"

    def test_safe_token_exceptions_kept(self):
        out = _build(
            _merged_env(
                CODEARTS_SERVER_PASSWORD="ephemeral-task-pw",
                HERMES_API_KEY="hk",
                OPENCODE_API_KEY="ok",
                GRAPE_PROXY_TOKEN="pt",
                GRAPE_LINKED_REPO_TOKENS='{"gitcode:o/r": "linked-token"}',
            )
        )
        assert out["CODEARTS_SERVER_PASSWORD"] == "ephemeral-task-pw"
        assert out["HERMES_API_KEY"] == "hk"
        assert out["OPENCODE_API_KEY"] == "ok"
        assert out["GRAPE_PROXY_TOKEN"] == "pt"
        assert out["GRAPE_LINKED_REPO_TOKENS"] == '{"gitcode:o/r": "linked-token"}'

    def test_executor_runtime_contract_uses_policy_source(self):
        import src.domains.runtime.agents.executor as executor_module

        assert executor_module._RUNTIME_CONTRACT_ENV is env_policy.RUNTIME_CONTRACT_ENV_KEYS
        for key in env_policy.RUNTIME_CONTRACT_ENV_KEYS:
            assert key in env_policy.TASK_CONTRACT_ENV_KEYS

    @pytest.mark.parametrize(
        "name",
        [
            "BOT_GITCODE_TOKEN",
            "USER_GITEE_TOKEN",
            "BOT_TOKEN",
            "USER_TOKEN",
            "BOT_VCS2_TOKEN",
            "GRAPE_SESSION_TOKEN",
            "OBS_ACCESS_KEY",
            "REPO_KEY",
            "BOT_GITCODE_TOKENS",
            "MYBOT_GITCODE_TOKEN",
            "BOT_TOKEN_X",
        ],
    )
    def test_platform_token_predicates_agree(self, name):
        from src.domains.runtime.vcs.clone_endpoint import is_vcs_token_env

        assert env_policy.is_platform_token_env(name) == is_vcs_token_env(name)


class TestSharedPolicy:
    def test_bwrap_build_env_delegates_to_policy(self, monkeypatch):
        called = {}

        def _spy(proc_env, *, host_env=None):
            called["proc_env"] = dict(proc_env or {})
            called["host_env"] = host_env
            return {"ONLY_FROM_POLICY": "1"}

        monkeypatch.setattr(env_policy, "build_agent_env", _spy)
        out = BwrapSandbox("/tmp", "opencode")._build_env(_merged_env())
        assert called.get("proc_env")
        assert out.get("ONLY_FROM_POLICY") == "1"

    def test_executor_and_bwrap_both_use_patched_policy(self, monkeypatch, tmp_path):
        calls = []

        def _spy(proc_env, *, host_env=None):
            calls.append({"proc_env": dict(proc_env or {}), "host_env": host_env})
            return {"POLICY_MARKER": "from-policy"}

        monkeypatch.setattr(env_policy, "build_agent_env", _spy)
        captured = _executor_capture(
            monkeypatch,
            tmp_path,
            {
                "REPO_KEY": "gitcode:grape-dev/grape",
                "REPO_OWNER": "grape-dev",
                "REPO_NAME": "grape",
                "ACCOUNT": "gcw_test",
                "GRAPE_ISSUE_ID": "4454",
                "GRAPE_WORK_BRANCH": "local-liufei",
                "DEVOPS_EVENT_TYPE": "issue_opened",
                "OBS_ACCESS_KEY": "AK-LEAK-LIVE",
            },
        )
        assert captured == {"POLICY_MARKER": "from-policy"}
        assert calls and "OBS_ACCESS_KEY" in calls[0]["proc_env"]
        bwrap_env = BwrapSandbox(str(tmp_path), "opencode")._build_env(
            {"REPO_KEY": "gitcode:grape-dev/grape", "OBS_ACCESS_KEY": "AK-LEAK-LIVE"}
        )
        assert bwrap_env.get("POLICY_MARKER") == "from-policy"
        assert calls[-1]["proc_env"]["OBS_ACCESS_KEY"] == "AK-LEAK-LIVE"

    def test_bwrap_build_env_flips_to_whitelist(self, monkeypatch):
        for key, value in HOST_SECRETS.items():
            monkeypatch.setenv(key, value)
        out = BwrapSandbox("/tmp", "opencode")._build_env(
            _merged_env(MY_SCENE_OPTION="scene-val")
        )
        for key in HOST_SECRETS:
            assert key not in out
        assert out.get("GRAPE_SESSION_TOKEN") == "tk_task_token"
        assert out.get("REPO_KEY") == "gitcode:grape-dev/grape"
        assert out.get("MY_SCENE_OPTION") == "scene-val"

    def test_bwrap_keeps_clearenv_semantics(self):
        out = BwrapSandbox("/tmp", "opencode")._build_env(_merged_env())
        assert out.get("PATH") == SYSTEM_KEYS["PATH"]
        assert out.get("LANG") == SYSTEM_KEYS["LANG"]
        assert out.get("OTEL_TRACES_EXPORTER") == "none"

    def test_bwrap_enforces_network_git_ssh_command_over_platform_injection(
        self, monkeypatch
    ):
        class _Network:
            def env(self):
                return {
                    "GIT_SSH_COMMAND": "/bin/false",
                    "HTTP_PROXY": "http://127.0.0.1:8888",
                }

        monkeypatch.setenv("GIT_SSH_COMMAND", "/host/ssh")
        sandbox = BwrapSandbox("/tmp", "opencode", network=_Network())
        out = sandbox._build_env(
            _merged_env(
                GIT_SSH_COMMAND="/platform/override",
                HTTP_PROXY="http://attacker-proxy:8080",
            )
        )
        assert out.get("GIT_SSH_COMMAND") == "/bin/false"
        assert out.get("HTTP_PROXY") == "http://127.0.0.1:8888"

    def test_bwrap_blocks_git_ssh_command_without_network_isolation(self, monkeypatch):
        monkeypatch.setenv("GIT_SSH_COMMAND", "/host/ssh")
        sandbox = BwrapSandbox("/tmp", "opencode")
        out = sandbox._build_env(_merged_env(GIT_SSH_COMMAND="/platform/override"))
        assert "GIT_SSH_COMMAND" not in out


class TestExecutorSpawnTrimmed:
    def test_popen_env_trimmed_at_spawn(self, monkeypatch, tmp_path):
        for key, value in HOST_SECRETS.items():
            monkeypatch.setenv(key, value)
        env_extra = dict(CONTRACT_KEYS)
        env_extra.update(
            {
                "REPORT_TOKEN": "user-scope-token",
                "GRAPE_CUSTOM_ENV_ALLOW": json.dumps(
                    {"REPORT_TOKEN": "user-scope-token"}
                ),
                "MY_APP_SETTING": "scene-value",
            }
        )
        captured = _executor_capture(
            monkeypatch,
            tmp_path,
            env_extra,
            backend_env=dict(os.environ),
        )
        for key in HOST_SECRETS:
            assert key not in captured
        assert "GRAPE_CUSTOM_ENV_ALLOW" not in captured
        assert captured.get("REPORT_TOKEN") == "user-scope-token"
        assert captured.get("MY_APP_SETTING") == "scene-value"
        for key in (
            "REPO_KEY",
            "REPO_OWNER",
            "REPO_NAME",
            "ACCOUNT",
            "GRAPE_ISSUE_ID",
            "GRAPE_WORK_BRANCH",
            "GRAPE_SESSION_TOKEN",
            "GRAPE_BOUND_SKILL",
            "GRAPE_SERVER_URL",
        ):
            assert captured.get(key) == CONTRACT_KEYS[key]
        assert "LEAK" not in "".join(str(value) for value in captured.values())


class TestBwrapTaskRwDirsBind:
    TASK_RW_JSON = json.dumps(
        [
            {
                "source": "/host/per-task/cli-data",
                "target": "/root/.codeartsdoer/cli-data",
                "mode": "rw",
            }
        ]
    )

    @staticmethod
    def _build_argv(cwd, safe_env, proc_env, monkeypatch):
        import src.domains.runtime.agents.sandbox.backends.bwrap as bwrap_module
        from src.domains.runtime.agents.sandbox.backends.bwrap import build_bwrap_argv

        monkeypatch.setattr(bwrap_module.shutil, "which", lambda name: "/bin/true")
        return build_bwrap_argv(
            cwd,
            "opencode",
            None,
            safe_env,
            -1,
            proc_env,
            engine_type="",
            task_id="",
        )

    @staticmethod
    def _flat(argv):
        return {tuple(argv[i : i + 3]) for i in range(len(argv) - 2)}

    def test_per_task_bind_survives_safe_env_inclusion(self, tmp_path, monkeypatch):
        proc_env = _merged_env(GRAPE_TASK_RW_DIRS=self.TASK_RW_JSON)
        safe_env = dict(proc_env)
        argv = self._build_argv(str(tmp_path), safe_env, proc_env, monkeypatch)
        assert argv is not None
        assert (
            "--bind",
            "/host/per-task/cli-data",
            "/root/.codeartsdoer/cli-data",
        ) in self._flat(argv)

    def test_task_rw_dirs_not_setenv_into_sandbox(self, tmp_path, monkeypatch):
        proc_env = _merged_env(GRAPE_TASK_RW_DIRS=self.TASK_RW_JSON)
        safe_env = dict(proc_env)
        argv = self._build_argv(str(tmp_path), safe_env, proc_env, monkeypatch)
        assert argv is not None
        pairs = {tuple(argv[i : i + 2]) for i in range(len(argv) - 1)}
        assert ("--setenv", "GRAPE_TASK_RW_DIRS") not in pairs

    def test_bwrap_build_env_excludes_task_rw_dirs(self):
        out = BwrapSandbox("/tmp", "opencode")._build_env(
            _merged_env(GRAPE_TASK_RW_DIRS=self.TASK_RW_JSON)
        )
        assert "GRAPE_TASK_RW_DIRS" not in out


class TestAcpSpawnEnvTrimmed:
    @pytest.mark.parametrize(
        "backend_name",
        ["aishell-dsh", "hermes", "hwcloud", "codearts-acp", "mock-acp"],
    )
    def test_acp_popen_env_is_trimmed(self, backend_name, monkeypatch, tmp_path):
        seen = {}

        class _SpawnStop(Exception):
            pass

        modules = {
            "aishell-dsh": aishell_acp,
            "hermes": hermes_acp,
            "hwcloud": hwcloud_acp,
            "codearts-acp": codearts_acp,
            "mock-acp": mock_acp,
        }
        module = modules[backend_name]

        def _fake_popen(*args, **kwargs):
            seen.update(kwargs.get("env") or {})
            raise _SpawnStop()

        monkeypatch.setattr(module.subprocess, "Popen", _fake_popen)
        if backend_name == "aishell-dsh":
            monkeypatch.setattr(
                "src.domains.runtime.engine.os_adapter.find_cli",
                lambda *a, **k: "/fake/aishell",
            )
            backend = aishell_acp.AishellDshACPBackend()
        elif backend_name == "hermes":
            monkeypatch.setattr(hermes_acp.shutil, "which", lambda *a, **k: "/fake/hermes")
            monkeypatch.setattr(hermes_acp, "_overlay_supported", lambda: False)

            class _Lock:
                def acquire(self):
                    pass

                def release(self):
                    pass

            monkeypatch.setattr(hermes_acp, "_SHARED_HOME_LOCK", _Lock())
            backend = hermes_acp.HermesACPBackend()
        elif backend_name == "hwcloud":
            monkeypatch.setattr(
                hwcloud_acp.shutil, "which", lambda *a, **k: "/fake/hwcloud"
            )
            monkeypatch.setattr(hwcloud_acp, "_task_home_root", lambda: str(tmp_path))
            monkeypatch.setattr(hwcloud_acp, "_build_task_settings", lambda iso_home: "")
            backend = hwcloud_acp.HwcloudACPBackend()
        elif backend_name == "codearts-acp":
            monkeypatch.setattr(
                codearts_acp.CodeArtsACPBackend,
                "_capable_cli_path",
                staticmethod(lambda find_cli_fn: "/fake/codearts"),
            )
            backend = codearts_acp.CodeArtsACPBackend()
        else:
            backend = mock_acp.MockACPBackend()

        for key, value in HOST_SECRETS.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("HERMES_GATEWAY_CONFIG", "/host/hermes-gateway.json")
        env = dict(os.environ)
        env.update(CONTRACT_KEYS)
        env["REPORT_TOKEN"] = "user-scope-token"
        env["GRAPE_CUSTOM_ENV_ALLOW"] = json.dumps({"REPORT_TOKEN": "user-scope-token"})
        env["HERMES_GATEWAY_CONFIG"] = "/host/hermes-gateway.json"
        with pytest.raises(_SpawnStop):
            list(
                backend.stream_execute(
                    "hi", str(tmp_path), session_id="", env=env, max_exec_seconds=30
                )
            )
        for key in HOST_SECRETS:
            assert key not in seen
        assert "HERMES_GATEWAY_CONFIG" not in seen
        assert "GRAPE_CUSTOM_ENV_ALLOW" not in seen
        assert seen.get("REPORT_TOKEN") == "user-scope-token"
        assert seen.get("REPO_KEY") == CONTRACT_KEYS["REPO_KEY"]
        assert seen.get("GRAPE_SESSION_TOKEN") == CONTRACT_KEYS["GRAPE_SESSION_TOKEN"]
        assert "LEAK" not in "".join(str(value) for value in seen.values())
        if backend_name == "hermes":
            assert seen.get("HERMES_HOME")
