import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.vcs.providers import _MODULES
from src.domains.runtime.vcs.providers import gitee as g, gitlab as gl, gitcode as gc


def test_s107_registry_matches_card_platforms():
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms
    assert set(_MODULES) == set(list_vcs_platforms())


def test_s107_gitee_v5_parity_with_gitcode():
    for (res, op), neutral, ctx in [
        (("issues", "update"), {"state": "open"}, {"owner_repo": "o/r"}),
        (("issues", "create"), {"title": "t", "body": "b", "assignee": "u"}, {"owner_repo": "o/r"}),
    ]:
        assert g.translate(res, op, dict(neutral), ctx) == gc.translate(res, op, dict(neutral), ctx), \
            f"gitee 与 gitcode v5 规则偏离: {res}/{op}"
    assert g.query_state("open") == "open" and gc.query_state("open") == "opened"


def test_s107_gitee_drops_unsupported_pr_mechanism():
    out = g.translate("pulls", "create",
                      {"title": "t", "head": "h", "base": "b",
                       "auto_close_issues": "1", "related_issue_nums": [1, 2]},
                      {"owner_repo": "o/r"})
    assert "auto_close_issues" not in out and "related_issue_nums" not in out
    assert out["head"] == "h" and out["base"] == "b"


def test_s107_gitlab_field_semantics():
    out = gl.translate("issues", "create",
                       {"title": "t", "body": "正文", "assignee": "someone"}, {})
    assert out == {"title": "t", "description": "正文"}
    out = gl.translate("issues", "update", {"state": "closed"}, {})
    assert out == {"state_event": "close"}
    out = gl.translate("pulls", "create",
                       {"title": "t", "head": "feat", "base": "main", "body": "b"}, {})
    assert out == {"title": "t", "source_branch": "feat", "target_branch": "main", "description": "b"}


def test_s107_gitlab_url_shape():
    from src.api.git_repo_api import _vcs_url
    url = _vcs_url("acme", "web", "/issues", {"state": "opened"}, provider="gitlab")
    assert url.startswith("https://gitlab.com/api/v4/projects/acme%2Fweb/issues")
    assert "state=opened" in url
    url_pr = _vcs_url("acme", "web", "/pulls", None, provider="gitlab")
    assert "/merge_requests" in url_pr and "/pulls" not in url_pr
    url_gc = _vcs_url("acme", "web", "/issues", None, provider="gitcode")
    assert url_gc == "https://gitcode.com/api/v5/repos/acme/web/issues"
    url_gh = _vcs_url("acme", "web", "/pulls", None, provider="github")
    assert url_gh == "https://api.github.com/repos/acme/web/pulls"


def test_s107_query_state_parity():
    for st, expect in (("open", "open"), ("closed", "closed"), ("all", "all")):
        assert g.query_state(st) == expect
    for st, expect in (("open", "opened"), ("closed", "closed"), ("all", "all")):
        assert gl.query_state(st) == expect
