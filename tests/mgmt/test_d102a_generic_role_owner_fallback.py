import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from unittest.mock import patch


def _mk_resolver():
    from src.domains.mgmt.vcs import create_provider
    return create_provider("gitee")


def _fake_http_gitee_page(login="example-user"):
    def _http(method, path, token):
        if path.startswith("/user/repos"):
            return [
                {
                    "full_name": f"{login}/my_test",
                    "owner": {"login": login},
                    "name": "my_test",
                    "html_url": f"https://gitee.com/{login}/my_test",
                },
                {
                    "full_name": "other/repo_b",
                    "owner": {"login": "other"},
                    "name": "repo_b",
                    "html_url": "https://gitee.com/other/repo_b",
                    "permissions": {"admin": False, "push": True, "pull": True},
                },
                {
                    "full_name": "org1/repo_c",
                    "owner": {"login": "org1"},
                    "name": "repo_c",
                    "html_url": "https://gitee.com/org1/repo_c",
                    "permissions": {"admin": True, "push": True, "pull": True},
                },
            ]
        if path == "/user":
            return {"login": login}
        raise AssertionError(f"unexpected http: {path}")

    return _http


def test_d102a_owner_fallback_is_admin():
    r = _mk_resolver()
    with patch.object(r, "_http", side_effect=_fake_http_gitee_page("example-user")):
        repos = r.fetch_repos_with_role("tok")
    by_name = {x["name"]: x for x in repos}
    assert by_name["my_test"]["is_admin"] is True, \
        "owner 仓库（permissions 缺失）应经 owner 兜底判 Admin"


def test_d102a_non_owner_still_permission_based():
    r = _mk_resolver()
    with patch.object(r, "_http", side_effect=_fake_http_gitee_page("example-user")):
        repos = r.fetch_repos_with_role("tok")
    by_name = {x["name"]: x for x in repos}
    assert by_name["repo_b"]["is_admin"] is False, "非 owner 且显式 admin=False 不应误报"
    assert by_name["repo_c"]["is_admin"] is True, "非 owner 但显式 admin=True 应判 Admin"


def test_d102a_explicit_admin_still_honored():
    r = _mk_resolver()
    login = "example-user"

    def _http(method, path, token):
        if path.startswith("/user/repos"):
            return [{"full_name": f"{login}/own_admin",
                     "owner": {"login": login},
                     "name": "own_admin",
                     "permissions": {"admin": True}}]
        if path == "/user":
            return {"login": login}
        raise AssertionError(path)

    with patch.object(r, "_http", side_effect=_http):
        repos = r.fetch_repos_with_role("tok")
    assert repos[0]["is_admin"] is True


def test_d102a_owner_login_fetch_fail_graceful():
    r = _mk_resolver()
    login = "example-user"

    def _http(method, path, token):
        if path == "/user":
            raise RuntimeError("gitee API /user failed (500)")
        if path.startswith("/user/repos"):
            return [{"full_name": f"{login}/my_test",
                     "owner": {"login": login},
                     "name": "my_test"}]
        raise AssertionError(path)

    with patch.object(r, "_http", side_effect=_http):
        repos = r.fetch_repos_with_role("tok")
    assert len(repos) == 1
    assert repos[0]["is_admin"] is False, "login 拉取失败时降级纯 permissions（缺失=False），列表完整返回"
