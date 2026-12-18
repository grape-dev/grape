"""Issue #7402 回归测试：`POST /api/repos/create` 失败可归因、可分类、可安全重试。

缺陷：`create_repo` 抛异常或返回 err-dict 时统一折成
`HTTPException(502, "创建仓库失败: {e}")`——服务端没有任何 error 级日志（Loki 只剩
access log `status=502`），4xx/409/429/5xx/超时全折叠成同一个 502，调用方只能盲重试；
而建仓非幂等，盲重试会把「其实已建仓」变成二次提交。

覆盖（seam = `create_new_repo` 的返回值 / `HTTPException` / 上游调用次数 / ERROR 日志行）：
1. 结构化 ERROR 字段齐全（provider/owner/name/异常类型/upstream_status/attempt/duration_ms），
   上游原文经脱敏后入日志；共享映射的 WARNING 同样不得带凭据；
2. 4xx 同码透传、重名 409（422 只在命中「已存在」文本时归冲突）、401/403 权限、429、5xx、
   超时各自的 `error_code` 与 `retryable`；上游返回非仓信息 → 显式 502；
3. 429 与连接未建立至多 3 次调用（1+2），5xx、超时与响应期断连 1 次；
4. 同名预检命中 → 409 且建仓 0 次；预检自身失败 → 降级继续建仓。
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from src.domains.mgmt.routes import _vcs_error_map  # noqa: E402
from src.domains.mgmt.routes import repos as repos_mod  # noqa: E402
from src.domains.mgmt.user.repo_manager import (  # noqa: E402
    UpstreamAPIError,
    UpstreamTimeoutError,
)

NAME = "newrepo7402"
OWNER = ""
TOKEN = "tk_LEAKED_SECRET"
UPSTREAM_URL = f"https://gitcode.com/api/v5/user/repos?access_token={TOKEN}"


class _LogRecorder:
    """捕获 `repos` 模块日志（只关心本单新增的结构化 ERROR 行）。"""

    def __init__(self):
        self.lines = []

    def _record(self, level, message, args):
        try:
            self.lines.append((level, message % args if args else message))
        except Exception:  # noqa: BLE001 - 格式串异常也要留证据
            self.lines.append((level, str(message)))

    def error(self, message, *args, **kwargs):
        self._record("ERROR", message, args)

    def warning(self, message, *args, **kwargs):
        self._record("WARNING", message, args)

    def info(self, message, *args, **kwargs):
        self._record("INFO", message, args)

    def debug(self, message, *args, **kwargs):
        self._record("DEBUG", message, args)

    def by_prefix(self, prefix):
        return [line for _lvl, line in self.lines if line.startswith(prefix)]


class _Provider:
    """建仓端口替身：`create_repo` 按用例注入行为，`verify_token` 返回身份登录名。"""

    def __init__(self, create_fn, login="u7402"):
        self._create_fn = create_fn
        self._login = login

    def create_repo(self, **kwargs):
        return self._create_fn(**kwargs)

    def verify_token(self, api_token):
        return {"login": self._login}


class _RepoLookup:
    """`VcsApiClient` 替身：默认「同名仓库不存在」，按用例覆盖。"""

    info = {"error": "HTTP 404"}
    raise_on_lookup = None

    def __init__(self, *args, **kwargs):
        pass

    def get_repo_info(self, timeout=30):
        if self.raise_on_lookup is not None:
            raise self.raise_on_lookup
        return self.info


def _wire(monkeypatch, create_fn, *, precheck_info=None, lookup_error=None):
    """装配路由依赖，返回 (create 调用记录, sleep 记录, 日志记录器)。"""
    calls = []
    slept = []
    logger = _LogRecorder()

    def _create(**_kwargs):
        calls.append(_kwargs.get("name"))
        return create_fn()

    monkeypatch.setattr(repos_mod, "get_user_token_for",
                        lambda username, user_id=0, provider="": "tok-user")
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda provider="": _Provider(_create))
    monkeypatch.setattr(repos_mod, "_host_after_create_sleep",
                        lambda seconds: slept.append(seconds))
    monkeypatch.setattr(repos_mod, "_fetch_and_cache", lambda *a, **kw: [])
    monkeypatch.setattr(repos_mod, "log", logger)
    monkeypatch.setattr("src.domains.runtime.public.VcsApiClient", _RepoLookup)
    _RepoLookup.info = precheck_info or {"error": "HTTP 404"}
    _RepoLookup.raise_on_lookup = lookup_error
    return calls, slept, logger


def _call(provider="gitcode"):
    from src.domains.mgmt.routes.repos import CreateRepoBody, create_new_repo

    user = {"id": 1, "username": "u7402", "auth_type": "jwt"}
    body = CreateRepoBody(name=NAME, provider=provider, owner=OWNER)
    return create_new_repo(body, user)


# === 1. 归因日志：字段齐全 + 原文脱敏 ===


def test_upstream_5xx_logs_structured_error_and_maps_502(monkeypatch):
    def _boom():
        raise UpstreamAPIError("POST", UPSTREAM_URL, 500, '{"message":"internal error"}')

    calls, slept, logger = _wire(monkeypatch, _boom)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert exc_info.value.status_code == 502
    detail = exc_info.value.detail
    assert detail["code"] == 502
    assert detail["error_code"] == "UPSTREAM_REPO_CREATE_500"
    assert detail["retryable"] is True
    assert detail["upstream"]["status"] == 500

    assert len(calls) == 1, "5xx 可能已建仓，不得自动重试"
    assert slept == []

    lines = logger.by_prefix("repo_create_failed")
    assert len(lines) == 1, logger.lines
    line = lines[0]
    for field in ("provider=gitcode", f"name={NAME}", "owner=-", "exc=UpstreamAPIError",
                  "upstream_status=500", "attempt=1", "duration_ms="):
        assert field in line, f"ERROR 日志缺字段 {field}: {line}"
    assert TOKEN not in line, f"ERROR 日志泄露 access_token: {line}"


def test_upstream_message_is_redacted_before_logging(monkeypatch):
    def _boom():
        raise RuntimeError(f"GitCode API POST {UPSTREAM_URL} failed: token={TOKEN}")

    _, _, logger = _wire(monkeypatch, _boom)

    with pytest.raises(HTTPException):
        _call()

    line = logger.by_prefix("repo_create_failed")[0]
    assert TOKEN not in line, f"ERROR 日志泄露凭据: {line}"
    assert "access_token=" not in line, f"ERROR 日志泄露 query 凭据: {line}"


def test_shared_map_warning_does_not_leak_token(monkeypatch):
    """共享映射的 WARNING 把 detail 原样打印——脱敏必须在交给它之前完成。"""

    def _boom():
        raise UpstreamAPIError("POST", UPSTREAM_URL, 500, '{"message":"internal error"}')

    _wire(monkeypatch, _boom)
    map_logger = _LogRecorder()
    monkeypatch.setattr(_vcs_error_map, "log", map_logger)

    with pytest.raises(HTTPException):
        _call()

    lines = [line for _lvl, line in map_logger.lines]
    assert lines, "映射出口应留下 WARNING"
    for line in lines:
        assert TOKEN not in line, f"映射日志泄露 access_token: {line}"
        assert "access_token=" not in line, f"映射日志泄露 query 凭据: {line}"


# === 2. 分类语义 ===


def test_upstream_400_passes_through_with_readable_message(monkeypatch):
    def _boom():
        raise UpstreamAPIError("POST", UPSTREAM_URL, 400, '{"message":"name is invalid"}')

    calls, _, _ = _wire(monkeypatch, _boom)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert exc_info.value.status_code == 400
    detail = exc_info.value.detail
    assert detail["code"] == 400
    assert detail["error_code"] == "UPSTREAM_REPO_CREATE_400"
    assert detail["retryable"] is False
    assert detail["message"] == "name is invalid"
    assert len(calls) == 1, "4xx 盲重试无效"


def test_upstream_403_maps_to_permission_insufficient(monkeypatch):
    def _boom():
        raise UpstreamAPIError("POST", UPSTREAM_URL, 403, '{"message":"forbidden"}')

    _wire(monkeypatch, _boom)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["error_code"] == "TOKEN_PERMISSION_INSUFFICIENT"


def test_gitlab_err_dict_conflict_maps_409(monkeypatch):
    """GitLab 把上游异常吞成 err-dict，状态码只留在文本里——必须走同一映射出口。"""

    def _err_dict():
        return {"error": "上游拒绝建仓: GitLab API POST https://gitlab.com/api/v4/projects "
                         "failed (400): {\"message\":\"path has already been taken\"}"}

    calls, _, _ = _wire(monkeypatch, _err_dict)

    with pytest.raises(HTTPException) as exc_info:
        _call("gitlab")

    assert exc_info.value.status_code == 409
    detail = exc_info.value.detail
    assert detail["error_code"] == "REPO_ALREADY_EXISTS"
    assert detail["retryable"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("body, expected", [
    ('{"message":"path is invalid"}', 422),                      # 参数校验：同码透传
    ('{"message":"path has already been taken"}', 409),          # 重名：命中文本才归冲突
])
def test_upstream_422_conflict_requires_already_exists_text(monkeypatch, body, expected):
    """422 也承载参数/路径校验失败，不能无条件当成同名仓库。"""

    def _boom():
        raise UpstreamAPIError("POST", UPSTREAM_URL, 422, body)

    _wire(monkeypatch, _boom)

    with pytest.raises(HTTPException) as exc_info:
        _call("gitlab")

    assert exc_info.value.status_code == expected
    detail = exc_info.value.detail
    if expected == 409:
        assert detail["error_code"] == "REPO_ALREADY_EXISTS"
    else:
        assert detail["message"] == "path is invalid"


def test_timeout_maps_504_uncertain_without_retry(monkeypatch):
    def _timeout():
        raise UpstreamTimeoutError(
            "Cannot reach GitCode API: HTTPSConnectionPool: Read timed out. (read timeout=30)")

    calls, slept, _ = _wire(monkeypatch, _timeout)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert exc_info.value.status_code == 504
    detail = exc_info.value.detail
    assert detail["error_code"] == "UPSTREAM_REPO_CREATE_TIMEOUT_UNCERTAIN"
    assert detail["retryable"] is True
    assert "已建仓" in detail["retry_hint"]
    assert len(calls) == 1, "超时可能已受理，不得重试"
    assert slept == []


# === 3. 有界重试 ===


def test_rate_limited_retries_twice_then_returns_429(monkeypatch):
    def _limited():
        raise UpstreamAPIError("POST", UPSTREAM_URL, 429, '{"message":"rate limited"}',
                               headers={"Retry-After": "2"})

    calls, slept, logger = _wire(monkeypatch, _limited)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert len(calls) == 3, "1 次首试 + 2 次重试"
    assert slept == [2, 2], f"应按 Retry-After 等待，实际 {slept}"
    assert exc_info.value.status_code == 429
    assert exc_info.value.detail["error_code"] == "UPSTREAM_REPO_CREATE_429"
    assert exc_info.value.detail["retryable"] is True
    assert [line.split("attempt=")[1].split()[0]
            for line in logger.by_prefix("repo_create_failed")] == ["1", "2", "3"]


def test_connection_not_established_retries_with_fixed_backoff(monkeypatch):
    def _refused():
        raise RuntimeError(
            "Cannot reach GitCode API: HTTPConnectionPool(host='gitcode.com', port=443): "
            "Max retries exceeded (Caused by NewConnectionError('Failed to establish a new "
            "connection: [Errno 111] Connection refused'))")

    calls, slept, _ = _wire(monkeypatch, _refused)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert len(calls) == 3
    assert slept == [1, 3]
    assert exc_info.value.status_code == 502
    assert exc_info.value.detail["error_code"] == "UPSTREAM_REPO_CREATE"
    assert exc_info.value.detail["retryable"] is True


def test_response_phase_disconnect_does_not_retry(monkeypatch):
    """响应期断连时请求已到达上游：可能已建仓，重试会多建一个仓库。"""

    def _aborted():
        raise RuntimeError(
            "Cannot reach GitCode API: HTTPSConnectionPool(host='gitcode.com', port=443): "
            "Max retries exceeded (Caused by ProtocolError('Connection aborted.', "
            "RemoteDisconnected('Remote end closed connection without response')))")

    calls, slept, _ = _wire(monkeypatch, _aborted)

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert len(calls) == 1, "响应期断连可能已建仓，不得重试"
    assert slept == []
    assert exc_info.value.status_code == 502


def test_non_dict_create_response_is_explicit_failure(monkeypatch):
    """建仓返回非仓信息 = 上游契约破坏，必须显式失败，不得折算成空仓信息继续托管。"""

    calls, _, _ = _wire(monkeypatch, lambda: ["unexpected"])

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert exc_info.value.status_code == 502
    detail = exc_info.value.detail
    assert detail["error_code"] == "UPSTREAM_REPO_CREATE_INVALID_RESPONSE"
    assert len(calls) == 1, "认不出响应时不能盲重试"


# === 4. 建仓前同名预检 ===


def _created():
    return {"full_name": f"u7402/{NAME}", "owner": "u7402", "name": NAME}


def test_precheck_hit_returns_409_without_create_call(monkeypatch):
    def _must_not_create():
        raise AssertionError("预检命中时不得调用 create_repo")

    calls, _, _ = _wire(monkeypatch, _must_not_create,
                        precheck_info={"full_name": f"u7402/{NAME}"})

    with pytest.raises(HTTPException) as exc_info:
        _call()

    assert calls == [], "预检命中时 create 调用应为 0 次"
    assert exc_info.value.status_code == 409
    detail = exc_info.value.detail
    assert detail["error_code"] == "REPO_ALREADY_EXISTS"
    assert detail["retryable"] is False


@pytest.mark.parametrize("precheck", [
    {"lookup_error": RuntimeError("lookup boom")},   # 预检调用失败
    {"precheck_info": {}},                            # 查不出仓库身份（空载荷）
])
def test_precheck_failure_degrades_and_creates(monkeypatch, precheck):
    calls, _, _ = _wire(monkeypatch, _created, **precheck)

    result = _call()

    assert calls == [NAME], "预检查不出结果必须降级继续建仓"
    assert result["full_name"] == f"u7402/{NAME}"
    assert result["hosted"] is False


def test_precheck_lookup_failure_leaves_warning(monkeypatch):
    _, _, logger = _wire(monkeypatch, _created, lookup_error=RuntimeError("lookup boom"))

    _call()

    assert logger.by_prefix("repo_create precheck failed"), logger.lines