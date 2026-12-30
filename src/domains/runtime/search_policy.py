"""Shared search guardrails: deadline, result cap and deadline-aware cursors.

Every keyword search primitive runs with:

- ``SEARCH_TIMEOUT_SECONDS`` (``<= 0`` disables): wall-clock deadline enforced by
  SQLite ``set_progress_handler`` / MySQL ``max_execution_time``. ``run_search``
  re-checks the deadline after the operation returns, so a late result still
  surfaces ``search_timeout`` instead of a partial 200 response.
- ``SEARCH_MAX_RESULTS``: upper bound for result sets and search page sizes.

A timed-out search raises :class:`SearchTimeoutError` carrying the wire error code
``search_timeout`` so HTTP callers can return a diagnostic instead of hanging.
"""
from __future__ import annotations

import math
import os
import threading
import time
from contextlib import contextmanager
from typing import Any

from src.kernel.config import log

SEARCH_ERROR_CODE = "search_timeout"
SEARCH_TRUNCATION_RESULTS = ("timeout", "result_cap")
SEARCH_TRUNCATION_METRIC = "grape_search_truncation_total"

_truncation_lock = threading.Lock()
_truncation_installs: list[dict] = []
# rationale: Issue #7793 requires the server threshold to stay below the client/gateway
# timeout so the request returns search_timeout instead of hanging (env overridable).
# Source: repo precedents at 5.0s — GRAPE_PROBE_TIMEOUT_S (upstream_repo.py:312),
# attach wait (issues.py:2312), security_rotation/contract.py:142, local_probe.py:7,
# db_lock_metrics.py:170; stays below gateway default DEFAULT_TIMEOUT_SEC=8.0
# (endpoint_guard.py:17-18). No production measurement; see docs/issue-7793/pending-values.md.
DEFAULT_SEARCH_TIMEOUT_SECONDS = 5.0
# requirement: SEARCH_MAX_RESULTS bounds result sets; 100 matches existing per-page max.
DEFAULT_SEARCH_MAX_RESULTS = 100
DEFAULT_GLOBAL_EVENT_LIMIT = 10

# SQLite progress handler step count (env overridable).
# <undecided: 需要 SQLite progress handler 粒度与额外 CPU 开销测量>
# See docs/issue-7793/pending-values.md.
_SQLITE_PROGRESS_STEPS = 1000
_ps_raw = os.environ.get("GRAPE_SEARCH_SQLITE_PROGRESS_STEPS")
if _ps_raw and str(_ps_raw).strip():
    try:
        _ps_val = int(float(_ps_raw))
    except (TypeError, ValueError, OverflowError):
        log.warning(f"GRAPE_SEARCH_SQLITE_PROGRESS_STEPS={_ps_raw!r} is not numeric, using 1000")
    else:
        if _ps_val < 1:
            log.warning(f"GRAPE_SEARCH_SQLITE_PROGRESS_STEPS={_ps_raw!r} < 1, using 1")
            _ps_val = 1
        _SQLITE_PROGRESS_STEPS = _ps_val

_MYSQL_TIMEOUT_ERRNOS = frozenset({1205, 1317, 3024})
_TIMEOUT_TEXT_MARKERS = (
    "maximum statement execution time exceeded",
    "query execution was interrupted",
    "lock wait timeout exceeded",
    "lock wait timeout; try restarting",
    "interrupted",
)

_local = threading.local()


class SearchTimeoutError(RuntimeError):
    """Search exceeded its server-side time budget (wire code: ``search_timeout``)."""

    code = SEARCH_ERROR_CODE

    def __init__(self, timeout_seconds: float | None = None, detail: str = ""):
        self.timeout_seconds = float(timeout_seconds if timeout_seconds is not None
                                     else search_timeout_seconds())
        self.detail = detail
        msg = f"{SEARCH_ERROR_CODE} after {self.timeout_seconds:g}s"
        if detail:
            msg = f"{msg} ({detail})"
        super().__init__(msg)


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        log.warning(f"search_policy: {name}={raw!r} is not numeric, using {default}")
        return float(default)
    if not math.isfinite(value):
        log.warning(f"search_policy: {name}={raw!r} is not finite, using {default}")
        return float(default)
    return value


