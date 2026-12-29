"""Issue #8177: pulls get returns neutral branch and sha fields across providers."""
from unittest.mock import patch

import pytest

from src.api import git_repo_api as gra
from src.api.git_repo_api import PRCreateBody, create_pull, get_pull, list_pulls
from src.domains.runtime.vcs import providers as vcs_providers

_CREATE_RESP = {
    "number": 31,
    "state": "open",
    "title": "feat: #8177 demo",
    "source_branch": "feat/issue-8177",
    "target_branch": "dev-zrr",
    "sha": "head_sha_a1b2c3",
    "web_url": "https://gitcode.com/o/r/pulls/31",
}


def _detail(**overrides):
    payload = {
        "number": 31,
        "state": "open",
        "title": "feat: #8177 demo",
        "head": {"ref": "feat/issue-8177", "sha": "head_sha_a1b2c3"},
        "base": {"ref": "dev-zrr", "sha": "base_sha_d4e5f6"},
        "html_url": "https://gitcode.com/o/r/pulls/31",
        "changed_files": 1,
        "additions": 1,
        "deletions": 0,
    }
    payload.update(overrides)
    return payload


def _get_pull(payload, provider="gitcode"):
    with patch.object(gra, "_vcs_req", lambda *a, **k: dict(payload)), \
            patch.object(gra, "_repo_token", lambda *a, **k: "tok"):
        return get_pull("o", "r", 31, user={"id": 1}, p=provider)


def _list_pulls(payload, provider="gitcode"):
    with patch.object(gra, "_vcs_req", lambda *a, **k: payload), \
            patch.object(gra, "_repo_token", lambda *a, **k: "tok"):
        return list_pulls("o", "r", state="all", page=1, per_page=50,
                          user={"id": 1}, p=provider)


