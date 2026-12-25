"""运行期故障面计数器（kernel 注入模式）。

wrapper 身份不一致 / 绑定技能物化等待超时 / XFF fail-closed 拒绝三类故障只落
log 与结构化字段时 Grafana 无面板。收集器定义在 kernel（kernel 不依赖 domains），
由 insight 域 registry 注入；口径与 ``runs_dedupe_metrics`` / ``claim_metrics``
一致，install 前全部 no-op：

    grape_batch_fault_total{kind, detail}   Counter
        kind: wrapper_identity_mismatch | skill_materialize_timeout
        detail: 有界标签（引擎名 / 超时分类 / 封禁键来源形态），基数固定枚举。

标签基数有界：detail 只取固定枚举值或引擎名（引擎名集合本就有界）。
"""
from __future__ import annotations

from typing import Any

_KINDS = ("wrapper_identity_mismatch", "skill_materialize_timeout")

# install 前为 None，调用点 no-op（worker 包不带 prometheus_client 也能 import）。
_FAULT: Any = None


def install(registry: Any) -> None:
    """把计数器注册进 insight registry；重复 install 幂等。"""
    global _FAULT
    if _FAULT is not None:
        return
    from prometheus_client import Counter
    _FAULT = Counter(
        "grape_batch_fault_total",
        "Runtime fault surfaces: wrapper identity mismatch, skill materialize timeout, XFF fail-closed",
        ["kind", "detail"], registry=registry)


def fault_inc(kind: str, detail: str = "", amount: int = 1) -> None:
    """计数一次故障；kind 必须来自 _KINDS，未 install 时 no-op。"""
    if _FAULT is None or kind not in _KINDS:
        return
    try:
        _FAULT.labels(kind=kind, detail=detail).inc(amount)
    except Exception:  # noqa: BLE001 - 指标失败不影响故障路径本身
        pass
