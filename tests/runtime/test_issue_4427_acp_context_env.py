import logging

import pytest

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.agents.executor import (
    _build_acp_envs,
    _ACP_CONTEXT_ENV_KEYS,
    is_acp_context_env,
)
from src.domains.runtime.vcs.clone_endpoint import is_vcs_token_env



@pytest.mark.parametrize("name", [
    "REPO_OWNER", "REPO_NAME", "REPO_FULL_NAME", "REPO_KEY",
    "GRAPE_ISSUE_ID", "GRAPE_SCENE_ID", "GRAPE_WORK_BRANCH",
    "GRAPE_SERVER_URL", "GRAPE_CLI_MODE", "GRAPE_LINKED_REPOS",
])
def test_context_env_prefix_recognised(name):
    assert is_acp_context_env(name)



@pytest.mark.parametrize("name", [
    "GRAPE_SESSION_TOKEN", "GRAPE_NEW_TOKEN", "REPO_DEPLOY_TOKEN",
    "GRAPE_SIGNING_SECRET", "REPO_REGISTRY_PASSWORD", "GRAPE_API_CREDENTIAL",
    "BOT_TOKEN", "USER_GITLAB_TOKEN", "", "ACCOUNT", "ISSUE_NUMBER",
    "GRAPE_LINKED_REPO_TOKENS", "GRAPE_API_KEY", "GRAPE_DB_ENCRYPTION_KEY",
    "GRAPE_CREDENTIAL_KEYS", "REPO_DEPLOY_KEYS", "GRAPE_PROXY_TOKEN",
    "GRAPE_ACCESS_SK", "REPO_PROXY_PWD", "GRAPE_API_CREDENTIALS",
])
def test_sensitive_or_nonprefix_env_rejected(name):
    assert not is_acp_context_env(name)


def test_sensitive_suffixes_sourced_from_authoritative_is_secret_name():
    import inspect
    from src.kernel.scene_custom_env import is_secret_name
    from src.domains.runtime.agents.executor import _is_sensitive_env_name
    src = inspect.getsource(_is_sensitive_env_name)
    assert "from src.kernel.scene_custom_env import is_secret_name" in src, \
        "敏感后缀判定必须引用权威 is_secret_name（单源），不得平行维护清单"
    assert "is_secret_name(name)" in src, "必须实际调用权威判定而非仅 import"
    for suffix in ("_KEY", "_SK", "_SECRET", "_TOKEN", "_PASSWORD", "_PWD", "_CREDENTIALS"):
        probe = "GRAPE_TEST" + suffix
        assert is_secret_name(probe) == _is_sensitive_env_name(probe) is True, probe
    for name in ("GRAPE_LINKED_REPO_TOKENS", "GRAPE_CREDENTIAL_KEYS"):
        assert _is_sensitive_env_name(name), name


def test_repo_key_explicitly_exempt_from_sensitive_suffix():
    from src.domains.runtime.agents.executor import _ACP_CONTEXT_ENV_EXEMPT_KEYS
    assert "REPO_KEY" in _ACP_CONTEXT_ENV_EXEMPT_KEYS
    assert is_acp_context_env("REPO_KEY")
    env = _build_acp_envs({}, {"REPO_KEY": "gitcode:grape-dev/grape"})
    assert env["REPO_KEY"] == "gitcode:grape-dev/grape"



def test_acp_env_forwards_repo_context_vars():
    proc_env = {
        "REPO_OWNER": "grape-dev",
        "REPO_NAME": "grape",
        "REPO_FULL_NAME": "grape-dev/grape",
        "REPO_KEY": "gitcode:grape-dev/grape",
    }
    env = _build_acp_envs({}, proc_env)
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["REPO_NAME"] == "grape"
    assert env["REPO_FULL_NAME"] == "grape-dev/grape"
    assert env["REPO_KEY"] == "gitcode:grape-dev/grape"


def test_acp_env_forwards_issue_number_vars():
    proc_env = {
        "ORG_ISSUE_NUMBER": "4427",
        "GRAPE_ISSUE_ID": "21205",
        "ISSUE_NUMBER": "4427",
        "ACCOUNT": "alice",
    }
    env = _build_acp_envs({}, proc_env)
    assert env["ORG_ISSUE_NUMBER"] == "4427"
    assert env["GRAPE_ISSUE_ID"] == "21205"
    assert env["ISSUE_NUMBER"] == "4427"
    assert env["ACCOUNT"] == "alice"
    assert "GRAPE_ISSUE_ID" in _ACP_CONTEXT_ENV_KEYS


def test_acp_env_forwards_grape_session_token_via_enum():
    env = _build_acp_envs({}, {"GRAPE_SESSION_TOKEN": "tk-x"})
    assert env["GRAPE_SESSION_TOKEN"] == "tk-x"



