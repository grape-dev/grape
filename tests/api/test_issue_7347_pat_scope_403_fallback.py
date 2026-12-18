"""Issue #7347 回归：凭据域 PAT「无仓库作用域」导致的上游 403，用同一用户的 OAuth 重试一次。

生产现场（后台 fatiaolanlan）：平台取用户令牌的解析序是「① 凭据域 PAT 优先 → ② 登录域
OAuth 兜底」，但两条令牌的上游权限**不等价**——用户手工建的 PAT 只带身份、没有仓库作用域：
``GET /user`` 200、``GET /user/repos`` 200，而 ``GET .../issues/8/comments`` 一律
403 ``{"error_code":403,"error_code_name":"UN_KNOW","error_message":"403 Forbidden -
Unauthorized access"}``（与完全匿名请求逐字一致，公开仓同样 403）；同一账号的 OAuth
令牌对同样请求 200。

本文件锁四件事：
1. `get_user_token_for` 的 PAT 分支返回带「凭据来源 + 惰性 OAuth 备用」的令牌，且正常路径
   不额外读 OAuth（惰性）；OAuth 分支标注 `credential_kind="oauth"`；
2. 403 回落判据只认「PAT + 非归档 + 非账号安全策略 + 备用令牌不同」；
3. `_req`（JSON 通道）与 `gitcode_req_form`（form 通道）在上游 403 时用备用令牌重试**一次**，
   重试仍失败则抛原始 403，不是 424/401；
4. `_IdentToken` 包装后属性继续往下带（否则传输层拿不到备用令牌）。
"""
from __future__ import annotations

import pytest

import src.api.deps as deps
import src.domains.mgmt.user.repo_manager as rm
from src.api.git_repo_api import _IdentToken
from src.domains.mgmt.user.repo_manager import UpstreamAPIError, pat_403_fallback_token

_PAT = "pat-token-24chars-000000"
_OAUTH = "oauth-token-24chars-0000"
_ACCESS_DENIED = ('{"error_code":403,"error_code_name":"UN_KNOW",'
                  '"error_message":"403 Forbidden - Unauthorized access"}')
_ARCHIVED = '{"error_code":"CH.00905403","error_message":"repository archived"}'


class _Resp:
    def __init__(self, status_code: int, text: str = "{}", payload=None):
        self.status_code = status_code
        self.text = text
        self.headers = {}
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeRequests:
    """按脚本逐次返回响应/抛异常，并记录每次出站的 Authorization 头。"""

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

    def post(self, url, json=None, headers=None, timeout=None, **kw):
        return self._do("POST", url, headers, timeout, **kw)

    def request(self, method, url, data=None, headers=None, timeout=None, **kw):
        return self._do(method, url, headers, timeout, **kw)

    put = patch = delete = post


def _pat_token(fallback=_OAUTH):
    return deps.UserToken(_PAT, credential_kind="pat", pat_fallback=lambda: fallback)


# ---------- ① 令牌来源标注 + 惰性备用 ----------

def test_pat_branch_returns_lazy_oauth_fallback(monkeypatch):
    reads = {"n": 0}

    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": _PAT})

    def _oauth(username, provider):
        reads["n"] += 1
        return _OAUTH

    monkeypatch.setattr(deps, "_get_oauth_token_from_identity", _oauth)

    tok = deps.get_user_token_for("fatiaolanlan", user_id="58b329b2", provider="gitcode")
    assert str(tok) == _PAT
    assert getattr(tok, "credential_kind", "") == "pat"
    # 惰性：解析阶段不读 OAuth，避免正常路径多一次 DB 往返
    assert reads["n"] == 0
    assert getattr(tok, "pat_fallback")() == _OAUTH
    assert reads["n"] == 1


