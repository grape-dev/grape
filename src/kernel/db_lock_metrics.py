from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import sys
import threading
import time
import traceback
import weakref
from typing import Any

_dbg = logging.getLogger(__name__)


_WAIT: Any = None
_HOLD: Any = None
_WAITERS: Any = None
_HOLDER: Any = None
_HOLDS: Any = None
_TIMEOUTS: Any = None
_WATCHDOG_HITS_METRIC: Any = None
_HOLD_MAX_HITS: Any = None
_COMPLETE_RETRIES: Any = None

HOLD_MAX_ENV = "DB_LOCK_HOLD_MAX_S"

_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)

_SLOW_WAIT_S = float(os.environ.get("DB_LOCK_SLOW_WAIT_S", "2.0") or 2.0)
_SLOW_HOLD_S = float(os.environ.get("DB_LOCK_SLOW_HOLD_S", "2.0") or 2.0)


def hold_max_s() -> float:
    return _env_float(HOLD_MAX_ENV, 5.0)


BG_ACQUIRE_TIMEOUT_ENV = "DB_LOCK_BG_ACQUIRE_TIMEOUT_S"
_BG_ACQUIRE_TIMEOUT_DEFAULT_S = 300.0
LEAK_AUTO_RESET_ENV = "DB_LOCK_LEAK_AUTO_RESET"
LEAK_CONFIRM_ENV = "DB_LOCK_LEAK_CONFIRM_S"
_LEAK_CONFIRM_DEFAULT_S = 30.0


def bg_acquire_timeout_s() -> float:
    return _env_float(BG_ACQUIRE_TIMEOUT_ENV, _BG_ACQUIRE_TIMEOUT_DEFAULT_S)


def leak_auto_reset_enabled() -> bool:
    raw = str(os.environ.get(LEAK_AUTO_RESET_ENV, "0") or "0").strip().lower()
    return raw in ("1", "true", "on", "yes")


def leak_confirm_s() -> float:
    return _env_float(LEAK_CONFIRM_ENV, _LEAK_CONFIRM_DEFAULT_S)


_BG_OWNER: contextvars.ContextVar = contextvars.ContextVar("db_lock_bg_owner", default=None)


@contextlib.contextmanager
def background_owner(job: str, slot: Any = 0):
    name = f"bg:{(str(job) or 'job').strip()[:40]}#{slot}"
    tok = _BG_OWNER.set(name)
    try:
        yield name
    finally:
        _BG_OWNER.reset(tok)


def owner_kind(owner: str) -> str:
    return "bg" if str(owner or "").startswith("bg:") else "fg"


ACQUIRE_TIMEOUT_ENV = "DB_LOCK_ACQUIRE_TIMEOUT_S"
_ACQUIRE_TIMEOUT_DEFAULT_S = 5.0

COMPLETE_RETRY_BUDGET_ENV = "DB_LOCK_COMPLETE_RETRY_BUDGET_S"
_COMPLETE_RETRY_BUDGET_DEFAULT_S = 30.0
_COMPLETE_RETRY_BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 16.0)
_COMPLETE_RETRY_MIN_REMAINING_S = 0.001
_COMPLETE_RETRY_BUDGET_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar(
    "db_lock_complete_retry_state", default=None)
TIMEOUT_LOG_DEDUP_ENV = "DB_LOCK_TIMEOUT_LOG_DEDUP_S"
_TIMEOUT_REPORTED: dict[str, float] = {}
_TIMEOUT_REPORTED_LOCK = threading.Lock()


def _env_float(name: str, default: float) -> float:
    try:
        raw = os.environ.get(name, "")
        return float(raw) if str(raw).strip() != "" else float(default)
    except (TypeError, ValueError):
        return float(default)


class LockAcquireTimeout(RuntimeError):

    def __init__(self, timeout: float, waited: float, holder: str = "-", owner: str = "-") -> None:
        self.timeout = float(timeout)
        self.waited = float(waited)
        self.holder = holder or "-"
        self.owner = owner or "-"
        super().__init__(
            f"db_lock acquire timed out after {self.timeout:.2f}s "
            f"(waited {self.waited:.2f}s, holder={self.holder}, waiter={self.owner})")


def _request_path() -> str:
    try:
        from src.kernel.config import path_var
        return path_var.get() or ""
    except Exception:
        return ""


_BUDGET_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar(
    "db_lock_budget_override", default=None)


def acquire_budget_s() -> float:
    override = _BUDGET_OVERRIDE.get()
    if override is not None:
        return max(0.0, float(override))
    budget = _env_float(ACQUIRE_TIMEOUT_ENV, _ACQUIRE_TIMEOUT_DEFAULT_S)
    if budget <= 0:
        return 0.0
    return budget if _request_path() else 0.0


