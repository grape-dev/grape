from __future__ import annotations

import json
import os
import time
from typing import Any

from fastapi import HTTPException

from src.api.auth_caps import SESSION_TOKEN, auth_type_of
from src.kernel.config import log
from src.kernel.credential_errors import CredentialFailureLayer, auth_failure_fields
from src.kernel.repo_key import same_repo_key, to_repo_key
from src.kernel.session_scope_metrics import (
    record_bypass,
    record_denied,
    record_resolve_failed,
    record_shadow_denied,
)

ENV_MODE = "GRAPE_SESSION_REPO_SCOPE"
ENV_CACHE_TTL = "GRAPE_SESSION_REPO_SCOPE_CACHE_S"
ENV_CACHE_MAX = "GRAPE_SESSION_REPO_SCOPE_CACHE_MAX"

DEFAULT_CACHE_TTL_S = 30.0
DEFAULT_CACHE_MAX = 4096
MIN_CACHE_MAX = 16
MAX_CACHE_MAX = 65536

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"

CAP_READ = "read"
CAP_ISSUES_CREATE = "issues:create"
CAP_ISSUES_UPDATE = "issues:update"
CAP_ISSUES_COMMENT = "issues:comment"
CAP_ISSUES_COMMENT_EDIT = "issues:comment:edit"
CAP_LABELS_WRITE = "labels:write"
CAP_MILESTONES_WRITE = "milestones:write"
CAP_PULLS_WRITE = "pulls:write"
CAP_PULLS_UPDATE = "pulls:update"
CAP_PULLS_COMMENT = "pulls:comment"
CAP_PULLS_UNLINK = "pulls:unlink"
CAP_ARTIFACTS_CLEAN = "artifacts:clean"
CAP_REPO_PUSH = "git:push"

LINKED_ALLOWED_CAPABILITIES = frozenset({
    CAP_READ, CAP_ISSUES_CREATE, CAP_ISSUES_COMMENT, CAP_PULLS_UPDATE})

_LINKED_ALLOWED_LABELS: tuple[tuple[str, str], ...] = (
    (CAP_READ, "读取"),
    (CAP_ISSUES_CREATE, "建单"),
    (CAP_ISSUES_COMMENT, "评论"),
    (CAP_PULLS_UPDATE, "更新本任务 PR 的 title/body"),
)


def _linked_allowed_summary() -> str:
    return "、".join(label for cap, label in _LINKED_ALLOWED_LABELS
                     if cap in LINKED_ALLOWED_CAPABILITIES)

ERROR_CODE = "REPO_OUT_OF_SESSION_SCOPE"
REASON_REPO_OUT_OF_SCOPE = "repo_not_in_session_scope"
REASON_CAPABILITY_NOT_ALLOWED = "capability_not_allowed_for_linked_repo"

_cache: dict[tuple[str, str], tuple[float, tuple[str, ...], str, str]] = {}



def _mode() -> str:
    raw = (os.environ.get(ENV_MODE) or MODE_OFF).strip().lower()
    return raw if raw in (MODE_OFF, MODE_SHADOW, MODE_ENFORCE) else MODE_OFF


def _cache_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get(ENV_CACHE_TTL) or DEFAULT_CACHE_TTL_S))
    except (TypeError, ValueError):
        return DEFAULT_CACHE_TTL_S


def _cache_max() -> int:
    try:
        value = int(os.environ.get(ENV_CACHE_MAX) or DEFAULT_CACHE_MAX)
    except (TypeError, ValueError):
        return DEFAULT_CACHE_MAX
    return max(MIN_CACHE_MAX, min(value, MAX_CACHE_MAX))


def normalize_repo_key(repo_key: Any) -> str:
    raw = str(repo_key or "").strip()
    if not raw:
        return ""
    try:
        return to_repo_key(raw)
    except (TypeError, ValueError):
        return raw


def reset_scope_cache() -> None:
    _cache.clear()


def _applicable(user: dict) -> bool:
    if auth_type_of(user) != SESSION_TOKEN:
        return False
    if str((user or {}).get("agent_type") or "") == "chat":
        return False
    return bool(str((user or {}).get("repo_key") or "").strip())