def test_pat_branch_fallback_empty_when_oauth_equals_pat(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": _PAT})
    monkeypatch.setattr(deps, "_get_oauth_token_from_identity",
                        lambda username, provider: _PAT)
    tok = deps.get_user_token_for("bob", user_id="7", provider="gitcode")
    assert getattr(tok, "pat_fallback")() == ""


def test_oauth_branch_is_marked_oauth(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {})
    monkeypatch.setattr(deps, "_get_oauth_token_from_identity",
                        lambda username, provider: _OAUTH)
    monkeypatch.setattr("src.domains.mgmt.auth.grape_account_db._has_refresh_token",
                        lambda uid, provider: False)
    tok = deps.get_user_token_for("bob", user_id="7", provider="gitcode")
    assert str(tok) == _OAUTH
    assert getattr(tok, "credential_kind", "") == "oauth"
    assert getattr(tok, "pat_fallback", None) is None


def test_ident_token_propagates_pat_fallback():
    tok = _IdentToken(_pat_token(), "gitcode:o/r", "user")
    assert tok.credential_kind == "pat"
    assert callable(tok.pat_fallback)
    assert tok.pat_fallback() == _OAUTH


# ---------- ② 回落判据 ----------

def test_fallback_guard_rejects_non_pat_and_other_status():
    assert pat_403_fallback_token(_pat_token(), 401, _ACCESS_DENIED) == ""
    assert pat_403_fallback_token(_pat_token(), 200, _ACCESS_DENIED) == ""
    assert pat_403_fallback_token("plain-pat", 403, _ACCESS_DENIED) == ""
    assert pat_403_fallback_token(
        deps.UserToken(_OAUTH, credential_kind="oauth"), 403, _ACCESS_DENIED) == ""


def test_fallback_guard_skips_archived_and_account_security():
    assert pat_403_fallback_token(_pat_token(), 403, _ARCHIVED) == ""
    sec = '{"message":"请先完成两步验证后再访问 API"}'
    assert pat_403_fallback_token(_pat_token(), 403, sec) == ""


def test_fallback_guard_returns_alt_on_scope_denied():
    assert pat_403_fallback_token(_pat_token(), 403, _ACCESS_DENIED) == _OAUTH
    # 备用令牌与自身相同 → 不重试
    assert pat_403_fallback_token(_pat_token(fallback=_PAT), 403, _ACCESS_DENIED) == ""
    # 备用为空 → 不重试
    assert pat_403_fallback_token(_pat_token(fallback=""), 403, _ACCESS_DENIED) == ""


def test_fallback_guard_skips_genuine_permission_denial():
    """真实权限拒绝（换令牌也不会过）不重试，避免多打一次上游并掩盖原始原因。"""
    body = '{"error_message":"当前用户需要仓库维护者级权限"}'
    assert pat_403_fallback_token(_pat_token(), 403, body) == ""


# ---------- ③ 传输层重试一次 ----------

def test_req_retries_once_on_pat_scope_denied(monkeypatch):
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)

    out = rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments",
                  _pat_token())
    assert out == {"ok": 1}
    assert len(fake.calls) == 2
    assert fake.calls[0].endswith(_PAT)
    assert fake.calls[1].endswith(_OAUTH)


def test_req_no_retry_for_plain_token(monkeypatch):
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED)])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", _PAT)
    assert ei.value.status_code == 403
    assert len(fake.calls) == 1


def test_req_retries_only_once_and_preserves_original_error(monkeypatch):
    """回落失败时对外错误必须还是原来那个 403（不把备用令牌那条的 404 透出去）。"""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(404, '{"error_message":"Not Found"}')])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments",
                _pat_token())
    assert ei.value.status_code == 403
    assert "UN_KNOW" in str(ei.value.message)
    assert len(fake.calls) == 2


def test_req_retry_failure_keeps_error_identical_to_plain_token(monkeypatch):
    """同一上游 403，PAT（回落也失败）与普通 str 的对外错误逐字段一致。"""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(403, _ACCESS_DENIED)])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as a:
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    fake.calls.clear()
    fake.script = [_Resp(403, _ACCESS_DENIED)]
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as b:
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _PAT)
    assert (a.value.status_code, a.value.message) == (b.value.status_code, b.value.message)


