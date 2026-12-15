"""git-credential 端点的会话级凭据缓存（Issue #6331，reland #3504）。

CLI 每条 `grape git` 命令都会向 GET /api/repos/{owner}/{repo}/git-credential 换券；
服务端每次重新解析平台 token（解密 / OAuth 刷新 / 在线探活），解析慢时 CLI 等满
自身超时后回退 native git，同会话多条命令累计数分钟开销。本模块在解析路径前加
进程内缓存：

- TTL 缓存（``GIT_CREDENTIAL_CACHE_TTL_S``，0 = 关闭）；
- single-flight：同键并发只解析一次；等待有界（``GIT_CREDENTIAL_RESOLVE_TIMEOUT_S``），
  超时抛 502 快速回退，解析线程不取消，完成后回填缓存；
- 失败短缓存（``GIT_CREDENTIAL_FAILURE_TTL_S``）：失败结果不进正常缓存，窗口内
  快速失败、不重复解析；``refresh=true`` 旁路缓存强制重取；
- 结构化事件日志：``git_credential_cache_hit/_miss/_timeout/_failed/_invalidate``。

缓存键 = provider + repo_key + 请求身份（auth_type / agent_type / id / username /
session_key）：凭据只按「仓库 + 身份」隔离，绝不跨用户/跨会话复用。凭据值只在
进程内内存中出现，不落盘、不进日志。
"""
from __future__ import annotations

import contextvars
import os
import threading
import time
from collections import OrderedDict
from typing import Callable

from fastapi import HTTPException

from src.kernel.config import log

TTL_ENV = "GIT_CREDENTIAL_CACHE_TTL_S"
MAX_ENTRIES_ENV = "GIT_CREDENTIAL_CACHE_MAX"
RESOLVE_TIMEOUT_ENV = "GIT_CREDENTIAL_RESOLVE_TIMEOUT_S"
FAILURE_TTL_ENV = "GIT_CREDENTIAL_FAILURE_TTL_S"

# 默认值口径（来源 / 单位 / 边界，env 名见上一组常量）：
# · RESOLVE_TIMEOUT=3s：CLI 换券等满自身 30s 超时后回退 native git（#3504 实测），
#   服务端在 3s 就返回 502，让 CLI 在自身超时前拿到可用的快速回退信号，只占 CLI
#   预算的十分之一。单位秒；0 = 不设上界（一直等到解析完成）。
# · TTL=300s：与 repo_bot_status 的探活缓存 TTL（GRAPE_BOT_TOKEN_PROBE_TTL 默认
#   300s）同量级——同一仓库的凭据在探活窗口内复用，平台侧轮换传播到本缓存的延迟
#   容忍 ≤300s。单位秒；0 = 关闭缓存与 single-flight（逐请求解析）。
# · FAILURE_TTL：30s = 解析失败后的快速失败窗口（PR #3462 审查 CS4-22 定值）。
#   来源口径：CLI 单条 git 命令整条重试节奏在 10s 量级（#3504 实测），30s 覆盖
#   「一次失败 → 命令重试 → 换新会话」窗口，窗口内不再重复解析（防解析风暴）；
#   超窗后自愈重试。单位秒；0 = 失败不缓存。
# · MAX：4096 = 防御性容量上限（PR #3462 审查 CS4-22 定值），非业务语义。
#   来源口径：13 台 worker × 常用「仓库 × 身份」组合百量级 ≈ 数干条，4096 留量级余量；
#   条目只存进程内 token 字符串，单条 KB 级。单位条；0 = 不做容量裁剪。
#   超限先清扫已过期条目，再按 LRU 淘汰最旧条目。
TTL_DEFAULT_S = 300.0
MAX_ENTRIES_DEFAULT = 4096  # 防御性上限，非业务值（见上）
RESOLVE_TIMEOUT_DEFAULT_S = 3.0
FAILURE_TTL_DEFAULT_S = 30.0  # 快速失败窗口（见上），超窗后自愈重试

TIMEOUT_ERROR_CODE = "CREDENTIAL_RESOLVE_TIMEOUT"

# 请求身份字段（Spec：缓存键 = provider + repo_key + 请求身份）——凭据隔离的最小集，
# 缺任何一项都可能让两个身份落到同一条目（跨用户串用凭据）。
_IDENTITY_FIELDS = ("auth_type", "agent_type", "id", "username", "session_key")

# 进程级状态：entries（LRU）/failures/inflight 共用一把锁。epoch 由 reset() 递增：
# 在飞解析线程完成时按 epoch 失配丢弃写入——reset 之后才完成的旧结果不得再落缓存
# （测试逐用例复位后，上一用例的后台线程写进来就是跨用例污染）。
_lock = threading.Lock()
_entries: "OrderedDict[str, list]" = OrderedDict()  # key -> [value, expires_at, stored_at]
_failures: dict[str, list] = {}  # key -> [error, expires_at]
_inflight: dict[str, "_Flight"] = {}
_epoch = 0
_bad_env_warned: set[tuple[str, str]] = set()
_undecided_warned: set[str] = set()