@contextlib.contextmanager
def foreground_lock_budget(seconds: float | None = None):
    if seconds is None:
        yield acquire_budget_s()
        return
    budget = max(0.0, float(seconds))
    tok = _BUDGET_OVERRIDE.set(budget)
    try:
        yield budget
    finally:
        _BUDGET_OVERRIDE.reset(tok)


def _bg_budget_allowed(lock: "TrackedRLock") -> bool:
    if not lock._bound_in_request:
        return True
    if _BUDGET_OVERRIDE.get() is not None:
        return False
    if _env_float(ACQUIRE_TIMEOUT_ENV, _ACQUIRE_TIMEOUT_DEFAULT_S) <= 0:
        return False
    return True


def _complete_retry_state() -> dict | None:
    return _COMPLETE_RETRY_BUDGET_OVERRIDE.get()


def complete_retry_budget_s() -> float:
    state = _COMPLETE_RETRY_BUDGET_OVERRIDE.get()
    if not state:
        return 0.0
    return max(0.0, float(state.get("budget") or 0.0)
               - float(state.get("consumed") or 0.0))


def _complete_attempt_budget(state: dict | None, budget: float) -> float:
    if not state:
        return float(budget)
    rem = float(state.get("budget") or 0.0) - float(state.get("consumed") or 0.0)
    deadline = state.get("deadline")
    if deadline is not None:
        rem = min(rem, float(deadline) - time.monotonic())
    rem = min(float(budget), max(0.0, rem))
    return 0.0 if rem < _COMPLETE_RETRY_MIN_REMAINING_S else rem


@contextlib.contextmanager
def complete_lock_retry(seconds: float | None = None):
    budget = (_env_float(COMPLETE_RETRY_BUDGET_ENV, _COMPLETE_RETRY_BUDGET_DEFAULT_S)
              if seconds is None else max(0.0, float(seconds)))
    state = {
        "budget": budget,
        "consumed": 0.0,
        "deadline": time.monotonic() + budget + sum(_COMPLETE_RETRY_BACKOFF_S),
    }
    tok = _COMPLETE_RETRY_BUDGET_OVERRIDE.set(state if budget > 0 else None)
    try:
        yield budget
    finally:
        _COMPLETE_RETRY_BUDGET_OVERRIDE.reset(tok)

_STATE: dict[int, dict] = {}
_STATE_GUARD = threading.Lock()
_INSTANCES: "weakref.WeakSet[TrackedRLock]" = weakref.WeakSet()
_CHILD_CACHE: dict[str, tuple] = {}

_LAST_HOLD: dict | None = None
HOLD_MAX_LOG_DEDUP_ENV = "DB_LOCK_HOLD_MAX_LOG_DEDUP_S"
_HOLD_MAX_REPORTED: dict[str, float] = {}
_HOLD_MAX_REPORTED_LOCK = threading.Lock()
_STACK_LINE_MAX = 200
_STACK_FRAMES = 12


def _report_fork_under_lock() -> None:
    try:
        holders = [f"{v.get('owner')}#{v.get('rid')}" for v in _STATE.values()
                   if v.get("depth", 0) > 0]
    except Exception:
        return
    if not holders:
        return
    try:
        _log().error(
            "db_lock fork under lock: child inherited %d held entry(s) (%s); "
            "state reset but the underlying RLock is not rebuilt by fork reset "
            "(if DB_LOCK_LEAK_AUTO_RESET=1 the watchdog can rebuild it on "
            "owner_thread_dead); otherwise first db access may block forever",
            len(holders), ", ".join(holders),
            extra={"db_lock_fork_holders": len(holders)},
        )
    except Exception as _le:
        _dbg.debug("db_lock fork-under-lock log failed: %s", _le)


def reset_after_fork() -> None:
    global _STATE_GUARD, _CHILD_CACHE, _WATCHDOG_THREAD, _WATCHDOG_START_LOCK
    global _WATCHDOG_REPORTED_LOCK, _TIMEOUT_REPORTED_LOCK
    _report_fork_under_lock()
    _STATE.clear()
    _CHILD_CACHE = {}
    _STATE_GUARD = threading.Lock()
    _TIMEOUT_REPORTED.clear()
    _TIMEOUT_REPORTED_LOCK = threading.Lock()
    _WATCHDOG_REPORTED.clear()
    _WATCHDOG_REPORTED_LOCK = threading.Lock()
    _WATCHDOG_STOP.clear()
    _WATCHDOG_THREAD = None
    _WATCHDOG_START_LOCK = threading.Lock()
    global _LAST_HOLD, _HOLD_MAX_REPORTED, _HOLD_MAX_REPORTED_LOCK
    _LAST_HOLD = None
    _HOLD_MAX_REPORTED = {}
    _HOLD_MAX_REPORTED_LOCK = threading.Lock()


