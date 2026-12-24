from __future__ import annotations

import atexit
import contextlib
import json
import os
import signal
import sys
import threading
import time
import traceback
import uuid
from typing import Any

_BOOT_ID = uuid.uuid4().hex[:12]
_LOCK = threading.Lock()
_SERVICE = "grape"
_STARTED_AT = time.time()
_LAST_REQUEST: dict | None = None

_REASON_PRIORITY = {
    "signal:sigterm": 40,
    "signal:sigint": 41,
    "uncaught_exception": 30,
    "lifespan_shutdown": 20,
    "atexit": 10,
}
_EMITTED_REASONS: set[str] = set()
_CURRENT_EXIT: dict | None = None
_HOOKS_INSTALLED = False
_PREV_HANDLERS: dict[int, Any] = {}
_PREV_EXCEPTHOOK: Any = None

_RECORD_MAX = 400
_STACK_FRAMES = 20
_STACK_LINE_MAX = 240
_STATE_FILENAME = "service_lifecycle_state.json"
_STATE_DIR_ENV = "GRAPE_LIFECYCLE_STATE_DIR"
_INSTANCE_ENV = "GRAPE_INSTANCE_ID"
_STATE_ENTRY_MAX_AGE_S = 7 * 24 * 3600
_STATE_WRITE_WARNED = False

_METRIC = None
_METRIC_REGISTRY = None
_UNPAIRED_METRIC = None

_START_BOOT = ""
_EXIT_BOOT = ""
_TOTALS = {"start": 0, "exit": 0}
_UNPAIRED_TOTALS: dict[str, int] = {}


def boot_id() -> str:
    return _BOOT_ID


def new_boot_id() -> str:
    global _BOOT_ID
    _BOOT_ID = uuid.uuid4().hex[:12]
    return _BOOT_ID


def startup_attrs() -> dict:
    return {"boot_id": _BOOT_ID, "pid": os.getpid()}


def mark_service(service: str) -> None:
    global _SERVICE
    _SERVICE = str(service or "grape")
    record_start("start")


def _state_dir() -> str:
    explicit = os.environ.get(_STATE_DIR_ENV, "").strip()
    if explicit:
        return explicit
    try:
        from src.kernel.config import LOG_DIR as _log_dir
        return os.path.join(os.path.dirname(_log_dir), ".lifecycle")
    except Exception:
        return ""


def _state_path() -> str:
    base = _state_dir()
    return os.path.join(base, _STATE_FILENAME) if base else ""


def _read_state() -> dict:
    path = _state_path()
    if not path:
        return {}
    try:
        from src.kernel.localfs import read_text
        raw = read_text(path)
        if not raw:
            return {}
        data = json.loads(raw)
    except Exception:
        return {}
    boots = data.get("boots") if isinstance(data, dict) else None
    return boots if isinstance(boots, dict) else {}


def _write_state(boots: dict) -> None:
    global _STATE_WRITE_WARNED
    path = _state_path()
    if not path:
        return
    try:
        from src.kernel.localfs import write_text
        write_text(path, json.dumps({"boots": boots}, ensure_ascii=False, sort_keys=True))
    except Exception as e:
        try:
            from src.kernel.config import log
            if not _STATE_WRITE_WARNED:
                _STATE_WRITE_WARNED = True
                log.warning(
                    f"service_lifecycle state write disabled ({path}): {e} "
                    "— boot pairing alerts will stop working until writable")
            else:
                log.debug(f"service_lifecycle state write skipped ({path}): {e}")
        except Exception:
            pass


@contextlib.contextmanager
def _state_lock():
    path = _state_path()
    if not path:
        yield
        return
    lock_path = path + ".lock"
    handle = None
    try:
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)) or ".", exist_ok=True)
        handle = open(lock_path, "a+")
    except Exception:
        handle = None
    if handle is None:
        yield
        return
    fcntl = None
    try:
        import fcntl as _fcntl
        fcntl = _fcntl
    except Exception:
        fcntl = None
    try:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            handle.close()
        except Exception:
            pass


def _instance_id() -> str:
    explicit = os.environ.get(_INSTANCE_ENV, "").strip()
    if explicit:
        return explicit[:128]
    host = os.environ.get("HOSTNAME", "").strip()
    if not host:
        try:
            import socket
            host = socket.gethostname()
        except Exception:
            host = ""
    return (host or "unknown")[:128]


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True
    return True


