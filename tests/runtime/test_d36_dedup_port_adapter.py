import inspect


def test_s56_find_open_issue_branchless_structure():
    from src.domains.runtime import issues_center as ic
    src = inspect.getsource(ic._find_open_issue_by_title)
    stripped = "\n".join(ln.split("#")[0] for ln in src.splitlines())
    for forbidden in ("_github_req", 'provider == "github"', '== "github"'):
        assert forbidden not in stripped, (
            f"_find_open_issue_by_title 仍含平台分支/直调: {forbidden!r} "
            f"——策略应下沉 VcsApiClient.find_open_issue_by_title")


def test_s56_client_port_exists():
    from src.domains.runtime.vcs.api_client import VcsApiClient
    assert hasattr(VcsApiClient, "find_open_issue_by_title")


def test_s56_find_impl_no_provider_literal():
    import inspect
    from src.domains.runtime.vcs.api_client import VcsApiClient
    src = inspect.getsource(VcsApiClient._find_open_issue_impl)
    stripped = "\n".join(ln.split("#")[0] for ln in src.splitlines())
    for forbidden in ('== "github"', "== 'github'", '!= "github"'):
        assert forbidden not in stripped, (
            f"_find_open_issue_impl 仍写死 provider 名: {forbidden!r} "
            f"——应改为卡字段 issue_search 能力分派")


def test_s56_card_issue_search_field():
    from src.domains.runtime.vcs.platform_card import get_platform_card
    gh = get_platform_card("github")
    gc = get_platform_card("gitcode")
    assert bool(getattr(gh, "issue_search", False)) is True
    assert bool(getattr(gc, "issue_search", False)) is False


def test_s56_client_error_form_classifiable():
    from unittest.mock import patch
    from src.domains.runtime.vcs.api_client import VcsApiClient
    from src.domains.runtime.vcs.token_error import is_auth_error_exc

    def _fake(url, method, data=None, headers=None, **kw):
        return {"error": "HTTP 401"}
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=_fake):
        c = VcsApiClient("github", "tok", "o", "r")
        try:
            c.find_open_issue_by_title("T")
            raise AssertionError("expected RuntimeError")
        except RuntimeError as e:
            assert is_auth_error_exc(e), f"401 未被识别: {e}"
