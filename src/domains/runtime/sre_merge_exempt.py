from __future__ import annotations

from src.kernel.agent_roles import ROLE_GENERATOR, ROLE_VALIDATOR, to_role
from src.kernel.config import log

SWITCH_PREFIX = "sre-merge-exempt:switch"
_OK = "ok"

_HUMAN_TERMINAL_REASONS = frozenset({
    "user_cancelled", "user_confirmed", "admin_confirmed",
})

_RESUMABLE_STATUSES = ("pending_review", "active", "failed", "processing")

_EXEMPT_STAGE_ROLES = frozenset({ROLE_VALIDATOR})
_EXEMPT_PHASES = frozenset({"pending_review"})
_EXEMPT_INACTIVE_STAGE_ROLES = frozenset({ROLE_GENERATOR})
_INACTIVE_STATUSES = frozenset({"pending_review"})


def is_enabled(repo_key: str, scene_id: str = "") -> bool:
    from src.domains.runtime import meta_switch
    return meta_switch.is_enabled(SWITCH_PREFIX, repo_key, scene_id, default=True)



def _read_lifecycle(repo_key: str, issue_number) -> tuple:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.kernel.db_registry import cursor_for
        _num = native_issue_number(issue_number)
        if not _num:
            return None, "", "", ""
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT status, completed_reason, stage, owner_agent FROM issue "
                "WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, _num))
            row = c.fetchone()
        if not row:
            return None, "", "", ""
        return (str(row[0] or "").strip().lower(),
                str(row[1] or "").strip().lower(),
                str(row[2] or "").strip().lower(),
                str(row[3] or "").strip().lower())
    except Exception as exc:
        log.warning(f"sre-merge-exempt: lifecycle read failed {repo_key}: {exc}")
        return "", "", "", ""


def _read_sre_activity(repo_key: str, issue_number) -> bool:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.kernel.db_registry import cursor_for
        _num = native_issue_number(issue_number)
        if not _num:
            return True
        variants = (f"#{_num}", str(_num))
        ph = ",".join("?" for _ in variants)
        with cursor_for("runtime") as c:
            c.execute(
                f"SELECT 1 FROM events WHERE repo_key=? AND issue_id IN ({ph}) "
                "AND agent_type='sre' LIMIT 1", (repo_key, *variants))
            if c.fetchone():
                return True
            c.execute(
                f"SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id IN ({ph}) "
                "AND agent_type='sre' AND status IN "
                "('queued','dispatched','running','completed') LIMIT 1",
                (repo_key, *variants))
            return c.fetchone() is not None
    except Exception as exc:
        log.warning(f"sre-merge-exempt: sre activity read failed {repo_key}: {exc}")
        return True


def _read_merge_evidence(repo_key: str, issue_number) -> bool:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.kernel.db_registry import cursor_for
        _num = native_issue_number(issue_number)
        if not _num:
            return False
        variants = (f"#{_num}", str(_num))
        ph = ",".join("?" for _ in variants)
        with cursor_for("runtime") as c:
            c.execute(
                f"SELECT 1 FROM events WHERE repo_key=? AND issue_id IN ({ph}) "
                "AND event_type='pull_request_merged' LIMIT 1", (repo_key, *variants))
            return c.fetchone() is not None
    except Exception as exc:
        log.warning(f"sre-merge-exempt: merge evidence read failed {repo_key}: {exc}")
        return False


def _close_is_merge_driven(repo_key: str, issue_number, status: str,
                           stage: str, owner: str) -> bool:
    closed_like = status == "completed" or owner == "issue_closed" or stage == "done"
    if not closed_like:
        return True
    try:
        from src.domains.runtime.pr_issue_auto_close import was_autoclosed_on_merge
        return bool(was_autoclosed_on_merge(repo_key, issue_number))
    except Exception as exc:
        log.warning(f"sre-merge-exempt: merged-close probe failed {repo_key}: {exc}")
        return False


