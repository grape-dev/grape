import json
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


def _mock_transport(responses):
    calls = []
    seq = list(responses)

    def _fake(url, method, data=None, headers=None, **kw):
        calls.append({"url": url, "method": method, "data": data, "headers": headers or {}})
        if seq:
            return seq.pop(0)
        return []
    return calls, _fake



def test_s55_find_open_issue_gitee_hits_card_endpoint(gitee_card):
    from src.domains.runtime.issues_center import _find_open_issue_by_title
    calls, fake = _mock_transport([[{"title": "Fix login", "number": 28, "state": "open"}]])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        n = _find_open_issue_by_title("tok-g", "acme", "web", "Fix login", provider="gitee")
    assert n == 28
    assert calls[0]["url"].startswith("https://gitee.com/api/v5/repos/acme/web/issues")
    assert "state=open" in calls[0]["url"] and "access_token=tok-g" in calls[0]["url"]


def test_s55_find_open_issue_gitcode_parity():
    from src.domains.runtime.issues_center import _find_open_issue_by_title
    calls, fake = _mock_transport([[{"title": "Fix login", "number": 9, "state": "open"}],
                                   []])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        n = _find_open_issue_by_title("tok-c", "acme", "web", "Fix login", provider="gitcode")
    assert n == 9
    assert calls[0]["url"].startswith("https://gitcode.com/api/v5/repos/acme/web/issues")
    assert "state=open" in calls[0]["url"] and "access_token=tok-c" in calls[0]["url"]


def test_s55_find_open_issue_dict_data_shape():
    from src.domains.runtime.issues_center import _find_open_issue_by_title
    calls, fake = _mock_transport([{"data": [{"title": "T1", "number": 5, "state": "open"}]}])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        assert _find_open_issue_by_title("t", "o", "r", "T1", provider="gitcode") == 5


def test_s55_find_open_issue_github_search_unchanged():
    from src.domains.runtime.issues_center import _find_open_issue_by_title
    calls, fake = _mock_transport([{"items": [{"title": "T1", "number": 3}]}])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        n = _find_open_issue_by_title("tok-h", "octo", "app", "T1", provider="github")
    assert n == 3
    assert "search/issues" in calls[0]["url"]
    assert "in%3Atitle" in calls[0]["url"] or "in:title" in calls[0]["url"]
    assert calls[0]["headers"].get("Authorization") == "token tok-h"


def test_s55_find_open_issue_token_error_raises():
    from src.domains.runtime.issues_center import _find_open_issue_by_title
    calls, fake = _mock_transport([{"error": "401 unauthorized"}])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        with pytest.raises(RuntimeError):
            _find_open_issue_by_title("bad", "acme", "web", "T", provider="gitcode")



def test_s55_create_issue_unified_gitee(gitee_card):
    from src.domains.runtime.issues_center import _create_issue_unified
    calls, fake = _mock_transport([{"number": 77}])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        resp = _create_issue_unified("tok-g", "gitee", "acme", "web",
                                     "T1", "desc", assignee="bob")
    assert resp.get("number") == 77
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "https://gitee.com/api/v5/repos/acme/web/issues?access_token=tok-g"


def test_s55_create_issue_unified_github_parity():
    from src.domains.runtime.issues_center import _create_issue_unified
    calls, fake = _mock_transport([{"number": 12}])
    with patch("src.domains.runtime.vcs.api_client.VcsApiClient._do_request", side_effect=fake):
        resp = _create_issue_unified("tok-h", "github", "octo", "app",
                                     "T1", "desc", assignee="alice")
    assert resp.get("number") == 12
    assert calls[0]["url"] == "https://api.github.com/repos/octo/app/issues"
    assert calls[0]["headers"].get("Authorization") == "token tok-h"
