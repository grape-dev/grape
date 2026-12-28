from __future__ import annotations

import json
import time

from src.api.pipeline_constants import (
    DISPATCHABLE_AGENTS, FAILED_ISSUE_STATUS, RESUMABLE_ISSUE_STATUSES)
from src.kernel.agent_roles import REMEDIATION_ROLE, role_to_legacy
from src.kernel.config import log

TERMINAL_ACTIONS = ("new_carrier", "reassign", "close")

_CLOSABLE_ISSUE_STATUSES = tuple(
    s for s in RESUMABLE_ISSUE_STATUSES if s != FAILED_ISSUE_STATUS)

_CARRIER_META_PREFIX = "terminal-disposition:carrier:"
_OVERRIDE_META_PREFIX = "terminal-disposition:override:"
_LAST_META_PREFIX = "terminal-disposition:last:"
_DISPOSITION_INDEX = "terminal-disposition:index"


def get_carrier_override(repo_key: str, issue_number) -> int:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        raw = get_meta_value(f"{_CARRIER_META_PREFIX}{repo_key}:{issue_number}") or ""
        return int(raw) if str(raw).strip().isdigit() else 0
    except Exception:
        return 0


def set_carrier_override(repo_key: str, issue_number, carrier_pr: int) -> None:
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value(f"{_CARRIER_META_PREFIX}{repo_key}:{issue_number}", str(int(carrier_pr)))


def clear_carrier_override(repo_key: str, issue_number) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(f"{_CARRIER_META_PREFIX}{repo_key}:{issue_number}", "")
    except Exception as e:
        log.warning(f"terminal-disposition: clear carrier failed {repo_key}/#{issue_number}: {e}")


def set_manual_override(repo_key: str, issue_number, action: str,
                        carrier_pr: int = 0, by: str = "") -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        payload = {"action": action, "carrier_pr": int(carrier_pr or 0),
                   "by": by or "", "at": int(time.time())}
        set_meta_value(f"{_OVERRIDE_META_PREFIX}{repo_key}:{issue_number}",
                       json.dumps(payload, ensure_ascii=False))
    except Exception as e:
        log.warning(f"terminal-disposition: record override failed {repo_key}/#{issue_number}: {e}")


def get_manual_override(repo_key: str, issue_number) -> dict:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        raw = get_meta_value(f"{_OVERRIDE_META_PREFIX}{repo_key}:{issue_number}") or ""
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict) and str(data.get("action") or "") in TERMINAL_ACTIONS:
            return data
    except Exception as e:
        log.warning(f"terminal-disposition: read override failed {repo_key}/#{issue_number}: {e}")
    return {}


def clear_manual_override(repo_key: str, issue_number) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(f"{_OVERRIDE_META_PREFIX}{repo_key}:{issue_number}", "")
    except Exception as e:
        log.warning(f"terminal-disposition: clear override failed {repo_key}/#{issue_number}: {e}")


def record_disposition(repo_key: str, issue_number, action: str,
                       detail: dict | None = None) -> None:
    try:
        from src.domains.mgmt.user.db import set_meta_value
        payload = dict(detail or {})
        payload.update({"action": action, "at": int(time.time())})
        set_meta_value(f"{_LAST_META_PREFIX}{repo_key}:{issue_number}",
                       json.dumps(payload, ensure_ascii=False))
        set_meta_value(f"{_DISPOSITION_INDEX}:{repo_key}:{issue_number}", action)
    except Exception as e:
        log.warning(f"terminal-disposition: record meta failed {repo_key}/#{issue_number}: {e}")


def validate_disposition(action: str, carrier_pr: int = 0, target_agent: str = "") -> str:
    action = str(action or "").strip().lower()
    if action not in TERMINAL_ACTIONS:
        return f"action 必须是 {', '.join(TERMINAL_ACTIONS)}"
    if action == "new_carrier":
        try:
            carrier_pr = int(carrier_pr or 0)
        except (TypeError, ValueError):
            carrier_pr = 0
        if carrier_pr <= 0:
            return "new_carrier 需要 carrier_pr（新载体 PR 编号，正整数）"
    if action == "reassign":
        target_agent = str(target_agent or "").strip().lower()
        if target_agent not in DISPATCHABLE_AGENTS:
            return f"reassign 需要 target_agent（{'/'.join(DISPATCHABLE_AGENTS)}）"
    return ""


def resume_issue(repo_key: str, issue_number, stage: str = "coding",
                 owner_agent: str = role_to_legacy(REMEDIATION_ROLE)) -> bool:
    try:
        from src.domains.runtime.issues_center import resume_issue_from_manual
        return resume_issue_from_manual(repo_key, issue_number, stage, owner_agent)
    except Exception as e:
        log.warning(f"terminal-disposition: resume failed {repo_key}/#{issue_number}: {e}")
        return False


def suspend_issue_for_unconsumed(repo_key: str, issue_number, reason: str = "",
                                 detail: str = "") -> str:
    try:
        from src.domains.runtime.issues_center import mark_issue_manual_status
        return mark_issue_manual_status(
            repo_key, issue_number, reason=reason or "unconsumed_artifacts")
    except Exception as e:
        log.warning(f"terminal-disposition: suspend failed {repo_key}/#{issue_number}: {e}")
        return ""


def close_issue(repo_key: str, issue_number, confirmed_by: str = "terminal_disposition") -> int:
    from src.domains.runtime.issues_center import confirm_issue_done
    return confirm_issue_done(
        repo_key, issue_number, confirmed_by=confirmed_by,
        extra_statuses=tuple(s for s in _CLOSABLE_ISSUE_STATUSES
                             if s not in ("active", "processing")),
        skip_stage_if_no_change=True)


def available_actions(state: dict | None = None) -> list[dict]:
    state = state or {}
    intersect = bool(state.get("intersect"))
    return [
        {"action": "new_carrier", "label": "指定新载体 PR",
         "requires": "carrier_pr", "recommended": intersect},
        {"action": "reassign", "label": "改派到其它 Agent",
         "requires": "target_agent", "recommended": False},
        {"action": "close", "label": "关闭本单",
         "requires": "", "recommended": not intersect},
    ]