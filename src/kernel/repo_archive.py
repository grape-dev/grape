from __future__ import annotations

import re
from datetime import datetime, timezone

REPO_ARCHIVED = "repo_archived"
REPO_ARCHIVED_ERROR_TYPE = "RepoArchivedError"

FAILURE_LAYER_GIT_PROXY = "git_proxy"
FAILURE_LAYER_GIT_REPO_API = "git_repo_api"
FAILURE_LAYER_EXECUTION_WRITE = "execution_write"

FAILURE_CATEGORY_REPO_STATE = "repo_state_fault"

REASON_ARCHIVED = "archived_marker"
REASON_DISABLED = "disabled_marker"
REASON_PROJECT_NOT_FOUND = "project_not_found"

_ARCHIVE_MARKERS = (
    "ch.00905403",
    "project has archived",
    "project is archived",
    "project has been archived",
    "project was archived",
    "repository has been archived",
    "repository is archived",
    "repo has been archived",
    "repo is archived",
    "仓库已归档",
    "仓库被归档",
    "仓库已归档或被删除",
)

_DISABLED_MARKERS = (
    "project has been disabled",
    "project is disabled",
    "repository has been disabled",
    "repository is disabled",
    "仓库已禁用",
    "仓库被禁用",
)

_PROJECT_NOT_FOUND_MARKERS = ("project not found",)

_REQ_ID_PATTERNS = (
    re.compile(r'["\']?request[-_ ]?id["\']?\s*[:=]\s*["\']?'
               r'([A-Za-z0-9._/+\-]{6,})', re.I),
    re.compile(r'(?<![A-Za-z0-9_])request[-_ ]?id(?![A-Za-z0-9_])[\s:=]+["\']?'
               r'([A-Za-z0-9._/+\-]{6,})', re.I),
    re.compile(r"x-request-id\s*[:=]\s*[\"']?([A-Za-z0-9._/+\-]{6,})", re.I),
)
_REQ_ID_HEADERS = (
    "x-request-id", "request-id", "x-gitcode-request-id",
    "x-gitlab-request-id", "x-github-request-id",
)


def extract_request_id(text: str = "", headers=None) -> str:
    if headers is not None:
        try:
            items = headers.items() if hasattr(headers, "items") else ()
        except Exception:
            items = ()
        lowered = {str(k).lower(): str(v or "") for k, v in items}
        for key in _REQ_ID_HEADERS:
            val = lowered.get(key)
            if val:
                return val.strip()
    raw = str(text or "")
    for pattern in _REQ_ID_PATTERNS:
        m = pattern.search(raw)
        if m:
            return m.group(1).strip()
    return ""


def is_archived_marker(text: str = "") -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _ARCHIVE_MARKERS)


def is_disabled_marker(text: str = "") -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _DISABLED_MARKERS)


def is_project_not_found(text: str = "") -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _PROJECT_NOT_FOUND_MARKERS)


def classify(status_code, text: str = "") -> str:
    if is_archived_marker(text):
        return REASON_ARCHIVED
    if is_disabled_marker(text):
        return REASON_DISABLED
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        code = 0
    if code == 404 and is_project_not_found(text):
        return REASON_PROJECT_NOT_FOUND
    return ""


def is_repo_archived(status_code, text: str = "") -> bool:
    return bool(classify(status_code, text))


def classify_text(text: str = "") -> str:
    return classify(404, text)


def recovery_guidance(reason: str = "") -> str:
    if reason == REASON_DISABLED:
        return ("目标仓库已被禁用（disabled）：请仓库属主在 GitCode 仓库设置中启用后重试；"
                "request-id 可用于向 GitCode 核对仓库状态。")
    if reason == REASON_PROJECT_NOT_FOUND:
        return ("上游返回 Project not found：请确认仓库是否被归档、改名或删除；"
                "若为归档，请仓库属主在 GitCode 仓库设置中取消归档后重试；"
                "若为改名，请重新绑定实际仓库路径。request-id 可用于向 GitCode 核对。")
    return ("目标仓库已被归档：请仓库属主在 GitCode 仓库设置中取消归档（Unarchive），"
            "恢复后重新派发/重试任务；request-id 可用于向 GitCode 核对归档操作。")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_message(repo: str, reason: str, guidance: str) -> str:
    name = repo or "(unknown)"
    if reason == REASON_DISABLED:
        return f"仓库 {name} 当前不可写：仓库已禁用（{reason}）。{guidance}"
    if reason == REASON_PROJECT_NOT_FOUND:
        return f"仓库 {name} 当前不可用：上游返回 Project not found（{reason}）。{guidance}"
    return f"仓库 {name} 当前不可写：仓库已归档（{reason or 'unknown'}）。{guidance}"


def archive_failure_fields(payload: dict | None) -> dict:
    payload = payload or {}
    fields = {
        "error_type": payload.get("error_type") or REPO_ARCHIVED_ERROR_TYPE,
        "error_code": payload.get("error_code") or REPO_ARCHIVED,
        "failure_category": payload.get("failure_category") or FAILURE_CATEGORY_REPO_STATE,
        "repo_state_fault": True,
        "failure_layer": payload.get("failure_layer") or FAILURE_LAYER_EXECUTION_WRITE,
        "request_id": payload.get("request_id") or "",
        "failed_at": payload.get("failed_at") or "",
        "recovery": payload.get("recovery") or "",
        "reason": payload.get("reason") or "",
    }
    if payload.get("repo"):
        fields["repo"] = payload["repo"]
    return fields


def build_error_payload(*, status_code=0, text: str = "", headers=None,
                        repo: str = "", provider: str = "", layer: str = "",
                        message: str = "", reason: str = "",
                        request_id: str = "", failed_at: str = "") -> dict:
    _reason = reason or classify(status_code, text)
    _rid = request_id or extract_request_id(text, headers)
    guidance = recovery_guidance(_reason)
    try:
        _code = int(status_code)
    except (TypeError, ValueError):
        _code = 0
    payload = {
        "code": _code,
        "error_code": REPO_ARCHIVED,
        "error_type": REPO_ARCHIVED_ERROR_TYPE,
        "reason": _reason,
        "repo_state_fault": True,
        "failure_category": FAILURE_CATEGORY_REPO_STATE,
        "failure_layer": layer or FAILURE_LAYER_GIT_REPO_API,
        "request_id": _rid,
        "failed_at": failed_at or _now_iso(),
        "recovery": guidance,
        "message": message or _default_message(repo, _reason, guidance),
        "request_id_available": bool(_rid),
    }
    if repo:
        payload["repo"] = repo
    if provider:
        payload["provider"] = provider
    return payload
