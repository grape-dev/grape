import pytest

from src.domains.runtime.vcs.clone_endpoint import (
    is_vcs_token_env,
    vcs_token_env_names,
    vcs_token_values,
)
from src.domains.runtime.agents.executor import _build_acp_envs


@pytest.mark.parametrize("name", [
    "BOT_GITLAB_TOKEN", "USER_GITLAB_TOKEN",
    "BOT_GITEE_TOKEN", "USER_GITEE_TOKEN",
    "BOT_GITCODE_TOKEN", "BOT_GITHUB_TOKEN",
    "BOT_TOKEN",
    "BOT_MYOWN_VCS_TOKEN",
])
def test_vcs_token_env_recognised(name):
    assert is_vcs_token_env(name)


@pytest.mark.parametrize("name", [
    "OPENAI_API_KEY", "HERMES_CUSTOM_API_KEY", "JWT_SECRET",
    "BOT_USERNAME", "USER_NAME", "GRAPE_SESSION_TOKEN", "",
])
def test_non_vcs_env_not_recognised(name):
    assert not is_vcs_token_env(name)


def test_env_names_derived_per_platform():
    assert vcs_token_env_names("gitlab:grp/sub/repo") == ("BOT_GITLAB_TOKEN", "USER_GITLAB_TOKEN")
    assert vcs_token_env_names("gitee:owner/repo") == ("BOT_GITEE_TOKEN", "USER_GITEE_TOKEN")


def test_token_values_cover_every_platform():
    env = {
        "BOT_GITLAB_TOKEN": "gl", "USER_GITEE_TOKEN": "ge",
        "BOT_GITCODE_TOKEN": "gc", "BOT_TOKEN": "bt",
        "OPENAI_API_KEY": "sk-should-not-leak-into-list",
        "HERMES_CUSTOM_API_KEY": "x",
    }
    assert sorted(vcs_token_values(env)) == sorted(["gl", "ge", "gc", "bt"])


def test_acp_env_forwards_provider_tokens_and_context():
    sandbox_envs = {"_HERMES_BIN": "/opt/hermes/bin/hermes"}
    proc_env = {
        "BOT_GITLAB_TOKEN": "gl-token",
        "USER_GITLAB_TOKEN": "gl-user",
        "BOT_GITEE_TOKEN": "ge-token",
        "BOT_GITCODE_TOKEN": "gc-token",
        "GRAPE_SERVER_URL": "http://127.0.0.1",
        "REPO_FULL_NAME": "account-a/demo-repo",
        "NO_COLOR": "1",
        "OPENAI_API_KEY": "sk-must-not-be-forwarded",
    }
    env = _build_acp_envs(sandbox_envs, proc_env)
    assert env["BOT_GITLAB_TOKEN"] == "gl-token"
    assert env["BOT_GITEE_TOKEN"] == "ge-token"
    assert env["USER_GITLAB_TOKEN"] == "gl-user"
    assert env["BOT_GITCODE_TOKEN"] == "gc-token"
    assert env["GRAPE_SERVER_URL"] == "http://127.0.0.1"
    assert env["NO_COLOR"] == "1"
    assert env["_HERMES_BIN"] == "/opt/hermes/bin/hermes"
    assert "OPENAI_API_KEY" not in env, "非 VCS 密钥不进 ACP 白名单"

def test_legacy_gitcode_key_still_works_for_other_platforms():
    from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env

    env = {"BOT_GITCODE_TOKEN": "legacy-token"}
    assert bot_token_from_env(env, "gitlab:grp/repo") == "legacy-token"
    assert bot_token_from_env(env, "gitee:owner/repo") == "legacy-token"


def test_provider_key_preferred_over_legacy():
    from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env

    env = {"BOT_GITLAB_TOKEN": "new-token", "BOT_GITCODE_TOKEN": "legacy-token"}
    assert bot_token_from_env(env, "gitlab:grp/repo") == "new-token"


def test_askpass_script_falls_back_to_legacy_for_gitlab(tmp_path):
    from src.domains.runtime.engine.repogit import _write_askpass

    script = _write_askpass(str(tmp_path), "gitlab:grp/repo")
    text = open(script, encoding="utf-8").read()
    assert "BOT_GITLAB_TOKEN" in text and "USER_GITLAB_TOKEN" in text
    assert "BOT_GITCODE_TOKEN" in text, "老派发只写 gitcode 键时仍需兜底"