def _create_pull():
    body = PRCreateBody(title="feat: #8177 demo",
                        head="feat/issue-8177", base="dev-zrr")
    with patch.object(gra, "_capability_guard", lambda *a, **k: None), \
            patch.object(gra, "_release_guard_reject", lambda *a, **k: None), \
            patch.object(gra, "_vcs_req", lambda *a, **k: dict(_CREATE_RESP)), \
            patch.object(gra, "_repo_token", lambda *a, **k: "tok"), \
            patch("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None):
        return create_pull("o", "r", body, user={"id": 1}, p="gitcode")


def test_get_pull_derives_sha_and_branch_fields():
    resp = _get_pull(_detail())
    assert resp["source_branch"] == "feat/issue-8177"
    assert resp["target_branch"] == "dev-zrr"
    assert resp["sha"] == "head_sha_a1b2c3"
    assert resp["head_ref"] == resp["source_branch"]
    assert resp["base_ref"] == resp["target_branch"]
    assert resp["head_sha"] == resp["sha"]
    assert resp["base_sha"] == "base_sha_d4e5f6"


def test_get_pull_preserves_nested_head_and_base():
    detail = _detail()
    resp = _get_pull(detail)
    assert resp["head"] == detail["head"]
    assert resp["base"] == detail["base"]


def test_get_after_create_matches_identity_fields():
    created = _create_pull()
    fetched = _get_pull(_detail())
    for key in ("source_branch", "target_branch", "sha", "web_url"):
        assert fetched[key] == created[key]
        assert fetched[key]


def test_identity_fields_are_explicit_null_when_upstream_omits_them():
    resp = _get_pull({"number": 31, "state": "open", "title": "feat: #8177 demo",
                      "changed_files": 0, "additions": 0, "deletions": 0})
    for key in ("source_branch", "target_branch", "sha", "web_url"):
        assert key in resp
        assert resp[key] is None


def test_sha_falls_back_to_top_level_sha_and_branch_fallbacks():
    resp = _get_pull({
        "number": 31,
        "state": "open",
        "title": "feat: #8177 demo",
        "head": {"label": "feat/issue-8177"},
        "base": {"label": "dev-zrr"},
        "sha": "top_sha_g7h8i9",
        "changed_files": 0,
        "additions": 0,
        "deletions": 0,
    })
    assert resp["source_branch"] == "feat/issue-8177"
    assert resp["target_branch"] == "dev-zrr"
    assert resp["sha"] == "top_sha_g7h8i9"


def test_get_matches_list_fields_for_same_pr():
    detail = _detail()
    list_item = dict(detail,
                     source_branch=detail["head"]["ref"],
                     target_branch=detail["base"]["ref"],
                     sha=detail["head"]["sha"])
    fetched = _get_pull(detail)
    listed = _list_pulls([list_item])[0]
    for key in ("source_branch", "target_branch", "sha"):
        assert fetched[key] == listed[key]


@pytest.mark.parametrize("provider,payload", [
    ("gitcode", {
        "head": {"ref": "feat/issue-8177", "sha": "sha_gitcode"},
        "base": {"ref": "dev-zrr", "sha": "base_gitcode"},
        "html_url": "https://gitcode.com/o/r/pulls/31",
    }),
    ("github", {
        "head": {"ref": "feat/issue-8177", "sha": "sha_github"},
        "base": {"ref": "dev-zrr", "sha": "base_github"},
        "html_url": "https://github.com/o/r/pull/31",
    }),
    ("gitee", {
        "head": {"ref": "feat/issue-8177", "sha": "sha_gitee"},
        "base": {"ref": "dev-zrr", "sha": "base_gitee"},
        "html_url": "https://gitee.com/o/r/pulls/31",
    }),
    ("gitlab", {
        "source_branch": "feat/issue-8177",
        "target_branch": "dev-zrr",
        "sha": "sha_gitlab",
        "diff_refs": {"head_sha": "diff_head_gitlab"},
        "web_url": "https://gitlab.com/o/r/-/merge_requests/31",
    }),
])
def test_get_pull_reads_provider_specific_shapes(provider, payload):
    detail = {"number": 31, "state": "open", "title": "feat: #8177 demo",
              "changed_files": 0, "additions": 0, "deletions": 0, **payload}
    resp = _get_pull(detail, provider=provider)
    assert resp["source_branch"] == "feat/issue-8177"
    assert resp["target_branch"] == "dev-zrr"
    assert resp["sha"] == f"sha_{provider}"


@pytest.mark.parametrize("provider,payload,expect_sha", [
    ("gitcode", {
        "head": {"ref": "feat/issue-8177", "sha": "sha_gitcode"},
        "base": {"ref": "dev-zrr"},
        "html_url": "https://gitcode.com/o/r/pulls/31",
    }, "sha_gitcode"),
    ("github", {
        "head": {"ref": "feat/issue-8177", "sha": "sha_github"},
        "base": {"ref": "dev-zrr"},
        "html_url": "https://github.com/o/r/pull/31",
    }, "sha_github"),
    ("gitee", {
        "head": {"ref": "feat/issue-8177", "sha": "sha_gitee"},
        "base": {"ref": "dev-zrr"},
        "web_url": "https://gitee.com/o/r/pulls/31",
    }, "sha_gitee"),
    ("gitlab", {
        "source_branch": "feat/issue-8177",
        "target_branch": "dev-zrr",
        "sha": "sha_gitlab",
        "web_url": "https://gitlab.com/o/r/-/merge_requests/31",
    }, "sha_gitlab"),
])
def test_provider_inbound_mapping_normalizes_pull_identity(provider, payload, expect_sha):
    out = vcs_providers.pull_identity_fields(provider, payload)
    assert out["source_branch"] == "feat/issue-8177"
    assert out["target_branch"] == "dev-zrr"
    assert out["sha"] == expect_sha
    assert out["web_url"]


@pytest.mark.parametrize("provider,payload,expect_sha", [
    ("gitcode", {
        "head": {"label": "feat/issue-8177"},
        "base": {"label": "dev-zrr"},
        "sha": "top_sha_g7h8i9",
    }, "top_sha_g7h8i9"),
    ("gitlab", {
        "head": {"ref": "feat/issue-8177", "sha": "head_sha_gitlab"},
        "source_branch": "feat/issue-8177",
        "target_branch": "dev-zrr",
        "sha": "top_sha_gitlab",
    }, "head_sha_gitlab"),
    ("gitlab", {
        "source_branch": "feat/issue-8177",
        "target_branch": "dev-zrr",
        "diff_refs": {"head_sha": "diff_head_gitlab"},
    }, "diff_head_gitlab"),
])
def test_get_pull_flat_head_sha_matches_normalized_sha(provider, payload, expect_sha):
    detail = {"number": 31, "state": "open", "title": "feat: #8177 demo",
              "changed_files": 0, "additions": 0, "deletions": 0, **payload}
    resp = _get_pull(detail, provider=provider)
    assert resp["sha"] == expect_sha
    assert resp["head_sha"] == resp["sha"]


def test_gitlab_resync_prefers_refreshed_head_sha_over_top_level_sha():
    from src.domains.runtime.vcs.pr_resync import apply_head_sync

    detail = {
        "source_branch": "feat/issue-8177",
        "target_branch": "dev-zrr",
        "sha": "top_sha_old",
        "head": {"ref": "feat/issue-8177", "sha": "top_sha_old"},
        "diff_refs": {"head_sha": "diff_old", "base_sha": "base_sha_d4e5f6"},
        "web_url": "https://gitlab.com/o/r/-/merge_requests/31",
    }
    apply_head_sync(detail, "head_sha_refreshed", "feat/issue-8177", True,
                    "remote_branch_tip")
    out = vcs_providers.pull_identity_fields("gitlab", detail)
    assert out["sha"] == "head_sha_refreshed"
    resp = _get_pull(detail, provider="gitlab")
    assert resp["sha"] == "head_sha_refreshed"
    assert resp["head_sha"] == "head_sha_refreshed"


def test_get_pull_flat_head_sha_stays_empty_when_sha_absent():
    resp = _get_pull({"number": 31, "state": "open", "title": "feat: #8177 demo",
                      "changed_files": 0, "additions": 0, "deletions": 0})
    assert resp["sha"] is None
    assert resp["head_sha"] == ""