"""沙箱模板统一模型（用户 API 与 Admin API 共用）。

数据库只有一张 ``grape_t_sandbox_templates``；两个 API 入口保留：
- 用户：``GET /settings/sandbox-templates``
- 管理：``GET /global-workers/{provider_id}/templates``

两边必须共用这里的 effective_status / available_for_task 判定，
不能一边只看 enabled，另一边看 review_status。
"""
from __future__ import annotations

from typing import Any, Mapping


def effective_template_status(row: Mapping[str, Any]) -> str:
    """把平台状态 + 本地治理 + 探测结果收敛为一个可用性状态。

    返回 disabled / draft / published。
    """
    src = str(row.get("source_status") or "unknown").lower()
    review = str(row.get("review_status") or "draft").lower()
    probe = str(row.get("probe_status") or "pending").lower()
    enabled = bool(row.get("enabled"))

    if src in ("failed", "missing"):
        return "disabled"
    if review in ("disabled", "offline", "offline_pending", "deprecated", "needs_reprobe"):
        return "disabled"
    if review == "published" and probe == "ok" and enabled:
        return "published"
    # 不变量：published 但 probe 不是 ok 时，只算 draft，不能作为可用。
    return "draft"


def template_available_for_task(row: Mapping[str, Any]) -> bool:
    return effective_template_status(row) == "published"


def apply_template_model(row: Mapping[str, Any]) -> dict:
    """在既有行上补统一派生字段，不改变原有字段/类型。"""
    out = dict(row)
    status = effective_template_status(out)
    out["effective_status"] = status
    out["available_for_task"] = status == "published"
    return out