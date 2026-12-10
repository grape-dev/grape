"""全接口 PEP 的路径推导规则（纯函数，覆盖主要路由族）。"""

from src.api.authz_global import derive


def test_derive_repo_route():
    assert derive("/api/git-repo/developer_ch/grape-auth/issues/9/close", "POST") == (
        "repo.issue.close", "repo")
    assert derive("/api/repos/acme/web/pulls/1/merge", "PUT") == (
        "repo.pull_request.merge", "repo")


def test_derive_org_route():
    assert derive("/api/orgs/7e92/members/9/roles", "POST") == ("org.member.create", "org")


def test_derive_platform_route():
    assert derive("/api/scenes/9/apply", "POST") == ("platform.scene.apply", "platform")
    assert derive("/health", "GET") is None