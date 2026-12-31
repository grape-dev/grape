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
        except (json.JSONDecodeError, TypeError):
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
    src = str(row.get("source_status") or "unknown").lower()
    review = str(row.get("review_status") or "draft").lower()
    probe = str(row.get("probe_status") or "pending").lower()
    enabled = bool(row.get("enabled"))

    if src in ("failed", "missing"):
        return "disabled"
    if review in ("disabled", "offline", "offline_pending", "deprecated", "needs_reprobe"):
        return "disabled"
    if review == "published" and probe in ("ok", "partial") and enabled:
        return "published"
    return "draft"


def template_available_for_task(row: Mapping[str, Any]) -> bool:
    return (effective_template_status(row) == "published"
            and _has_engine_binding(row))


def _bound_engine_summaries(row: Mapping[str, Any]) -> list[dict]:
    raw = row.get("bound_engines")
    if isinstance(raw, (list, tuple)):
        out = []
        for item in raw:
            if isinstance(item, Mapping):
                out.append(dict(item))
            elif str(item or "").strip():
                out.append({"engine": str(item), "engine_name": str(item),
                            "source_device": "", "source_credential": "",
                            "effective": None, "template_probe_status": "", "state": ""})
        return out
    probe = str(row.get("probe_status") or "")
    return [{"engine": name, "engine_name": name, "source_device": "",
             "source_credential": "", "effective": None,
             "template_probe_status": probe, "state": ""} for name in _engine_names(row)]


def apply_template_model(row: Mapping[str, Any]) -> dict:
    out = dict(row)
    status = effective_template_status(out)
    bound = _bound_engine_summaries(out)
    engine_count = len(bound) if "bound_engines" in out else len(_engine_names(out))
    out["bound_engines"] = bound
    out["effective_status"] = status
    out["engine_count"] = engine_count
    out["engines_bound"] = _has_engine_binding(out)
    out["available_for_task"] = template_available_for_task(out)
    return out