def install_metrics(registry: Any) -> bool:
    with _truncation_lock:
        if any(inst["registry"] is registry for inst in _truncation_installs):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "truncation": Counter(
                    SEARCH_TRUNCATION_METRIC,
                    "Search truncation events by enum kind "
                    "(timeout/result_cap).",
                    ["kind"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _truncation_installs.append(_inst)
        return True


def observe_search_truncation(kind: str) -> str:
    k = (kind or "").strip().lower()
    if k not in SEARCH_TRUNCATION_RESULTS:
        k = SEARCH_TRUNCATION_RESULTS[-1]
    with _truncation_lock:
        for inst in _truncation_installs:
            inst["truncation"].labels(kind=k).inc()
    return k


def search_timeout_seconds() -> float:
    """Server-side timeout for one search request (``SEARCH_TIMEOUT_SECONDS``)."""
    value = _env_number("SEARCH_TIMEOUT_SECONDS", DEFAULT_SEARCH_TIMEOUT_SECONDS)
    if value <= 0:
        return 0.0
    return value


def search_timeout_ms() -> int:
    seconds = search_timeout_seconds()
    if seconds <= 0:
        return 0
    try:
        return max(1, int(round(seconds * 1000)))
    except (OverflowError, ValueError, TypeError):
        return max(1, int(round(DEFAULT_SEARCH_TIMEOUT_SECONDS * 1000)))


def search_max_results() -> int:
    """Upper bound for search result sets and page sizes (``SEARCH_MAX_RESULTS``)."""
    try:
        value = int(_env_number("SEARCH_MAX_RESULTS", DEFAULT_SEARCH_MAX_RESULTS))
    except (OverflowError, ValueError, TypeError):
        log.warning("search_policy: SEARCH_MAX_RESULTS overflow, using default")
        return DEFAULT_SEARCH_MAX_RESULTS
    return max(1, value)


def global_event_limit(max_results: int | None = None) -> int:
    """Global event search keeps its 10-row candidate window unless capped lower."""
    cap = search_max_results() if max_results is None else max(1, int(max_results))
    return min(DEFAULT_GLOBAL_EVENT_LIMIT, cap)


def mysql_backend() -> bool:
    """True when the active database backend is MySQL."""
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return bool(_is_mysql_backend())
    except ImportError:
        return False
    except Exception as exc:
        log.warning(f"search_policy: mysql_backend probe failed: {exc!r}")
        return False


def is_search_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (SearchTimeoutError, TimeoutError)):
        return True
    if getattr(exc, "code", None) == SEARCH_ERROR_CODE:
        return True
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and args[0] in _MYSQL_TIMEOUT_ERRNOS:
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _TIMEOUT_TEXT_MARKERS)


def _timeout_detail(exc: BaseException | None, scope: str | None) -> dict:
    timeout_s = getattr(exc, "timeout_seconds", None) if exc is not None else None
    hint = f"超过 {timeout_s:g}s" if isinstance(timeout_s, (int, float)) else "超过服务端时限"
    detail = {
        "code": getattr(exc, "code", None) or SEARCH_ERROR_CODE,
        "message": f"搜索超时（{hint}），请缩小关键字范围后重试",
        "timeout_seconds": timeout_s,
    }
    if scope:
        detail["scope"] = scope
    return detail


