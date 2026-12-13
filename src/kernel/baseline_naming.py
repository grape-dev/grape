"""工作区基线命名语义（Issue #5325）。

`local-*`（如 `local-dev-a`）是**本机（设备级）工作区基线哨兵**：它只描述某台
设备上的本地工作区，天然不等于任何共享 head，不得作为 `expected_baseline` 参与
SHA / ahead-behind 比对。本模块只放纯命名判定，供运行时（repogit）与 API 读取侧
（session_store）共用，避免两边各写一份口径漂移。
"""

from __future__ import annotations

__all__ = [
    "LOCAL_BASELINE_PREFIX",
    "REPO_DEFAULT_SOURCE",
    "SCENE_INJECTED_SOURCE",
    "expected_baseline_source",
    "is_local_baseline_sentinel",
    "strip_branch_ref",
]

LOCAL_BASELINE_PREFIX = "local-"

# `expected_baseline` 取值来源：场景注入基线优先，缺省（未注入/不可用/哨兵）回退仓库
# 默认分支。来源随基线一起透出，使分叉/不可达诊断能区分「场景基线被误取成默认分支」。
SCENE_INJECTED_SOURCE = "scene_injected"
REPO_DEFAULT_SOURCE = "repo_default"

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


def expected_baseline_source(resolved, requested, fallback_reason="") -> str:
    """解析后的基线取自场景注入值还是仓库默认分支。

    只有 requested 非空、与 resolved 同名、且未发生回退时才判定为场景注入；
    其余（无注入、注入分支远端缺失、`local-*` 哨兵回退）都是仓库默认分支。
    """
    resolved_name = strip_branch_ref(resolved)
    requested_name = strip_branch_ref(requested)
    if (requested_name and resolved_name == requested_name
            and not str(fallback_reason or "").strip()):
        return SCENE_INJECTED_SOURCE
    return REPO_DEFAULT_SOURCE
