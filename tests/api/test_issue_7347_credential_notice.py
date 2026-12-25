"""Issue #7347 补充：403 兜底「救回来」之后，必须把结论说给用户一次（chat agent 转述）。

评审拍板的边界（见 issue 方案定稿）：
- 结论只来自**真实发生过的兜底**，不做配置期权限推断（探公开仓会给出假安全感）；
- 只在 chat 读 issue 评论这条链路的信封上带字段，其它接口/平台行为零变化；
- 同一「用户 + 仓库」TTL 内只提示一次，进程内记忆，不落库；
- 字段缺省不出现 —— 没发生兜底时响应与改前逐字一致。

本文件锁五件事：
1. 兜底成功 → 记下「谁」，端点在信封上带 credential_source/credential_used/provider/repo_key/recovery；
2. 兜底失败 → 不记（对外仍是原始 403，文案走「本人账号无该仓权限」）；
3. TTL 内同一仓库不重复提示；换仓库重新提示；
4. 没发生兜底 → 信封与改前逐字一致（不多一个 key）；
5. shape=array 兼容出参不受影响（顶层数组不塞字段）。
"""
from __future__ import annotations

import time

import pytest

import src.api.git_repo_api as api
import src.domains.mgmt.user.repo_manager as rm
from src.api.deps import UserToken
from src.domains.mgmt.user.repo_manager import UpstreamAPIError
from src.kernel import pat_fallback_notice as notice

_PAT = "pat-token-24chars-000000"
_OAUTH = "oauth-token-24chars-0000"
_ACCESS_DENIED = ('{"error_code":403,"error_code_name":"UN_KNOW",'
                  '"error_message":"403 Forbidden - Unauthorized access"}')


class _Resp:
    def __init__(self, status_code: int, text: str = "{}", payload=None):
        self.status_code = status_code
        self.text = text
        self.headers = {}
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeRequests:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[str] = []
        self.exceptions = rm._requests.exceptions

    def _do(self, _method, url, headers=None, timeout=None, **_kw):
        self.calls.append(str((headers or {}).get("Authorization") or ""))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, headers=None, timeout=None, **kw):
        return self._do("GET", url, headers, timeout, **kw)

    post = put = patch = delete = request = get


def _pat_token():
    return UserToken(_PAT, credential_kind="pat", pat_fallback=lambda: _OAUTH, user_id="u1")


@pytest.fixture(autouse=True)
def _clean():
    notice._clear_seen_for_tests()
    yield
    notice._clear_seen_for_tests()


# ---------- ① 传输层：成功记、失败不记 ----------

def test_fallback_success_records_notice(monkeypatch):
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)

    assert rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments",
                   _pat_token()) == {"ok": 1}
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r") is not None


def test_fallback_failure_records_nothing(monkeypatch):
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(403, _ACCESS_DENIED)])
    monkeypatch.setattr(rm, "_requests", fake)

    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", _pat_token())
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r") is None


def test_plain_token_records_nothing(monkeypatch):
    fake = _FakeRequests([_Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)

    rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _PAT)
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r") is None


# ---------- ② 提示内容与去重 ----------

def test_notice_payload_shape_and_wording():
    notice.record_notice("u1")
    got = notice.take_notice("u1", "gitcode", "gitcode:o/r")
    assert got["credential_source"] == "user"
    assert got["credential_used"] == "oauth"
    assert got["provider"] == "gitcode"
    assert got["repo_key"] == "gitcode:o/r"
    # 给人看的一句话，且必须点名「PAT 缺该仓读权限」（避免又被说成机器人令牌）
    assert "PAT" in got["recovery"] and "读权限" in got["recovery"]
    assert "机器人" not in got["recovery"]


def test_notice_is_deduped_within_ttl_but_new_repo_reopens():
    notice.record_notice("u1")
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r") is not None
    notice.record_notice("u1")
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r") is None        # TTL 内同仓不再念
    notice.record_notice("u1")
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r2") is not None   # 换仓库重新提示


def test_notice_without_fallback_is_none():
    assert notice.take_notice("u1", "gitcode", "gitcode:o/r") is None


# ---------- ③ 端点：信封带字段 / 不带字段两种情况 ----------

def _call_endpoint(monkeypatch, fetcher, user_id="u1", shape="envelope"):
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(api, "_fetch_all_issue_comments", fetcher)
    return api.list_issue_comments("o", "r", 8, page=1, per_page=20, shape=shape,
                                   user={"id": user_id}, p="gitcode")


