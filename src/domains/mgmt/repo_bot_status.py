"""仓库级 bot token 凭据状态（Issue #3589）。

git-credential 端点过去只检查「token 是否存在」，仓库 bot token 失效时仍返回
200 + 死凭据，调用方写操作静默 401。本模块提供三态凭据状态：

- ``ok``      : 最近一次验证通过（或从未失败且存在 token）
- ``invalid`` : 写操作 401 / 主动探测 401 写入的失效记忆
- ``unknown`` : 无 token，或探测无法判定（网络/5xx/限流）

失效记忆沿用 ``managed_repos.bot_token_status``（历史值 ``expired`` 归一为
``invalid``），故与既有健康巡检/TokenResolver 短路逻辑兼容。未命中失效记忆时
做一次低频只读探测（``/user``），结果按 TTL 缓存；探测非 401 失败做短退避。
"""
from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log
from src.domains.mgmt.user.credential_health import BOT_STATUS_INACTIVE

STATUS_OK = "ok"
STATUS_INVALID = "invalid"
STATUS_UNKNOWN = "unknown"

BOT_TOKEN_INVALID_ERROR_CODE = "BOT_TOKEN_INVALID"
# 重绑入口：仓库 bot token 与管理设置同页；账户类 token 仍走 /#account。
REBIND_URL = "/#settings"

# 失效记忆值域：库内既有 ``invalid``/``expired`` 与新写侧 ``denied`` 同属失效，
# 与凭据健康投影共用一份映射（单处定义见 credential_health.BOT_STATUS_INACTIVE）。
_INVALID_STORED = BOT_STATUS_INACTIVE

# 数值五源（QA F2）：TTL=300s 取 git-credential 端点 `expires_in` 刷新提示
# （`_CREDENTIAL_TTL=600s`）的 1/2——探测结果在该窗口内复用，单仓凭据换券
# QPS≤1/300s 不放大上游限流；失效窗口容忍 ≤300s（下一次换券即拦截）。BACKOFF=60s 取上游 429 Retry-After 典型值——非 401
# 失败（网络抖动/5xx）短退避防抖，不写失效记忆。两者 env 可覆盖；后续按探测命中率
# 实测（pending 决策清单）再调优。
_PROBE_TTL_SECONDS = float(os.environ.get("GRAPE_BOT_TOKEN_PROBE_TTL", "300"))
_PROBE_BACKOFF_SECONDS = float(os.environ.get("GRAPE_BOT_TOKEN_PROBE_BACKOFF", "60"))

_probe_cache: dict[str, dict] = {}
_probe_lock = threading.Lock()