def _boot_key() -> str:
    return f"{_SERVICE}@{_instance_id()}@{os.getpid()}"


def _begin_boot_marker() -> list[dict]:
    current_key = _boot_key()
    instance = _instance_id()
    with _state_lock():
        boots = _read_state()
        now = time.time()
        unpaired: list[dict] = []
        keep: dict[str, dict] = {}
        for key, entry in list(boots.items()):
            if not isinstance(entry, dict):
                continue
            if key == current_key:
                if str(entry.get("boot_id") or "") == _BOOT_ID:
                    keep[key] = entry
                    continue
                if (str(entry.get("service") or "") == _SERVICE
                        and not bool(entry.get("clean_exit"))):
                    unpaired.append(entry)
                continue
            same_service = str(entry.get("service") or "") == _SERVICE
            same_instance = str(entry.get("instance") or instance) == instance
            age = now - float(entry.get("updated_at") or entry.get("started_at") or 0)
            if same_instance:
                alive = _pid_alive(entry.get("pid"))
                stale = False
            else:
                alive = False
                stale = age >= _STATE_ENTRY_MAX_AGE_S
            if alive:
                keep[key] = entry
                continue
            if same_service and same_instance and not stale:
                if not bool(entry.get("clean_exit")):
                    unpaired.append(entry)
                continue
            if stale:
                continue
            keep[key] = entry
        keep[current_key] = {
            "boot_id": _BOOT_ID, "service": _SERVICE, "instance": instance,
            "pid": os.getpid(), "started_at": now, "updated_at": now,
            "clean_exit": False,
        }
        _write_state(keep)
    return unpaired


def _mark_clean_exit() -> None:
    key = _boot_key()
    with _state_lock():
        boots = _read_state()
        entry = boots.get(key) if isinstance(boots, dict) else None
        if not isinstance(entry, dict):
            entry = {"boot_id": _BOOT_ID, "service": _SERVICE, "pid": os.getpid(),
                     "instance": _instance_id(), "started_at": _STARTED_AT}
        entry["clean_exit"] = True
        entry["updated_at"] = time.time()
        entry["boot_id"] = _BOOT_ID
        if isinstance(boots, dict):
            boots[key] = entry
            _write_state(boots)


def _note_unpaired(prev: dict) -> None:
    service = str(prev.get("service") or _SERVICE)
    with _LOCK:
        _UNPAIRED_TOTALS[service] = int(_UNPAIRED_TOTALS.get(service, 0)) + 1
    try:
        from src.kernel.config import log
        log.warning(
            "service_lifecycle: unpaired_previous_boot previous_boot_id=%s boot_id=%s "
            "previous_pid=%s service=%s previous_started_at=%s exit_record=missing",
            prev.get("boot_id", "-"), _BOOT_ID, prev.get("pid", "-"), service,
            prev.get("started_at", "-"))
    except Exception:
        pass
    _inc_unpaired(service)


def unpaired_boot_count(service: str | None = None) -> int:
    with _LOCK:
        if service is None:
            return sum(int(v) for v in _UNPAIRED_TOTALS.values())
        return int(_UNPAIRED_TOTALS.get(str(service), 0))


def record_start(event: str = "start", extra: dict | None = None) -> dict:
    global _START_BOOT
    rec = {"event": event, "boot_id": _BOOT_ID, "pid": os.getpid(),
           "service": _SERVICE, "started_at": _STARTED_AT}
    if extra:
        rec.update(extra)
    with _LOCK:
        first = _START_BOOT != _BOOT_ID
        if first:
            _START_BOOT = _BOOT_ID
            _TOTALS["start"] = int(_TOTALS.get("start", 0)) + 1
    if not first:
        return rec
    unpaired = _begin_boot_marker()
    try:
        from src.kernel.config import log
        log.info("service_lifecycle: event=%s boot_id=%s pid=%s service=%s",
                 event, _BOOT_ID, rec["pid"], _SERVICE,
                 extra={**rec, "service_event": event})
    except Exception:
        pass
    _inc_metric(event)
    for prev in unpaired:
        _note_unpaired(prev)
    return rec


