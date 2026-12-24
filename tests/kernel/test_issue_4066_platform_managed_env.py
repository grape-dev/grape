import pytest

from src.kernel.scene_custom_env import (
    _PLATFORM_MANAGED_ENV,
    custom_env_error,
    is_reserved_name,
)

WHITELIST = {"GRAPE_ANALYSIS_MODE", "GRAPE_ORG_ID", "GRAPE_MANAGED_BY"}

SENSITIVE_GRAPE = [
    "GRAPE_SESSION_TOKEN",
    "GRAPE_API_TOKEN",
    "GRAPE_WORK_BRANCH",
    "GRAPE_SERVER_URL",
    "GRAPE_SCENE_ID",
    "GRAPE_CLI_MODE",
    "GRAPE_LINKED_REPOS",
    "GRAPE_UNLISTED_FLAG",
]


def test_platform_managed_env_is_exact_whitelist():
    assert set(_PLATFORM_MANAGED_ENV) == WHITELIST


@pytest.mark.parametrize("name", sorted(WHITELIST))
def test_whitelisted_names_are_not_reserved(name):
    assert is_reserved_name(name) is False
    assert custom_env_error(name) == ""


@pytest.mark.parametrize("name", SENSITIVE_GRAPE)
def test_sensitive_grape_names_stay_reserved(name):
    assert is_reserved_name(name) is True
    assert "保留" in custom_env_error(name)


@pytest.mark.parametrize("name", [
    "BOT_USERNAME", "BOT_GITCODE_TOKEN", "USER_ID", "USER_TOKEN",
    "PATH", "REPO_FULL_NAME", "ACCOUNT", "AGENT_NAME", "RUNTIME_SERVER_URL",
])
def test_credential_namespaces_and_explicit_set_unchanged(name):
    assert is_reserved_name(name) is True


def test_ordinary_custom_name_still_allowed():
    assert is_reserved_name("TEAM_FLAG") is False
    assert custom_env_error("TEAM_FLAG") == ""


def test_lowercase_whitelist_name_still_rejected_by_uppercase_rule():
    assert is_reserved_name("grape_analysis_mode") is False
    assert "大写" in custom_env_error("grape_analysis_mode")


def test_empty_name_rejected():
    assert custom_env_error("") == "自定义环境变量名不能为空"
