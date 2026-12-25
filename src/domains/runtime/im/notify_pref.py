"""User-level IM notification preference resolution and storage facade (Issue #7901).

Storage lives in the mgmt-owned table ``grape_t_notify_pref``; this module is the
runtime notify path's read/write facade. Every switch column is a nullable
tri-state: ``NULL`` means unspecified, so the repository override row inherits
each field from the global row and finally falls back to default receive.

``allow`` is the single decision function shared by the fan-out gates
(``notify_user`` / ``enqueue_user_notify`` / outbox relay). Lookup failures fail
open (default receive) so a preference-table problem never silences existing
notifications.
"""
from __future__ import annotations

import logging
from typing import Any

from src.kernel.repo_key import to_repo_key
from src.kernel.user_ids import norm_uid

log = logging.getLogger(__name__)

GLOBAL_REPO_KEY = ""
KINDS = (
    "task",
    "awaiting",
    "pending_review",
    "done",
    "error",
    "handoff_alert",
    "pipeline_failed",
)
KIND_COLUMNS = {kind: f"kind_{kind}" for kind in KINDS}
FIELDS = ("master",) + tuple(KIND_COLUMNS[kind] for kind in KINDS)

LAYER_REPO = "repo"
LAYER_GLOBAL = "global"
LAYER_DEFAULT = "default"