def _children(owner: str):
    ch = _CHILD_CACHE.get(owner)
    if ch is None:
        try:
            ch = (_HOLDER.labels(owner=owner), _HOLDS.labels(owner=owner))
        except Exception:
            return (None, None)
        if len(_CHILD_CACHE) > 2000:
            _CHILD_CACHE.clear()
        _CHILD_CACHE[owner] = ch
    return ch

_NUM_SEG_RE = re.compile(r"[0-9]{2,}")
_HEX_SEG_RE = re.compile(r"[0-9a-fA-F]{8,}")
_UUID_SEG_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _normalize_path(path: str) -> str:
    out = []
    for seg in path.split("/"):
        if seg and (_UUID_SEG_RE.fullmatch(seg) or _HEX_SEG_RE.fullmatch(seg)
                    or _NUM_SEG_RE.fullmatch(seg)):
            out.append("{id}")
        else:
            out.append(seg)
    return "/".join(out)


def install(registry: Any) -> None:
    global _WAIT, _HOLD, _WAITERS, _HOLDER, _HOLDS, _TIMEOUTS, _WATCHDOG_HITS_METRIC, _HOLD_MAX_HITS, _COMPLETE_RETRIES
    from prometheus_client import Counter, Gauge, Histogram

    try:
        _WAIT = Histogram(
            "grape_db_lock_wait_seconds",
            "db_lock acquisition wait time (all owners).",
            buckets=_BUCKETS,
            registry=registry,
        )
        _HOLD = Histogram(
            "grape_db_lock_hold_seconds",
            "db_lock hold time per acquisition (all owners).",
            buckets=_BUCKETS,
            registry=registry,
        )
        _WAITERS = Gauge(
            "grape_db_lock_waiters",
            "Threads currently blocked waiting for db_lock.",
            registry=registry,
        )
        _HOLDER = Gauge(
            "grape_db_lock_holder",
            "1 while db_lock is held by this owner, 0 after release.",
            ["owner"],
            registry=registry,
        )
        _HOLDS = Counter(
            "grape_db_lock_holds_total",
            "db_lock acquisitions by owner.",
            ["owner"],
            registry=registry,
        )
        _TIMEOUTS = Counter(
            "grape_db_lock_acquire_timeouts_total",
            "db_lock bounded acquisitions that ran out of budget (Issue #4295).",
            ["owner"],
            registry=registry,
        )
        _WATCHDOG_HITS_METRIC = Counter(
            "grape_db_lock_watchdog_events_total",
            "db_lock holders reported by the hold watchdog (Issue #4295).",
            ["owner"],
            registry=registry,
        )
        _HOLD_MAX_HITS = Counter(
            "grape_db_lock_hold_max_exceeded_total",
            "db_lock holds that exceeded DB_LOCK_HOLD_MAX_S (Issue #4366).",
            ["owner"],
            registry=registry,
        )
        _COMPLETE_RETRIES = Counter(
            "grape_db_lock_complete_retry_attempts_total",
            "db_lock acquire retry attempts on the tasks complete path (Issue #5439).",
            ["owner"],
            registry=registry,
        )
    except ValueError:
        return None
    _CHILD_CACHE.clear()


def _owner_key() -> str:
    try:
        from src.kernel.config import path_var
        p = path_var.get() or ""
    except Exception:
        p = ""
    if p:
        return _normalize_path(p)[:80]
    explicit = _BG_OWNER.get()
    if explicit:
        return str(explicit)[:80]
    try:
        name = threading.current_thread().name or "thread"
    except Exception:
        name = "thread"
    return ("bg:" + name)[:80]


def _request_id() -> str:
    try:
        from src.kernel.config import request_id_var
        return request_id_var.get() or "-"
    except Exception:
        return "-"


def _log():
    from src.kernel.config import log
    return log


def _current_holder_desc() -> str:
    with _STATE_GUARD:
        for st in _STATE.values():
            if st.get("depth", 0) > 0:
                return f"{st.get('owner')}#{st.get('rid')}"
    return "-"


def over_hold_budget(now: float | None = None) -> bool:
    limit = hold_max_s()
    if limit <= 0:
        return False
    now = time.perf_counter() if now is None else float(now)
    tid = threading.get_ident()
    with _STATE_GUARD:
        st = _STATE.get(tid)
        if not st or st.get("depth", 0) <= 0:
            return False
        return (now - float(st.get("since") or now)) >= limit


