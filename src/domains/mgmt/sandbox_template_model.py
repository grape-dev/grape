"""沙箱模板统一模型（用户 API 与 Admin API 共用）。

数据库只有一张 ``grape_t_sandbox_templates``；两个 API 入口保留：
- 用户：``GET /settings/sandbox-templates``
- 管理：``GET /global-workers/{provider_id}/templates``

两边必须共用这里的 effective_status / available_for_task 判定，
不能一边只看 enabled，另一边看 review_status。
"""
from __future__ import annotations

import json
from typing import Any, Mapping


def _engine_names(row: Mapping[str, Any]) -> list[str]:
    """把 engines 字段（JSON 字符串或列表）解析成引擎名列表；空/非法按空列表处理。"""
    raw = row.get("engines")
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x or "").strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001 - 脏数据按未绑定处理，不阻断列表
            return []
        if isinstance(parsed, (list, tuple)):
            return [str(x) for x in parsed if str(x or "").strip()]
    return []


def _has_engine_binding(row: Mapping[str, Any]) -> bool:
    """engines 字段缺失时保持旧口径（调用方未提供绑定信息）；显式提供时按是否非空。"""
    if "engines" not in row:
        return True
    return bool(_engine_names(row))


def effective_template_status(row: Mapping[str, Any]) -> str:
    """把平台状态 + 本地治理 + 探测结果收敛为一个可用性状态。

    返回 disabled / draft / published。

    注意：effective_status 仍是「治理状态」，不因未绑定引擎被改写；
    任务可用性由 available_for_task 叠加引擎绑定事实（避免 published 但无引擎可跑）。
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
    return (effective_template_status(row) == "published"
            and _has_engine_binding(row))


def apply_template_model(row: Mapping[str, Any]) -> dict:
    """在既有行上补统一派生字段，不改变原有字段/类型。"""
    out = dict(row)
    status = effective_template_status(out)
    engine_count = len(_engine_names(out))
    out["effective_status"] = status
    out["engine_count"] = engine_count
    out["engines_bound"] = _has_engine_binding(out)
    out["available_for_task"] = template_available_for_task(out)
    return out