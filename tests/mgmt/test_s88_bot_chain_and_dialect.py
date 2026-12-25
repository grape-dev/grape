import json

import pytest

from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _env():
    with db_lock:
        db.cursor().execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                            "('global_bot_github_username','gh-bot-x')")
        db.cursor().execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                            "('global_bot_usernames','[\"gc-bot-a\",\"gc-bot-b\"]')")
        db.commit()
    from src.domains.mgmt.user.db import _invalidate_global_bot_cache
    _invalidate_global_bot_cache()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key IN "
                            "('global_bot_github_username','global_bot_usernames')")
        db.commit()
    _invalidate_global_bot_cache()



def test_s88_bot_username_github_single_value_source():
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("github") == "gh-bot-x"


def test_s88_bot_username_gitcode_pool_first():
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("gitcode") == "gc-bot-a"


def test_s88_bot_username_gitlab_card_only():
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("gitlab") == ""


def test_s88_bot_username_config_only_card_only():
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("gitee") == ""


def test_s88_bot_username_unknown_provider_fail_closed():
    import pytest as _pytest
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    with _pytest.raises(ValueError) as ei:
        resolve_bot_username("nosuchplatform")
    assert "nosuchplatform" in str(ei.value)



def test_s88_global_bot_usernames_for_regression():
    from src.domains.mgmt.user.db import get_global_bot_usernames_for
    assert get_global_bot_usernames_for("github") == ["gh-bot-x"]
    assert get_global_bot_usernames_for("gitcode") == ["gc-bot-a", "gc-bot-b"]
    assert get_global_bot_usernames_for("gitee") == ["gc-bot-a", "gc-bot-b"]



def test_s88_pr_comment_endpoint_capability():
    from src.domains.runtime.vcs.platform_card import get_platform_card
    assert get_platform_card("github").pr_comment_endpoint == "issues"
    assert get_platform_card("gitcode").pr_comment_endpoint == "pulls"
    assert get_platform_card("gitee").pr_comment_endpoint == "pulls"
    assert get_platform_card("gitlab").pr_comment_endpoint == "pulls"


def test_s88_pr_labels_via_issues_capability():
    from src.domains.runtime.vcs.platform_card import get_platform_card
    assert get_platform_card("github").pr_labels_via_issues is True
    assert get_platform_card("gitcode").pr_labels_via_issues is False
    assert get_platform_card("gitee").pr_labels_via_issues is False


def test_s88_no_platform_comparison_in_labels_and_comment_paths():
    import pathlib, re
    src = (pathlib.Path(__file__).resolve().parent.parent.parent / "src/api/git_repo_api.py").read_text()
    assert '_gh_labels = _labels if p == "github"' not in src, (
        "labels 拆分请求仍内联平台比较——改 _card_dialect 派生（D64/S88）")
    assert '_comments_path = f"/issues/{number}/comments" if p == "github"' not in src, (
        "PR 评论端点路径仍内联平台比较——改 _card_dialect 派生（D64/S88）")