def _inc_metric(event: str, amount: int = 1) -> None:
    if _METRIC is None or amount <= 0:
        return
    try:
        _METRIC.labels(event=event).inc(amount)
    except Exception:
        pass


def _inc_unpaired(service: str, amount: int = 1) -> None:
    if _UNPAIRED_METRIC is None or amount <= 0:
        return
    try:
        _UNPAIRED_METRIC.labels(service=str(service or _SERVICE)).inc(amount)
    except Exception:
        pass


def install_metrics(registry) -> None:
    global _METRIC, _METRIC_REGISTRY, _UNPAIRED_METRIC
    if registry is _METRIC_REGISTRY and _METRIC is not None:
        return
    try:
        from prometheus_client import Counter
        _METRIC = Counter(
            "grape_service_lifecycle_events_total",
            "Process lifecycle events (start/exit) for boot_id pairing (Issue #4458).",
            ["event"],
            registry=registry,
        )
        _UNPAIRED_METRIC = Counter(
            "grape_service_lifecycle_unpaired_boots_total",
            "Boots whose previous process stopped without a paired service_exit record "
            "(Issue #4458); running processes are never counted.",
            ["service"],
            registry=registry,
        )
        _METRIC_REGISTRY = registry
    except ValueError:
        return
    except Exception:
        return
    _inc_metric("start", int(_TOTALS.get("start", 0)))
    _inc_metric("exit", int(_TOTALS.get("exit", 0)))
    for svc, n in list(_UNPAIRED_TOTALS.items()):
        _inc_unpaired(svc, int(n))


def record_request(method: str, path: str, status: int) -> None:
    global _LAST_REQUEST
    try:
        _LAST_REQUEST = {"method": str(method or ""), "path": str(path or "")[:200],
                         "status": int(status), "at": time.time()}
    except Exception:
        pass


def last_request() -> dict | None:
    return dict(_LAST_REQUEST) if _LAST_REQUEST else None


