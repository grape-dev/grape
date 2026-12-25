import json
import uuid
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


class _FakeResp:
    def __init__(self, data):
        self._data = json.dumps(data).encode()
        self.headers = {}

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _capture(monkeypatch):
    captured = []

    class _Req:
        def __init__(self, url, data=None, method="", headers=None):
            self.url, self.data, self.method, self.headers = url, data, method, headers or {}

    import urllib.request
    monkeypatch.setattr(urllib.request, "Request", _Req)
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=30: (captured.append(req), _FakeResp(
                            {"number": 21, "id": 21}))[1])
    return captured


def test_s32_release_subissue_uses_client(gitee_card, monkeypatch):
    captured = _capture(monkeypatch)
    from src.domains.runtime import issues_center as ic
    from src.domains.runtime.vcs.api_client import VcsApiClient
    resp = VcsApiClient("gitee", "TK", "o", "r").create_issue("T-sub", "body-sub")
    assert resp["number"] == 21
    req = captured[-1]
    assert req.url == "https://gitee.com/api/v5/repos/o/issues?access_token=TK"
    assert req.headers.get("Content-Type") == "application/x-www-form-urlencoded"
    assert b"repo=r" in req.data and b"title=T-sub" in req.data


def test_s32_source_code_has_no_dual_issue_create_branch():
    import inspect
    from src.domains.runtime import issues_center as ic
    src = inspect.getsource(ic)
    assert 'if _provider == "github":\n            _resp = _post_github_issue' not in src
    assert '_resp = _post_github_issue(api_token or "", _owner' not in src
    assert '_client.create_issue(' in src


def test_s33_labels_dialect(gitee_card):
    from src.api.git_repo_api import _provider_labels, _PROVIDER_MODULES
    assert getattr(_PROVIDER_MODULES["github"], "LABELS_ARRAY_FORM", False) is True
    assert getattr(_PROVIDER_MODULES["gitcode"], "LABELS_ARRAY_FORM", False) is False
    assert getattr(_PROVIDER_MODULES["gitee"], "LABELS_ARRAY_FORM", False) is False
    assert getattr(_PROVIDER_MODULES["gitlab"], "LABELS_ARRAY_FORM", False) is False
    assert _provider_labels("nonexist", ["a", "b"]) == "a,b"


def test_s33_labels_normalize_passthrough_vs_array():
    from src.api.git_repo_api import _provider_labels
    gh = _provider_labels("github", ["a", "b"])
    assert isinstance(gh, list) and gh == ["a", "b"]
    assert _provider_labels("gitcode", "a,b") == "a,b"
    gc = _provider_labels("gitcode", ["a", "b"])
    assert gc == "a,b"
    assert _provider_labels("gitee", "a,b") == "a,b"
