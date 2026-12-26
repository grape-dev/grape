"""Issue #5048：agent 孤儿进程治理指标（残留 Gauge + 回收 Counter）。

背景：leader 崩溃/OOM 后忽略 SIGTERM 的孙进程脱离进程组长期残留（单机实测 65 个
node 进程、RSS 合计 2.4G、24h 内 3 次 OOM），此前 /metrics 上零序列——「看不见」
也就无法设限与告警，只能靠外部 CPU 告警事后发现。

拉取时采样（on_metrics_scrape 钩子调用，无新链路，对齐 process_memory 模式）：
- grape_agent_orphan_processes              残留孤儿进程数（Gauge，无标签）
- grape_agent_orphan_rss_bytes              残留孤儿进程 RSS 合计（Gauge，无标签）
- grape_agent_orphan_reaped_total{reason}   兜底回收计数（Counter，reason 固定枚举
  sigterm / sigkill / skip_active；由 executor.sweep_orphan_processes 增量上报）

口径（QA 复审 PR #2581）：
- 采样与 sweep 共用 _orphan_candidates 的活跃护栏（本进程 _active_procs +
  跨 worker 活跃工位登记 note_task_active 及其子目录，前缀语义）——两侧对称，
  多 worker 部署下 gauge 不把其它 worker 在跑任务计成残留；
- 计数为整组口径：deadline 到点升级 SIGKILL 时全组记 sigkill（含实际死于
  SIGTERM 的成员）；SIGKILL 恰逢 ESRCH 不计；SIGKILL 前复核无根内存成员
  （pgid 复用形态）跳过且不计。详见 sweep_orphan_processes docstring。

文档化告警阈值（告警平台规则不在 Issue #5048 范围，仅在此登记口径）：
- grape_agent_orphan_processes > 0 持续 5min → 告警
- grape_agent_orphan_processes > 10          → 立即告警

install(registry) 与 kernel *_metrics.py 同模式，由 observability.__init__ 注册；
无 prometheus_client 时为 no-op 桩，模块仍可导入（worker 包路径）。
"""
import threading

try:
    from prometheus_client import Counter, Gauge
except Exception:


    class _NoopMetric:
        def __init__(self, *a, **k):
            pass

        def labels(self, *a, **k):
            return self

        def inc(self, *a, **k):
            pass

        def set(self, *a, **k):
            pass

    Counter = Gauge = _NoopMetric

_orphan_count_gauge = None
_orphan_rss_gauge = None
_orphan_reaped_counter = None


_REAP_REASONS = ("sigterm", "sigkill", "skip_active")

_sampling_lock = threading.Lock()


def install(registry) -> None:
    """把 2 个 Gauge + 1 个 Counter 注册进指定 registry（幂等）。"""
    global _orphan_count_gauge, _orphan_rss_gauge, _orphan_reaped_counter
    if _orphan_reaped_counter is not None:
        return
    _orphan_count_gauge = Gauge(
        "grape_agent_orphan_processes",
        "Residual agent orphan processes under the workspace roots whose group "
        "leader is gone (sampled from /proc at scrape time).",
        [], registry=registry)
    _orphan_rss_gauge = Gauge(
        "grape_agent_orphan_rss_bytes",
        "Aggregated RSS of residual agent orphan processes under the workspace "
        "roots (sampled from /proc at scrape time).",
        [], registry=registry)
    _orphan_reaped_counter = Counter(
        "grape_agent_orphan_reaped_total",
        "Processes reaped by sweep_orphan_processes, by reason "
        "(whole-group counting: sigterm=group exited on SIGTERM, "
        "sigkill=group needed SIGKILL, skip_active=skipped due to "
        "active-task guard).",
        ["reason"], registry=registry)


def record_orphan_reaped(reason: str, count: int = 1) -> None:
    """sweep_orphan_processes 回收计数（枚举外/未安装时静默丢弃，绝不抛错）。"""
    if _orphan_reaped_counter is None or reason not in _REAP_REASONS:
        return
    try:
        _orphan_reaped_counter.labels(reason=reason).inc(count)
    except Exception:
        pass


def collect_orphan_processes() -> None:
    """拉取时采样入口：按 WORKSPACE_DIR 只读扫描刷新两个 Gauge。

    任何异常吞掉（埋点绝不拖垮 /metrics）；指标未安装（无 metrics server 的
    worker）时为 no-op。
    """
    if _orphan_count_gauge is None:
        return
    try:
        with _sampling_lock:
            from src.kernel.config import WORKSPACE_DIR
            from src.domains.runtime.agents.executor import find_orphan_processes
            found = find_orphan_processes(WORKSPACE_DIR)
            _orphan_count_gauge.set(len(found))
            _orphan_rss_gauge.set(
                sum(int(entry.get("rss_bytes") or 0) for entry in found))
    except Exception:
        return


def _reset_metrics_for_test() -> None:
    """测试专用：清空模块级指标引用（允许对独立 registry 重新 install）。"""
    global _orphan_count_gauge, _orphan_rss_gauge, _orphan_reaped_counter
    with _sampling_lock:
        _orphan_count_gauge = None
        _orphan_rss_gauge = None
        _orphan_reaped_counter = None
