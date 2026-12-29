from __future__ import annotations

import importlib
import math
import os
import re
import shutil
import subprocess
import sys
import uuid

WINDOWSAPPS_PATH_RE = re.compile(r"windowsapps", re.IGNORECASE)
INTERPRETER_PROBE_TIMEOUT_ENV = "GRAPE_INTERPRETER_PROBE_TIMEOUT_SECONDS"
LOCK_PROBE_TTL_ENV = "GRAPE_LOCK_PROBE_TTL_SECONDS"
PR_QUERY_TIMEOUT_ENV = "BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS"
PR_QUERY_RETRIES_ENV = "BRANCH_GUARD_PR_QUERY_RETRIES"
PR_QUERY_BACKOFF_ENV = "BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS"
PR_QUERY_CACHE_TTL_ENV = "BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS"
# 来源=五源登记：<undecided: 缺 pulls list 延迟分布与推送时延预算实测>。
DEFAULT_PR_QUERY_TIMEOUT = 30.0
# 来源=五源登记：<undecided: 缺上游超时分布与可接受附加推送时延实测>。
DEFAULT_PR_QUERY_RETRIES = 1
# 来源=五源登记：<undecided: 缺上游故障恢复时间与重试退避预算实测>。
DEFAULT_PR_QUERY_BACKOFF = 0.5
# 来源=五源登记：<undecided: 缺 PR 状态变更频率与陈旧容忍度实测>。
DEFAULT_PR_QUERY_CACHE_TTL = 15
GUARD_DEP_UNAVAILABLE_REASON = "guard_dependency_unavailable"
GUARD_TABLE_NAMES = ("distributed_locks", "branch_guard_state")


def _debug(debug, message: str) -> None:
    if debug is not None:
        try:
            debug(message)
        except Exception:
            return


def classify_branch_strength(ref) -> str:
    _r = str(ref or "").strip().lower()
    if _r in ("main", "master", "dev", "develop", "development") or _r.endswith("_baseline"):
        return "baseline"
    if _r.startswith(("release/", "hotfix/", "weekly-", "arch-weekly-")):
        return "baseline"
    return "dev"


def windowsapps_shim(path: str) -> bool:
    return bool(path) and bool(
        WINDOWSAPPS_PATH_RE.search(str(path).replace("\\", "/")))


def is_windows_runtime() -> bool:
    if (os.environ.get("OS") or "").strip() == "Windows_NT":
        return True
    return sys.platform.startswith("win")


