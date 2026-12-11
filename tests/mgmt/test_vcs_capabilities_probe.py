"""Issue #5993 A 档：VCS 能力位探针 + 来源归档适配器测试。"""
from __future__ import annotations

import pytest

from src.domains.mgmt.plugin_market import source_consistency
from src.domains.mgmt.vcs import capabilities as caps
from src.domains.mgmt.vcs.gitee import GiteeProvider
from src.domains.mgmt.vcs.gitlab import GitLabProvider


def test_fetch_archive_capability_follows_adapter_port():
    assert caps.can_fetch_archive("gitcode") is True
    assert caps.can_fetch_archive("github") is True
    assert caps.can_fetch_archive("gitee") is False
    assert caps.can_fetch_archive("gitlab") is False


def test_permission_probe_capability_follows_adapter_port():
    assert caps.can_probe_permission("gitcode") is True
    assert caps.can_probe_permission("github") is True
    assert caps.can_probe_permission("gitee") is False
    assert caps.can_probe_permission("gitlab") is False


def test_assignee_member_check_capability_follows_adapter_port():
    """#3486 CS8-02：指派成员预检能力位必须由适配器声明，不得靠 provider 白名单。"""
    assert caps.can_check_assignee_member("gitcode") is True
    assert caps.can_check_assignee_member("github") is False
    assert caps.can_check_assignee_member("gitee") is False
    assert caps.can_check_assignee_member("gitlab") is False
    assert caps.can_check_assignee_member("unknown-provider") is False


def test_assignee_member_check_flag_on_adapters():
    from src.domains.mgmt.vcs.base import RepoCapability
    from src.domains.mgmt.vcs.gitcode import GitCodeProvider
    from src.domains.mgmt.vcs.gitee import GiteeProvider

    assert RepoCapability.supports_assignee_member_check is False
    assert GitCodeProvider.supports_assignee_member_check is True
    assert GiteeProvider.supports_assignee_member_check is False


def test_unsupported_adapters_return_explicit_unsupported():
    for provider_cls, name in ((GiteeProvider, "gitee"), (GitLabProvider, "gitlab")):
        result = provider_cls().fetch_archive("o", "r", "main", "")
        assert result["ok"] is False
        assert result["unsupported"] is True
        assert name in result["error"]


def test_gitcode_fetch_archive_delegates_to_snapshot(monkeypatch):
    from src.domains.mgmt.vcs.gitcode import GitCodeProvider

    monkeypatch.setattr(source_consistency, "_gitcode_snapshot",
                        lambda owner, repo, branch, token: (branch or "main", "sha1", b"zip"))
    out = GitCodeProvider().fetch_archive("o", "r", "dev", "tok")
    assert out == {"ok": True, "archive": b"zip", "head_sha": "sha1", "branch": "dev"}


def test_github_fetch_archive_uses_immutable_head(monkeypatch):
    from src.domains.mgmt.vcs.github import GitHubProvider

    seen = {}

    def _head(owner, repo, token, branch):
        seen["head"] = (owner, repo, token, branch)
        return branch or "main", "sha2"

    def _archive(owner, repo, ref, token):
        seen["archive"] = (owner, repo, ref, token)
        return b"zip2"

    monkeypatch.setattr(source_consistency, "_github_head", _head)
    monkeypatch.setattr(source_consistency, "_download_github_archive", _archive)
    out = GitHubProvider().fetch_archive("o", "r", "dev", "tok")
    assert out == {"ok": True, "archive": b"zip2", "head_sha": "sha2", "branch": "dev"}
    assert seen["archive"] == ("o", "r", "sha2", "tok")


def test_unknown_provider_capabilities_fail_closed():
    """Issue #5993 QA Critical：未知平台不得落 GitCode 兜底拿到能力位。"""
    for name in ("gitea", "gitlab-corp", "", "unknown-vcs"):
        assert caps.can_fetch_archive(name) is False
        assert caps.can_probe_permission(name) is False


def test_unknown_provider_snapshot_is_explicit_unsupported():
    out = source_consistency.fetch_source_repo_snapshot("gitea:owner/repo")
    assert out["ok"] is False
    assert out.get("unsupported") is True


def test_capability_probe_exception_degrades_not_raises(monkeypatch):
    """能力位抛异常（卡损坏/装载失败）也必须 unverified 降级，不得 500。"""
    def _boom(provider):
        raise RuntimeError("platform card broken")

    monkeypatch.setattr(caps, "can_fetch_archive", _boom)
    out = source_consistency.fetch_source_repo_snapshot("gitcode:owner/repo")
    assert out["ok"] is False
    assert "platform card broken" in out["error"]


def test_source_snapshot_gitee_returns_unsupported_not_generic_error():
    out = source_consistency.fetch_source_repo_snapshot("gitee:owner/repo")
    assert out["ok"] is False
    assert out.get("unsupported") is True
    assert "该平台暂不支持来源校验" in out["error"]


def test_set_default_branch_unknown_provider_does_not_reach_gitcode(monkeypatch):
    """Issue #5993 QA Required：未装卡平台不得经 create_provider 兜底打 GitCode。"""
    from src.domains.mgmt.user import repo_manager

    calls = []

    def _record(*args, **kwargs):
        calls.append(args)
        return {}

    monkeypatch.setattr(repo_manager, "_req", _record)
    monkeypatch.setattr(repo_manager, "_github_req", _record)
    for name in ("gitea", "gitlab-corp"):
        assert repo_manager.set_default_branch(
            "unknown-platform-token", "owner", "repo", "main", provider=name) is False
    assert calls == []


def test_vcs_token_login_status_unknown_provider_does_not_reach_gitcode(monkeypatch):
    """Issue #5993 QA Required：未知平台 token 状态不得打 GitCode /user 被判 invalid。"""
    from src.domains.mgmt.user import repo_manager

    calls = []

    def _record(*args, **kwargs):
        calls.append(args)
        return {}

    monkeypatch.setattr(repo_manager, "_req", _record)
    monkeypatch.setattr(repo_manager, "_github_req", _record)
    for name in ("gitea", "gitlab-corp"):
        assert repo_manager.vcs_token_login_status(name, "unknown-platform-token") == {
            "status": 0, "login": ""}
    assert calls == []
