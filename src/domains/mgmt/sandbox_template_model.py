from __future__ import annotations

from typing import Any, Mapping


def effective_template_status(row: Mapping[str, Any]) -> str:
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
    return "draft"


def template_available_for_task(row: Mapping[str, Any]) -> bool:
    return effective_template_status(row) == "published"


def apply_template_model(row: Mapping[str, Any]) -> dict:
    out = dict(row)
    status = effective_template_status(out)
    out["effective_status"] = status
    out["available_for_task"] = status == "published"
    return out