def interpreter_probe_timeout() -> "float | None":
    raw = (os.environ.get(INTERPRETER_PROBE_TIMEOUT_ENV) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def lock_probe_ttl() -> "int | None":
    raw = (os.environ.get(LOCK_PROBE_TTL_ENV) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _env_float(name: str, default: float, *, allow_zero: bool) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    if value < 0 or (not allow_zero and value == 0):
        return default
    return value


def _env_positive_float(name: str, default: float) -> float:
    return _env_float(name, default, allow_zero=False)


def _env_nonnegative_float(name: str, default: float) -> float:
    return _env_float(name, default, allow_zero=True)


def _env_nonnegative_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = None
    if value is not None:
        return value if value >= 0 else default
    try:
        from src.kernel.config import env_int
    except ImportError:
        return default
    return env_int(name, default, minimum=0)


def pr_query_timeout() -> float:
    return _env_positive_float(PR_QUERY_TIMEOUT_ENV, DEFAULT_PR_QUERY_TIMEOUT)


def pr_query_retries() -> int:
    return _env_nonnegative_int(PR_QUERY_RETRIES_ENV, DEFAULT_PR_QUERY_RETRIES)


def pr_query_backoff() -> float:
    return _env_nonnegative_float(PR_QUERY_BACKOFF_ENV, DEFAULT_PR_QUERY_BACKOFF)


def pr_query_cache_ttl() -> int:
    return _env_nonnegative_int(PR_QUERY_CACHE_TTL_ENV, DEFAULT_PR_QUERY_CACHE_TTL)


def _lock_probe_call_kwargs(holder: str) -> dict:
    ttl = lock_probe_ttl()
    kwargs = {"holder": holder}
    if ttl is not None:
        kwargs["ttl"] = ttl
    return kwargs


def _unique_probe_identity(prefix: str) -> tuple:
    token = uuid.uuid4().hex
    return f"{prefix}-{token}", f"{prefix}:{token}"


def interpreter_usable(path: str, args=(), debug=None) -> bool:
    if not path or windowsapps_shim(path):
        return False
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        return False
    kwargs = {"capture_output": True, "text": True}
    timeout = interpreter_probe_timeout()
    if timeout is not None:
        kwargs["timeout"] = timeout
    try:
        r = subprocess.run([path, *args, "--version"], **kwargs)
    except Exception as e:
        _debug(debug,
               f"branch guard interpreter probe failed candidate={path} "
               f"args={list(args)} exception={e.__class__.__name__}: {e}")
        return False
    output = ((r.stdout or "") + (r.stderr or "")).strip()
    return r.returncode == 0 and bool(output)


def interpreter_candidates(hook_root: str) -> list:
    candidates = []
    grape_py = (os.environ.get("GRAPE_PYTHON") or "").strip()
    if grape_py:
        candidates.append((grape_py, ()))
    venv = (os.environ.get("VIRTUAL_ENV") or "").strip()
    if venv:
        candidates.append((os.path.join(venv, "bin", "python3"), ()))
    candidates.append((os.path.join(hook_root, ".venv", "bin", "python3"), ()))
    if is_windows_runtime():
        py = shutil.which("py")
        if py:
            candidates.append((py, ("-3",)))
    for name in ("python3", "python"):
        resolved = shutil.which(name)
        if resolved:
            candidates.append((resolved, ()))
    return candidates


def resolve_hook_interpreter(hook_root: str, debug=None) -> str:
    candidates = interpreter_candidates(hook_root)
    for path, args in candidates:
        if interpreter_usable(path, args, debug=debug):
            return path
    _debug(debug, "branch guard no usable interpreter; candidates="
           + ", ".join(f"{p}:{list(a)}" for p, a in candidates))
    return ""


def missing_hook_deps(hook_dep_modules, debug=None) -> list:
    missing = []
    for name in hook_dep_modules:
        try:
            importlib.import_module(name)
        except Exception as e:
            missing.append(name)
            _debug(debug,
                   f"branch guard dependency import failed: {name} "
                   f"({e.__class__.__name__}: {e})")
    return missing


def distributed_locks_queryable(debug=None) -> bool:
    probe_key, holder = _unique_probe_identity("branch-guard-dep-probe")
    try:
        probe_lock = importlib.import_module("src.kernel.lock")
        acquired = probe_lock.acquire_lock(
            probe_key, **_lock_probe_call_kwargs(holder))
    except Exception as e:
        _debug(debug,
               f"branch guard distributed_locks probe failed key={probe_key} "
               f"({e.__class__.__name__}: {e})")
        return False
    if not acquired:
        _debug(debug,
               f"branch guard distributed_locks probe rejected key={probe_key} "
               f"holder={holder} (lock busy or unavailable)")
        return False
    try:
        probe_lock.release_lock(probe_key, holder=holder)
    except Exception as e:
        _debug(debug,
               f"branch guard distributed_locks probe release failed "
               f"key={probe_key} ({e.__class__.__name__}: {e})")
        return False
    return True


def _missing_guard_tables_on_conn(c) -> list:
    from src.kernel.session_manager import _is_mysql_backend
    if _is_mysql_backend():
        rows = c.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema=DATABASE() AND table_name IN "
            "('distributed_locks','branch_guard_state')"
        ).fetchall()
    else:
        rows = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('distributed_locks','branch_guard_state')"
        ).fetchall()
    found = {str(r[0]).lower() for r in rows if r and r[0] is not None}
    return [name for name in GUARD_TABLE_NAMES if name not in found]


def probe_distributed_locks_table(c) -> bool:
    return not _missing_guard_tables_on_conn(c)


def _missing_schema_error(exc) -> bool:
    try:
        from src.kernel.db_errors import missing_schema
        return bool(missing_schema(exc))
    except Exception:
        return "no such table" in str(exc or "").lower()


def missing_guard_tables(debug=None) -> list:
    try:
        from src.kernel import session_manager as _sm
        with _sm.db_lock:
            return _missing_guard_tables_on_conn(_sm.db.cursor())
    except Exception as e:
        if _missing_schema_error(e):
            _debug(debug,
                   f"branch guard local guard tables missing "
                   f"({e.__class__.__name__}: {e})")
            return list(GUARD_TABLE_NAMES)
        _debug(debug,
               f"branch guard local guard tables probe failed non-schema "
               f"({e.__class__.__name__}: {e})")
        return []


