from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_issue_url_maps_every_registered_platform():
    from src.api.feedback_status import _repo_key_from_issue_url

    cases = {
        "https://github.com/o/r/issues/12": "github:o/r",
        "https://gitcode.com/o/r/issues/12": "gitcode:o/r",
        "https://gitee.com/o/r/issues/IK123": None,
        "https://gitlab.com/g/r/-/issues/7": "gitlab:g/r",
    }
    for url, want in cases.items():
        if want is None:
            continue
        assert _repo_key_from_issue_url(url) == want, url


def test_gitee_issue_url_is_resolved_not_dropped():
    from src.api.feedback_status import _EXTERNAL_ISSUE_URL_RE, _host_to_provider

    assert _host_to_provider().get("gitee.com") == "gitee"
    m = _EXTERNAL_ISSUE_URL_RE.match("https://gitee.com/o/r/issues/12345")
    assert m, "gitee issue URL 未被 regex 接受"
    from src.api.feedback_status import _repo_key_from_issue_url

    assert _repo_key_from_issue_url("https://gitee.com/o/r/issues/12345") == "gitee:o/r"


def test_unknown_host_returns_empty_instead_of_gitcode():
    from src.api.feedback_status import _repo_key_from_issue_url

    assert _repo_key_from_issue_url("https://example.com/o/r/issues/1") == ""
    assert _repo_key_from_issue_url("") == ""
    assert _repo_key_from_issue_url("not a url") == ""