class TrackedRLock:

    __slots__ = ("_lock", "_bound_in_request", "_hold_tid", "_hold_depth",
                 "_hold_since", "_wait_since", "__weakref__")

    def __init__(self, bound_in_request: bool = False) -> None:
        self._lock = threading.RLock()
        self._bound_in_request = bool(bound_in_request)
        self._hold_tid: int | None = None
        self._hold_depth = 0
        self._hold_since = 0.0
        self._wait_since: dict[int, float] = {}
        with _STATE_GUARD:
            _INSTANCES.add(self)


    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        t0 = time.perf_counter()
        tid = threading.get_ident()
        holder_before = _current_holder_desc()
        bounded = bool(timeout is None or timeout < 0)
        budget = (acquire_budget_s()
                  if (bounded and blocking and self._bound_in_request) else 0.0)
        state = _complete_retry_state() if budget > 0 else None
        if state is not None and float(state.get("budget") or 0.0) <= 0:
            state = None
        attempt = 0
        lock_waited = 0.0
        if _WAITERS is not None:
            _WAITERS.inc()
        with _STATE_GUARD:
            self._wait_since[tid] = t0
        try:
            if budget > 0 and state is not None:
                _t_attempt = time.perf_counter()
                ok = self._lock.acquire(blocking, _complete_attempt_budget(state, budget))
                _waited_now = time.perf_counter() - _t_attempt
                lock_waited += _waited_now
                state["consumed"] = float(state.get("consumed") or 0.0) + _waited_now
                while (not ok
                       and attempt < len(_COMPLETE_RETRY_BACKOFF_S)
                       and _complete_attempt_budget(state, budget) > 0):
                    delay = _COMPLETE_RETRY_BACKOFF_S[attempt]
                    attempt += 1
                    self._on_retry(attempt, delay, time.perf_counter() - t0,
                                   holder_before)
                    time.sleep(delay)
                    _t_attempt = time.perf_counter()
                    ok = self._lock.acquire(blocking, _complete_attempt_budget(state, budget))
                    _waited_now = time.perf_counter() - _t_attempt
                    lock_waited += _waited_now
                    state["consumed"] = float(state.get("consumed") or 0.0) + _waited_now
            elif budget > 0:
                _t_attempt = time.perf_counter()
                ok = self._lock.acquire(blocking, budget)
                lock_waited += time.perf_counter() - _t_attempt
            elif bounded:
                bg_timeout = (bg_acquire_timeout_s()
                              if (blocking and _bg_budget_allowed(self)) else 0.0)
                if bg_timeout > 0:
                    _t_attempt = time.perf_counter()
                    ok = self._lock.acquire(blocking, bg_timeout)
                    lock_waited += time.perf_counter() - _t_attempt
                    if not ok:
                        self._on_bg_timeout(bg_timeout, lock_waited, holder_before)
                else:
                    ok = self._lock.acquire(blocking)
            else:
                ok = self._lock.acquire(blocking, timeout)
        finally:
            with _STATE_GUARD:
                self._wait_since.pop(tid, None)
            if _WAITERS is not None:
                _WAITERS.dec()
        waited = time.perf_counter() - t0
        if ok:
            try:
                self._on_acquired(waited, holder_before)
            except Exception:
                try:
                    self._lock.release()
                except Exception:
                    pass
                raise
            with _STATE_GUARD:
                if self._hold_depth == 0:
                    self._hold_tid = tid
                    self._hold_since = time.perf_counter()
                self._hold_depth += 1
        elif budget > 0:
            self._on_budget_exhausted(budget, waited, holder_before,
                                      retries=attempt)
        return ok

    def release(self) -> None:
        held = self._on_release_pre()
        self._lock.release()
        with _STATE_GUARD:
            if self._hold_depth > 0:
                self._hold_depth -= 1
                if self._hold_depth == 0:
                    self._hold_tid = None
                    self._hold_since = 0.0
        if held is not None:
            self._on_release_post(held)

    def __enter__(self) -> "TrackedRLock":
        if self.acquire() is False:
            raise LockAcquireTimeout(0.0, 0.0, "-", _owner_key())
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    def _is_owned(self) -> bool:
        return self._lock._is_owned()


    def _on_acquired(self, waited: float, holder_before: str = "-") -> None:
        tid = threading.get_ident()
        first = False
        with _STATE_GUARD:
            st = _STATE.get(tid)
            if st is None:
                st = {"owner": _owner_key(), "rid": _request_id(), "tid": tid,
                      "since": time.perf_counter(), "depth": 0}
                _STATE[tid] = st
            st["depth"] += 1
            first = st["depth"] == 1
        if waited >= _SLOW_WAIT_S:
            try:
                _log().warning(
                    "db_lock slow wait: waited=%.2fs waiter=%s holder=%s",
                    waited, f"{st['owner']}#{st['rid']}", holder_before,
                    extra={"db_lock_waited_s": round(waited, 3),
                           "db_lock_holder": holder_before},
                )
            except Exception as _le:
                _dbg.debug("db_lock slow-wait log failed: %s", _le)
        if first:
            if _WAIT is not None:
                try:
                    _WAIT.observe(waited)
                except Exception as _me:
                    _dbg.debug("db_lock wait metric failed: %s", _me)
            if _HOLDER is not None:
                try:
                    _hc, _kc = _children(st["owner"])
                    if _hc is not None:
                        _hc.set(1)
                    if _kc is not None:
                        _kc.inc()
                except Exception as _me:
                    _dbg.debug("db_lock holder metric failed: %s", _me)

    def _on_retry(self, attempt: int, delay: float, waited: float,
                  holder_before: str) -> None:
        owner = _owner_key()
        if _COMPLETE_RETRIES is not None:
            try:
                _COMPLETE_RETRIES.labels(owner=owner).inc()
            except Exception as _me:
                _dbg.debug("db_lock complete retry metric failed: %s", _me)
        _dbg.info(
            "db_lock acquire retry: attempt=%s delay=%.1fs waited=%.2fs "
            "waiter=%s holder=%s",
            attempt, delay, waited, f"{owner}#{_request_id()}", holder_before)

    def _on_budget_exhausted(self, budget: float, waited: float, holder_before: str,
                             retries: int = 0) -> None:
        owner = _owner_key()
        if _TIMEOUTS is not None:
            try:
                _TIMEOUTS.labels(owner=owner).inc()
            except Exception as _me:
                _dbg.debug("db_lock timeout metric failed: %s", _me)
        if _WAIT is not None:
            try:
                _WAIT.observe(waited)
            except Exception as _me:
                _dbg.debug("db_lock wait metric failed: %s", _me)
        now = time.perf_counter()
        dedup_s = _env_float(TIMEOUT_LOG_DEDUP_ENV, 60.0)
        with _TIMEOUT_REPORTED_LOCK:
            last = _TIMEOUT_REPORTED.get(owner)
            emit = dedup_s <= 0 or last is None or (now - last) >= dedup_s
            if emit:
                _TIMEOUT_REPORTED[owner] = now
            stale = [k for k, ts in _TIMEOUT_REPORTED.items() if (now - ts) >= max(dedup_s, 60.0)]
            for key in stale:
                _TIMEOUT_REPORTED.pop(key, None)
        if emit:
            try:
                _log().error(
                    "db_lock acquire timeout: budget=%.2fs waited=%.2fs retries=%d "
                    "waiter=%s holder=%s",
                    budget, waited, retries, f"{owner}#{_request_id()}", holder_before,
                    extra={"db_lock_waited_s": round(waited, 3),
                           "db_lock_holder": holder_before,
                           "db_lock_budget_s": round(budget, 3),
                           "db_lock_retries": int(retries)},
                )
            except Exception as _le:
                _dbg.debug("db_lock timeout log failed: %s", _le)
        else:
            _dbg.debug("db_lock acquire timeout suppressed for owner=%s (dedup %.1fs)",
                       owner, dedup_s)
        raise LockAcquireTimeout(budget, waited, holder_before, owner)

    def _on_bg_timeout(self, timeout: float, waited: float, holder_before: str) -> None:
        owner = _owner_key()
        if _TIMEOUTS is not None:
            try:
                _TIMEOUTS.labels(owner=owner).inc()
            except Exception as _me:
                _dbg.debug("db_lock bg timeout metric failed: %s", _me)
        try:
            _log().error(
                "db_lock background acquire timeout: timeout=%.2fs waited=%.2fs "
                "waiter=%s holder=%s (bounded wait; lock may be leaked)",
                timeout, waited, f"{owner}#{_request_id()}", holder_before,
                extra={"db_lock_waited_s": round(waited, 3),
                       "db_lock_holder": holder_before,
                       "db_lock_bg_timeout_s": round(timeout, 3)},
            )
        except Exception as _le:
            _dbg.debug("db_lock bg timeout log failed: %s", _le)
        raise LockAcquireTimeout(timeout, waited, holder_before, owner)

    def _on_release_pre(self):
        tid = threading.get_ident()
        with _STATE_GUARD:
            st = _STATE.get(tid)
            if st is None:
                return None
            st["depth"] -= 1
            if st["depth"] > 0:
                return None
            _STATE.pop(tid, None)
            return (time.perf_counter() - st["since"], st)

    def _on_release_post(self, held_payload) -> None:
        global _LAST_HOLD
        held, st = held_payload
        with _STATE_GUARD:
            _LAST_HOLD = {"owner": st.get("owner") or "-", "rid": st.get("rid") or "-",
                          "held_s": round(held, 3),
                          "owner_kind": owner_kind(st.get("owner") or ""),
                          "current": False}
        if _HOLD is not None:
            _HOLD.observe(held)
        if _HOLDER is not None:
            try:
                _hc, _kc = _children(st["owner"])
                if _hc is not None:
                    _hc.set(0)
            except Exception as _me:
                _dbg.debug("db_lock holder metric failed: %s", _me)
        if held >= _SLOW_HOLD_S:
            try:
                _log().warning(
                    "db_lock slow hold: held=%.2fs owner=%s",
                    held, f"{st['owner']}#{st['rid']}",
                    extra={"db_lock_held_s": round(held, 3),
                           "db_lock_owner": st["owner"]},
                )
            except Exception as _le:
                _dbg.debug("db_lock slow-hold log failed: %s", _le)
        limit = hold_max_s()
        if limit > 0 and held >= limit:
            if _HOLD_MAX_HITS is not None:
                try:
                    _HOLD_MAX_HITS.labels(owner=st["owner"]).inc()
                except Exception as _me:
                    _dbg.debug("db_lock hold-max metric failed: %s", _me)
            now = time.perf_counter()
            dedup_s = _env_float(HOLD_MAX_LOG_DEDUP_ENV, 60.0)
            with _HOLD_MAX_REPORTED_LOCK:
                last = _HOLD_MAX_REPORTED.get(st["owner"])
                sample = dedup_s <= 0 or last is None or (now - last) >= dedup_s
                if sample:
                    _HOLD_MAX_REPORTED[st["owner"]] = now
                stale = [k for k, ts in _HOLD_MAX_REPORTED.items()
                         if (now - ts) >= max(dedup_s, 60.0)]
                for key in stale:
                    _HOLD_MAX_REPORTED.pop(key, None)
            stack = _sampled_holder_stack(st.get("tid")) if sample else []
            try:
                _log().error(
                    "db_lock hold max exceeded: held=%.2fs limit=%.2fs owner=%s "
                    "owner_kind=%s (degraded, not killed; idempotent appends may bypass lock)"
                    "%s",
                    held, limit, f"{st['owner']}#{st['rid']}", owner_kind(st["owner"]),
                    ("\nholder_stack=\n" + "\n".join(stack)) if stack else "",
                    extra={"db_lock_held_s": round(held, 3),
                           "db_lock_hold_max_s": round(limit, 3),
                           "db_lock_owner": st["owner"],
                           "db_lock_owner_kind": owner_kind(st["owner"]),
                           "db_lock_degraded": True,
                           "db_lock_stack_sampled": bool(stack),
                           "db_lock_holder_stack": stack},
                )
            except Exception as _le:
                _dbg.debug("db_lock hold-max log failed: %s", _le)