def bypass_reason(user: dict) -> str:
    if auth_type_of(user) != SESSION_TOKEN:
        return ""
    if str((user or {}).get("agent_type") or "") == "chat":
        return "chat_agent"
    if not str((user or {}).get("repo_key") or "").strip():
        return "token_without_repo_key"
    return ""


def _note_bypass(user: dict) -> None:
    reason = bypass_reason(user)
    if not reason:
        return
    record_bypass(reason)
    log.debug("session_repo_scope.bypass " + json.dumps(
        {"reason": reason, "session_key": str((user or {}).get("session_key") or "")},
        ensure_ascii=False))



def _issue_id_for_session(session_key: str) -> str:
    from src.domains.runtime.public import task_attribution_row_any

    row = task_attribution_row_any(session_key)
    if not row:
        return ""
    if isinstance(row, dict):
        issue_id = row.get("issue_id")
    else:
        issue_id = row[4] if len(row) > 4 else ""
    value = str(issue_id or "").strip()
    if not value or value.startswith("#pr_"):
        return ""
    digits = value.lstrip("#")
    if not digits.isdigit():
        return ""
    return f"#{digits}"


def _scene_id_for(repo_key: str, issue_id: str) -> str:
    if not issue_id:
        return ""
    from src.api.session_store import resolve_scene_id

    return str(resolve_scene_id(repo_key, issue_id) or "")


def _parse_linked_entries(raw: Any) -> list[str]:
    if not raw:
        return []
    data = raw
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        key = ""
        if isinstance(item, dict):
            key = str(item.get("repo_key") or "")
        elif isinstance(item, str):
            key = item
        key = normalize_repo_key(key)
        if key:
            out.append(key)
    return out


def _linked_repo_keys(scene_id: str, repo_key: str) -> list[str]:
    if not scene_id:
        return []
    from src.domains.mgmt.public import scene_linked_repos_any

    row = scene_linked_repos_any(scene_id, repo_key)
    if not row:
        return []
    if isinstance(row, dict):
        column_raw = row.get("linked_repos")
        advanced_raw = row.get("advanced_options")
    else:
        column_raw = row[0] if len(row) > 0 else ""
        advanced_raw = row[1] if len(row) > 1 else ""
    keys = _parse_linked_entries(column_raw)
    if not keys:
        advanced: Any = advanced_raw
        if isinstance(advanced, str):
            try:
                advanced = json.loads(advanced)
            except (TypeError, ValueError):
                advanced = {}
        if isinstance(advanced, dict):
            keys = _parse_linked_entries(advanced.get("linked_repos"))
    return keys


def _resolve_scope(user: dict) -> dict:
    session_repo = normalize_repo_key((user or {}).get("repo_key"))
    session_key = str((user or {}).get("session_key") or "")
    if not session_repo or not session_key:
        return {"session_repo": session_repo, "linked": [], "scene_id": "", "issue_id": ""}

    now = time.time()
    ttl = _cache_ttl()
    cached = _cache.get((session_key, session_repo))
    if cached and cached[0] > now:
        return {"session_repo": session_repo, "linked": list(cached[1]),
                "scene_id": cached[2], "issue_id": cached[3]}

    issue_id = ""
    scene_id = ""
    linked: list[str] = []
    resolved = True
    try:
        issue_id = _issue_id_for_session(session_key)
        scene_id = _scene_id_for(session_repo, issue_id)
        if scene_id:
            linked = [k for k in _linked_repo_keys(scene_id, session_repo)
                      if not same_repo_key(k, session_repo)]
    except Exception as exc:
        resolved = False
        record_resolve_failed("resolve_error")
        log.warning(f"session_repo_scope: resolve failed session={session_key} "
                    f"repo={session_repo}: {exc}")
        issue_id, scene_id, linked = "", "", []

    if resolved and ttl > 0:
        if len(_cache) >= _cache_max():
            _cache.clear()
        _cache[(session_key, session_repo)] = (now + ttl, tuple(linked), scene_id, issue_id)
    return {"session_repo": session_repo, "linked": linked,
            "scene_id": scene_id, "issue_id": issue_id}



def _in_linked(scope: dict, target: str) -> bool:
    return any(same_repo_key(k, target) for k in scope.get("linked") or [])