def test_req_does_not_retry_archived_403(monkeypatch):
    fake = _FakeRequests([_Resp(403, _ARCHIVED)])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    assert len(fake.calls) == 1


def test_form_channel_retries_once(monkeypatch):
    from src.domains.mgmt.public import gitcode_req_form
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(201, '{"id":1}', {"id": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    out = gitcode_req_form("POST", "https://gitcode.com/api/v5/repos/o/r/labels",
                           _pat_token(), {"name": "bug"})
    assert out == {"id": 1}
    assert len(fake.calls) == 2
    assert fake.calls[1].endswith(_OAUTH)


# ---------- ③b 开关与审计日志 ----------

def test_switch_off_disables_fallback_entirely(monkeypatch):
    """GRAPE_PAT_403_OAUTH_FALLBACK=0 → 连判据都不进，行为退回未引入本机制之前。"""
    monkeypatch.setenv("GRAPE_PAT_403_OAUTH_FALLBACK", "0")
    assert pat_403_fallback_token(_pat_token(), 403, _ACCESS_DENIED) == ""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED)])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", _pat_token())
    assert len(fake.calls) == 1


@pytest.mark.parametrize("value", ["1", "true", "on", "", "yes"])
def test_switch_default_on(monkeypatch, value):
    if value == "":
        monkeypatch.delenv("GRAPE_PAT_403_OAUTH_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("GRAPE_PAT_403_OAUTH_FALLBACK", value)
    assert pat_403_fallback_token(_pat_token(), 403, _ACCESS_DENIED) == _OAUTH


def test_fallback_records_usage_audit(monkeypatch):
    """命中回落记一条可盘点「谁还在用弱 PAT」的审计：operation/user_id/repo_key。"""
    seen = []
    monkeypatch.setattr("src.kernel.persistence.credential_usage_log.log_usage",
                        lambda *a, **kw: seen.append((a, kw)))
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    tok = deps.UserToken(_PAT, credential_kind="pat", pat_fallback=lambda: _OAUTH,
                         user_id="58b329b2")
    rm._req("GET", "https://gitcode.com/api/v5/repos/huaweicloudeducation/university-platform/issues/8/comments", tok)
    assert len(seen) == 1
    _args, kw = seen[0]
    assert kw["operation"] == "pat_403_oauth_fallback_ok"
    assert kw["user_id"] == "58b329b2"
    assert kw["repo_key"] == "gitcode:huaweicloudeducation/university-platform"
    assert kw["credential_kind"] == "user_credentials"


def test_fallback_failure_records_audit_with_failed_operation(monkeypatch):
    seen = []
    monkeypatch.setattr("src.kernel.persistence.credential_usage_log.log_usage",
                        lambda *a, **kw: seen.append(kw))
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(404, '{"m":"Not Found"}')])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    assert [s["operation"] for s in seen] == ["pat_403_oauth_fallback_failed"]


def test_user_id_propagates_to_ident_token():
    tok = deps.UserToken(_PAT, credential_kind="pat", pat_fallback=lambda: _OAUTH,
                         user_id="58b329b2", identifier="fatiaolanlan")
    wrapped = _IdentToken(tok, "gitcode:o/r", "user")
    assert wrapped.user_id == "58b329b2"
    assert wrapped.credential_kind == "pat"


# ---------- ④ 非 gitcode provider：行为零变化（机检守卫） ----------
# github / gitee / gitlab 各有独立传输层（repo_manager._github_req_with_headers /
# providers/gitee.request / providers/gitlab.request），本次改动只接在 gitcode 的两个
# 通道上。以下用例把「行为与改动前完全一致」钉成断言，而不是靠口头保证：
#   - 备用令牌绝不被调用；
#   - 403 错误体（status_code + detail 全字段）与传普通 str 令牌时逐字段相同；
#   - provider 收到的 token 与普通 str 等值（str 子类对传输层完全透明）。