def distributed_locks_table_missing(is_missing_schema, debug=None) -> bool:
    try:
        from src.kernel import session_manager as _sm
        with _sm.db_lock:
            c = _sm.db.cursor()
            return not probe_distributed_locks_table(c)
    except Exception as e:
        if is_missing_schema(e):
            _debug(debug,
                   f"branch guard distributed_locks table missing "
                   f"({e.__class__.__name__}: {e})")
            return True
        _debug(debug,
               f"branch guard distributed_locks table probe failed non-schema "
               f"({e.__class__.__name__}: {e})")
        return False


def distributed_locks_store_readonly(is_readonly, is_degraded, debug=None) -> bool:
    try:
        from src.domains.runtime import lock_store
        result = lock_store.probe_writable(debug=debug)
    except Exception as e:
        _debug(debug,
               f"branch guard readonly probe failed "
               f"({e.__class__.__name__}: {e})")
        try:
            readonly = bool(callable(is_readonly) and is_readonly(e))
        except Exception:
            readonly = False
        try:
            degraded = bool(callable(is_degraded) and is_degraded())
        except Exception:
            degraded = False
        return bool(readonly or degraded)
    return bool(result.get("readonly"))


def guard_port_binding_status(debug=None) -> dict:
    try:
        from src.api.contracts_wiring import guard_pipeline_binding_status
    except (ImportError, AttributeError) as e:
        _debug(debug,
               f"branch guard port status helper unavailable "
               f"({e.__class__.__name__}: {e})")
    else:
        try:
            return guard_pipeline_binding_status()
        except Exception as e:
            _debug(debug,
                   f"branch guard port status probe failed "
                   f"({e.__class__.__name__}: {e})")
            return {"pipeline_bound": False, "tokens_bound": False,
                    "missing_ports": ["pipeline", "tokens"]}
    try:
        from src.kernel.ports import pipeline, tokens
        from src.api import contracts_wiring as _cw
        ports = getattr(_cw, "_PORTS", {})
        missing = [name for name, port in ports.items() if not port.is_bound()]
        return {"pipeline_bound": pipeline.is_bound(),
                "tokens_bound": tokens.is_bound(),
                "missing_ports": missing}
    except Exception as e:
        _debug(debug,
               f"branch guard port status probe failed "
               f"({e.__class__.__name__}: {e})")
        return {"pipeline_bound": False, "tokens_bound": False,
                "missing_ports": ["pipeline", "tokens"]}


def precheck_guard_deps(missing_deps_fn, queryable_fn, port_status_fn) -> dict:
    missing_modules = list(missing_deps_fn() or [])
    problems = list(missing_modules)
    queryable = queryable_fn() if callable(queryable_fn) else queryable_fn
    if not queryable or missing_guard_tables():
        problems.append("distributed_locks")
    status = port_status_fn()
    missing_ports = list(status.get("missing_ports") or [])
    if (not status.get("pipeline_bound") or not status.get("tokens_bound")
            or missing_ports):
        problems.append("kernel_ports")
    return {"ok": not problems, "problems": problems,
            "missing_modules": missing_modules, "missing_ports": missing_ports}


def ensure_local_guard_tables(debug=None) -> bool:
    try:
        schema = importlib.import_module(
            "src.domains.runtime.distributed_locks_schema")
        from src.kernel.session_manager import db as _process_db
        state = schema.ensure_distributed_locks(_process_db)
        if state == schema.SKIPPED:
            return True
        schema.verify_branch_guard_tables(_process_db)
        repair_lock = importlib.import_module("src.kernel.lock")
        repair_lock.cleanup_expired_locks()
        return True
    except Exception as e:
        _debug(debug,
               f"branch guard local table repair failed "
               f"({e.__class__.__name__}: {e})")
        return False


def repair_and_recheck_guard_deps(precheck_fn, ensure_tables_fn,
                                  ensure_ports_fn) -> dict:
    first = precheck_fn()
    if first.get("ok"):
        return {"ok": True, "problems": [], "missing_modules": [],
                "missing_ports": [], "repaired": []}
    problems = list(first.get("problems") or [])
    repaired = []
    if "distributed_locks" in problems and ensure_tables_fn():
        repaired.append("distributed_locks")
    if "kernel_ports" in problems and ensure_ports_fn():
        repaired.append("kernel_ports")
    second = precheck_fn()
    return {"ok": bool(second.get("ok")),
            "problems": list(second.get("problems") or []),
            "missing_modules": list(second.get("missing_modules") or []),
            "missing_ports": list(second.get("missing_ports") or []),
            "repaired": repaired}