def test_envelope_carries_notice_once(monkeypatch):
    def _fetch(*_a, **_k):
        notice.record_notice("u1")          # 模拟传输层在本请求内救回
        return [{"id": 1}], False

    first = _call_endpoint(monkeypatch, _fetch)
    assert first["comments"] == [{"id": 1}]
    assert first["credential_used"] == "oauth"
    assert first["repo_key"] == "gitcode:o/r"
    assert first["total"] == 1

    # 第二次（TTL 内）不再出现任何提示 key，但业务字段照旧
    second = _call_endpoint(monkeypatch, lambda *a, **k: ([{"id": 2}], False))
    assert second["comments"] == [{"id": 2}]
    for key in ("credential_source", "credential_used", "repo_key", "recovery"):
        assert key not in second


def test_envelope_untouched_without_fallback(monkeypatch):
    payload = _call_endpoint(monkeypatch, lambda *a, **k: ([{"id": 1}], False))
    assert set(payload) == {"comments", "total", "page", "per_page", "has_more", "truncated"}


def test_array_shape_never_carries_notice(monkeypatch):
    def _fetch(*_a, **_k):
        notice.record_notice("u1")
        return [{"id": 1}], False

    assert _call_endpoint(monkeypatch, _fetch, shape="array") == [{"id": 1}]

# ---------- ④ 覆盖 issue 详情：chat 常只读正文，不读评论 ----------

def _call_get_issue(monkeypatch, user_id="u1"):
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(api, "_vcs_req", lambda *a, **k: {"id": 8, "title": "t", "state": "open"})
    return api.get_issue("o", "r", 8, user={"id": user_id}, p="gitcode")


def test_issue_detail_carries_notice(monkeypatch):
    notice._clear_seen_for_tests()
    monkeypatch.setattr(api, "_vcs_req", lambda *a, **k: (
        notice.record_notice("u1") or {"id": 8, "title": "t", "state": "open"}))
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "tok")

    payload = api.get_issue("o", "r", 8, user={"id": "u1"}, p="gitcode")
    assert payload["title"] == "t"           # 上游字段原样保留
    assert payload["credential_used"] == "oauth"
    assert payload["credential_source"] == "user"
    assert payload["repo_key"] == "gitcode:o/r"

    # TTL 内第二次不再出现提示，业务字段照旧
    second = api.get_issue("o", "r", 8, user={"id": "u1"}, p="gitcode")
    for key in ("credential_source", "credential_used", "repo_key", "recovery"):
        assert key not in second


def test_issue_detail_untouched_without_fallback(monkeypatch):
    notice._clear_seen_for_tests()
    payload = _call_get_issue(monkeypatch)
    assert set(payload) == {"id", "title", "state"}


def test_issue_detail_non_dict_payload_untouched():
    assert api._attach_credential_notice([{"id": 1}], {"id": "u1"}, "gitcode", "o", "r") == [{"id": 1}]


def test_seen_table_has_hard_bound():
    """去重记忆必须有硬上界：TTL 内灌满上限也不许无界增长。"""
    notice._clear_seen_for_tests()
    cap = notice._SEEN_MAX
    for i in range(cap + 500):
        notice.record_notice(f"u{i}")
        notice.take_notice(f"u{i}", "gitcode", f"gitcode:o/r{i}")
    assert len(notice._seen) <= cap


def test_seen_eviction_drops_least_recently_notified(monkeypatch):
    """淘汰必须按「最久未提醒」而不是「最早插入」：刷新过的键不能被先弹出。

    否则刚提醒过的键会被淘汰，紧接着又提醒一次，TTL 去重等于失效。
    """
    notice._clear_seen_for_tests()
    monkeypatch.setattr(notice, "_SEEN_MAX", 3)

    def _take(tag, ts=None):
        notice.record_notice(f"u{tag}")
        return notice.take_notice(f"u{tag}", "gitcode", f"gitcode:o/r{tag}")

    assert _take("a")                        # 三个键填满上限
    assert _take("b")
    assert _take("c")
    # a 的 TTL 已过期，重新提醒后应移到末尾（最近提醒）
    notice._seen["ua|gitcode|gitcode:o/ra"] = time.monotonic() - notice.NOTICE_TTL_SECONDS - 10
    assert _take("a")

    _take("d")                               # 触发淘汰：弹掉的应是 b（最久未提醒）
    keys = list(notice._seen)
    assert "ua|gitcode|gitcode:o/ra" in keys, "刚刷新过的键不能被先淘汰"
    assert "ub|gitcode|gitcode:o/rb" not in keys
    # TTL 内再次请求 a：去重仍有效，不再提醒
    notice.record_notice("ua")
    assert notice.take_notice("ua", "gitcode", "gitcode:o/ra") is None
