"""终止原因归因。

数值来源（Issue #4921 B2 台账）：
- STARTUP_GRACE_DEFAULT_SECONDS 默认 30.0s：来源=五源登记：<undecided: 缺 engine 冷启动耗时分布实测>；待决策占位，非最终策略值；env GRAPE_STARTUP_GRACE_SECONDS 可覆盖。
"""
from __future__ import annotations

import os
import re
import time

ATTRIBUTION_ERROR_CODE = "TERMINATION_ATTRIBUTION"

PARENT_CHAIN_DEPTH = 8

RECOVERABLE_SOURCES = frozenset({"silent_timeout_sigterm", "upgrade_restart", "startup_kill"})

STARTUP_GRACE_DEFAULT_SECONDS = 30.0

_UPGRADE_ENV_FLAGS = ("GRAPE_UPGRADE_WINDOW", "GRAPE_UPGRADE_IN_PROGRESS",
                      "GRAPE_WORKER_UPGRADING")
_UPGRADE_PARENT_HINTS = ("install-worker", "install.sh", "install.ps1",
                         "grape-upgrade", "upgrade-worker", "auto-upgrade")
_UPGRADE_MARKER_NAME = "upgrade_in_progress"
_TRUE_TOKENS = frozenset({"1", "true", "yes", "y", "on"})

_BLOCK_ERROR_CODES = frozenset({
    "BLOCKED_CREDENTIAL", "BLOCKED_PERMISSION", "BLOCKED_CONFIG",
    "BLOCKED_WORKSPACE", "ACCOUNT_SECURITY_BLOCKED",
    "WORKSPACE_BASELINE_MISMATCH", "WORKSPACE_BASELINE_UNAVAILABLE",
    "CREDENTIAL_UNAVAILABLE", "WORKSPACE_UNAVAILABLE",
})
_BLOCK_TEXT_RE = re.compile(
    r"credential_not_configured|credential_unavailable|"
    r"workspace baseline mismatch|workspace_unavailable|worktree_failed|"
    r"\bBLOCKED_(?:CREDENTIAL|PERMISSION|CONFIG|WORKSPACE)\b|"
    r"ACCOUNT_SECURITY_BLOCKED|WORKSPACE_BASELINE_(?:MISMATCH|UNAVAILABLE)",
    re.IGNORECASE)
_BLOCK_CODE_RE = re.compile(r"\berror_code=([A-Za-z0-9_]+)")


def has_structured_block_reason(errors=None, result_text: str = "") -> bool:
    entries = errors
    if isinstance(entries, str):
        try:
            import json as _json
            parsed = _json.loads(entries)
            entries = parsed if isinstance(parsed, list) else [parsed]
        except Exception:
            entries = [entries]
    for entry in entries or []:
        if isinstance(entry, dict):
            if entry.get("blocked") is True:
                return True
            reason = entry.get("blocked_reason")
            if isinstance(reason, dict) and reason:
                return True
            code = str(entry.get("error_code") or "").strip().upper()
            if code in _BLOCK_ERROR_CODES:
                return True
            for key in ("message", "reason"):
                val = str(entry.get(key) or "")
                if val and _BLOCK_TEXT_RE.search(val):
                    return True
        else:
            match = _BLOCK_CODE_RE.search(str(entry or ""))
            if match and match.group(1).strip().upper() in _BLOCK_ERROR_CODES:
                return True
    return False


BLOCKED_KIND_PHASE_MAP = {
    "workspace": ("workspace", "WorkspaceSetupError"),
    "credential": ("workspace", "CredentialUnavailable"),
    "missing_config": ("workspace", "WorkspaceSetupError"),
    "permission": ("blocked_permission", "PermissionDenied"),
    "account_security": ("blocked_permission", "AccountSecurityBlocked"),
}


def extract_block_kind(errors=None, message="") -> tuple[str, str]:
    kind = ""
    entries = errors if isinstance(errors, list) else ([errors] if errors else [])
    block_message = ""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        br = entry.get("blocked_reason")
        if isinstance(br, dict) and br:
            kind = str(br.get("kind") or "").strip().lower()
            block_message = str(br.get("message") or entry.get("message") or "")
            if kind:
                break
        code = str(entry.get("error_code") or "").strip().upper()
        if code.startswith("BLOCKED_"):
            kind = kind or code[len("BLOCKED_"):].lower()
        if code in ("WORKSPACE_BASELINE_MISMATCH", "WORKSPACE_BASELINE_UNAVAILABLE"):
            kind = kind or "workspace"
        if code == "CREDENTIAL_UNAVAILABLE":
            kind = kind or "credential"
    if not kind:
        text = str(message or "").lower()
        kind = "credential" if ("credential" in text) else "workspace"
    return kind, block_message


def resolve_blocked_kind_phase(errors=None, message="") -> dict:
    if not has_structured_block_reason(errors):
        return {}
    kind, block_message = extract_block_kind(errors, message)
    phase, error_type = BLOCKED_KIND_PHASE_MAP.get(
        kind, ("workspace", "WorkspaceSetupError"))
    return {"kind": kind, "phase": phase, "error_type": error_type,
            "message": block_message}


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
    # Per-process filename: a fresh marker left by a previous worker process
    # must not make the restarted (or a co-hosted) worker report upgrading.
    return os.path.join(os.path.expanduser("~"), ".grape",
                        f"{_UPGRADE_MARKER_NAME}.{os.getpid()}")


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


