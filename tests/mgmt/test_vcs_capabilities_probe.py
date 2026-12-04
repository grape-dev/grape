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


def test_source_snapshot_gitee_returns_unsupported_not_generic_error():
    out = source_consistency.fetch_source_repo_snapshot("gitee:owner/repo")
    assert out["ok"] is False
    assert out.get("unsupported") is True
    assert "该平台暂不支持来源校验" in out["error"]