def _tri(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("", "none", "null"):
        return None
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def _empty_row() -> dict:
    return {field: None for field in FIELDS}


def _row_fields(row: dict | None) -> dict:
    if not row:
        return _empty_row()
    return {field: _tri(row.get(field)) for field in FIELDS}


def _norm_repo_key(repo_key: Any) -> str:
    return to_repo_key(str(repo_key or "").strip())


REPO_KEY_MAX_LEN = 191


def normalize_repo_key(repo_key: Any) -> str:
    rk = _norm_repo_key(repo_key)
    if not rk:
        raise ValueError("repo_key 不能为空")
    if len(rk) > REPO_KEY_MAX_LEN:
        raise ValueError(f"repo_key 过长（>{REPO_KEY_MAX_LEN}）")
    provider, sep, bare = rk.partition(":")
    if not sep or not provider or any(
            not (ch.isalnum() or ch in "-_.") for ch in provider):
        raise ValueError("repo_key 平台前缀无效")
    from src.kernel.repo_path import RepoPathError, validate_repo_path
    try:
        normalized = validate_repo_path(bare)
    except RepoPathError as exc:
        raise ValueError(str(exc)) from exc
    normalized_rk = f"{provider.lower()}:{normalized}"
    if len(normalized_rk) > REPO_KEY_MAX_LEN:
        raise ValueError(f"repo_key 过长（>{REPO_KEY_MAX_LEN}）")
    return normalized_rk


def _rows_for_pair(rows: list[dict] | None, repo_key: str = "") -> tuple[dict, dict]:
    rk = _norm_repo_key(repo_key)
    global_row: dict = {}
    repo_row: dict = {}
    for row in rows or []:
        row_rk = str(row.get("repo_key") or "")
        fields = _row_fields(row)
        if row_rk == GLOBAL_REPO_KEY:
            global_row = fields
        elif rk and row_rk == rk:
            repo_row = fields
    return global_row, repo_row


def _load_two_rows(user_id: Any, repo_key: str = "") -> tuple[dict, dict]:
    from src.kernel import im_notify_pref_metrics as metrics

    rk = _norm_repo_key(repo_key)
    try:
        from src.domains.mgmt import public as mgmt_public

        rows = mgmt_public.notify_pref_rows_any(user_id, rk)
    except Exception as exc:  # noqa: BLE001 - fail open to default receive
        metrics.record_lookup_failure("rows")
        log.warning("[im-notify] preference lookup failed user=%s repo=%s: %s",
                    user_id, rk, exc)
        return {}, {}
    return _rows_for_pair(rows, repo_key)


def _load_all_rows(user_id: Any) -> list[dict]:
    from src.kernel import im_notify_pref_metrics as metrics

    try:
        from src.domains.mgmt import public as mgmt_public

        return list(mgmt_public.notify_pref_list_by_user_any(user_id) or [])
    except Exception as exc:  # noqa: BLE001 - fail open to default view
        metrics.record_lookup_failure("list")
        log.warning("[im-notify] preference list failed user=%s: %s", user_id, exc)
        return []


def _pick(global_row: dict, repo_row: dict, field: str) -> tuple[bool, str]:
    repo_value = repo_row.get(field)
    if repo_value is not None:
        return bool(repo_value), LAYER_REPO
    global_value = global_row.get(field)
    if global_value is not None:
        return bool(global_value), LAYER_GLOBAL
    return True, LAYER_DEFAULT


def _merge_pair(global_row: dict, repo_row: dict) -> dict:
    master, master_layer = _pick(global_row, repo_row, "master")
    fields: dict[str, bool] = {}
    layers: dict[str, str] = {"master": master_layer}
    for kind, column in KIND_COLUMNS.items():
        value, layer = _pick(global_row, repo_row, column)
        fields[kind] = value
        layers[column] = layer
    effective = {kind: bool(master and fields[kind]) for kind in KINDS}
    return {
        "master": bool(master),
        "master_layer": master_layer,
        "fields": fields,
        "layers": layers,
        "effective": effective,
    }


def _decide_pair(global_row: dict, repo_row: dict, kind: str) -> tuple[bool, str]:
    resolved = _merge_pair(global_row, repo_row)
    if not resolved["master"]:
        return False, resolved["master_layer"]
    kind_key = str(kind or "task")
    column = KIND_COLUMNS.get(kind_key)
    if column is None:
        return True, resolved["master_layer"]
    decision_layer = resolved["layers"].get(column, LAYER_DEFAULT)
    return bool(resolved["fields"].get(kind_key, True)), decision_layer


def allow(user_id: Any, repo_key: str = "", kind: str = "task") -> tuple[bool, str]:
    from src.kernel import im_notify_pref_metrics as metrics
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    uid = norm_uid(user_id or 0)
    if not uid:
        metrics.record_decision("allowed", LAYER_DEFAULT, kind)
        return True, LAYER_DEFAULT
    with feature_span("im.notify_pref.decision", {"kind": str(kind or "task")}), \
            feature_profile({"feature": "im.notify_pref", "operation": "decision"}):
        global_row, repo_row = _load_two_rows(uid, repo_key)
        decision = _decide_pair(global_row, repo_row, kind)
    metrics.record_decision(
        "allowed" if decision[0] else "denied", decision[1], kind)
    return decision


def decide_many(entries: list[tuple[Any, str, str]]) -> list[tuple[bool, str]]:
    from src.kernel import im_notify_pref_metrics as metrics
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    entries = list(entries or [])
    if not entries:
        return []
    uids = list(dict.fromkeys(
        uid for uid in (norm_uid(entry[0] or 0) for entry in entries) if uid))
    rows_by_uid: dict | None = None
    if uids:
        try:
            from src.domains.mgmt import public as mgmt_public

            rows = mgmt_public.notify_pref_list_by_users_any(uids)
            rows_by_uid = {}
            for row in rows or []:
                rows_by_uid.setdefault(
                    norm_uid(row.get("user_id") or 0), []).append(row)
        except Exception as exc:  # noqa: BLE001 - fail open to default receive
            metrics.record_lookup_failure("batch")
            log.warning("[im-notify] preference batch lookup failed users=%d: %s",
                        len(uids), exc)
    results: list[tuple[bool, str]] = []
    with feature_span("im.notify_pref.decision_batch", {"count": len(entries)}), \
            feature_profile({"feature": "im.notify_pref", "operation": "decide_many"}):
        for entry in entries:
            uid = norm_uid(entry[0] or 0)
            repo_key = entry[1] if len(entry) > 1 else ""
            kind = entry[2] if len(entry) > 2 else "task"
            if not uid or rows_by_uid is None:
                decision = (True, LAYER_DEFAULT)
            else:
                global_row, repo_row = _rows_for_pair(
                    rows_by_uid.get(uid, []), repo_key)
                decision = _decide_pair(global_row, repo_row, kind)
            metrics.record_decision(
                "allowed" if decision[0] else "denied", decision[1], kind)
            results.append(decision)
    return results


def _raw_fields(row: dict | None) -> dict:
    return _row_fields(row)


def _effective_flat(merged: dict) -> dict:
    out = {"master": bool(merged["master"])}
    for kind, column in KIND_COLUMNS.items():
        out[column] = bool(merged["effective"][kind])
    return out


def get_prefs(user_id: Any) -> dict:
    uid = norm_uid(user_id or 0)
    rows = _load_all_rows(uid) if uid else []
    global_fields = _empty_row()
    override_rows: list[tuple[str, dict]] = []
    for row in rows:
        rk = str(row.get("repo_key") or "")
        fields = _row_fields(row)
        if rk == GLOBAL_REPO_KEY:
            global_fields = fields
        else:
            override_rows.append((rk, fields))
    global_merged = _merge_pair(global_fields, {})
    repos = []
    for rk, fields in override_rows:
        merged = _merge_pair(global_fields, fields)
        repos.append({
            "repo_key": rk,
            **_raw_fields(fields),
            "effective": _effective_flat(merged),
        })
    return {
        "scope": "global",
        "repo_key": GLOBAL_REPO_KEY,
        **_raw_fields(global_fields),
        "effective": _effective_flat(global_merged),
        "repos": repos,
    }


def get_repo_pref(user_id: Any, repo_key: str) -> dict:
    uid = norm_uid(user_id or 0)
    rk = _norm_repo_key(repo_key)
    if not rk:
        return get_prefs(uid)
    global_row, repo_row = _load_two_rows(uid, rk) if uid else ({}, {})
    merged = _merge_pair(global_row, repo_row)
    return {
        "scope": "repo",
        "repo_key": rk,
        **_raw_fields(repo_row),
        "effective": _effective_flat(merged),
    }


def _clean_fields(fields: dict) -> dict:
    cleaned: dict = {}
    for key in FIELDS:
        if key in (fields or {}):
            cleaned[key] = _tri(fields[key])
    return cleaned


def put_prefs(user_id: Any, fields: dict, repo_key: str = "") -> dict:
    from src.domains.mgmt import public as mgmt_public

    uid = norm_uid(user_id or 0)
    rk = normalize_repo_key(repo_key) if str(repo_key or "").strip() else ""
    cleaned = _clean_fields(fields)
    if uid and cleaned:
        mgmt_public.notify_pref_save_any(uid, rk, cleaned)
    return get_repo_pref(uid, rk) if rk else get_prefs(uid)


def delete_repo_pref(user_id: Any, repo_key: str) -> bool:
    from src.domains.mgmt import public as mgmt_public

    uid = norm_uid(user_id or 0)
    rk = normalize_repo_key(repo_key)
    if not uid:
        return False
    return mgmt_public.notify_pref_delete_repo_any(uid, rk) > 0
