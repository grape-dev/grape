from __future__ import annotations

import re

from src.domains.runtime import public as rt
from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS, missing_schema


def _issue_num_or_ident(issue_id):
    from src.kernel.issue_ident import card_ident_number
    return card_ident_number(issue_id)


def _scene_uid_or_zero(value):
    raw = str(value or "").strip()
    return 0 if raw.lower() in ("", "0", "none", "null") else value


def _get_issue_stage_impl(repo_key: str, issue_id: str) -> tuple[dict | None, bool]:
    _num = _issue_num_or_ident(issue_id)
    _read_ok = False
    if _num:
        try:
            from src.kernel.gsb.provider import get_service as _get_service
            _card = _get_service("runtime").get_issue_card(repo_key, _num)
            _read_ok = True
            if _card:
                return _card, False
        except Exception as _ge:
            log.warning(
                "issue_query.get_issue_stage: provider failed, fallback to _any: "
                f"repo_key={repo_key} issue_id={issue_id!r} ident={_num!r}: {_ge}"
            )
        try:
            row = rt.read_one_any("issue_card_row", (repo_key, _num))
            _read_ok = True
            if row:
                return {"id": None, "stage": row[0], "owner_agent": row[1],
                        "a2a_seq": row[2], "updated_at": row[3], "assignee": row[4] or "",
                        "scene_id": row[5] or "",
                        "scene_user_id": row[6] or 0,
                        "parent_issue_id": row[7] or "",
                        "is_subtask_mode": row[8] or 0,
                        "allow_scene_override": row[9] or 0}, False
        except Exception as _fe:
            log.warning(
                "issue_query.get_issue_stage: card fallback read failed: "
                f"repo_key={repo_key} issue_id={issue_id!r} ident={_num!r}: {_fe}"
            )
    elif str(issue_id or "").strip():
        from src.kernel.gsb.issue_card_metrics import observe_invalid_ident
        _provider = observe_invalid_ident(repo_key)
        log.debug(
            "issue_query.get_issue_stage: ident not usable as card key, skip provider: "
            f"repo_key={repo_key} issue_id={issue_id!r} provider={_provider}"
        )
        _read_ok = True
    try:
        row = rt.read_one_any("issue_state_legacy_row", (repo_key, issue_id))
        if row:
            return {"id": row[0], "stage": row[1], "owner_agent": row[2],
                    "a2a_seq": row[3], "updated_at": row[4], "assignee": row[5] or "",
                    "scene_id": row[6] or "",
                    "scene_user_id": row[7] or 0,
                    "parent_issue_id": row[8] or "",
                    "is_subtask_mode": row[9] or 0,
                    "allow_scene_override": row[10] or 0}, False
    except (KeyError, IndexError, TypeError, ValueError) as _e:
        log.debug(f"issue_state_legacy read skipped: {_e}")
    except DB_ERRORS as _e:
        if missing_schema(_e):
            log.debug(f"issue_state legacy table absent (Phase C5 已收编进 issue 单表): {_e}")
        else:
            log.warning(f"issue_state legacy read failed: {_e}")
    return None, (bool(_num) and not _read_ok)


def get_issue_stage(repo_key: str, issue_id: str) -> dict | None:
    stage, _read_failed = _get_issue_stage_impl(repo_key, issue_id)
    return stage


def get_issue_scene(repo_key: str, issue_id: str) -> tuple:
    _m = re.match(r"^#?pr_\d+_(.+)$", str(issue_id or ""))
    if _m:
        return _m.group(1), 0
    st = get_issue_stage(repo_key, issue_id)
    if st and st.get("scene_id"):
        return st["scene_id"], _scene_uid_or_zero(st.get("scene_user_id", 0))
    _num = _issue_num_or_ident(issue_id)
    if _num:
        try:
            r = rt.read_one_any("issue_card_row", (repo_key, _num))
            if r and r[5]:
                return r[5], _scene_uid_or_zero(r[6])
        except (KeyError, IndexError, TypeError, ValueError) as _e:
            log.debug(f"issue_card scene read skipped: {_e}")
    try:
        from src.domains.mgmt.public import get_repo_scene
        _repo_scene = get_repo_scene(repo_key) or ""
        if _repo_scene:
            return _repo_scene, 0
    except (ImportError, KeyError, TypeError, ValueError) as _e:
        log.debug(f"repo scene fallback skipped: {_e}")
    return "", 0
