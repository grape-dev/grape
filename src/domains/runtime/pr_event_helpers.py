"""Shared PR subscription event/card helpers.

Kept free of route/database imports so both the materialized summary layer
(pr_subscription_summary) and the issue routes can depend on this module
without a circular dependency.
"""
from __future__ import annotations

import json
import re

from src.kernel.time_utils import normalize_event_time

_PR_PSEUDO_RE = re.compile(r"^#?pr_([0-9]+)(?:_([A-Za-z0-9._-]+))?$")


def _parse_pr_pseudo_issue_id(raw) -> dict | None:
    """Parse a PR subscription pseudo issue id (#pr_<n>[_<scene>])."""
    t = str(raw or "").strip()
    _m = _PR_PSEUDO_RE.fullmatch(t)
    if not _m:
        return None
    _pr_num = int(_m.group(1))
    if _pr_num <= 0:
        return None
    _scene = (_m.group(2) or "").strip()
    _key = f"pr_{_pr_num}_{_scene}" if _scene else f"pr_{_pr_num}"
    return {"pr_number": _pr_num, "scene_id": _scene,
            "issue_number": _key, "ref": f"#{_key}"}


def _pr_json_dict(raw) -> dict:
    """Parse JSON text into a dict; non-JSON/non-object returns an empty dict."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        _obj = json.loads(raw) if isinstance(raw, str) else raw
        return _obj if isinstance(_obj, dict) else {}
    except Exception:
        return {}


def _pr_versions_from_text(*texts) -> str:
    """Extract a head sha from free-form summary/result text as a fallback."""
    _pat = re.compile(
        r"\b(?:commit|head(?:\s*sha)?|sha|被审\s*head)\s*[:=]?\s*([0-9a-f]{7,64})\b",
        re.IGNORECASE)
    for _t in texts:
        if not _t:
            continue
        _m = _pat.search(str(_t))
        if _m:
            return _m.group(1)
    return ""


def _pr_versions_from_event(payload, result, summary="") -> dict:
    """Extract target/reviewed PR head versions from one event payload/result."""
    _p = _pr_json_dict(payload)
    _r = _pr_json_dict(result)
    _pr_obj = _p.get("pull_request") or _p.get("merge_request") or {}
    _pr_head = ""
    if isinstance(_pr_obj, dict):
        _head_obj = _pr_obj.get("head") if isinstance(_pr_obj.get("head"), dict) else {}
        _pr_head = str(_head_obj.get("sha") or _pr_obj.get("sha") or "")
    _target = (_p.get("head_sha") or _p.get("delivery_sha") or _p.get("_review_head_sha")
               or _p.get("review_head_sha") or _p.get("_qa_verdict_head_sha")
               or _p.get("target_version") or _p.get("_qa_verdict_live_head_sha")
               or _pr_head or _r.get("target_version") or _r.get("head_sha") or "")
    _reviewed = (_p.get("reviewed_head_sha") or _p.get("_reviewed_head_sha")
                 or _p.get("_qa_verdict_head_sha") or _p.get("reviewed_version")
                 or _r.get("reviewed_version") or _r.get("reviewed_head_sha") or "")
    if not _target and not _reviewed:
        _target = _pr_versions_from_text(summary, result)
    return {"target_version": str(_target or ""), "reviewed_version": str(_reviewed or "")}


def _pr_event_scene(ev: dict) -> str:
    """Return the scene owning an event (pseudo issue id first, then scene_id)."""
    _parsed = _parse_pr_pseudo_issue_id((ev or {}).get("issue_id"))
    return (_parsed or {}).get("scene_id") or str((ev or {}).get("scene_id") or "")


__all__ = [
    "normalize_event_time",
    "_parse_pr_pseudo_issue_id",
    "_pr_json_dict",
    "_pr_versions_from_text",
    "_pr_versions_from_event",
    "_pr_event_scene",
]