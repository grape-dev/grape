import os
import inspect

import pytest


_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "routes")


def _read_repos_source():
    with open(os.path.join(_STATIC_DIR, "repos.py"), encoding="utf-8") as f:
        return f.read()



class TestHostRepoPathAFallback:

    def test_t11_01_add_collaborator_fail_fallback(self):
        src = _read_repos_source()
        assert 'raise HTTPException(status_code=502, detail={"code": 502, "message": f"托管失败: {add_err}"})' not in src, \
            "add_collaborator failure should not raise 502 (should fallback to path B)"
        assert "path_b_fallback" in src, \
            "path A fallback to path B logic not found"

    def test_t11_02_get_member_permission_exception_fallback(self):
        src = _read_repos_source()
        assert "path A get_member_permission failed, falling back to path B" in src or \
               "path A perm check failed, falling back to path B" in src, \
            "non-RateLimited exception should fallback to path B"

    def test_t11_03_access_level_low_fallback(self):
        src = _read_repos_source()
        assert '托管部分完成' not in src or 'raise HTTPException(status_code=502' not in src.split('托管部分完成')[0][-200:], \
            "access_level < 40 should not raise 502 (should fallback to path B)"
        assert "access_level" in src and "path_b_fallback" in src, \
            "access_level < 40 fallback logic not found"



class TestRepairHostPathAFallback:

    def test_t11_04_bot_not_ok_fallback_not_return_error(self):
        src = _read_repos_source()
        repair_idx = src.find("def repair_host")
        assert repair_idx > 0
        repair_src = src[repair_idx:]
        assert 'return {"status": "error", "host_status": "bot_missing"' not in repair_src, \
            "repair_host should not return error when bot fails (should fallback to path B)"
        assert "falling back to path B" in repair_src, \
            "repair_host should have path B fallback logic"

    def test_t11_05_add_collaborator_has_try_except(self):
        src = _read_repos_source()
        repair_idx = src.find("def repair_host")
        repair_src = src[repair_idx:]
        assert "try:" in repair_src and "add_collaborator" in repair_src, \
            "add_collaborator should be in try block"
        assert "bot invite failed" in repair_src, \
            "add_collaborator failure should be caught with warning"



class TestTryGithubBotCollaboratorCatch:

    def test_t11_06_function_has_try_except(self):
        src = _read_repos_source()
        func_idx = src.find("def _try_github_bot_collaborator")
        assert func_idx > 0
        next_def = src.find("\ndef ", func_idx + 10)
        func_src = src[func_idx:next_def] if next_def > 0 else src[func_idx:]
        assert "try:" in func_src, \
            "_try_github_bot_collaborator should have try block"
        assert "except Exception" in func_src, \
            "_try_github_bot_collaborator should catch Exception"
        assert '"bot_status": "error"' in func_src, \
            "_try_github_bot_collaborator should return bot_status=error on exception"



class TestPathASuccessNoFallback:

    def test_t11_07_path_a_success_stays_path_a(self):
        src = _read_repos_source()
        assert '"bot_status": "ok"' in src, \
            "successful bot collaborator should return bot_status=ok"
        assert "already maintainer" in src, \
            "path A success path (bot already maintainer) should exist"

    def test_t11_08_github_bot_error_fallback_to_path_b(self):
        src = _read_repos_source()
        assert '"error"' in src and "bot_status" in src, \
            "GitHub host_repo should check bot_status=error"
        assert 'bot_github_token=("" if _gh_use_path_b else gh_bot_token)' in src, \
            "GitHub host_repo should write empty bot_github_token when path B (fallback)"
        gh_host_idx = src.find("GitHub 仓库托管")
        if gh_host_idx < 0:
            gh_host_idx = src.find("host_repo GitHub")
        gh_block = src[gh_host_idx:gh_host_idx + 2000] if gh_host_idx > 0 else src
        bot_check_idx = gh_block.find('bot_status") == "error"')
        add_repo_idx = gh_block.find("add_managed_repo")
        if bot_check_idx > 0 and add_repo_idx > 0:
            assert bot_check_idx < add_repo_idx, \
                "bot_status check should be before add_managed_repo (check before writing DB)"

    def test_t11_09_github_fallback_no_invalid_bot_token_in_db(self):
        src = _read_repos_source()
        assert 'bot_github_token=("" if _gh_use_path_b else gh_bot_token)' in src, \
            "bot_github_token should be empty string when path B fallback (not invalid bot token)"
        gh_host_idx = src.find("GitHub 仓库托管")
        if gh_host_idx < 0:
            gh_host_idx = src.find("host_repo GitHub")
        gh_block = src[gh_host_idx:gh_host_idx + 2000] if gh_host_idx > 0 else src
        assert 'bot_github_token=gh_bot_token' not in gh_block, \
            "should not write gh_bot_token directly (could be invalid) — use conditional empty"