def _truncate(value: Any, limit: int = _RECORD_MAX) -> str:
    text = "" if value is None else str(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def _stack_summary(exc: BaseException | None = None) -> list[str]:
    try:
        if exc is not None:
            lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        else:
            lines = traceback.format_stack()
    except Exception:
        return []
    out = []
    for line in lines[-_STACK_FRAMES:]:
        for sub in str(line).rstrip("\n").splitlines():
            out.append(sub[:_STACK_LINE_MAX] + ("…" if len(sub) > _STACK_LINE_MAX else ""))
    return out[-_STACK_FRAMES:]


def _last_lock() -> dict | None:
    try:
        from src.kernel.db_lock_metrics import last_hold_snapshot
        return last_hold_snapshot()
    except Exception:
        return None


def _inflight() -> int:
    try:
        from src.kernel.db_lock_metrics import snapshot
        return len(snapshot())
    except Exception:
        return 0


def _priority(reason: str) -> int:
    return _REASON_PRIORITY.get(str(reason or ""), 0)


def emit_exit(reason: str, exc: BaseException | None = None,
              *, extra: dict | None = None) -> dict | None:
    global _CURRENT_EXIT, _EXIT_BOOT
    reason = str(reason or "unknown")
    with _LOCK:
        prior = _CURRENT_EXIT
        if prior is not None and _priority(reason) <= _priority(prior.get("exit_reason", "")):
            return None
        if reason in _EMITTED_REASONS:
            return None
        _EMITTED_REASONS.add(reason)
        first_exit = _EXIT_BOOT != _BOOT_ID
        if first_exit:
            _EXIT_BOOT = _BOOT_ID
            _TOTALS["exit"] = int(_TOTALS.get("exit", 0)) + 1
        rec = {
            "service_exit": True,
            "service": _SERVICE,
            "boot_id": _BOOT_ID,
            "pid": os.getpid(),
            "exit_reason": reason,
            "uptime_s": round(time.time() - _STARTED_AT, 3),
            "last_request": last_request(),
            "last_lock": _last_lock(),
            "inflight_lock_holders": _inflight(),
        }
        if prior is not None:
            rec["previous_exit_reason"] = prior.get("exit_reason")
        if exc is not None:
            rec["exc_type"] = type(exc).__name__
            rec["exc_repr"] = _truncate(repr(exc))
            rec["exc_stack"] = _stack_summary(exc)
        if extra:
            rec.update(extra)
        _CURRENT_EXIT = rec
    _log_exit(rec, update=prior is not None)
    if first_exit:
        _inc_metric("exit")
        _mark_clean_exit()
    return rec


def _log_exit(rec: dict, *, update: bool) -> None:
    from src.kernel.config import log

    label = "service_exit_update" if update else "service_exit"
    lr = rec.get("last_request") or {}
    ll = rec.get("last_lock") or {}
    msg = (
        f"{label}: boot_id={rec['boot_id']} pid={rec['pid']} "
        f"exit_reason={rec['exit_reason']} uptime={rec['uptime_s']}s "
        f"last_request={lr.get('method', '-')} {lr.get('path', '-')} "
        f"status={lr.get('status', '-')} "
        f"last_lock={ll.get('owner', '-')} held={ll.get('held_s', '-')}s "
        f"owner_kind={ll.get('owner_kind', '-')} inflight={rec['inflight_lock_holders']}"
    )
    if rec.get("exc_type"):
        msg += f" exc_type={rec['exc_type']} exc_repr={rec.get('exc_repr', '')}"
        stack = rec.get("exc_stack") or []
        if stack:
            msg += "\n" + "\n".join(stack)
    extra = {k: v for k, v in rec.items() if k != "service_exit"}
    try:
        if rec["exit_reason"] in ("uncaught_exception",) or _priority(rec["exit_reason"]) >= 30:
            log.error(msg, extra=extra)
        else:
            log.warning(msg, extra=extra)
    except Exception:
        pass


def current_exit() -> dict | None:
    return dict(_CURRENT_EXIT) if _CURRENT_EXIT else None


def _signal_handler(signum, frame):
    name = "sigterm" if signum == getattr(signal, "SIGTERM", None) else (
        "sigint" if signum == getattr(signal, "SIGINT", None) else f"sig{signum}")
    emit_exit(f"signal:{name}")
    prev = _PREV_HANDLERS.get(signum)
    if callable(prev) and prev is not _signal_handler:
        try:
            prev(signum, frame)
        except Exception:
            pass


def _excepthook(exc_type, exc, tb):
    try:
        emit_exit("uncaught_exception", exc)
    finally:
        prev = _PREV_EXCEPTHOOK
        if callable(prev):
            try:
                prev(exc_type, exc, tb)
            except Exception:
                pass
        else:
            sys.__excepthook__(exc_type, exc, tb)


def install_lifecycle(service: str = "grape") -> bool:
    global _SERVICE, _HOOKS_INSTALLED, _PREV_EXCEPTHOOK
    _SERVICE = str(service or "grape")
    with _LOCK:
        if _HOOKS_INSTALLED:
            return False
        _HOOKS_INSTALLED = True
    atexit.register(lambda: emit_exit("atexit"))
    _PREV_EXCEPTHOOK = sys.excepthook
    sys.excepthook = _excepthook
    try:
        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is None:
                continue
            try:
                _PREV_HANDLERS[sig] = signal.getsignal(sig)
                signal.signal(sig, _signal_handler)
            except (ValueError, OSError):
                continue
    except Exception:
        pass
    record_start("start")
    return True


def _reset_for_tests() -> None:
    global _EMITTED_REASONS, _CURRENT_EXIT, _LAST_REQUEST, _HOOKS_INSTALLED, _PREV_EXCEPTHOOK
    global _START_BOOT, _EXIT_BOOT, _TOTALS, _UNPAIRED_TOTALS, _METRIC, _METRIC_REGISTRY
    global _UNPAIRED_METRIC, _STATE_WRITE_WARNED
    with _LOCK:
        _EMITTED_REASONS = set()
        _CURRENT_EXIT = None
        _LAST_REQUEST = None
        _HOOKS_INSTALLED = False
        _PREV_EXCEPTHOOK = None
        _START_BOOT = ""
        _EXIT_BOOT = ""
        _TOTALS = {"start": 0, "exit": 0}
        _UNPAIRED_TOTALS = {}
        _METRIC = None
        _METRIC_REGISTRY = None
        _UNPAIRED_METRIC = None
        _STATE_WRITE_WARNED = False
