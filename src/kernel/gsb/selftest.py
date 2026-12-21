"""GSB 自检循环：周期性跨域读一次，验证总线可用并给流量看板提供稳定信号。

只在 ``GRAPE_PROVIDER_MODE=remote`` 时启用（Local 模式下没有跨域调用，探它没意义）。
全部是只读调用，异常吞掉只告警，不影响业务；单次最坏耗时受客户端总预算约束。

自检失败必须可被指标/告警/健康视图看见：失败进 ``gsb_selftest_failures_total``，连续失败轮数进
``gsb_selftest_consecutive_failures`` 与进程内快照（``selftest_snapshot()``，由 ``/health`` 暴露）。
轮数只有进程自己数得准——自检周期可配，Prometheus 的 rate 窗口会随周期漂移。
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.gsb import metrics as _gsb_metrics
from src.kernel.gsb.provider import get_service, is_remote_mode

SELFTEST_INTERVAL = int(os.environ.get("GRAPE_GSB_SELFTEST_INTERVAL", "300"))

#: 连续失败达到该轮数才算总线到该服务不通——一次采样抖动不告警、不摘流。
#: 告警规则读进程已判定的 ``gsb_selftest_failing``，阈值只在这里定义。
SELFTEST_FAILING_ROUNDS = 2

# 服务名 → (方法名, 说明)。只挑无参只读方法，避免影响业务数据。
_PROBES = (
    ("runtime", "get_runtimes"),
    ("insight", "aggregate_runtime_stats"),
)

_STATE_LOCK = threading.Lock()
#: service → {result, last_run_at, last_success_at, consecutive_failures, last_error}
_STATE: dict[str, dict] = {}


def selftest_enabled() -> bool:
    """remote 模式 + 未显式关闭时启用。"""
    if os.environ.get("GRAPE_GSB_SELFTEST", "").strip().lower() in ("0", "false", "off"):
        return False
    return is_remote_mode()


def _iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _record(service: str, method: str, err: str | None) -> int:
    """记一轮探针结果，返回该服务的当前连续失败轮数。"""
    now = time.time()
    with _STATE_LOCK:
        row = _STATE.setdefault(service, {
            "result": "unknown", "last_run_at": 0.0, "last_success_at": 0.0,
            "consecutive_failures": 0, "last_error": "",
        })
        row["last_run_at"] = now
        if err:
            row["result"] = err
            row["last_error"] = err
            row["consecutive_failures"] += 1
        else:
            row["result"] = "ok"
            row["last_error"] = ""
            row["last_success_at"] = now
            row["consecutive_failures"] = 0
        consecutive = row["consecutive_failures"]
    if err:
        _gsb_metrics.observe_selftest_failure(service, method)
    _gsb_metrics.set_selftest_consecutive(service, consecutive)
    _gsb_metrics.set_selftest_failing(service, consecutive >= SELFTEST_FAILING_ROUNDS)
    return consecutive


def selftest_snapshot() -> dict:
    """各服务最近一次自检结果（供 ``/health`` 与严格就绪判定读取）。"""
    with _STATE_LOCK:
        rows = {svc: dict(row) for svc, row in _STATE.items()}
    return {
        svc: {
            "result": row["result"],
            "consecutive_failures": row["consecutive_failures"],
            "last_run_at": _iso(row["last_run_at"]),
            "last_success_at": _iso(row["last_success_at"]),
            "last_error": row["last_error"],
        }
        for svc, row in rows.items()
    }


def failing_services(threshold: int = SELFTEST_FAILING_ROUNDS) -> list[str]:
    """连续失败达阈值的服务名（健康视图据此判定，阈值只在这里定义）。"""
    with _STATE_LOCK:
        rows = {svc: row["consecutive_failures"] for svc, row in _STATE.items()}
    return sorted(svc for svc, rounds in rows.items() if int(rounds or 0) >= threshold)


def reset_selftest_state() -> None:
    """清空进程内自检快照（测试/配置热更新用）。"""
    with _STATE_LOCK:
        _STATE.clear()


def run_selftest_once() -> dict:
    """同步执行一轮自检，返回 {service: "ok" | 错误类型}。"""
    result: dict[str, str] = {}
    for service, method in _PROBES:
        try:
            svc = get_service(service)
            getattr(svc, method)()
            result[service] = "ok"
            _record(service, method, None)
        except Exception as exc:  # noqa: BLE001 - 自检失败不能拖垮进程
            result[service] = type(exc).__name__
            _record(service, method, type(exc).__name__)
            log.warning(f"GSB selftest failed: service={service} method={method} err={type(exc).__name__}: {exc}")
    return result


async def gsb_selftest_loop(interval: int | None = None) -> None:
    """后台循环：每 interval 秒跑一次自检（默认 300s）。"""
    if not selftest_enabled():
        return
    wait = interval or SELFTEST_INTERVAL
    log.info(f"GSB selftest loop started (interval={wait}s, mode=remote)")
    while True:
        try:
            result = await asyncio.to_thread(run_selftest_once)
            if all(v == "ok" for v in result.values()):
                log.info(f"GSB selftest ok: {result}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning(f"GSB selftest loop error: {type(exc).__name__}: {exc}")
        await asyncio.sleep(wait)