def snapshot() -> list[dict]:
    with _STATE_GUARD:
        return [dict(v) for v in _STATE.values() if v.get("depth", 0) > 0]


@contextlib.contextmanager
def segmented_hold(lock, *, job: str, segment: int, budget_s: float | None = None):
    with background_owner(job, segment):
        with lock:
            yield segment


def run_in_segments(lock, items, handler, *, job: str,
                    segment_size: int = 200) -> int:
    size = max(1, int(segment_size))
    batches = 0
    count = 0
    batch: list = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            batches += 1
            with segmented_hold(lock, job=job, segment=batches):
                handler(batch)
            count += len(batch)
            batch = []
    if batch:
        batches += 1
        with segmented_hold(lock, job=job, segment=batches):
            handler(batch)
        count += len(batch)
    return count


WATCHDOG_HOLD_ENV = "DB_LOCK_WATCHDOG_HOLD_S"
WATCHDOG_PERIOD_ENV = "DB_LOCK_WATCHDOG_S"
WATCHDOG_DEDUP_ENV = "DB_LOCK_WATCHDOG_DEDUP_S"
_WATCHDOG_STACK_FRAMES = 15


_SAMPLE_SINKS: list = []


def register_sample_sink(fn) -> None:
    if fn not in _SAMPLE_SINKS:
        _SAMPLE_SINKS.append(fn)