def _release_pending(repo_key: str, issue_number) -> bool:
    try:
        from src.domains.runtime.issues_center import issue_pending_release
        return bool(issue_pending_release(repo_key, issue_number))
    except Exception as exc:
        log.warning(f"sre-merge-exempt: release-pending probe failed {repo_key}: {exc}")
        return False


def _scene_has_sre(repo_key: str, issue_number) -> bool:
    try:
        from src.domains.runtime.routes.webhook import _scene_node_check
        from src.kernel.issue_ident import native_issue_number
        _num = native_issue_number(issue_number)
        if not _num:
            return False
        return bool(_scene_node_check(repo_key, _num, "sre").get("in_scene"))
    except Exception as exc:
        log.warning(f"sre-merge-exempt: scene sre node check failed {repo_key}: {exc}")
        return False


def _resolve_scene_id(repo_key: str, issue_number) -> str:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.api.session_store import get_issue_scene
        _num = native_issue_number(issue_number)
        if not _num:
            return ""
        scene_id, _uid = get_issue_scene(repo_key, f"#{_num}")
        return scene_id or ""
    except Exception:
        return ""



def allow_sre_after_close(repo_key: str, issue_number, *,
                          require_merge: bool = True,
                          scene_id: str = "") -> tuple:
    if not repo_key or not issue_number:
        return False, "no_issue"
    _scene = scene_id or _resolve_scene_id(repo_key, issue_number)
    if not is_enabled(repo_key, _scene):
        return False, "switch_off"
    status, reason, stage, owner = _read_lifecycle(repo_key, issue_number)
    if status is None:
        return False, "no_issue_row"
    if status == "":
        return False, "lifecycle_unreadable"
    if status == "cancelled":
        return False, "cancelled"
    if reason in _HUMAN_TERMINAL_REASONS:
        return False, f"human_terminal:{reason}"
    if not _close_is_merge_driven(repo_key, issue_number, status, stage, owner):
        return False, "closed_by_human"
    if _read_sre_activity(repo_key, issue_number):
        return False, "sre_already_ran"
    if not _release_pending(repo_key, issue_number):
        return False, "release_done"
    _stage_role = to_role(stage)
    if _stage_role not in _EXEMPT_STAGE_ROLES and stage not in _EXEMPT_PHASES:
        if not (_stage_role in _EXEMPT_INACTIVE_STAGE_ROLES and status in _INACTIVE_STATUSES):
            return False, f"stage_not_exempt:{stage or 'empty'}"
    if require_merge and not _read_merge_evidence(repo_key, issue_number):
        return False, "no_merge_evidence"
    if not _scene_has_sre(repo_key, issue_number):
        return False, "no_sre_node"
    return True, _OK


def resume_card_for_sre(repo_key: str, issue_number) -> bool:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.domains.runtime.issues_center import _resume_issue_rows
        _num = native_issue_number(issue_number)
        if not _num:
            return False
        changed, _prev_stage, _prev_owner = _resume_issue_rows(
            repo_key, int(_num), _RESUMABLE_STATUSES,
            new_stage="sre", new_owner="sre")
        if not changed:
            from src.api.session_store import set_issue_stage
            set_issue_stage(repo_key, f"#{_num}", "sre", "sre")
            log.info(f"sre-merge-exempt: stage advanced only, status untouched "
                     f"repo={repo_key} issue=#{_num} stage={_prev_stage or '?'}")
            return True
        log.info(f"sre-merge-exempt: card resumed to processing/sre "
                 f"repo={repo_key} issue=#{_num}")
        return True
    except Exception as exc:
        log.warning(f"sre-merge-exempt: resume card failed {repo_key}: {exc}")
        try:
            from src.kernel.issue_ident import native_issue_number as _n
            from src.api.session_store import _sync_issue_fields
            _n2 = _n(issue_number)
            if _n2:
                _sync_issue_fields(repo_key, f"#{int(_n2)}", {"status": "processing"})
                log.warning(f"sre-merge-exempt: status fallback to processing "
                            f"repo={repo_key} issue=#{_n2}")
        except Exception as exc2:
            log.warning(f"sre-merge-exempt: status fallback failed {repo_key}: {exc2}")
        return False