_PROVIDERS = ("github", "gitee", "gitlab")


def _capture_provider(monkeypatch, provider, status, message):
    """替换 provider.request：记录收到的 token，并按指定上游错误抛出。"""
    import src.api.git_repo_api as gra
    mod = gra._provider_module(provider)
    seen = {}

    def _req(method, url, token, body=None):
        seen["token"] = token
        raise UpstreamAPIError(method, url, status, message)

    monkeypatch.setattr(mod, "request", _req)
    return seen


def _call_and_capture_detail(gra, provider, token):
    from fastapi import HTTPException
    try:
        gra._vcs_req(provider, "GET",
                     f"https://{provider}.example/api/v5/repos/o/r/issues/8/comments",
                     token)
    except HTTPException as e:
        return e.status_code, e.detail
    raise AssertionError("expected HTTPException")


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_non_gitcode_provider_403_unchanged_and_never_uses_fallback(monkeypatch, provider):
    import src.api.git_repo_api as gra
    calls = []
    tok_with_alt = deps.UserToken(
        _PAT, credential_kind="pat",
        pat_fallback=lambda: (calls.append(1), _OAUTH)[1])

    seen = _capture_provider(monkeypatch, provider, 403, _ACCESS_DENIED)
    got_status, got_detail = _call_and_capture_detail(gra, provider, tok_with_alt)
    assert calls == [], "非 gitcode provider 不得触发 OAuth 回落"
    assert seen["token"] == _PAT
    assert isinstance(seen["token"], str)

    # 同一上游错误、普通 str 令牌 → 错误体必须逐字段相同
    seen_plain = _capture_provider(monkeypatch, provider, 403, _ACCESS_DENIED)
    plain_status, plain_detail = _call_and_capture_detail(gra, provider, _PAT)
    assert seen_plain["token"] == _PAT
    assert (got_status, got_detail) == (plain_status, plain_detail)


# ---------- ⑤ 解析入口：其它 provider 令牌仍按原优先级返回 ----------

def test_github_pat_still_resolved_first_but_marked(monkeypatch):
    """github 也走同一解析函数：优先级不变（PAT 先），只是多了随行标注，传输层不消费。"""
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": _PAT})
    monkeypatch.setattr(deps, "_get_oauth_token_from_identity",
                        lambda username, provider: _OAUTH)
    tok = deps.get_user_token_for("bob", user_id="7", provider="github")
    assert str(tok) == _PAT                      # 解析结果与改动前一致
    assert getattr(tok, "credential_kind", "") == "pat"


# ---------- ⑥ 回落单入口（架构守护 A8）与指标（架构守护 A13） ----------

def test_fallback_records_metrics_ok_and_failed(monkeypatch):
    """A13：命中与失败各记一次计数——静默兜底必须在 /metrics 上可观测。"""
    from src.kernel import pat_fallback_metrics as pfm
    seen: list[str] = []
    monkeypatch.setattr(pfm, "record", lambda outcome: seen.append(outcome))

    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    assert seen == ["ok"]

    seen.clear()
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(404, '{}')])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    assert seen == ["failed"]


def test_fallback_metric_is_registered_and_scrapable():
    """A13：收集器注册后 /metrics 上能看到 ok / failed 两条序列。"""
    from prometheus_client import CollectorRegistry, generate_latest
    from src.kernel import pat_fallback_metrics as pfm

    reg = CollectorRegistry()
    assert pfm.install(reg) is True
    assert pfm.install(reg) is False, "同一 registry 重复 install 必须幂等"
    pfm.record("ok")
    pfm.record("failed")
    text = generate_latest(reg).decode()
    assert 'grape_pat_403_oauth_fallback_total{outcome="ok"}' in text
    assert 'grape_pat_403_oauth_fallback_total{outcome="failed"}' in text


