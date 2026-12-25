import os, sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))



def test_from_repo_key_strips_provider_prefix():
    from src.kernel.repo_key import from_repo_key
    assert from_repo_key("gitcode:GTDTeam/CodeArts") == "GTDTeam/CodeArts"
    assert from_repo_key("github:org/repo") == "org/repo"


def test_from_repo_key_idempotent_on_clean_input():
    from src.kernel.repo_key import from_repo_key
    assert from_repo_key("grape-dev/grape") == "grape-dev/grape"
    assert from_repo_key("") == ""



def _env_extra(repository):
    from src.kernel.repo_key import split_owner_repo, from_repo_key
    _owner, _repo_name = split_owner_repo(repository)
    return {
        "REPO_FULL_NAME": from_repo_key(repository) or repository,
        "REPO_OWNER": _owner,
        "REPO_NAME": _repo_name,
    }


def test_env_extra_prefixed_repository_normalized():
    env = _env_extra("gitcode:GTDTeam/CodeArts")
    assert env["REPO_FULL_NAME"] == "GTDTeam/CodeArts"
    assert env["REPO_OWNER"] == "GTDTeam"
    assert env["REPO_NAME"] == "CodeArts"


def test_env_extra_clean_repository_unchanged():
    env = _env_extra("grape-dev/grape")
    assert env["REPO_FULL_NAME"] == "grape-dev/grape"
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["REPO_NAME"] == "grape"



def _clone_url(repo_full_name):
    from src.kernel.repo_key import from_repo_key
    _normalized = from_repo_key(repo_full_name or "")
    return f"https://gitcode.com/{_normalized}.git" if _normalized else ""


def test_clone_url_template_normal_input():
    assert _clone_url("GTDTeam/CodeArts") == "https://gitcode.com/GTDTeam/CodeArts.git"


def test_clone_url_template_prefixed_input_fixed():
    assert _clone_url("gitcode:GTDTeam/CodeArts") == "https://gitcode.com/GTDTeam/CodeArts.git"


def test_clone_url_template_empty_value_guard():
    assert _clone_url("") == ""
    assert _clone_url(None) == ""



def test_injection_checklist_family_keys_present():
    from src.kernel.scene_custom_env import is_reserved_name
    for name in ("REPO_FULL_NAME", "BOT_USERNAME", "PR_NUMBER"):
        assert is_reserved_name(name), f"{name} 应为保留注入名"
