"""任务终态取值表与可重试判据（Issue #4902 / #6445）。

终态推导（``finish_reason``）要拿 provider 空响应的分类结果，而分类器归一出的
分类码又取自本表；取值单独成模块，推导侧与分类侧都只向下依赖它，避免
``finish_reason`` 与 ``provider_check`` 互相 import。

``FINISH_REASONS`` 是终态语义的单一来源：写入侧落库取值、读取侧看板口径与
``normalize_finish_reason`` 的校验都按它判定——新增终态必须先在表里登记，
否则落库值会在读取侧被当成未知值丢掉。
"""
from __future__ import annotations

FINISH_COMPLETED = "completed"
FINISH_TIMEOUT = "timeout"
FINISH_STALLED = "stalled"
FINISH_BLOCKED_PERMISSION = "blocked_permission"
FINISH_CANCELLED = "cancelled"
#: 普通非零退出 / 未分类失败的兜底值。
FINISH_FAILED = "failed"
#: provider 返回空内容（no content / no tool calls）：终态失败但可换 backend 或按
#: checkpoint 续跑，与普通 ``failed`` 区分，避免整单判死并丢弃已完成的工具工作。
FINISH_PROVIDER_EMPTY_RESPONSE = "provider_empty_response"
#: 业务产出已形成但收尾写操作失败，保留完成语义但不计成功。
FINISH_COMPLETED_WITH_ERRORS = "completed_with_errors"

#: 全部终态取值（``failed`` 为普通失败兜底，其余为业务终态分类）。
FINISH_REASONS = (
    FINISH_COMPLETED,
    FINISH_COMPLETED_WITH_ERRORS,
    FINISH_TIMEOUT,
    FINISH_STALLED,
    FINISH_BLOCKED_PERMISSION,
    FINISH_CANCELLED,
    FINISH_FAILED,
    FINISH_PROVIDER_EMPTY_RESPONSE,
)

#: 可重试终态：命中后允许换 backend / 按 checkpoint 续跑，而不是直接判死。
RETRIABLE_FINISH_REASONS = (FINISH_PROVIDER_EMPTY_RESPONSE,)


def is_retriable_finish_reason(reason) -> bool:
    """终态归因是否可重试（换 backend / checkpoint 续跑）。"""
    return str(reason or "").strip().lower() in RETRIABLE_FINISH_REASONS


__all__ = [
    "FINISH_COMPLETED",
    "FINISH_TIMEOUT",
    "FINISH_STALLED",
    "FINISH_BLOCKED_PERMISSION",
    "FINISH_CANCELLED",
    "FINISH_FAILED",
    "FINISH_PROVIDER_EMPTY_RESPONSE",
    "FINISH_COMPLETED_WITH_ERRORS",
    "FINISH_REASONS",
    "RETRIABLE_FINISH_REASONS",
    "is_retriable_finish_reason",
]