def search_timeout_detail(exc: BaseException, scope: str | None = None) -> dict | None:
    """HTTP detail for a search timeout, or None when ``exc`` is not a timeout.

    Remote providers wrap a downstream 504 as an HTTP status error; its JSON
    detail is forwarded so callers see the same ``search_timeout`` payload.
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status == 504:
        body = None
        try:
            body = response.json()
        except Exception:  # noqa: BLE001 - non-JSON upstream body
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        if isinstance(detail, dict) and detail.get("code") == SEARCH_ERROR_CODE:
            out = dict(detail)
            if scope and not out.get("scope"):
                out["scope"] = scope
            return out
        return _timeout_detail(None, scope)
    if isinstance(exc, SearchTimeoutError) or is_search_timeout_error(exc):
        return _timeout_detail(exc, scope)
    return None


def _sqlite_target(cursor):
    """Return the sqlite3 connection behind a cursor wrapper, else None.

    SQLite cursor proxies forward ``connection`` to their underlying sqlite
    cursor, so the public attribute resolves the real connection.
    """
    try:
        conn = cursor.connection
    except Exception:  # noqa: BLE001 - wrapper may not expose connection
        return None
    if conn is not None and callable(getattr(conn, "set_progress_handler", None)) \
            and callable(getattr(conn, "interrupt", None)):
        return conn
    return None


def _connection_identity(cursor) -> int:
    try:
        conn = cursor.connection
    except Exception:  # noqa: BLE001 - wrapper may not expose connection
        conn = None
    return id(conn) if conn is not None else id(cursor)


class SearchDeadline:
    """Deadline shared by one search operation and every cursor it opens."""

    def __init__(self, timeout_seconds: float):
        self.timeout_seconds = float(timeout_seconds or 0.0)
        self.expires_at = (time.monotonic() + self.timeout_seconds
                           if self.timeout_seconds > 0 else None)
        self._progress: dict[int, list] = {}
        self._mysql: dict[int, list] = {}

    def expired(self) -> bool:
        return self.expires_at is not None and time.monotonic() >= self.expires_at

    def _attach_sqlite(self, target) -> int:
        key = id(target)
        entry = self._progress.get(key)
        if entry is not None:
            entry[0] += 1
            return key
        handler = lambda: 1 if self.expired() else 0  # noqa: E731
        target.set_progress_handler(handler, _SQLITE_PROGRESS_STEPS)
        self._progress[key] = [1, target, handler]
        return key

    def _release_sqlite(self, key: int) -> None:
        entry = self._progress.get(key)
        if entry is None:
            return
        entry[0] -= 1
        if entry[0] > 0:
            return
        target = entry[1]
        try:
            target.set_progress_handler(None, 0)
        except Exception:  # noqa: BLE001 - connection may be closing
            pass
        self._progress.pop(key, None)

    def _attach_mysql(self, cursor) -> tuple[int, bool]:
        key = _connection_identity(cursor)
        entry = self._mysql.get(key)
        if entry is not None:
            entry[0] += 1
            entry[3] = cursor
            return key, False
        prev = None
        try:
            row = cursor.execute("SELECT @@SESSION.max_execution_time").fetchone()
            if row:
                prev = int(row[0])
        except Exception:  # noqa: BLE001 - older MySQL or wrapper without variable
            prev = None
        ms = self.timeout_ms()
        try:
            cursor.execute(f"SET SESSION MAX_EXECUTION_TIME={ms}")
        except Exception as exc:  # noqa: BLE001 - optimize hint still protects
            log.debug(f"search_policy: MySQL max_execution_time unavailable: {exc}")
            self._mysql[key] = [1, prev, False, cursor]
            return key, False
        self._mysql[key] = [1, prev, True, cursor]
        return key, True

    def _release_mysql(self, key: int) -> None:
        entry = self._mysql.get(key)
        if entry is None:
            return
        entry[0] -= 1
        if entry[0] > 0:
            return
        prev, configured, cursor = entry[1], entry[2], entry[3]
        self._mysql.pop(key, None)
        if configured:
            restore = 0 if prev is None else int(prev)
            try:
                cursor.execute(f"SET SESSION MAX_EXECUTION_TIME={restore}")
            except Exception:  # noqa: BLE001 - connection may be rebuilding/closed
                pass

    def timeout_ms(self) -> int:
        if self.expires_at is None:
            return 0
        remaining = max(0.0, self.expires_at - time.monotonic())
        return max(1, int(round(remaining * 1000)))

    @contextmanager
    def guard(self, cursor):
        if self.expires_at is None:
            yield
            return
        target = _sqlite_target(cursor)
        if target is not None:
            key = self._attach_sqlite(target)
            try:
                yield
            finally:
                self._release_sqlite(key)
            return
        if mysql_backend():
            key, _configured = self._attach_mysql(cursor)
            try:
                yield
            finally:
                self._release_mysql(key)
            return
        yield


def current_deadline() -> SearchDeadline | None:
    return getattr(_local, "deadline", None)


@contextmanager
def guard_search_cursor(cursor):
    """Attach the active search deadline to a cursor (no-op outside timed searches)."""
    deadline = current_deadline()
    if deadline is None:
        yield
        return
    with deadline.guard(cursor):
        yield


def run_search(fn, *, label: str = "search", timeout_s: float | None = None):
    """Run ``fn(deadline)`` under a wall-clock deadline; convert DB cancels to timeout."""
    timeout = search_timeout_seconds() if timeout_s is None else max(0.0, float(timeout_s))
    deadline = SearchDeadline(timeout)
    prev = getattr(_local, "deadline", None)
    _local.deadline = deadline
    try:
        value = fn(deadline)
    except BaseException as exc:
        if isinstance(exc, SearchTimeoutError):
            observe_search_truncation("timeout")
            raise
        if is_search_timeout_error(exc):
            observe_search_truncation("timeout")
            raise SearchTimeoutError(timeout, f"{label}: {exc}") from exc
        raise
    finally:
        _local.deadline = prev
    if deadline.expired():
        observe_search_truncation("timeout")
        raise SearchTimeoutError(timeout, label)
    return value