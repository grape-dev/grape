"""S28/D18 用例：管道内 Issue 读取走统一命令层（VcsApiClient 卡驱动）。"""
import json
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
from src.domains.runtime.vcs.api_client import clear_ref_404_neg_cache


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


@pytest.fixture(autouse=True)
def _isolate_repo_vcs_ledger(monkeypatch):
    """隔离仓库级熔断台账（Issue #3759）：`_vcs_get_issue` 的失败/成功都会写
    `managed_repos.vcs_*`（DB 级全局状态），且首次 404 会真探测上游。

    不隔离的后果（实测）：本文件某用例把 `gitcode:o/r` 记成 `vcs_missing` 后，
    同进程后跑的 `test_pipeline_title_backfill_2925.py` 里同一 repo_key 的批量标题
    兜底全部被短路成 missing → 单跑绿、连跑红。这里把台账读写压成内存态、探测固定
    为 unknown（零上游请求），用例之间与文件之间互不影响。
    """
    from src.domains.runtime.vcs import issue_poll_breaker as br
    from src.domains.runtime.vcs.api_client import clear_ref_404_neg_cache

    _mem: dict = {}

    def _read(rk):
        return dict(_mem.get(rk, {}))

    def _write(rk, fields):
        _mem[rk] = {**_mem.get(rk, {}), **fields}
        return True

    monkeypatch.setattr(br, "_read_state_db", _read)
    monkeypatch.setattr(br, "_write_state_db", _write)
    monkeypatch.setattr(br, "probe_repo", lambda rk, **kw: "unknown")
    br.clear_cache()
    # Issue #4343 的 ref 级 404 负缓存同样是进程级全局状态（repo_key+ident → missing，
    # 默认 TTL 60s）：`_vcs_get_issue` 在 token 解析之前预检它，残留命中会把「无凭据
    # → unknown」的用例改写成 missing（实测：本文件 404 用例污染同进程后续用例）。
    clear_ref_404_neg_cache()
    yield
    br.clear_cache()
    clear_ref_404_neg_cache()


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


def _mock_issue_api(monkeypatch, resp_data):
    seen = []

    class _Req:
        def __init__(self, url, data=None, method="", headers=None):
            self.url, self.method, self.headers = url, method, headers or {}

    import urllib.request
    import urllib.error

    def fake_urlopen(req, timeout=30):
        seen.append(req)
        if isinstance(resp_data, urllib.error.HTTPError):
            raise resp_data
        return _FakeResp(resp_data)

    monkeypatch.setattr(urllib.request, "Request", _Req)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return seen


def test_s28_gitee_issue_fetch_via_client(gitee_card, monkeypatch):
    """gitee：_vcs_get_issue 命中卡 api_base + query_token（统一命令层）。"""
    from src.domains.runtime.pipeline.event_pipeline import _vcs_get_issue
    seen = _mock_issue_api(monkeypatch, {"number": 5, "title": "T5", "state": "open"})
    with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="TK"):
        state, d = _vcs_get_issue("gitee:o/r", "5")
    assert state == "exists" and d["title"] == "T5"
    assert seen[-1].url == "https://gitee.com/api/v5/repos/o/r/issues/5?access_token=TK"


def test_s28_github_regression(monkeypatch):
    """github 回归：token 走 get_github_token，endpoint 原样。"""
    from src.domains.runtime.pipeline.event_pipeline import _vcs_get_issue
    seen = _mock_issue_api(monkeypatch, {"number": 3, "title": "GH"})
    with patch("src.domains.mgmt.user.db.get_github_token", return_value="GHTK"):
        state, d = _vcs_get_issue("github:o/r", "3")
    assert state == "exists"
    assert seen[-1].url == "https://api.github.com/repos/o/r/issues/3"
    assert seen[-1].headers.get("Authorization") == "token GHTK"


def test_s28_missing_and_unknown(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _vcs_get_issue, _fetch_issue_title_via_api
    import urllib.error
    # 404 → missing（映射保持）
    _mock_issue_api(monkeypatch, urllib.error.HTTPError(
        "u", 404, "Not Found", {}, io_bytes := type("B", (), {"read": lambda s: b"{}"})()))
    with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="TK"):
        assert _vcs_get_issue("gitcode:o/r", "9")[0] == "missing"
        assert _fetch_issue_title_via_api("gitcode:o/r", "9") == ""
    # 无 token → unknown。先清 #4343 的 ref 404 负缓存：上面的 404 已把
    # (gitcode:o/r, 9) 记为 missing，残留命中会在 token 解析之前短路，
    # 掩盖本用例要验的「无凭据即 unknown」。
    clear_ref_404_neg_cache()
    with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value=""):
        assert _vcs_get_issue("gitcode:o/r", "9")[0] == "unknown"


def test_s28_credential_resolution_error_degrades_to_unknown(monkeypatch):
    """凭据解析抛异常也必须降级（Issue #3759 复审 Required 2：不抛异常契约）。

    为什么锁死：`_vcs_get_issue` 曾把凭据解析/客户端构建移到 try 之外，凭据刷新
    撞上 DB 抖动时直接抛出——`_fetch_issue_assignee` / `_fetch_issue_title_via_api`
    的 docstring 明写「无法核实一律返回空串（不抛异常）」，且调用方（标题/责任人
    回填、routes/issues.py 的 awaiting-input 兜底）都没有 try 包裹，会把 pipeline
    读路径打成 5xx，与熔断的 fail-open 设计相反。
    """
    from src.domains.runtime.pipeline import event_pipeline as ep

    def _boom(repo_key):  # noqa: ANN001 - 复现凭据刷新异常
        raise RuntimeError("token refresh hit DB jitter")

    monkeypatch.setattr(ep, "_resolve_issue_read_token", _boom)
    assert ep._vcs_get_issue("gitcode:o/r", "9") == ("unknown", {})
    assert ep._fetch_issue_assignee("gitcode:o/r", "9") == ""
    assert ep._fetch_issue_title_via_api("gitcode:o/r", "9") == ""


def test_s28_title_fetch_gitee(gitee_card, monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _fetch_issue_title_via_api
    _mock_issue_api(monkeypatch, {"number": 7, "title": "Gitee T7"})
    with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="TK"):
        assert _fetch_issue_title_via_api("gitee:o/r", "7") == "Gitee T7"
        assert _fetch_issue_title_via_api("gitee:o/r", "") == ""
