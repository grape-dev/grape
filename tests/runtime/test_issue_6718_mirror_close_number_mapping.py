"""Issue #6718：confirm-done 外关 GitHub 孪生仓前校验编号映射。

生产现象（Loki prod 2026-12-13 22:07–23:07 +0800）：
- `confirm-done: close_issue github:grape-dev/grape#<n> → {... HTTP 404 ...}` 499 条/小时；
- `VcsApiClient: issue ref negative-cached ...` 515 条/小时；
- 主平台（gitcode）关闭成功后仍向调用方回「Issue 关闭失败」。

根因：`_close_vcs_issues` 对 github 孪生行直接复用主平台编号外关，两平台编号空间
不同（GitHub 侧 #1–#38，GitCode 侧已 #67xx），上游必 404；`message` 又对全部平台
结果取 failed。

行为约束：
- 孪生编号缺失（上游 404）→ `skipped`，不发起 close_issue；
- 孪生探针 404 不落 negative-cached WARN，按 24h 负缓存（TTL 内零上游调用）；
- `message` 只由主平台结果派生。
"""
import logging
import os
import sys
import time
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.routes import issues as issues_mod
from src.domains.runtime.routes.issues import _close_vcs_issues
from src.domains.runtime.vcs import api_client as api

REPO_KEY = "gitcode:acme/twin"
MIRROR_KEY = "github:acme/twin"
ISSUE = 5054

_NOT_FOUND = {"error": "HTTP 404", "status_code": 404,
              "detail": "Not Found", "error_code": "not_found"}
_FORBIDDEN = {"error": "HTTP 403", "status_code": 403,
              "detail": "Forbidden", "error_code": "auth_failed"}


@pytest.fixture(autouse=True)
def _isolated_negcache():
    api.clear_ref_404_neg_cache()
    yield
    api.clear_ref_404_neg_cache()


def _request_stub(calls, probe):
    """VcsApiClient._request 打桩：主平台恒 open/closed，孪生 GET 走 probe。"""

    def _request(self, method, path, data=None, form=False, timeout=30):
        calls.append((self.provider, method, path))
        if self.provider == "github" and method == "GET":
            return probe()
        if method == "GET":
            return {"state": "open", "number": ISSUE}
        return {"state": "closed", "number": ISSUE}

    return _request


def _run(calls, probe, number=ISSUE):
    with patch("src.api.issues_center._mirror_repo_keys", return_value=[MIRROR_KEY]), \
         patch("src.domains.runtime.vcs.human_token.write_tokens",
               return_value=[("TOK", "bot")]), \
         patch.object(api.VcsApiClient, "_request", _request_stub(calls, probe)):
        return _close_vcs_issues(REPO_KEY, number, {"id": 1})


def test_twin_number_absent_is_skipped_not_failed(caplog):
    """孪生编号不存在：skipped、不发 close、无失败文案、无负缓存 WARN。"""
    calls = []
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        res = _run(calls, lambda: dict(_NOT_FOUND))

    assert res["gitcode"] == "success", res
    assert res["github"] == "skipped", res
    assert res["message"] == "", res
    assert not [c for c in calls if c[0] == "github" and c[1] == "PATCH"], calls
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "negative-cached" not in joined, joined


def test_twin_probe_404_is_cached_for_24h():
    """永久缺失落 24h 负缓存：同一 repo_key+ident 重复 confirm-done 零新增上游。"""
    calls = []
    res = _run(calls, lambda: dict(_NOT_FOUND))
    assert res["github"] == "skipped"
    assert len([c for c in calls if c[0] == "github" and c[1] == "GET"]) == 1

    exp, _payload = api._ref_404_cache[api._ref_404_key(MIRROR_KEY, ISSUE)]
    assert exp - time.monotonic() > 3600, "孪生永久缺失负缓存 TTL 应远大于通用 60s"

    calls2 = []
    res2 = _run(calls2, lambda: dict(_NOT_FOUND))
    assert res2["github"] == "skipped"
    assert not [c for c in calls2 if c[0] == "github" and c[1] == "GET"], calls2


def test_twin_number_present_is_closed():
    """孪生确有同编号件：正常关闭，不被映射校验误跳过。"""
    calls = []
    res = _run(calls, lambda: {"state": "open", "number": ISSUE})

    assert res["github"] == "success", res
    assert res["message"] == "", res
    assert [c for c in calls if c[0] == "github" and c[1] == "PATCH"], calls


def test_message_only_from_primary_platform():
    """message 只由主平台派生：主平台成功 + 孪生 failed → 不向调用方报失败。"""
    def _fake(rk, number, user, **kwargs):
        return "failed" if rk.startswith("github:") else "success"

    with patch("src.api.issues_center._mirror_repo_keys", return_value=[MIRROR_KEY]), \
         patch.object(issues_mod, "_try_close_issue_for_repo", side_effect=_fake):
        res = issues_mod._close_vcs_issues(REPO_KEY, 12, {"id": 1})
    assert res["github"] == "failed", res
    assert res["message"] == "", res

    with patch("src.api.issues_center._mirror_repo_keys", return_value=[]), \
         patch.object(issues_mod, "_try_close_issue_for_repo", return_value="failed"):
        res2 = issues_mod._close_vcs_issues(REPO_KEY, 12, {"id": 1})
    assert res2["message"], "主平台失败必须保留 user-facing 提示"


def _run_with_tokens(calls, probe_by_token, tokens, number=ISSUE):
    def _request(self, method, path, data=None, form=False, timeout=30):
        calls.append((self.provider, self.token, method, path))
        if self.provider == "github" and method == "GET":
            return probe_by_token(self.token)
        if method == "GET":
            return {"state": "open", "number": number}
        return {"state": "closed", "number": number}

    with patch("src.api.issues_center._mirror_repo_keys", return_value=[MIRROR_KEY]), \
         patch("src.domains.runtime.vcs.human_token.write_tokens", return_value=tokens), \
         patch("src.domains.runtime.vcs.human_token.refresh_user_token",
               return_value="") as refresh, \
         patch.object(api.VcsApiClient, "_request", _request):
        res = _close_vcs_issues(REPO_KEY, number, {"id": 1})
    return res, refresh


def test_twin_probe_403_user_falls_back_to_bot():
    """用户凭据探针 403：不跳过整条链路、不刷新 token，交 bot 候选完成关闭。"""
    calls = []
    res, refresh = _run_with_tokens(
        calls,
        lambda tok: dict(_FORBIDDEN) if tok == "UTOK" else {"state": "open", "number": ISSUE},
        [("UTOK", "user"), ("BTOK", "bot")])
    assert res["github"] == "success", res
    assert res["message"] == "", res
    assert not refresh.called, "403 不应触发用户 token 刷新"
    assert [c for c in calls if c[1] == "BTOK" and c[2] == "GET"], calls
    assert [c for c in calls if c[0] == "github" and c[2] == "PATCH"], calls


def test_twin_probe_403_all_candidates_failed_not_skipped():
    """全部候选探针 403：failed（不当作不可判定 skipped）、不盲发 close。"""
    calls = []
    res, refresh = _run_with_tokens(
        calls,
        lambda tok: dict(_FORBIDDEN),
        [("UTOK", "user"), ("BTOK", "bot")])
    assert res["github"] == "failed", res
    assert not refresh.called, "403 不应触发用户 token 刷新"
    assert not [c for c in calls if c[0] == "github" and c[2] == "PATCH"], calls