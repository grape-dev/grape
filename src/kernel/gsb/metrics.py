"""GSB 客户端侧指标（跨域调用流向）。

分层约束：kernel 不能 import domains（check-arch R1 HARD），而 Prometheus 的
CollectorRegistry 由 insight 域持有。所以这里只定义「可安装的收集器 + 无副作用的
observe 入口」，由 insight 的 metrics server 启动时调用 ``install(registry)`` 注入。

安装前 observe() 是 no-op（METRICS_ADDR 未设时零开销）。
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any

_CLIENT_REQUESTS: Any = None
_CLIENT_DURATION: Any = None
# Issue #6742：非幂等写在读相位超时后既不能重试也不能判定，单独计数。
_WRITE_AMBIGUOUS: Any = None
# 自检失败与连续失败轮数：自检失败此前只有 WARNING，告警与健康视图都看不到。
_SELFTEST_FAILURES: Any = None
_SELFTEST_CONSECUTIVE: Any = None
_SELFTEST_FAILING: Any = None

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)

# 写歧义时间线（进程内）：回答「窗口内发生了几次、命中哪些实例」。
# Prometheus 计数器只增不减，累计值不能直接当窗口量用——那会让告警一旦越阈就永久 firing，
# 也让 overview 的 stale 归因在历史任意一次歧义后永久停在 event_write_failure。
_WRITE_AMBIGUOUS_EVENTS: deque[tuple[float, str]] = deque()
_WRITE_AMBIGUOUS_WINDOW_SECONDS = 600.0
# 时间线保留 7 天（覆盖 overview 最长 range），并按条数封顶防止风暴期无界增长。
_WRITE_AMBIGUOUS_RETENTION_SECONDS = 7 * 86400.0
_WRITE_AMBIGUOUS_MAX_EVENTS = 5000


def install(registry: Any) -> None:
    """把 GSB 客户端指标注册到给定的 prometheus_client CollectorRegistry。

    幂等：重复调用不会重复注册（重复注册会抛 ValueError，这里直接忽略）。
    """
    global _CLIENT_REQUESTS, _CLIENT_DURATION, _WRITE_AMBIGUOUS
    global _SELFTEST_FAILURES, _SELFTEST_CONSECUTIVE, _SELFTEST_FAILING
    if _CLIENT_REQUESTS is not None:
        return
    from prometheus_client import Counter, Gauge, Histogram

    try:
        _CLIENT_REQUESTS = Counter(
            "grape_gsb_client_requests_total",
            "Cross-domain calls issued through the GSB client.",
            ["target", "caller", "method", "status", "instance"],
            registry=registry,
        )
        _CLIENT_DURATION = Histogram(
            "grape_gsb_client_duration_seconds",
            "GSB client call duration.",
            ["target", "method", "status", "instance"],
            registry=registry,
            buckets=_BUCKETS,
        )
        # Issue #6742：读相位超时后「写结果不可判定」的独立计数。与 remote_timeout
        # 分开是因为语义不同——超时只说明没读到响应，写歧义说明请求可能已落库。
        _WRITE_AMBIGUOUS = Counter(
            "gsb_write_ambiguous_total",
            "Non-idempotent GSB writes whose read phase timed out (result undeterminable).",
            # 不用 Prometheus 保留标签 `instance`：默认 honor_labels:false 下它会被 scrape
            # 目标重命名为 exported_instance，按实例分组的 brownout 规则就会分组到抓取目标。
            ["service", "path", "gsb_instance", "err", "method"],
            registry=registry,
        )
        # 自检失败此前只落 WARNING：告警通道看不见，健康视图也没有它。
        _SELFTEST_FAILURES = Counter(
            "gsb_selftest_failures_total",
            "GSB selftest probe failures.",
            ["service", "method"],
            registry=registry,
        )
        # 连续失败轮数用 Gauge 而不是 rate()：自检周期可配，rate 窗口会随周期漂移，
        # 「连续 ≥2 轮」这种轮次语义只有进程自己数得准。成功一轮即归零。
        _SELFTEST_CONSECUTIVE = Gauge(
            "gsb_selftest_consecutive_failures",
            "Consecutive GSB selftest rounds that failed for a service.",
            ["service"],
            registry=registry,
        )
        # 「连续 N 轮失败」这一判定由进程按自检模块的阈值给出，告警规则只读结果：
        # 规则里再写一遍阈值，两处就会各自漂移。
        _SELFTEST_FAILING = Gauge(
            "gsb_selftest_failing",
            "GSB selftest currently failing for a service (1 = failing).",
            ["service"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
        pass


def observe(
    target: str,
    caller: str,
    method: str,
    status: str,
    seconds: float,
    instance: str = "",
) -> None:
    """记录一次跨域调用（未安装指标时为 no-op）。

    ``instance`` 是本次命中的实例（host:port）。多实例负载均衡后，
    没有这个维度就看不出发往哪个实例、各实例的错误率与延迟差异。
    """
    if _CLIENT_REQUESTS is None or _CLIENT_DURATION is None:
        return
    _CLIENT_REQUESTS.labels(
        target=target, caller=caller, method=method, status=str(status), instance=instance
    ).inc()
    _CLIENT_DURATION.labels(
        target=target, method=method, status=str(status), instance=instance
    ).observe(seconds)


def observe_write_ambiguous(
    service: str, path: str, instance: str, err: str, method: str = "POST"
) -> None:
    """记录一次「非幂等写 + 读相位超时」的写歧义。

    时间线始终记录（不依赖指标是否安装），因为进程内告警与 overview 归因在
    未挂 /metrics 时也要能读到；Prometheus Counter 仅在 install 后累加。
    """
    now = time.time()
    _WRITE_AMBIGUOUS_EVENTS.append((now, instance))
    while len(_WRITE_AMBIGUOUS_EVENTS) > _WRITE_AMBIGUOUS_MAX_EVENTS:
        _WRITE_AMBIGUOUS_EVENTS.popleft()
    if _WRITE_AMBIGUOUS is None:
        return
    _WRITE_AMBIGUOUS.labels(
        service=service, path=path, gsb_instance=instance, err=err, method=method
    ).inc()


def observe_selftest_failure(service: str, method: str) -> None:
    """记录一次自检失败（未安装指标时为 no-op）。"""
    if _SELFTEST_FAILURES is None:
        return
    _SELFTEST_FAILURES.labels(service=service, method=method).inc()


def set_selftest_consecutive(service: str, rounds: int) -> None:
    """发布某服务的连续失败轮数（成功一轮后由调用方置 0）。"""
    if _SELFTEST_CONSECUTIVE is None:
        return
    _SELFTEST_CONSECUTIVE.labels(service=service).set(float(rounds))


def set_selftest_failing(service: str, failing: bool) -> None:
    """发布某服务是否已达「连续失败」判定（未安装指标时为 no-op）。"""
    if _SELFTEST_FAILING is None:
        return
    _SELFTEST_FAILING.labels(service=service).set(1.0 if failing else 0.0)


def _prune_events(now: float) -> None:
    """丢弃超出保留期的旧事件（时间线按追加时间单调，头部即最旧）。"""
    horizon = now - _WRITE_AMBIGUOUS_RETENTION_SECONDS
    while _WRITE_AMBIGUOUS_EVENTS and _WRITE_AMBIGUOUS_EVENTS[0][0] < horizon:
        _WRITE_AMBIGUOUS_EVENTS.popleft()


def write_ambiguous_snapshot(window_seconds: float | None = None) -> dict:
    """当前进程内 ``window_seconds`` 窗口的写歧义计数（供告警/归因读取）。

    返回 ``{"total": n, "instances": k, "by_instance": {...}}``，全部按窗口计算
    （默认 10 分钟）：``total`` 只数窗口内事件，滑出窗口即归零，规则才能 resolved。
    计数不依赖指标是否安装，未安装时同样能读到窗口量。
    """
    span = float(window_seconds or _WRITE_AMBIGUOUS_WINDOW_SECONDS)
    now = time.time()
    _prune_events(now)
    cutoff = now - span
    by_instance: dict[str, int] = {}
    total = 0
    for ts, inst in list(_WRITE_AMBIGUOUS_EVENTS):
        if ts < cutoff:
            continue
        total += 1
        if inst:
            by_instance[inst] = by_instance.get(inst, 0) + 1
    return {"total": total, "instances": len(by_instance), "by_instance": by_instance}