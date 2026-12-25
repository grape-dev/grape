import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def _src():
    from pathlib import Path
    return (Path(__file__).parent.parent.parent / "src" / "domains" / "runtime" / "routes" / "issues.py").read_text()


def test_s98_guard_clarify_no_dual_branch():
    src = _src()
    start = src.index("async def clarify_issue")
    end = src.index("\n@router", start)
    fn = src[start:end]
    assert "_is_github" not in fn
    assert "_github_req" not in fn
    assert "api.github.com" not in fn
    assert "api.github.com" not in fn
    assert "TOKEN_NOT_BOUND" in fn


def test_s98_guard_repo_routes_github_req_gone():
    src = _src()
    assert "_github_req" not in src


def test_s98_clarify_posts_via_card_client():
    from unittest.mock import patch, MagicMock
    from src.domains.runtime.routes.issues import clarify_issue
    import asyncio

    async def _run(repo_key):
        with patch("src.domains.runtime.issues_center._get_task_issue_info",
                   return_value=(repo_key, 5, "conv1")), \
             patch("src.domains.mgmt.public.get_repo_token_for", return_value="BOT_TOK"), \
             patch("src.domains.runtime.vcs.api_client.VcsApiClient") as VC, \
             patch("src.kernel.session_manager.add_message"), \
             patch("src.domains.runtime.issues_center._resume_issue_waiting", return_value=False):
            VC.return_value.post_issue_comment.return_value = {"id": 1}
            r = await clarify_issue(9, type("B", (), {"message": "hello"})(),
                                    user={"id": 1, "username": "u"})
            return r, VC

    r, VC = asyncio.run(_run("gitee:o/r"))
    assert r["ok"]
    VC.assert_called_once_with("gitee", "BOT_TOK", "o", "r")
    VC.return_value.post_issue_comment.assert_called_once()

    r, VC = asyncio.run(_run("github:o/r"))
    assert r["ok"]
    VC.assert_called_once_with("github", "BOT_TOK", "o", "r")
    VC.return_value.post_issue_comment.assert_called_once()


def test_s98_clarify_no_token_bound_error():
    from unittest.mock import patch
    from src.domains.runtime.routes.issues import clarify_issue
    from fastapi import HTTPException
    import asyncio

    async def _run(repo_key):
        with patch("src.domains.runtime.issues_center._get_task_issue_info",
                   return_value=(repo_key, 5, "")), \
             patch("src.domains.mgmt.public.get_repo_token_for", return_value=""):
            return await clarify_issue(9, type("B", (), {"message": "hi"})(),
                                       user={"id": 1, "username": "u"})

    for rk in ("gitee:o/r", "github:o/r", "gitcode:o/r"):
        try:
            asyncio.run(_run(rk))
            raise AssertionError(f"{rk} 应抛 TOKEN_NOT_BOUND")
        except HTTPException as e:
            assert e.status_code == 400
            assert e.detail.get("error_code") == "TOKEN_NOT_BOUND"
