# -*- coding: utf-8 -*-
"""跨 fork PR 的 head 分支 tip 在 head 仓解析，不落到 base 仓的同名分支。

跨 fork 时 head 分支名与 base 仓某个分支同名是常态（``dev`` → ``dev``）。若用 base 仓
解析 head tip，命中的是 base 仓那条同名分支，recorded head.sha 会被改写成 base tip 并
打上 ``head_sha_mismatch``，``pulls files`` 也随之变成 base...base 的 0 变更。
"""
from unittest.mock import patch

import pytest

from src.api import git_repo_api
from src.api.git_repo_api import get_pull, _pull_head_repo
from src.domains.runtime.vcs import pr_resync

_BASE_TIP = "a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0"
_HEAD_TIP = "b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1"
_NEW_HEAD_TIP = "c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2"


def _fork_detail(head_sha=_HEAD_TIP):
    return {
        "number": 42,
        "state": "open",
        "mergeable": True,
        "head": {
            "ref": "dev",
            "sha": head_sha,
            "label": "dev",
            "repo": {"path": "demo", "name": "demo",
                     "full_name": "fork-owner/demo",
                     "namespace": {"path": "fork-owner"}},
        },
        "base": {
            "ref": "dev",
            "repo": {"path": "demo", "name": "demo",
                     "full_name": "example-org/demo",
                     "namespace": {"path": "example-org"}},
        },
        "mergeable_state": {},
    }


def _fake_vcs(detail, branch_tips, calls=None):
    """branch_tips: {"owner/repo": sha}；分支查询按 URL 里的仓段返回对应 tip。"""
    def _req(provider, method, url, token, body=None):
        if calls is not None:
            calls.append(url)
        if "/pulls/42/files" in url:
            return []
        if "/pulls/42" in url:
            return dict(detail)
        if "/branches/" in url:
            for repo_id, sha in branch_tips.items():
                if f"/repos/{repo_id}/branches/" in url:
                    return {"name": "dev", "commit": {"id": sha}}
            return {}
        if "/branches" in url:
            return []
        if "/commits" in url:
            return []
        return {}

    return _req


@pytest.fixture(autouse=True)
def _clear_caches():
    pr_resync.clear_push_tips()
    pr_resync.clear_branch_tips()
    pr_resync.clear_pull_contexts()
    yield
    pr_resync.clear_push_tips()
    pr_resync.clear_branch_tips()
    pr_resync.clear_pull_contexts()


def test_head_repo_read_from_provider_shapes():
    assert _pull_head_repo(_fork_detail(), "example-org", "demo") == ("fork-owner", "demo")
    # GitLab 形态：path_with_namespace 可带子组
    gitlab = {"head": {"ref": "dev", "sha": _HEAD_TIP,
                       "repo": {"path_with_namespace": "group/sub/demo"}}}
    assert _pull_head_repo(gitlab, "example-org", "demo") == ("group/sub", "demo")
    # GitHub 形态：owner.login
    github = {"head": {"ref": "dev", "sha": _HEAD_TIP,
                       "repo": {"name": "demo", "owner": {"login": "fork-owner"}}}}
    assert _pull_head_repo(github, "example-org", "demo") == ("fork-owner", "demo")
    # 同仓 PR 或 provider 未给 head 仓信息 → 回落 base 仓
    assert _pull_head_repo({"head": {"ref": "dev", "sha": _HEAD_TIP}},
                           "example-org", "demo") == ("example-org", "demo")


def test_fork_pr_head_tip_resolved_on_head_repo():
    calls = []
    # base 的 dev 停在分叉点、head 仓的 dev 就是被审提交 → 一致，不得改写
    vcs = _fake_vcs(_fork_detail(), {"example-org/demo": _BASE_TIP,
                                     "fork-owner/demo": _HEAD_TIP}, calls)
    with patch.object(git_repo_api, "_vcs_req", vcs), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", vcs), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("example-org", "demo", 42, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _HEAD_TIP
    assert "stale" not in resp
    assert not resp.get("head_sha_refreshed")
    assert any("/repos/fork-owner/demo/branches/" in u for u in calls)
    assert not any("/repos/example-org/demo/branches/" in u for u in calls)


def test_fork_pr_branch_rewritten_resyncs_to_fork_tip():
    # head 仓的 dev 真被重建/force-push → 仍按远端 tip 重解析
    vcs = _fake_vcs(_fork_detail(), {"example-org/demo": _BASE_TIP,
                                     "fork-owner/demo": _NEW_HEAD_TIP})
    with patch.object(git_repo_api, "_vcs_req", vcs), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", vcs), \
            patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"):
        resp = get_pull("example-org", "demo", 42, user={"id": 1}, p="gitcode")
    assert resp["head"]["sha"] == _NEW_HEAD_TIP
    assert resp["stale"]["head_stale_reason"] == "head_sha_mismatch"
    assert resp["head_sha_source"] == "remote_branch_tip"