def test_form_channel_goes_through_shared_fallback_entry(monkeypatch):
    """守架构守护 A8「回落单一入口」：form 通道不再自带一份回落实现。

    注意本用例断言的是**结构约束**（共享入口的存在与其被复用），不是用户可见行为回归；
    用户可见行为由 `test_form_channel_rebuilt_error_keeps_upstream_headers` 与
    `test_req_retry_failure_keeps_error_identical_to_plain_token` 等用例覆盖。
    """
    from src.domains.mgmt.public import gitcode_req_form

    monkeypatch.setattr(rm, "retry_pat_scope_403",
                        lambda method, url, token, resp, send: {"from_shared_entry": True})
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED)])
    monkeypatch.setattr(rm, "_requests", fake)
    out = gitcode_req_form("POST", "https://gitcode.com/api/v5/repos/o/r/labels",
                           _pat_token(), {"name": "bug"})
    assert out == {"from_shared_entry": True}
    assert len(fake.calls) == 1, "共享入口负责重试，通道本身不再二次发请求"


def test_form_channel_rebuilt_error_keeps_upstream_headers(monkeypatch):
    """A8：form 侧重抛的原始 403 必须和 JSON 侧一样带上响应头（request-id 留证）。"""
    from src.domains.mgmt.public import gitcode_req_form

    first = _Resp(403, _ACCESS_DENIED)
    first.headers = {"X-Request-Id": "rid-7347"}
    fake = _FakeRequests([first, _Resp(444, '{}')])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        gitcode_req_form("POST", "https://gitcode.com/api/v5/repos/o/r/labels",
                         _pat_token(), {"name": "bug"})
    assert ei.value.status_code == 403
    assert "UN_KNOW" in str(ei.value.message)
    assert (ei.value.headers or {}).get("X-Request-Id") == "rid-7347"


def test_shared_entry_is_the_only_judgement_site(monkeypatch):
    """守架构守护 A8「回落单一入口」：判据只在共享入口调用一次。

    同上：这是结构约束用例（spy 统计判据调用次数），共享入口签名或内部布局调整时它可能
    需要同步更新，不应被读成行为回归信号。
    """
    from src.domains.mgmt.public import gitcode_req_form

    hits: list[int] = []
    _orig = rm.pat_403_fallback_token

    def _spy(token, status_code, message):
        hits.append(status_code)
        return _orig(token, status_code, message)

    monkeypatch.setattr(rm, "pat_403_fallback_token", _spy)

    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())

    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(201, '{"id":1}', {"id": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    gitcode_req_form("POST", "https://gitcode.com/api/v5/repos/o/r/labels",
                     _pat_token(), {"name": "bug"})

    assert hits == [403, 403], "每个通道各判一次，判据实现只有一份"


def test_guard_chinese_unauthorized_requires_403_marker(monkeypatch):
    """CS3-08：裸「未授权」不算匿名签名，必须同时带 403 才回落（避免误判真实权限不足）。"""
    from src.domains.mgmt.user.repo_manager import pat_403_fallback_token

    assert pat_403_fallback_token(_pat_token(), 403, "未授权，请联系管理员开通权限") == ""
    assert pat_403_fallback_token(_pat_token(), 403, "403 未授权访问") == _OAUTH


# ---------- ⑦ 写请求回落失败的「可能已落地」语义 ----------

def test_write_retry_5xx_marks_uncertain(monkeypatch):
    """写请求：403 → 重试遇 5xx → 抛原始 403 但带 retry_uncertain 标记（可能已落地）。"""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(500, '{"error":"boom"}')])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("POST", "https://gitcode.com/api/v5/repos/o/r/labels", _pat_token(),
                {"name": "bug"})
    assert ei.value.status_code == 403, "对外仍是原始 403 语义（api 层再转 504）"
    assert ei.value.retry_uncertain is True
    assert ei.value.retry_status == 500
    assert ei.value.retry_error


