"""附件引用路径与 URL 兜底文案的共享口径（Issue #4555）。

prompt 构建（kernel）与附件物化/自检（domains.runtime.engine）共用同一套文件名
收敛与签名 URL 文案，避免两侧口径漂移。本模块只依赖标准库，可被 kernel 与
domains 双向引用（符合 R1：kernel 不 import domains）。
"""
from __future__ import annotations

import os


def safe_filename(name) -> str:
    """只保留 basename，并排除 ``.``/``..``，杜绝附件名逃逸 attachments/。"""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    if base in (".", ".."):
        return ""
    return base


def attachment_local_ref(filename) -> str:
    """附件本地引用占位符：``{{ATTACHMENTS_DIR}}/<safe filename>``。

    prompt 构建发生在服务端，此时任务 worktree 尚未建立、绝对路径未知，因此统一
    输出占位符；worker/direct 在 worktree 初始化后替换为 ``{ws}/attachments``。
    """
    return "{{ATTACHMENTS_DIR}}/" + safe_filename(filename)


def url_fallback_suffix(att) -> str:
    """URL 兜底后缀：带过期时间与刷新说明（#1996 同源口径）。"""
    expires_at = str((att or {}).get("expires_at") or "")
    if expires_at:
        return (f" (signed URL, expires_at: {expires_at}; "
                f"refresh via the issue attachment API if expired)")
    return " (permanent URL)"


def url_fallback_text(att) -> str:
    """完整 URL 兜底文案（URL + 过期说明），用于把缺失本地路径改写为签名 URL。"""
    url = str((att or {}).get("url") or "")
    return url + url_fallback_suffix(att)
