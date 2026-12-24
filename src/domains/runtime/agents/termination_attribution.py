from __future__ import annotations

import os
import time

ATTRIBUTION_ERROR_CODE = "TERMINATION_ATTRIBUTION"

PARENT_CHAIN_DEPTH = 8

RECOVERABLE_SOURCES = frozenset({"silent_timeout_sigterm"})

_UPGRADE_ENV_FLAGS = ("GRAPE_UPGRADE_WINDOW", "GRAPE_UPGRADE_IN_PROGRESS",
                      "GRAPE_WORKER_UPGRADING")
_UPGRADE_PARENT_HINTS = ("install-worker", "install.sh", "install.ps1",
                         "grape-upgrade", "upgrade-worker", "auto-upgrade")
_UPGRADE_MARKER_NAME = "upgrade_in_progress"
_TRUE_TOKENS = frozenset({"1", "true", "yes", "y", "on"})


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUE_TOKENS


def _read_proc_text(pid: int, name: str) -> str:
    try:
        with open(f"/proc/{pid}/{name}", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (OSError, ValueError):
        return ""


def _read_proc_int(pid: int, name: str) -> "int | None":
    raw = _read_proc_text(pid, name).strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _proc_comm(pid: int) -> str:
    comm = _read_proc_text(pid, "comm").strip()
    if comm:
        return comm
    stat = _read_proc_text(pid, "stat")
    if "(" in stat and ")" in stat:
        return stat[stat.index("(") + 1:stat.index(")")].strip()
    return ""


def _parent_pid(pid: int) -> int:
    stat = _read_proc_text(pid, "stat")
    if ")" not in stat:
        return 0
    fields = stat[stat.index(")") + 2:].split()
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return 0


def parent_chain(pid: "int | None" = None, limit: int = PARENT_CHAIN_DEPTH) -> list[str]:
    cur = int(pid or os.getpid())
    chain: list[str] = []
    for _ in range(max(0, limit)):
        cur = _parent_pid(cur)
        if cur <= 1:
            break
        name = _proc_comm(cur)
        if name:
            chain.append(name)
    return chain


def upgrade_marker_path() -> str:
    override = os.environ.get("GRAPE_UPGRADE_MARKER", "").strip()
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".grape", _UPGRADE_MARKER_NAME)


def upgrade_marker_ttl_seconds() -> float:
    try:
        return max(60.0, float(os.environ.get("GRAPE_UPGRADE_MARKER_TTL_SECONDS", "3600")))
    except (TypeError, ValueError):
        return 3600.0


def begin_upgrade_window() -> str:
    path = upgrade_marker_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(_now_iso())
        return path
    except OSError as exc:
        _log_marker_failure(exc)
        return ""


def end_upgrade_window() -> None:
    try:
        os.unlink(upgrade_marker_path())
    except FileNotFoundError:
        return
    except OSError as exc:
        _log_marker_failure(exc, action="delete")


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _log_marker_failure(exc, action: str = "write") -> None:
    try:
        import logging
        logging.getLogger("devops-bot").warning(
            "upgrade marker %s failed: %s", action, exc)
    except Exception:
        pass


def _marker_fresh(path: str) -> bool:
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return False
    return 0 <= age <= upgrade_marker_ttl_seconds()


def upgrade_window_active(chain: "list[str] | None" = None) -> bool:
    if any(_truthy(os.environ.get(flag)) for flag in _UPGRADE_ENV_FLAGS):
        return True
    if _marker_fresh(upgrade_marker_path()):
        return True
    joined = " ".join(chain if chain is not None else parent_chain()).lower()
    return any(hint in joined for hint in _UPGRADE_PARENT_HINTS)


def worker_code_version() -> str:
    try:
        from src.kernel.worker_package import worker_code_version as _wcv
        return str(_wcv() or "")
    except Exception:
        return str(os.environ.get("GRAPE_WORKER_VERSION", "") or "")


def collect_worker_context(pid: "int | None" = None,
                           chain: "list[str] | None" = None) -> dict:
    _pid = int(pid or os.getpid())
    _chain = list(chain) if chain is not None else parent_chain(_pid)
    return {
        "worker_version": worker_code_version(),
        "upgrade_window": upgrade_window_active(_chain),
        "oom_score": _read_proc_int(_pid, "oom_score"),
        "parent_chain": _chain,
    }


def _signal_name(returncode) -> str:
    try:
        import signal as _signal
        return _signal.Signals(-int(returncode)).name
    except (TypeError, ValueError, ImportError):
        return ""


def classify_termination_source(returncode, *, context: "dict | None" = None,
                                had_output: bool = False,
                                elapsed_seconds: "float | None" = None,
                                silent_timeout_seconds: "float | None" = None) -> str:
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return "unknown"
    if code >= 0:
        return "unknown"
    if code == -9:
        return "external_kill"
    ctx = context or {}
    if ctx.get("upgrade_window"):
        return "upgrade_restart"
    threshold = silent_timeout_seconds
    if threshold is None:
        try:
            threshold = float(os.environ.get("GRAPE_SILENT_TERM_SECONDS", "600"))
        except (TypeError, ValueError):
            threshold = 600.0
    if (not had_output and elapsed_seconds is not None
            and float(elapsed_seconds) >= float(threshold)):
        return "silent_timeout_sigterm"
    return "unknown"


def build_termination_attribution(returncode, *, context: "dict | None" = None,
                                  had_output: bool = False,
                                  elapsed_seconds: "float | None" = None) -> dict:
    ctx = context if context is not None else collect_worker_context()
    source = classify_termination_source(
        returncode, context=ctx,
        had_output=had_output, elapsed_seconds=elapsed_seconds)
    sig = _signal_name(returncode) or f"signal({returncode})"
    return {
        "termination_signal": sig,
        "termination_source": source,
        "recoverable": source in RECOVERABLE_SOURCES,
        "worker_context": ctx,
    }


def attribution_entry(attribution: "dict | None") -> "dict | None":
    if not isinstance(attribution, dict):
        return None
    entry = {"error_code": ATTRIBUTION_ERROR_CODE}
    entry.update({k: v for k, v in attribution.items() if k != "error_code"})
    return entry


def extract_attribution(*sources) -> "dict | None":
    for source in sources:
        for entry in (source or []):
            if not isinstance(entry, dict):
                continue
            if (entry.get("error_code") != ATTRIBUTION_ERROR_CODE
                    and not entry.get("termination_source")):
                continue
            out = {k: v for k, v in entry.items() if k != "error_code"}
            if out.get("termination_source"):
                return out
    return None


def attribution_summary(attribution: "dict | None") -> str:
    if not isinstance(attribution, dict):
        return ""
    ctx = attribution.get("worker_context") or {}
    parts = [
        f"termination_signal={attribution.get('termination_signal') or '-'}",
        f"termination_source={attribution.get('termination_source') or 'unknown'}",
        f"recoverable={'true' if attribution.get('recoverable') else 'false'}",
    ]
    version = str(ctx.get("worker_version") or "").strip()
    if version:
        parts.append(f"worker_version={version}")
    if ctx.get("upgrade_window") is not None:
        parts.append(f"upgrade_window={'true' if ctx.get('upgrade_window') else 'false'}")
    return " ".join(parts)
