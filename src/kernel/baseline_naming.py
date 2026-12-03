"""工作区基线命名语义（Issue #5325）。

`local-*`（如 `local-liufei`）是**本机（设备级）工作区基线哨兵**：它只描述某台
设备上的本地工作区，天然不等于任何共享 head，不得作为 `expected_baseline` 参与
SHA / ahead-behind 比对。本模块只放纯命名判定，供运行时（repogit）与 API 读取侧
（session_store）共用，避免两边各写一份口径漂移。
"""

from __future__ import annotations

__all__ = [
    "LOCAL_BASELINE_PREFIX",
    "is_local_baseline_sentinel",
    "strip_branch_ref",
]

LOCAL_BASELINE_PREFIX = "local-"

_REF_PREFIXES = (
    "refs/remotes/origin/",
    "remotes/origin/",
    "refs/heads/",
    "origin/",
)


def strip_branch_ref(value) -> str:
    """去掉常见 ref 前缀，返回裸分支名（无法识别时原样 strip 返回）。"""
    name = str(value or "").strip()
    for prefix in _REF_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def is_local_baseline_sentinel(value) -> bool:
    """是否 `local-*` 本机工作区基线哨兵（命名语义判定，不看远端是否存在）。"""
    name = strip_branch_ref(value)
    return bool(name) and name.lower().startswith(LOCAL_BASELINE_PREFIX)