def clear_sample_sinks() -> None:
    _SAMPLE_SINKS.clear()


def _sample_service() -> str:
    return (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower() or "mgmt"


def _emit_hold_sample(owner: str, rid: str, held: float, depth: int) -> None:
    if not _SAMPLE_SINKS:
        return
    from datetime import datetime, timezone
    sample = {
        "owner": str(owner or "-"),
        "rid": str(rid or "-"),
        "held_s": round(float(held), 3),
        "depth": int(depth or 1),
        "service": _sample_service(),
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    for fn in list(_SAMPLE_SINKS):
        try:
            fn(sample)
        except Exception as _se:
            _dbg.debug("db_lock hold sample sink failed: %s", _se)


_WATCHDOG_THREAD: threading.Thread | None = None
_WATCHDOG_STOP = threading.Event()
_WATCHDOG_START_LOCK = threading.Lock()
_WATCHDOG_REPORTED: dict[str, float] = {}
_WATCHDOG_REPORTED_LOCK = threading.Lock()


def watchdog_hold_s() -> float:
    return _env_float(WATCHDOG_HOLD_ENV, 5.0)


def watchdog_period_s() -> float:
    return _env_float(WATCHDOG_PERIOD_ENV, 1.0)


def watchdog_dedup_s() -> float:
    return _env_float(WATCHDOG_DEDUP_ENV, 60.0)


def _truncate_stack(stack: list[str], *, frames: int = _STACK_FRAMES,
                    line_max: int = _STACK_LINE_MAX) -> list[str]:
    out = []
    for line in (stack or [])[-frames:]:
        text = str(line).rstrip("\n")
        out.append(text[:line_max] + ("…" if len(text) > line_max else ""))
    return out


def _sampled_holder_stack(tid: Any) -> list[str]:
    return _truncate_stack(_holder_stack(tid, limit=_STACK_FRAMES))


def last_hold_snapshot() -> dict | None:
    now = time.perf_counter()
    with _STATE_GUARD:
        held = [dict(v) for v in _STATE.values() if v.get("depth", 0) > 0]
        if held:
            st = max(held, key=lambda v: now - float(v.get("since") or now))
            return {"owner": st.get("owner") or "-", "rid": st.get("rid") or "-",
                    "held_s": round(now - float(st.get("since") or now), 3),
                    "owner_kind": owner_kind(st.get("owner") or ""), "current": True}
        if _LAST_HOLD:
            return dict(_LAST_HOLD)
    return None


def _holder_stack(tid: Any, limit: int = _WATCHDOG_STACK_FRAMES) -> list[str]:
    try:
        frame = sys._current_frames().get(int(tid))
    except Exception:
        frame = None
    if frame is None:
        return ["<holder-frame-unavailable>"]
    try:
        return [ln.rstrip("\n") for ln in traceback.format_stack(frame)[-limit:]]
    except Exception as _e:
        return [f"<stack-dump-failed: {_e}>"]


def leaked_lock_snapshot(now: float | None = None) -> list[dict]:
    now = time.perf_counter() if now is None else float(now)
    alive = {t.ident for t in threading.enumerate() if t.ident is not None}
    confirm_s = leak_confirm_s()
    out: list[dict] = []
    with _STATE_GUARD:
        insts = list(_INSTANCES)
    for inst in insts:
        with _STATE_GUARD:
            depth = inst._hold_depth
            tid = inst._hold_tid
            since = inst._hold_since
            wait_since = inst._wait_since.get(tid) if tid is not None else None
        if depth <= 0 or tid is None:
            continue
        held = now - float(since or now)
        if tid not in alive:
            out.append({"lock": inst, "tid": tid, "held_s": round(held, 3),
                        "reason": "owner_thread_dead"})
        elif wait_since is not None and (now - float(wait_since)) >= confirm_s:
            out.append({"lock": inst, "tid": tid, "held_s": round(held, 3),
                        "reason": "owner_waiting_same_lock"})
    return out


def _reset_leaked_lock(inst: "TrackedRLock", info: dict) -> None:
    reason = info.get("reason")
    tid = info.get("tid")
    if reason != "owner_thread_dead":
        try:
            _log().error(
                "db_lock watchdog: leaked-state anomaly NOT rebuilt (reason=%s owner_tid=%s "
                "held=%.2fs); live owner must release via normal path",
                reason, tid, float(info.get("held_s") or 0.0),
                extra={"db_lock_leak_not_rebuilt": True, "db_lock_leak_reason": reason,
                       "db_lock_holder_tid": tid},
            )
        except Exception as _le:
            _dbg.debug("db_lock leak anomaly log failed: %s", _le)
        return
    with _STATE_GUARD:
        held_depth = int(inst._hold_depth or 0)
        inst._lock = threading.RLock()
        inst._hold_tid = None
        inst._hold_depth = 0
        inst._hold_since = 0.0
        inst._wait_since.clear()
        if tid is not None and held_depth > 0:
            st = _STATE.get(tid)
            if st is not None:
                depth = int(st.get("depth") or 0) - held_depth
                if depth <= 0:
                    _STATE.pop(tid, None)
                else:
                    st["depth"] = depth
    try:
        _log().error(
            "db_lock watchdog: leaked lock reset (reason=%s owner_tid=%s held=%.2fs); "
            "underlying RLock rebuilt for subsequent acquires only; threads already "
            "waiting on the old lock stay on it until their own timeout",
            reason, tid, float(info.get("held_s") or 0.0),
            extra={"db_lock_leak_reset": True, "db_lock_leak_reason": reason,
                   "db_lock_holder_tid": tid},
        )
    except Exception as _le:
        _dbg.debug("db_lock leak reset log failed: %s", _le)


def watchdog_scan(now: float | None = None) -> list[dict]:
    hold_s = watchdog_hold_s()
    dedup_s = watchdog_dedup_s()
    now = time.perf_counter() if now is None else float(now)
    if leak_auto_reset_enabled():
        try:
            for _info in leaked_lock_snapshot(now):
                _reset_leaked_lock(_info["lock"], _info)
        except Exception as _e:
            _dbg.debug("db_lock leak scan failed: %s", _e)
    if hold_s <= 0:
        return []
    hits: list[dict] = []
    for st in snapshot():
        held = now - float(st.get("since") or now)
        if held < hold_s:
            continue
        owner = str(st.get("owner") or "-")
        with _WATCHDOG_REPORTED_LOCK:
            last = _WATCHDOG_REPORTED.get(owner)
            if last is not None and (now - last) < dedup_s:
                continue
            _WATCHDOG_REPORTED[owner] = now
        stack = _holder_stack(st.get("tid"))
        hit = {"owner": owner, "rid": st.get("rid") or "-", "held_s": round(held, 3),
               "depth": st.get("depth", 1), "tid": st.get("tid"), "stack": stack}
        hits.append(hit)
        _emit_hold_sample(owner, st.get("rid") or "-", held, st.get("depth", 1))
        if _WATCHDOG_HITS_METRIC is not None:
            try:
                _WATCHDOG_HITS_METRIC.labels(owner=owner).inc()
            except Exception as _me:
                _dbg.debug("db_lock watchdog metric failed: %s", _me)
        try:
            _log().error(
                "db_lock watchdog: held=%.2fs owner=%s#%s depth=%s holder_stack=\n%s",
                held, owner, st.get("rid") or "-", st.get("depth", 1), "\n".join(stack),
                extra={"db_lock_held_s": round(held, 3), "db_lock_owner": owner,
                       "db_lock_holder_tid": st.get("tid")},
            )
        except Exception as _le:
            _dbg.debug("db_lock watchdog log failed: %s", _le)
    with _WATCHDOG_REPORTED_LOCK:
        stale = [k for k, ts in _WATCHDOG_REPORTED.items() if (now - ts) >= max(dedup_s, 60.0)]
        for key in stale:
            _WATCHDOG_REPORTED.pop(key, None)
    return hits


def _watchdog_loop() -> None:
    while not _WATCHDOG_STOP.is_set():
        period = watchdog_period_s()
        if period <= 0:
            return
        try:
            watchdog_scan()
        except Exception as _e:
            _dbg.debug("db_lock watchdog scan failed: %s", _e)
        _WATCHDOG_STOP.wait(period)


def watchdog_running() -> bool:
    t = _WATCHDOG_THREAD
    return bool(t is not None and t.is_alive())


def start_watchdog() -> bool:
    global _WATCHDOG_THREAD
    if watchdog_period_s() <= 0:
        return False
    if watchdog_hold_s() <= 0 and not leak_auto_reset_enabled():
        return False
    with _WATCHDOG_START_LOCK:
        if watchdog_running():
            return False
        _WATCHDOG_STOP.clear()
        t = threading.Thread(target=_watchdog_loop, name="db_lock_watchdog", daemon=True)
        _WATCHDOG_THREAD = t
        t.start()
        return True


def stop_watchdog(timeout: float = 2.0) -> None:
    global _WATCHDOG_THREAD
    _WATCHDOG_STOP.set()
    t = _WATCHDOG_THREAD
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    with _WATCHDOG_START_LOCK:
        if _WATCHDOG_THREAD is t:
            _WATCHDOG_THREAD = None


def _after_fork_in_child() -> None:
    try:
        reset_after_fork()
        start_watchdog()
    except Exception:
        _dbg.debug("db_lock watchdog restart after fork failed", exc_info=True)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
