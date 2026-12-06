"""codearts 引擎数据目录覆盖指标（Issue #6090）：可安装收集器 + 无依赖 no-op record。

背景（worker 启动日志，2026-12-05）：每次启动稳定出现
``codearts data-dir-overridden counter unavailable: ModuleNotFoundError:
No module named 'prometheus_client'``。根因是 ``src/domains/runtime/engine/codearts.py``
在**模块顶层**自建 ``Counter`` 并向 ``src.domains.insight`` 取主控 registry——worker
包按设计不装 ``prometheus_client``，于是业务模块硬依赖服务端依赖 + 每次启动刷一条
无行动价值的 WARNING；降级分支还靠 ``pragma: no cover`` 规避，单测覆盖不到。

本模块把该计数器下沉到 kernel，沿用既有分层契约
（``claim_metrics`` / ``webhook_metrics`` / ``sandbox_status_metrics``）：

- kernel 不 import domains（``scripts/check-arch.py`` R1 HARD），``CollectorRegistry``
  由 insight 域持有，这里只定义「可安装收集器 + record 入口」，由
  ``src/domains/insight/observability/__init__.py`` 启动时 ``install(registry)``；
- 顶层零硬依赖：不 import ``prometheus_client``（在 ``install`` 内延迟 import），
  worker 进程 import 本模块永不抛、不打 WARNING；
- 未安装时 ``record_overridden()`` 是 no-op；计数异常只记 debug（绝不影响任务执行）；
- 一个进程可注册进多个 registry（每个测试各 new 一个 ``CollectorRegistry``），
  record 对所有已注册收集器同步计数。

指标不带 label（口径只有「命中无条件 wrapper 的任务数」一个维度），基数恒定。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

_log = logging.getLogger(__name__)

#: Issue #5370 起沿用的指标名（看板/告警按此名检索，本单不改名）
OVERRIDDEN_TOTAL_METRIC = "grape_codearts_data_dir_overridden_total"

_LOCK = threading.Lock()
#: 已注册的 registry 及其收集器：[{"registry", "overridden"}]
_INSTALLS: list[dict] = []

_OVERRIDDEN_DESC = (
    "codearts tasks started with an installer wrapper that unconditionally "
    "overrides KERNEL_DATA_DIR (per-task write allowlist ineffective) (issue #5370)"
)


def install(registry: Any) -> bool:
    """把 codearts 数据目录覆盖计数器注册进给定 CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False（不重复建收集器）。
    依赖缺失（未装 prometheus_client → ImportError）或重名（ValueError）只降级为 no-op，
    绝不让 import 本模块的进程在启动期抛异常（本模块 docstring 的承诺）。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "overridden": Counter(OVERRIDDEN_TOTAL_METRIC, _OVERRIDDEN_DESC,
                                      registry=registry),
            }
        except (ImportError, ValueError):
            # ImportError：进程不带 prometheus_client（worker 包 / 精简镜像）；
            # ValueError：同一 registry 重复注册。两者都只降级为 no-op。
            return False
        _INSTALLS.append(_inst)
        return True


def reset_installs() -> None:
    """测试用：清空已注册收集器（生产不调用）。"""
    with _LOCK:
        _INSTALLS.clear()


def record_overridden() -> None:
    """记录一次「安装器 wrapper 无条件覆盖 KERNEL_DATA_DIR」（未安装指标时 no-op）。

    命名与 ``codearts.note_wrapper_overridden`` 的语义一一对应：每次命中记 1。
    计数失败只降级为 debug（指标绝不影响任务执行，但缺失必须可定位）。
    """
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["overridden"].inc()
        except Exception as e:  # noqa: BLE001 - 指标绝不影响任务，但缺失必须可定位
            _log.debug(f"codearts_metrics: overridden counter inc failed: {e}")