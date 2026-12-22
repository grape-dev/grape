"""自举 clone 指令统一走平台卡派生的完整 URL。

裸 `owner/repo.git` 会被 git 按本地相对路径解析并报 `repository does not exist`；
两条指令形态都必须带完整 URL。
"""
from __future__ import annotations

from src.domains.runtime.vcs import clone_endpoint as ce


def test_bootstrap_clone_command_gitcode_full_url():
    assert ce.bootstrap_clone_command("gitcode:owner/repo", depth=1) == (
        "grape git clone --depth 1 https://gitcode.com/owner/repo.git ."
    )


def test_bootstrap_clone_command_github_host_is_not_gitcode():
    assert ce.bootstrap_clone_command("github:owner/repo") == (
        "grape git clone https://github.com/owner/repo.git ."
    )


def test_bootstrap_clone_command_honours_url_override():
    assert ce.bootstrap_clone_command(
        "gitcode:owner/repo", url="https://proxy.test/api/git-proxy/owner/repo.git"
    ) == "grape git clone https://proxy.test/api/git-proxy/owner/repo.git ."


def test_bootstrap_clone_command_carries_dest():
    assert ce.bootstrap_clone_command("gitcode:owner/repo", dest="repo") == (
        "grape git clone https://gitcode.com/owner/repo.git repo"
    )


def test_resolve_clone_url_uses_proxy_when_configured():
    assert ce.resolve_clone_url("gitcode:owner/repo", "https://proxy.test/") == (
        "https://proxy.test/api/git-proxy/owner/repo.git"
    )


def test_resolve_clone_url_falls_back_to_direct_when_proxy_fails(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise RuntimeError("proxy down")

    monkeypatch.setattr(ce, "proxy_clone_url", _boom)
    assert ce.resolve_clone_url("gitcode:owner/repo", "https://proxy.test") == (
        "https://gitcode.com/owner/repo.git"
    )