def allowed_repo_keys(user: dict) -> list:
    mode = _mode()
    if mode == MODE_OFF:
        return []
    if not _applicable(user):
        _note_bypass(user)
        return []
    scope = _resolve_scope(user)
    session_repo = scope.get("session_repo") or ""
    out = [session_repo] if session_repo else []
    for k in scope.get("linked") or []:
        if k and not any(same_repo_key(k, o) for o in out):
            out.append(k)
    if mode != MODE_ENFORCE:
        if len(out) > 1:
            record_shadow_denied(CAP_READ, "linked_read_would_be_allowed")
            log.warning("session_repo_scope.shadow_allowed " + json.dumps(
                {"session_key": str((user or {}).get("session_key") or ""),
                 "session_repo": session_repo, "linked": out[1:]}, ensure_ascii=False))
        return []
    return out


def _deny_detail(user: dict, target: str, capability: str, scope: dict, reason: str) -> dict:
    session_repo = scope.get("session_repo") or ""
    allowed = [session_repo] + list(scope.get("linked") or []) if session_repo else list(scope.get("linked") or [])
    if reason == REASON_CAPABILITY_NOT_ALLOWED:
        message = (f"关联仓库 {target} 只允许{_linked_allowed_summary()}"
                   f"（当前操作能力 {capability} 不在授权内）；"
                   f"关联仓来自当前任务场景 {scope.get('scene_id') or '-'} 的 linked_repos 配置")
    else:
        message = (f"会话 token 仅限其任务仓库 {session_repo} 及该任务场景的关联仓库"
                   f"（{', '.join(scope.get('linked') or []) or '无'}），不能操作 {target}")
    detail = {
        "code": 403,
        "error_code": ERROR_CODE,
        "reason": reason,
        "session_repo": session_repo,
        "target_repo": target,
        "capability": capability,
        "scene_id": scope.get("scene_id") or "",
        "allowed": allowed,
        "message": message,
    }
    detail.update(auth_failure_fields(
        403, message, layer=CredentialFailureLayer.REPO_SCOPE.value))
    return detail


def _deny(user: dict, target: str, capability: str, scope: dict, reason: str) -> None:
    detail = _deny_detail(user, target, capability, scope, reason)
    payload = {"session_key": str((user or {}).get("session_key") or ""),
               "agent_type": str((user or {}).get("agent_type") or ""),
               "target_repo": target, "capability": capability,
               "reason": reason, "allowed": detail["allowed"],
               "scene_id": detail["scene_id"]}
    if _mode() == MODE_SHADOW:
        record_shadow_denied(capability, reason)
        log.warning("session_repo_scope.would_deny " + json.dumps(payload, ensure_ascii=False))
        return
    record_denied(capability, reason)
    log.warning("session_repo_scope.deny " + json.dumps(payload, ensure_ascii=False))
    raise HTTPException(status_code=403, detail=detail)


def check_session_repo_scope(user: dict, target_repo_key: str) -> None:
    if _mode() == MODE_OFF:
        return
    if not _applicable(user):
        _note_bypass(user)
        return
    target = normalize_repo_key(target_repo_key)
    if not target:
        return
    session_repo = normalize_repo_key((user or {}).get("repo_key"))
    if session_repo and same_repo_key(session_repo, target):
        return
    scope = _resolve_scope(user)
    if _in_linked(scope, target):
        return
    _deny(user, target, CAP_READ, scope, REASON_REPO_OUT_OF_SCOPE)


def check_session_capability(user: dict, target_repo_key: str, capability: str) -> None:
    if _mode() == MODE_OFF or not _applicable(user):
        return
    target = normalize_repo_key(target_repo_key)
    if not target:
        return
    session_repo = normalize_repo_key((user or {}).get("repo_key"))
    if session_repo and same_repo_key(session_repo, target):
        return
    scope = _resolve_scope(user)
    cap = str(capability or CAP_READ)
    if _in_linked(scope, target):
        if cap in LINKED_ALLOWED_CAPABILITIES:
            return
        _deny(user, target, cap, scope, REASON_CAPABILITY_NOT_ALLOWED)
        return
    _deny(user, target, cap, scope, REASON_REPO_OUT_OF_SCOPE)