def test_write_retry_timeout_marks_uncertain(monkeypatch):
    """写请求：403 → 重试超时（无 status_code）→ 同样标记 uncertain。"""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED),
                          rm._requests.exceptions.Timeout("read timeout")])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("POST", "https://gitcode.com/api/v5/repos/o/r/labels", _pat_token(),
                {"name": "bug"})
    assert ei.value.retry_uncertain is True
    assert ei.value.retry_status == 0


def test_write_retry_4xx_stays_plain_403(monkeypatch):
    """写请求：重试也 403（4xx）→ 未被受理是确定的，不打 uncertain 标记。"""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(403, _ACCESS_DENIED)])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("POST", "https://gitcode.com/api/v5/repos/o/r/labels", _pat_token(),
                {"name": "bug"})
    assert ei.value.status_code == 403
    assert ei.value.retry_uncertain is False


def test_read_retry_5xx_stays_plain_403(monkeypatch):
    """读请求无副作用：重试失败一律维持原 403，不做 uncertain 语义。"""
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(500, '{}')])
    monkeypatch.setattr(rm, "_requests", fake)
    with pytest.raises(UpstreamAPIError) as ei:
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    assert ei.value.status_code == 403
    assert ei.value.retry_uncertain is False

# ---------- ③b 备用令牌在一次调用链内只解析一次（翻页不放大） ----------

def _counting_pat_token(monkeypatch, reads: dict):
    """真的走 get_user_token_for 产出令牌，OAuth 解析次数记进 reads。"""
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": _PAT})
    monkeypatch.setattr("src.domains.mgmt.auth.grape_account_db._has_refresh_token",
                        lambda uid, provider: False)

    def _oauth(username, provider):
        reads["n"] += 1
        return _OAUTH

    monkeypatch.setattr(deps, "_get_oauth_token_from_identity", _oauth)
    return deps.get_user_token_for("fatiaolanlan", user_id="58b329b2", provider="gitcode")


def test_pat_fallback_lookup_is_memoized_within_one_token(monkeypatch):
    """同一令牌对象多次取备用令牌，只解析一次：翻页时不会每页查一次库。"""
    reads = {"n": 0}
    tok = _counting_pat_token(monkeypatch, reads)
    assert tok.pat_fallback() == _OAUTH
    assert tok.pat_fallback() == _OAUTH
    assert tok.pat_fallback() == _OAUTH
    assert reads["n"] == 1


def test_paged_reads_make_one_fallback_lookup(monkeypatch):
    """一次全量翻页（3 页，每页 403→200）只解析一次备用令牌，上游仍是 6 次出站。"""
    reads = {"n": 0}
    tok = _counting_pat_token(monkeypatch, reads)
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})] * 3)
    monkeypatch.setattr(rm, "_requests", fake)

    for _ in range(3):
        assert rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments",
                       tok) == {"ok": 1}
    assert len(fake.calls) == 6
    assert reads["n"] == 1


def test_pat_fallback_lookup_failure_is_not_memoized(monkeypatch):
    """解析失败不记忆：下一次请求仍会重新尝试，不把一次瞬时故障变成整轮静默失效。"""
    reads = {"n": 0}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credential",
                        lambda uid, provider, kind=None: {"token": _PAT})

    def _boom(username, provider):
        reads["n"] += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(deps, "_get_oauth_token_from_identity", _boom)
    tok = deps.get_user_token_for("bob", user_id="7", provider="gitcode")
    assert tok.pat_fallback() == ""
    assert tok.pat_fallback() == ""
    assert reads["n"] == 2

# ---------- ③c 写回落必须事后可查（读写分开审计） ----------

def _capture_audit(monkeypatch):
    seen = []
    monkeypatch.setattr("src.kernel.persistence.credential_usage_log.log_usage",
                        lambda *a, **k: seen.append(k))
    return seen


