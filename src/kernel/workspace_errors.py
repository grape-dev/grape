"""Issue #6132：工作区磁盘/容量错误码单一来源。

建树（`repo_base` 取基线 / `worktree_add`）阶段的本机文件系统故障
（ENOSPC / EDQUOT / EIO）过去会落入 `GIT_FETCH_NETWORK`（网络类）并被外层记成
`ProcessKilled`，排障方向完全反向。本模块只做两件事：

- 定义稳定错误码枚举 `GIT_DISK_FULL`（基线阶段）与 `WORKSPACE_NO_SPACE`（建树阶段），
  供 repogit 常量区**再导出**（与 `src.kernel.credential_errors` 同一模式，单一来源）；
- 提供磁盘 errno 文本判据 `capacity_errno_reason`，仅用于**归因/主机容量标记**。

设计约束（Spec）：
- 磁盘 errno（ENOSPC/EIO）**不算只读**——禁止据此走只读降级（会掩盖真实错误、
  产生同分支双工作树）；只读判据仍是 `repogit.readonly_errno_reason` 的
  EROFS/EACCES/EPERM。
"""
from __future__ import annotations

import re
from enum import Enum


class WorkspaceErrorCode(str, Enum):
    """工作区/交付阶段稳定错误码（task_errors / failure_info 值域）。"""

    GIT_DISK_FULL = "GIT_DISK_FULL"          # 基线 fetch/clone 阶段磁盘/容量故障
    WORKSPACE_NO_SPACE = "WORKSPACE_NO_SPACE"  # worktree add / 建树阶段磁盘/容量故障
    CREDENTIAL_UNAVAILABLE = "CREDENTIAL_UNAVAILABLE"  # 工作区已建好但凭据通道不可用
    DELIVERY_FAILED = "DELIVERY_FAILED"      # 推送点失败（已实现未交付）


#: 容量类错误码集合（外层归因、主机标记共用，避免各处再写字面量）。
CAPACITY_ERROR_CODES = frozenset((
    WorkspaceErrorCode.GIT_DISK_FULL.value,
    WorkspaceErrorCode.WORKSPACE_NO_SPACE.value,
))

#: 规范 errno 标签 → 文本判据。顺序即优先级（同一条 stderr 可能同时含
#: `file write error (No space left on device)`，先命中 ENOSPC 更准确）。
_CAPACITY_ERRNO_PATTERNS = (
    ("ENOSPC", re.compile(
        r"\bENOSPC\b|no space left on device|not enough space|"
        r"insufficient (?:disk )?space|disk full",
        re.IGNORECASE)),
    ("EDQUOT", re.compile(
        r"\bEDQUOT\b|disk quota exceeded|quota exceeded",
        re.IGNORECASE)),
    ("EIO", re.compile(
        r"\bEIO\b|input/output error|i/o error|file write error|"
        r"unable to write (?:new )?(?:loose object|index|pack).*|"
        r"unpack-objects failed|fatal: write error|write error:",
        re.IGNORECASE)),
)


def capacity_errno_reason(text) -> str:
    """从错误文本识别磁盘/容量 errno → 规范标签（ENOSPC/EDQUOT/EIO）。

    无命中返回空串。**仅用于归因与失败主机容量标记**，不得据此判只读或降级建树。
    接受 str 或带 ``stderr``/``stdout`` 属性的 git 结果对象。
    """
    if text is None:
        return ""
    raw = (getattr(text, "stderr", "") or "") + "\n" + (getattr(text, "stdout", "") or "")
    if not isinstance(text, str):
        text = raw if raw.strip() else ""
    s = str(text or "")
    if not s:
        return ""
    for label, pattern in _CAPACITY_ERRNO_PATTERNS:
        if pattern.search(s):
            return label
    return ""


def is_capacity_error_code(code) -> bool:
    """错误码是否属于磁盘/容量类（单一来源判定）。"""
    return str(code or "").strip() in CAPACITY_ERROR_CODES


__all__ = [
    "WorkspaceErrorCode",
    "CAPACITY_ERROR_CODES",
    "capacity_errno_reason",
    "is_capacity_error_code",
]
