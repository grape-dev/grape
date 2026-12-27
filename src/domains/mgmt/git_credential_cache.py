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

TTL_DEFAULT_S = 300.0
MAX_ENTRIES_DEFAULT = 4096
RESOLVE_TIMEOUT_DEFAULT_S = 3.0
FAILURE_TTL_DEFAULT_S = 30.0

TIMEOUT_ERROR_CODE = "CREDENTIAL_RESOLVE_TIMEOUT"

_IDENTITY_FIELDS = ("auth_type", "agent_type", "id", "username", "session_key")

_lock = threading.Lock()
_entries: "OrderedDict[str, list]" = OrderedDict()
_failures: dict[str, list] = {}
_inflight: dict[str, "_Flight"] = {}
_epoch = 0
_bad_env_warned: set[tuple[str, str]] = set()
_undecided_warned: set[str] = set()


def _warn_undecided(name: str, message: str) -> None:
    if name in _undecided_warned:
        return
    _undecided_warned.add(name)
    log.warning(f"git_credential_cache: {message}")


class _Flight:

    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value = None
        self.error: Exception | None = None


def _env_float(name: str, default: float | None) -> float | None:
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
    ident = "|".join(str(user.get(_f) or "") for _f in _IDENTITY_FIELDS)
    return f"{provider}|{repo_key}|{ident}"


def resolve_credential(key: str, resolver: Callable[[], dict], *, refresh: bool = False,
                        provider: str = "", repo_key: str = "",
                        auth_type: str = "", agent_type: str = "") -> dict:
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
    with _lock:
        dropped = _drop_locked(key)
    if dropped:
        log.info("git_credential_cache_invalidate", extra={
            "event": "git_credential_cache_invalidate",
            "provider": provider, "repo_key": repo_key,
            "auth_type": auth_type, "agent_type": agent_type, "reason": reason,
        })


def reset() -> None:
    global _epoch
    with _lock:
        _entries.clear()
        _failures.clear()
        _inflight.clear()
        _epoch += 1


def _drop_locked(key: str) -> bool:
    dropped = False
    if _entries.pop(key, None) is not None:
        dropped = True
    if _failures.pop(key, None) is not None:
        dropped = True
    return dropped


def _spawn_resolver(key: str, flight: "_Flight", claim_epoch: int,
                    resolver: Callable[[], dict], ttl: float, ctx: dict) -> None:
    request_ctx = contextvars.copy_context()

    def _run() -> None:
        t0 = time.monotonic()
        try:
            value = resolver()
        except Exception as exc:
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
    if limit is None:
        return
    for k in [k for k, e in _entries.items() if e[1] <= now]:
        _entries.pop(k, None)
    while len(_entries) > limit:
        _entries.popitem(last=False)


def _bound_failures_locked() -> None:
    limit = _env_max_entries()
    if limit is None:
        return
    now = time.monotonic()
    for k in [k for k, f in _failures.items() if f[1] <= now]:
        _failures.pop(k, None)
    while len(_failures) > limit:
        _failures.pop(next(iter(_failures)))


def _reraise(exc: Exception) -> Exception:
    if isinstance(exc, HTTPException):
        return HTTPException(status_code=exc.status_code, detail=exc.detail,
                             headers=exc.headers)
    return exc
