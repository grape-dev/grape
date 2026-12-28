"""进程 fd 占用与上限指标（拉取时采样，Issue #6868）。

EMFILE 事故期间 `/metrics` 上没有任何 fd 序列：占用爬到上限、accept 开始失败，只能事后翻
Loki 才知道。这组 gauge 给出占用、上限与占比，accept 侧计数与告警才有基线和分母。

采样 `/proc/self/fd` 的目录条目数减 1：列目录本身占一个 fd，不减会恒高 1 并让 ratio 在
上限附近出现假性打满。上限读 `getrlimit(RLIMIT_NOFILE)`，soft 为 -1（unlimited）时 ratio 报 0，
避免除零把「无上限」显示成打满。

install(registry) 与 kernel metrics 同模式，由 observability.__init__ 注册；worker 包无
prometheus_client 时 Gauge 为 no-op 桩，模块仍可导入。
"""
import threading

try:
    from prometheus_client import Gauge
except Exception:
    from src.domains.insight.observability import Gauge

from src.kernel.fd_probe import read_fd_count, read_nofile_limits
from src.domains.insight.observability.process_memory import process_role

_gauge_open = None
_soft_gauge = None
_hard_gauge = None
_ratio_gauge = None

_sampling_lock = threading.Lock()


def install(registry) -> None:
    """把 4 个 fd gauge 注册进指定 registry（observability.__init__ 调用，幂等）。"""
    global _gauge_open, _soft_gauge, _hard_gauge, _ratio_gauge
    if _gauge_open is not None:
        return
    _gauge_open = Gauge(
        "grape_process_fd_open",
        "Open file descriptors of this process (entries in /proc/<pid>/fd).",
        ["process"], registry=registry)
    _soft_gauge = Gauge(
        "grape_process_fd_soft_limit",
        "RLIMIT_NOFILE soft limit of this process; -1 when unlimited.",
        ["process"], registry=registry)
    _hard_gauge = Gauge(
        "grape_process_fd_hard_limit",
        "RLIMIT_NOFILE hard limit of this process; -1 when unlimited.",
        ["process"], registry=registry)
    _ratio_gauge = Gauge(
        "grape_process_fd_ratio",
        "Open descriptors / soft limit; 0 when the soft limit is unlimited.",
        ["process"], registry=registry)


def collect_process_fd(proc_root: str = "/proc", getrlimit=None, resource=None) -> None:
    """拉取时采样入口：刷新 4 个 gauge。任何异常吞掉，绝不拖垮 /metrics。"""
    if _gauge_open is None:
        return
    try:
        with _sampling_lock:
            role = process_role()
            opened = read_fd_count(proc_root=proc_root)
            soft, hard = read_nofile_limits(getrlimit=getrlimit, resource=resource)
            if opened < 0:
                return
            _gauge_open.labels(process=role).set(opened)
            _soft_gauge.labels(process=role).set(soft)
            _hard_gauge.labels(process=role).set(hard)
            _ratio_gauge.labels(process=role).set(opened / soft if soft > 0 else 0)
    except Exception:
        return