def startup_grace_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("GRAPE_STARTUP_GRACE_SECONDS", "30")))
    except (TypeError, ValueError):
        return STARTUP_GRACE_DEFAULT_SECONDS


def _cgroup_dirs() -> list[str]:
    dirs: list[str] = []
    try:
        with open("/proc/self/cgroup", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.strip().split(":", 2)
                if len(parts) != 3:
                    continue
                _hier, controllers, path = parts
                rel = path.lstrip("/")
                if not controllers:
                    dirs.append(os.path.join("/sys/fs/cgroup", rel))
                elif "memory" in controllers.split(","):
                    dirs.append(os.path.join("/sys/fs/cgroup", rel))
                    dirs.append(os.path.join("/sys/fs/cgroup/memory", rel))
    except OSError:
        pass
    dirs.extend(("/sys/fs/cgroup", "/sys/fs/cgroup/memory"))
    out: list[str] = []
    for d in dirs:
        if d and d not in out:
            out.append(d)
    return out


def _read_cgroup_text(name: str) -> "str | None":
    for d in _cgroup_dirs():
        try:
            with open(os.path.join(d, name), encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            continue
    return None


def _parse_memory_events(raw: "str | None") -> "dict | None":
    if raw is None:
        return None
    out: dict = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            out[parts[0]] = int(parts[1])
        except ValueError:
            continue
    return out or None


def _parse_cgroup_int(raw: "str | None") -> "int | None":
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_memory_max(raw: "str | None"):
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.lower() == "max":
        return "max"
    try:
        return int(text)
    except ValueError:
        return None


def collect_cgroup_evidence(oom_kill_baseline=None) -> dict:
    return {
        "memory_events": _parse_memory_events(_read_cgroup_text("memory.events")),
        "memory_peak": _parse_cgroup_int(_read_cgroup_text("memory.peak")),
        "memory_max": _parse_memory_max(_read_cgroup_text("memory.max")),
        "oom_kill_baseline": oom_kill_baseline,
    }


def published_worker_version() -> str:
    try:
        from src.kernel.worker_package import published_worker_version as _published
        return str(_published() or "")
    except Exception:
        return str(os.environ.get("GRAPE_WORKER_VERSION", "") or "")


def collect_worker_context(pid: "int | None" = None,
                           chain: "list[str] | None" = None,
                           oom_kill_baseline=None) -> dict:
    _pid = int(pid or os.getpid())
    _chain = list(chain) if chain is not None else parent_chain(_pid)
    return {
        "worker_version": published_worker_version(),
        "upgrade_window": upgrade_window_active(_chain),
        "oom_score": _read_proc_int(_pid, "oom_score"),
        "parent_chain": _chain,
        "cgroup": collect_cgroup_evidence(oom_kill_baseline=oom_kill_baseline),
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
                                silent_timeout_seconds: "float | None" = None,
                                has_structured_reason: bool = False) -> str:
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return "unknown"
    if code >= 0:
        return "unknown"
    ctx = context or {}
    if ctx.get("upgrade_window"):
        return "upgrade_restart"
    if (not has_structured_reason and not had_output and elapsed_seconds is not None
            and 0 <= float(elapsed_seconds) <= startup_grace_seconds()):
        return "startup_kill"
    if code == -9:
        return "external_kill"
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
                                  elapsed_seconds: "float | None" = None,
                                  oom_kill_baseline=None,
                                  has_structured_reason: bool = False) -> dict:
    ctx = context if context is not None else collect_worker_context(
        oom_kill_baseline=oom_kill_baseline)
    source = classify_termination_source(
        returncode, context=ctx,
        had_output=had_output, elapsed_seconds=elapsed_seconds,
        has_structured_reason=has_structured_reason)
    sig = _signal_name(returncode) or f"signal({returncode})"
    return {
        "termination_signal": sig,
        "termination_source": source,
        "recoverable": source in RECOVERABLE_SOURCES,
        "worker_context": ctx,
    }


def _elapsed_since_started_at(started_at, now=None) -> "float | None":
    text = str(started_at or "").strip()
    if not text:
        return None
    from datetime import datetime, timezone
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    base = now or datetime.now(timezone.utc)
    elapsed = (base - parsed).total_seconds()
    return elapsed if elapsed >= 0 else None


def build_server_fallback_attribution(exit_code, *, started_at=None,
                                      had_output: bool = False,
                                      now=None,
                                      has_structured_reason: bool = False) -> "dict | None":
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return None
    if code == 143:
        code = -15
    if code >= 0:
        return None
    elapsed = _elapsed_since_started_at(started_at, now=now)
    source = "unknown"
    if (not has_structured_reason and not had_output and elapsed is not None
            and 0.0 <= elapsed <= startup_grace_seconds()):
        source = "startup_kill"
    sig = _signal_name(code) or f"signal({code})"
    return {
        "termination_signal": sig,
        "termination_source": source,
        "recoverable": source in RECOVERABLE_SOURCES,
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