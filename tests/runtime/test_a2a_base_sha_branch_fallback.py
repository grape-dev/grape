from __future__ import annotations

RK = "gitcode:owner/repo"
SHA_DEFAULT = "a" * 40
SHA_ALIAS = "b" * 40


def _branch_resolver(available: dict):
    def _resolve(repo_key, branch, token=""):
        if branch in available:
            return {"sha": available[branch], "ref": branch,
                    "source": "api:branch_tip", "error": ""}
        return {"sha": "", "ref": branch, "source": "api:branch_tip",
                "error": "target_branch_not_found"}
    return _resolve


def test_missing_target_branch_falls_back_to_repo_default_branch():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, target_branch="main",
        branch_resolver=_branch_resolver({"master": SHA_DEFAULT}),
        default_branch_resolver=lambda repo_key: "master")
    assert out["target_base_sha"] == SHA_DEFAULT
    assert out["target_base_ref"] == "master"
    assert out["target_base_sha_source"] == "api:branch_tip"
    assert out["target_base_sha_unresolved"] is False
    assert out["target_base_sha_error"] == ""


def test_missing_target_branch_falls_back_to_main_master_alias():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, target_branch="main",
        branch_resolver=_branch_resolver({"master": SHA_ALIAS}),
        default_branch_resolver=lambda repo_key: "")
    assert out["target_base_sha"] == SHA_ALIAS
    assert out["target_base_ref"] == "master"
    assert out["target_base_sha_unresolved"] is False


def test_existing_target_branch_does_not_touch_default_branch():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    def _unexpected(repo_key):
        raise AssertionError("default branch resolver should not be called")

    out = resolve_target_base_sha(
        RK, target_branch="main",
        branch_resolver=_branch_resolver({"main": SHA_DEFAULT}),
        default_branch_resolver=_unexpected)
    assert out["target_base_sha"] == SHA_DEFAULT
    assert out["target_base_ref"] == "main"


def test_fallback_failure_keeps_unresolved_reason():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="109", target_branch="main",
        branch_resolver=_branch_resolver({}),
        default_branch_resolver=lambda repo_key: "master")
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_unresolved"] is True
    assert out["target_base_sha_error"] == "no_associated_pr"