def _warn_undecided(name: str, message: str) -> None:
    """未决默认值生效时告警一次，避免每次裁剪/失败都刷屏。"""
    if name in _undecided_warned:
        return
    _undecided_warned.add(name)
    log.warning(f"git_credential_cache: {message}")


class _Flight:
    """一次在飞解析：后台线程产出 value/error 后 set 事件，唤醒全部等待方。"""

    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value = None
        self.error: Exception | None = None


def _env_float(name: str, default: float | None) -> float | None:
    """逐次读 env（测试可逐用例 monkeypatch）；坏值回退默认并按 (name, raw) 告警一次。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        if (name, raw) not in _bad_env_warned:
            _bad_env_warned.add((name, raw))
            log.warning(f"git_credential_cache: invalid {name}={raw!r}, fallback {default}")
        return default


def _env_max_entries() -> int | None:
    raw = (os.environ.get(MAX_ENTRIES_ENV) or "").strip()
    if not raw:
        return MAX_ENTRIES_DEFAULT
    try:
        value = int(raw)
        return None if value <= 0 else value
    except ValueError:
        if (MAX_ENTRIES_ENV, raw) not in _bad_env_warned:
            _bad_env_warned.add((MAX_ENTRIES_ENV, raw))
            log.warning(f"git_credential_cache: invalid {MAX_ENTRIES_ENV}={raw!r}, "
                        f"fallback {MAX_ENTRIES_DEFAULT}")
        return MAX_ENTRIES_DEFAULT


def cache_key(provider: str, repo_key: str, user: dict) -> str:
    """缓存键：provider + repo_key + 请求身份（同仓同身份才复用）。"""
    ident = "|".join(str(user.get(_f) or "") for _f in _IDENTITY_FIELDS)
    return f"{provider}|{repo_key}|{ident}"


def resolve_credential(key: str, resolver: Callable[[], dict], *, refresh: bool = False,
                        provider: str = "", repo_key: str = "",
                        auth_type: str = "", agent_type: str = "") -> dict:
    """按 key 解析凭据响应：命中缓存直返；未命中 single-flight 解析并回填。

    resolver 在独立后台线程执行，本调用对解析的等待有界（默认 3s）：超时抛 502
    （CREDENTIAL_RESOLVE_TIMEOUT）快速回退，后台解析不取消、完成后回填缓存。
    resolver 抛出的异常在失败短缓存窗口内快速重抛，不进正常缓存。
    TTL<=0 时缓存整体关闭（含 single-flight），逐请求同步解析。
    """
    ctx = {"provider": provider, "repo_key": repo_key,
           "auth_type": auth_type, "agent_type": agent_type}
    ttl = _env_float(TTL_ENV, TTL_DEFAULT_S)
    if ttl <= 0:
        return resolver()

    now = time.monotonic()
    with _lock:
        if refresh:
            _drop_locked(key)
        failure = _failures.get(key)
        if failure is not None and failure[1] <= now:
            _failures.pop(key, None)
            failure = None
        entry = _entries.get(key)
        if entry is not None and entry[1] <= now:
            _entries.pop(key, None)
            entry = None
        flight = None
        spawn = False
        claim_epoch = _epoch
        if failure is None and entry is not None:
            _entries.move_to_end(key)
        elif failure is None and entry is None:
            flight = _inflight.get(key)
            if flight is None:
                flight = _Flight()
                _inflight[key] = flight
                spawn = True

    if failure is not None:
        log.debug("git_credential_cache_failed", extra={
            "event": "git_credential_cache_failed", **ctx,
            "reason": "failure_cache", "error_class": type(failure[0]).__name__,
        })
        raise _reraise(failure[0])
    if entry is not None:
        log.debug("git_credential_cache_hit", extra={
            "event": "git_credential_cache_hit", **ctx,
            "hit_kind": "ttl", "age_ms": round((now - entry[2]) * 1000),
        })
        return entry[0]
    if spawn:
        _spawn_resolver(key, flight, claim_epoch, resolver, ttl, ctx)

    timeout_s = _env_float(RESOLVE_TIMEOUT_ENV, RESOLVE_TIMEOUT_DEFAULT_S)
    signaled = flight.event.wait(None if timeout_s <= 0 else timeout_s)
    if not signaled:
        log.warning("git_credential_cache_timeout", extra={
            "event": "git_credential_cache_timeout", **ctx,
            "wait_timeout_s": timeout_s,
        })
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "error_code": TIMEOUT_ERROR_CODE,
            "stage": "resolve_wait",
            "message": (f"{(provider or 'git')} 凭据解析仍在进行（等待 {timeout_s:g}s 超时），"
                        "请稍后重试；后台解析完成后将回填缓存"),
            "retryable": True,
        })
    if flight.error is not None:
        raise _reraise(flight.error)
    log.debug("git_credential_cache_hit", extra={
        "event": "git_credential_cache_hit", **ctx, "hit_kind": "singleflight"})
    return flight.value


def invalidate(key: str, *, provider: str = "", repo_key: str = "",
               auth_type: str = "", agent_type: str = "", reason: str = "") -> None:
    """作废 key 的缓存条目（命中失效记忆等活闸时调用，防止陈旧好凭据继续外发）。

    只清 entries/failures：在飞解析不受影响——其产物由等待方直接消费，且逐请求
    实时判定的活闸（调用方职责）会在解析结果落缓存后继续拦截失效凭据。
    """
    with _lock:
        dropped = _drop_locked(key)
    if dropped:
        log.info("git_credential_cache_invalidate", extra={
            "event": "git_credential_cache_invalidate",
            "provider": provider, "repo_key": repo_key,
            "auth_type": auth_type, "agent_type": agent_type, "reason": reason,
        })


def reset() -> None:
    """清空全部进程级状态并作废在飞写入（测试逐用例复位用；生产不调用）。"""
    global _epoch
    with _lock:
        _entries.clear()
        _failures.clear()
        _inflight.clear()
        _epoch += 1


def _drop_locked(key: str) -> bool:
    """清除 key 的正常/失败条目；返回是否有条目被清除（无条目不刷 invalidate 噪音）。"""
    dropped = False
    if _entries.pop(key, None) is not None:
        dropped = True
    if _failures.pop(key, None) is not None:
        dropped = True
    return dropped


def _spawn_resolver(key: str, flight: "_Flight", claim_epoch: int,
                    resolver: Callable[[], dict], ttl: float, ctx: dict) -> None:
    """起后台线程跑解析（leader 与等待方一律有界等待，故无人同步持有解析时长）。

    解析链里存在按请求上下文取值的调用点（repo_key 前缀回退等 contextvar）；
    后台线程必须继承请求线程的 contextvars 快照，否则同一请求在两条线程里
    会解析出不同的 repo_key（凭据错发跨平台）。
    """
    request_ctx = contextvars.copy_context()

    def _run() -> None:
        t0 = time.monotonic()
        try:
            value = resolver()
        except Exception as exc:  # noqa: BLE001 - 失败必须回填/唤醒等待方
            _finish_failure(key, flight, claim_epoch, exc, t0, ctx)
            return
        _finish_success(key, flight, claim_epoch, value, ttl, t0, ctx)

    threading.Thread(target=request_ctx.run, args=(_run,),
                     daemon=True, name="git-cred-cache").start()


def _finish_success(key: str, flight: "_Flight", claim_epoch: int, value: dict,
                    ttl: float, t0: float, ctx: dict) -> None:
    now = time.monotonic()
    with _lock:
        if _epoch == claim_epoch:
            _entries[key] = [value, now + ttl, now]
            _bound_entries_locked(now)
            if _inflight.get(key) is flight:
                _inflight.pop(key, None)
    flight.value = value
    flight.event.set()
    log.info("git_credential_cache_miss", extra={
        "event": "git_credential_cache_miss", **ctx,
        "duration_ms": round((time.monotonic() - t0) * 1000),
    })


def _finish_failure(key: str, flight: "_Flight", claim_epoch: int,
                    exc: Exception, t0: float, ctx: dict) -> None:
    now = time.monotonic()
    failure_ttl = _env_float(FAILURE_TTL_ENV, FAILURE_TTL_DEFAULT_S)
    if failure_ttl is None:
        _warn_undecided(
            "failure_ttl",
            "failure TTL undecided, failure results are not cached (set "
            f"{FAILURE_TTL_ENV} to enable a failure window)")
    with _lock:
        if _epoch == claim_epoch:
            if failure_ttl is not None and failure_ttl > 0:
                _failures[key] = [exc, now + failure_ttl]
                _bound_failures_locked()
            if _inflight.get(key) is flight:
                _inflight.pop(key, None)
    flight.error = exc
    flight.event.set()
    log.warning("git_credential_cache_failed", extra={
        "event": "git_credential_cache_failed", **ctx,
        "duration_ms": round((time.monotonic() - t0) * 1000),
        "error_class": type(exc).__name__,
        "status_code": getattr(exc, "status_code", ""),
    })


def _bound_entries_locked(now: float) -> None:
    limit = _env_max_entries()
    if limit is None:  # 显式 0 = 关闭容量裁剪
        return
    # PR #3462 审查 CS4-22：超限时先清扫全部过期条目（不再等逐次读命中），
    # 再按 LRU 淘汰，避免「过期条目占坑 → 有效条目被提前淘汰」。
    for k in [k for k, e in _entries.items() if e[1] <= now]:
        _entries.pop(k, None)
    while len(_entries) > limit:
        _entries.popitem(last=False)


def _bound_failures_locked() -> None:
    limit = _env_max_entries()
    if limit is None:  # 显式 0 = 关闭容量裁剪
        return
    now = time.monotonic()
    for k in [k for k, f in _failures.items() if f[1] <= now]:
        _failures.pop(k, None)
    while len(_failures) > limit:
        _failures.pop(next(iter(_failures)))


def _reraise(exc: Exception) -> Exception:
    """重抛短缓存/在飞的异常；HTTPException 复制新实例，traceback 不跨线程累积。"""
    if isinstance(exc, HTTPException):
        return HTTPException(status_code=exc.status_code, detail=exc.detail,
                             headers=exc.headers)
    return exc
