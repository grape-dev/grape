import os
import threading

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

_STATUS_MAX_BYTES = 8192
_V1_PLACEHOLDER_LIMIT = 1 << 40

_rss_gauge = None
_limit_gauge = None
_ratio_gauge = None
_unbounded_gauge = None
_engine_child_gauge = None

_sampling_lock = threading.Lock()
_known_engines: set[str] = set()


def process_role() -> str:
    return (os.environ.get("GRAPE_PROCESS_ROLE") or "server").strip().lower() or "server"


def install(registry) -> None:
    global _rss_gauge, _limit_gauge, _ratio_gauge, _unbounded_gauge, _engine_child_gauge
    if _rss_gauge is not None:
        return
    _rss_gauge = Gauge(
        "grape_process_memory_rss_bytes",
        "Resident set size of this process, sampled from /proc/<pid>/status VmRSS.",
        ["process"], registry=registry)
    _limit_gauge = Gauge(
        "grape_process_memory_limit_bytes",
        "Effective cgroup memory limit for this process (v2 memory.max / v1 "
        "memory.limit_in_bytes); 0 when no limit is set.",
        ["process"], registry=registry)
    _ratio_gauge = Gauge(
        "grape_process_memory_ratio",
        "RSS / cgroup limit; 0 when no limit is set.",
        ["process"], registry=registry)
    _unbounded_gauge = Gauge(
        "grape_process_memory_limit_unbounded",
        "1 when this process has no cgroup memory limit (bare/dev host), else 0.",
        ["process"], registry=registry)
    _engine_child_gauge = Gauge(
        "grape_engine_child_rss_bytes",
        "Aggregated RSS of live engine child processes spawned by this process, "
        "grouped by backend (from the executor process registry).",
        ["process", "engine"], registry=registry)


def read_vm_rss_bytes(status_path: str) -> int:
    try:
        with open(status_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
                    return 0
    except (OSError, ValueError):
        return 0
    return 0


def _split_cgroup_entry(entry: str):
    parts = entry.split(":", 2)
    return tuple(parts) if len(parts) == 3 else None


def read_cgroup_memory_limit(proc_root: str = "/proc",
                             sys_fs: str = "/sys/fs/cgroup") -> int:
    try:
        with open(os.path.join(proc_root, "self", "cgroup"), "r",
                  encoding="utf-8", errors="replace") as f:
            entries = [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return 0
    for entry in entries:
        parts = _split_cgroup_entry(entry)
        if parts is None or parts[0] != "0":
            continue
        path = parts[2].strip("/")
        limit_path = os.path.join(sys_fs, path, "memory.max") if path \
            else os.path.join(sys_fs, "memory.max")
        value = _parse_limit_file(limit_path)
        if value > 0:
            return value
        break
    for entry in entries:
        parts = _split_cgroup_entry(entry)
        if parts is None or "memory" not in parts[1].split(","):
            continue
        path = parts[2].strip("/")
        limit_path = os.path.join(sys_fs, "memory", path, "memory.limit_in_bytes") \
            if path else os.path.join(sys_fs, "memory", "memory.limit_in_bytes")
        value = _parse_limit_file(limit_path)
        if 0 < value < _V1_PLACEHOLDER_LIMIT:
            return value
        return 0
    return 0


def _parse_limit_file(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read(_STATUS_MAX_BYTES).strip()
        if not raw or raw == "max":
            return 0
        return int(raw)
    except Exception:
        return 0


def _sample_engine_children(pid_status_dir: str = "/proc") -> dict[str, int]:
    try:
        from src.domains.runtime.agents.executor import _active_procs, _active_procs_lock
    except Exception:
        return {}
    per_engine: dict[str, int] = {}
    with _active_procs_lock:
        procs = list(_active_procs)
    for proc in procs:
        pid = getattr(proc, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            continue
        rss = read_vm_rss_bytes(os.path.join(pid_status_dir, str(pid), "status"))
        if rss <= 0:
            continue
        backend = (getattr(proc, "_grape_backend", "") or "unknown").strip().lower() or "unknown"
        per_engine[backend] = per_engine.get(backend, 0) + rss
    return per_engine


def collect_process_memory(proc_root: str = "/proc",
                           sys_fs: str = "/sys/fs/cgroup") -> None:
    if _rss_gauge is None:
        return
    try:
        with _sampling_lock:
            role = process_role()
            rss = read_vm_rss_bytes(os.path.join(proc_root, "self", "status"))
            limit = read_cgroup_memory_limit(proc_root=proc_root, sys_fs=sys_fs)
            _rss_gauge.labels(process=role).set(rss)
            _limit_gauge.labels(process=role).set(limit)
            if limit > 0:
                _ratio_gauge.labels(process=role).set(rss / limit)
                _unbounded_gauge.labels(process=role).set(0)
            else:
                _ratio_gauge.labels(process=role).set(0)
                _unbounded_gauge.labels(process=role).set(1)
            per_engine = _sample_engine_children(pid_status_dir=proc_root)
            _known_engines.update(set(per_engine))
            for engine in _known_engines:
                _engine_child_gauge.labels(process=role, engine=engine).set(
                    per_engine.get(engine, 0))
    except Exception:
        return


def effective_memory_limit_report(proc_root: str = "/proc",
                                  sys_fs: str = "/sys/fs/cgroup") -> str:
    role = process_role()
    limit = read_cgroup_memory_limit(proc_root=proc_root, sys_fs=sys_fs)
    if limit > 0:
        return (f"[memory-limit] process={role} cgroup limit={limit} bytes "
                f"({limit / (1024 ** 3):.2f} GiB)")
    return f"[memory-limit] process={role} cgroup limit=unbounded (no memory.max set)"


def log_effective_memory_limit() -> None:
    from src.kernel.config import log
    try:
        report = effective_memory_limit_report()
    except Exception as e:
        log.warning(f"[memory-limit] selfcheck failed: {e}")
        return
    if "unbounded" in report:
        log.warning(f"{report} — set systemd MemoryMax/MemoryHigh (deploy/systemd/"
                    f"grape-worker-server.service) to bound RSS growth")
    else:
        log.info(report)