def test_acp_env_rejects_sensitive_suffix_keys():
    proc_env = {
        "GRAPE_SIGNING_SECRET": "s",
        "REPO_DEPLOY_TOKEN": "t",
        "GRAPE_API_CREDENTIAL": "c",
        "OPENAI_API_KEY": "***",
        "GRAPE_API_KEY": "k",
        "GRAPE_DB_ENCRYPTION_KEY": "ek",
        "GRAPE_CREDENTIAL_KEYS": "ck",
    }
    env = _build_acp_envs({}, proc_env)
    assert "GRAPE_SIGNING_SECRET" not in env
    assert "REPO_DEPLOY_TOKEN" not in env
    assert "GRAPE_API_CREDENTIAL" not in env
    assert "OPENAI_API_KEY" not in env
    assert "GRAPE_API_KEY" not in env
    assert "GRAPE_DB_ENCRYPTION_KEY" not in env
    assert "GRAPE_CREDENTIAL_KEYS" not in env


def test_acp_env_linked_repo_tokens_stays_trimmed():
    proc_env = {
        "REPO_OWNER": "grape-dev",
        "GRAPE_LINKED_REPOS": '[{"repo_key": "gitcode:o/r"}]',
        "GRAPE_LINKED_REPO_TOKENS": '{"gitcode:o/r": "bot-token-value"}',
    }
    env = _build_acp_envs({}, proc_env)
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["GRAPE_LINKED_REPOS"] == '[{"repo_key": "gitcode:o/r"}]'
    assert "GRAPE_LINKED_REPO_TOKENS" not in env, "凭据映射键不得被前缀谓词放行"
    assert "bot-token-value" not in "".join(str(v) for v in env.values())



def test_acp_env_vcs_token_predicate_unchanged():
    proc_env = {
        "BOT_GITLAB_TOKEN": "gl", "USER_GITEE_TOKEN": "ge",
        "BOT_GITCODE_TOKEN": "gc", "BOT_TOKEN": "bt",
    }
    env = _build_acp_envs({}, proc_env)
    for k, v in proc_env.items():
        assert env[k] == v
    assert is_vcs_token_env("BOT_FUTURE_TOKEN")



def test_dropped_context_key_warns_once_with_name_and_label(caplog):
    proc_env = {
        "REPO_OWNER": "grape-dev",
        "GRAPE_NEW_SECRET": "injected-but-dropped",
    }
    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.agents.executor"):
        env = _build_acp_envs({}, proc_env, label="[task-4427] ")
    assert env["REPO_OWNER"] == "grape-dev"
    assert "GRAPE_NEW_SECRET" not in env
    warnings = [r for r in caplog.records
                if "dropped injected context keys" in r.getMessage()]
    assert len(warnings) == 1, "每任务 WARNING 有且仅有一次"
    msg = warnings[0].getMessage()
    assert "GRAPE_NEW_SECRET" in msg, "WARNING 必须含被裁键名"
    assert "[task-4427]" in msg, "WARNING 必须含任务标识"
    assert "injected-but-dropped" not in msg, "WARNING 不得打印变量值"


def test_no_warning_when_nothing_dropped(caplog):
    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.agents.executor"):
        _build_acp_envs({}, {"REPO_OWNER": "grape-dev", "ACCOUNT": "a"}, label="[t] ")
    assert not [r for r in caplog.records
                if "dropped injected context keys" in r.getMessage()]



def test_enum_keys_still_forwarded_for_worker_and_opencode_paths():
    proc_env = {
        "GRAPE_SESSION_TOKEN": "tk", "ACCOUNT": "acct", "ISSUE_NUMBER": "42",
        "ORG_ISSUE_NUMBER": "42", "PR_NUMBER": "7", "DEVOPS_EVENT_TYPE": "a2a_event",
        "AGENT_NAME": "coding", "GIT_ASKPASS": "/tmp/ask", "NO_COLOR": "1",
    }
    env = _build_acp_envs({"_SANDBOX_BASE": "1"}, proc_env)
    assert env["_SANDBOX_BASE"] == "1"
    for k in ("GRAPE_SESSION_TOKEN", "ACCOUNT", "ISSUE_NUMBER", "ORG_ISSUE_NUMBER",
              "PR_NUMBER", "DEVOPS_EVENT_TYPE", "AGENT_NAME", "GIT_ASKPASS", "NO_COLOR"):
        assert k in env, f"枚举/plain 键 {k} 不得回退"


def test_source_guard_build_acp_envs_signature():
    import inspect
    src = inspect.getsource(ex)
    assert "_build_acp_envs(_sandbox_envs, proc_env, label" in src
    assert "credential=_proxy_credential" in src