def _stored_status(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.domains.mgmt.public import repo_bot_token_status_any
        return str(repo_bot_token_status_any(repo_key) or "").strip().lower()
    except Exception as e:
        log.debug(f"repo_bot_status: read status failed for {repo_key}: {e}")
        return ""


def _write_stored_status(repo_key: str, status: str) -> None:
    if not repo_key:
        return
    try:
        from src.domains.mgmt.public import set_repo_bot_token_status_any
        set_repo_bot_token_status_any(repo_key, status)
    except Exception as e:
        log.warning(f"repo_bot_status: write status failed for {repo_key}: {e}")


def is_invalid(repo_key: str) -> bool:
    """是否命中失效记忆（写操作 401 / 探测 401 / 历史 expired）。"""
    return _stored_status(repo_key) in _INVALID_STORED


def record_invalid(repo_key: str) -> None:
    """写入失效记忆（幂等；已 invalid 不重复写）。"""
    if not repo_key:
        return
    if _stored_status(repo_key) in _INVALID_STORED:
        return
    _write_stored_status(repo_key, STATUS_INVALID)
    _cache_put(repo_key, STATUS_INVALID, backoff=False)


def is_repo_bot_token(repo_key: str, token: str) -> bool:
    """请求所用 token 是否即该仓库 bot token（身份判定，不触发在线验证）。

    仅当命中时才允许写失效记忆——用户 token / 会话 token / 全局 token 的 401
    不得误标仓库 bot 凭据（Spec「仅写操作 401 拦截」且须区分哪个凭据失败）。
    """
    if not repo_key or not token:
        return False
    try:
        from src.kernel.repo_key import parse_repo_key
        _, owner, repo = parse_repo_key(repo_key)
        if not owner or not repo:
            return False
        from src.domains.mgmt.user.db import get_bot_token_by_repo
        return bool(get_bot_token_by_repo(owner, repo) == token)
    except Exception as e:
        log.debug(f"repo_bot_status: token identity check failed for {repo_key}: {e}")
        return False


def rebind_detail(message: str, *, error_code: str = BOT_TOKEN_INVALID_ERROR_CODE,
                  status: str = STATUS_INVALID, http_code: int = 401,
                  provider: str = "", has_bot_token: bool | None = None,
                  rebind_url: str = REBIND_URL, include_http_code: bool = True,
                  include_action: bool = True) -> dict:
    """统一构造「需要重新绑定凭据」响应载荷（4 处调用点共用，避免字段漂移）。"""
    detail = {
        "error_code": error_code,
        "bot_token_status": status,
        "rebind_url": rebind_url,
        "message": message,
    }
    if include_http_code:
        detail["code"] = http_code
    if include_action:
        detail["action"] = "rebind_required"
    if provider:
        detail["provider"] = provider
    if has_bot_token is not None:
        detail["has_bot_token"] = has_bot_token
    return detail


def record_valid(repo_key: str) -> None:
    """清除失效记忆（仅当当前为失效值，避免覆盖未知/异常状态）。"""
    if not repo_key:
        return
    if _stored_status(repo_key) in _INVALID_STORED:
        _write_stored_status(repo_key, "")


def public_status(repo_key: str, has_token: bool) -> str:
    """对外三态（ok / invalid / unknown），不触发探测。"""
    if is_invalid(repo_key):
        return STATUS_INVALID
    if not has_token:
        return STATUS_UNKNOWN
    return STATUS_OK


def _cache_put(repo_key: str, status: str, backoff: bool) -> None:
    now = time.time()
    with _probe_lock:
        _probe_cache[repo_key] = {
            "status": status,
            "ts": now,
            "backoff_until": now + _PROBE_BACKOFF_SECONDS if backoff else 0.0,
        }


def _cache_get(repo_key: str) -> str | None:
    now = time.time()
    with _probe_lock:
        ent = _probe_cache.get(repo_key)
        if not ent:
            return None
        if ent["status"] == STATUS_OK:
            if now - ent["ts"] <= _PROBE_TTL_SECONDS:
                return STATUS_OK
            _probe_cache.pop(repo_key, None)
            return None
        if ent["status"] == STATUS_UNKNOWN:
            if now < ent.get("backoff_until", 0.0):
                return STATUS_UNKNOWN
            _probe_cache.pop(repo_key, None)
            return None
    return None


def reset_probe_cache() -> None:
    with _probe_lock:
        _probe_cache.clear()


def _verify_token_live(provider: str, token: str) -> dict:
    """只读探测 seam（测试可替换）：调用平台 /user 校验 token。"""
    from src.domains.mgmt.vcs.factory import create_provider
    return create_provider(provider).verify_token(token)


def probe_bot_token(provider: str, token: str, repo_key: str) -> str:
    """主动探测仓库 bot token，返回并缓存 ok / invalid / unknown。

    - 命中失效记忆 → 直接 invalid（零成本，不探测）
    - TTL 内 ok / 退避内 unknown → 直接返回缓存
    - 401 → 写失效记忆 + invalid
    - 其他失败 → unknown + 短退避（不写失效记忆，避免网络抖动误杀）
    """
    if is_invalid(repo_key):
        return STATUS_INVALID
    cached = _cache_get(repo_key)
    if cached:
        return cached
    try:
        _verify_token_live(provider, token)
    except Exception as e:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        if extract_http_status_from_exc(e) == 401:
            record_invalid(repo_key)
            return STATUS_INVALID
        log.warning(f"repo_bot_status: probe non-401 for {repo_key}: {str(e)[:120]}")
        _cache_put(repo_key, STATUS_UNKNOWN, backoff=True)
        return STATUS_UNKNOWN
    record_valid(repo_key)
    _cache_put(repo_key, STATUS_OK, backoff=False)
    return STATUS_OK