def test_write_fallback_audits_as_write(monkeypatch):
    """写请求被登录授权代做，审计必须能事后分开查（operation 不变，写标记在 executor_context）。"""
    seen = _capture_audit(monkeypatch)
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    rm._req("POST", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments",
            _pat_token())
    assert [s["executor_context"] for s in seen] == ["vcs_proxy_write"]
    assert seen[0]["operation"] == "pat_403_oauth_fallback_ok"


def test_read_fallback_audits_as_read(monkeypatch):
    seen = _capture_audit(monkeypatch)
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})])
    monkeypatch.setattr(rm, "_requests", fake)
    rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", _pat_token())
    assert [s["executor_context"] for s in seen] == ["vcs_proxy"]

# ---------- ⑦ 指标/日志/审计按逻辑请求去重（attempt vs logical call） ----------

def _metric_value(text: str, name: str, **labels) -> float:
    for ln in text.splitlines():
        if ln.startswith(name + "{"):
            if all(f'{k}="{v}"' in ln for k, v in labels.items()):
                return float(ln.rsplit(" ", 1)[1])
    return 0.0


def test_metrics_separate_attempts_from_logical_requests(monkeypatch):
    """3 页各回落一次：attempt 记 3，logical request 记 1（告警必须挂后者）。"""
    from prometheus_client import CollectorRegistry, generate_latest
    from src.kernel import pat_fallback_metrics as pfm

    reg = CollectorRegistry()
    assert pfm.install(reg) is True
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})] * 3)
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token()
    for _ in range(3):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", tok)

    text = generate_latest(reg).decode()
    assert _metric_value(text, "grape_pat_403_oauth_fallback_total", outcome="ok") == 3
    assert _metric_value(text, "grape_pat_403_oauth_fallback_request_total", outcome="ok") == 1


def test_audit_and_warning_once_per_token(monkeypatch):
    """同一令牌对象多次回落：审计只落一行。"""
    seen = _capture_audit(monkeypatch)
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1})] * 3)
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token()
    for _ in range(3):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", tok)
    assert len(seen) == 1


def test_unmatched_403_is_counted_but_not_retried(monkeypatch):
    """403 + PAT + 有备用令牌，但报文不像匿名（真实权限拒绝）→ 不重试，只记 unmatched。"""
    from src.kernel import pat_fallback_metrics as pfm
    seen: list[str] = []
    monkeypatch.setattr(pfm, "record", lambda outcome: seen.append(outcome))
    body = '{"error_message":"当前用户需要仓库维护者级权限"}'
    fake = _FakeRequests([_Resp(403, body)])
    monkeypatch.setattr(rm, "_requests", fake)

    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r", _pat_token())
    assert len(fake.calls) == 1          # 没有多打上游
    assert seen == ["unmatched"]

def test_request_metric_counts_failure_after_earlier_success(monkeypatch):
    """同一令牌对象先救回、后失败：request{failed} 必须记上，否则挂在该序列上的告警静默。"""
    from prometheus_client import CollectorRegistry, generate_latest
    from src.kernel import pat_fallback_metrics as pfm

    reg = CollectorRegistry()
    assert pfm.install(reg) is True
    fake = _FakeRequests([_Resp(403, _ACCESS_DENIED), _Resp(200, '{"ok":1}', {"ok": 1}),
                          _Resp(403, _ACCESS_DENIED), _Resp(500, "boom")])
    monkeypatch.setattr(rm, "_requests", fake)
    tok = _pat_token()
    rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", tok)   # 救回
    with pytest.raises(UpstreamAPIError):
        rm._req("GET", "https://gitcode.com/api/v5/repos/o/r/issues/8/comments", tok)  # 救不回

    text = generate_latest(reg).decode()
    assert _metric_value(text, "grape_pat_403_oauth_fallback_request_total",
                         outcome="failed") == 1

