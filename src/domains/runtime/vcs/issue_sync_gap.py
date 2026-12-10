from __future__ import annotations

from typing import Optional

from src.kernel.config import log

STATUS_EXISTS = "exists"
STATUS_VCS_MISSING = "vcs_missing"
STATUS_PLATFORM_MISSING = "platform_missing"
STATUS_UNKNOWN = "unknown"

ERROR_CODE_VCS_ISSUE_MISSING = "VCS_ISSUE_MISSING"


def _normalize_repo_keys(repo_keys) -> list[str]:
    if isinstance(repo_keys, str):
        return [repo_keys] if repo_keys else []
    return [str(rk) for rk in (repo_keys or []) if rk]


def platform_issue_row(repo_keys, issue_number) -> Optional[dict]:
    from src.domains.runtime import public as runtime_public

    for repo_key in _normalize_repo_keys(repo_keys):
        try:
            row = runtime_public.issue_brief(repo_key, issue_number)
        except Exception as exc:  # noqa: BLE001 - 读失败按「无台账」降级，由调用方兜底 404
            log.warning(
                f"issue_sync_gap: read platform row failed {repo_key}#{issue_number}: {exc}")
            continue
        if row:
            return row
    return None


def _checked_row_vcs_check(row: dict) -> str:
    return "missing" if not row.get("vcs_exists", True) else "ok"


def _persist_state(row: dict, state: str) -> None:
    _id = row.get("id")
    if not _id:
        return
    if state not in (STATUS_EXISTS, STATUS_VCS_MISSING):
        return
    try:
        from src.domains.runtime import public as runtime_public

        if state == STATUS_EXISTS:
            runtime_public.apply_issue_vcs_existence_any([], [int(_id)], [])
        else:
            runtime_public.apply_issue_vcs_existence_any([int(_id)], [], [])
    except Exception as exc:  # noqa: BLE001 - 回写失败不改变本次判定，下次请求再核验
        log.warning(
            f"issue_sync_gap: persist vcs state failed id={_id} state={state}: {exc}")


def _probe_vcs_state(repo_key: str, issue_number) -> str:
    try:
        from src.domains.runtime.pipeline.event_pipeline import fetch_issue_via_vcs

        state, _ = fetch_issue_via_vcs(repo_key, issue_number)
        if state == "missing":
            return STATUS_VCS_MISSING
        if state == STATUS_EXISTS:
            return STATUS_EXISTS
        return STATUS_UNKNOWN
    except Exception as exc:  # noqa: BLE001 - 核验异常一律 unknown（fail-open）
        log.warning(
            f"issue_sync_gap: probe VCS failed {repo_key}#{issue_number}: {exc}")
        return STATUS_UNKNOWN


def resolve_issue_sync(repo_keys, issue_number, *, probe: bool = True,
                       persist: bool = True, known_exists: bool = False) -> dict:
    row = platform_issue_row(repo_keys, issue_number)
    if not row:
        return {
            "status": STATUS_PLATFORM_MISSING,
            "repo_key": "",
            "row": None,
            "vcs_check": "unavailable",
            "vcs_exists": True,
            "vcs_checked_at": "",
            "probed": False,
        }

    if known_exists and not str(row.get("vcs_checked_at") or "").strip():
        # 调用方已在本次请求内确认 VCS 存在（如 detail 的 VCS 兜底补建），
        # 直接盖章，避免同一请求链重复打上游。
        if persist:
            _persist_state(row, STATUS_EXISTS)
        return {
            "status": STATUS_EXISTS,
            "repo_key": str(row.get("repo_key") or ""),
            "row": row,
            "vcs_check": "ok",
            "vcs_exists": True,
            "vcs_checked_at": str(row.get("vcs_checked_at") or ""),
            "probed": False,
        }

    _checked = bool(str(row.get("vcs_checked_at") or "").strip())
    if _checked:
        _vcs_check = _checked_row_vcs_check(row)
        return {
            "status": STATUS_EXISTS if _vcs_check == "ok" else STATUS_VCS_MISSING,
            "repo_key": str(row.get("repo_key") or ""),
            "row": row,
            "vcs_check": _vcs_check,
            "vcs_exists": bool(row.get("vcs_exists", True)),
            "vcs_checked_at": str(row.get("vcs_checked_at") or ""),
            "probed": False,
        }

    if not probe:
        return {
            "status": STATUS_UNKNOWN,
            "repo_key": str(row.get("repo_key") or ""),
            "row": row,
            "vcs_check": "unavailable",
            "vcs_exists": bool(row.get("vcs_exists", True)),
            "vcs_checked_at": "",
            "probed": False,
        }

    _repo_key = str(row.get("repo_key") or "")
    _state = _probe_vcs_state(_repo_key, issue_number)
    if persist:
        _persist_state(row, _state)
    if _state == STATUS_EXISTS:
        return {
            "status": STATUS_EXISTS,
            "repo_key": _repo_key,
            "row": row,
            "vcs_check": "ok",
            "vcs_exists": True,
            "vcs_checked_at": str(row.get("vcs_checked_at") or ""),
            "probed": True,
        }
    if _state == STATUS_VCS_MISSING:
        return {
            "status": STATUS_VCS_MISSING,
            "repo_key": _repo_key,
            "row": row,
            "vcs_check": "missing",
            "vcs_exists": False,
            "vcs_checked_at": str(row.get("vcs_checked_at") or ""),
            "probed": True,
        }
    return {
        "status": STATUS_UNKNOWN,
        "repo_key": _repo_key,
        "row": row,
        "vcs_check": "unavailable",
        "vcs_exists": bool(row.get("vcs_exists", True)),
        "vcs_checked_at": "",
        "probed": True,
    }


def sync_gap_detail(repo_key: str, issue_number) -> dict:
    from src.kernel.issue_ident import native_issue_number

    _number = native_issue_number(issue_number)
    _owner_repo = _owner_repo_from_repo_key(repo_key)
    return {
        "error_code": ERROR_CODE_VCS_ISSUE_MISSING,
        "reason": "vcs_issue_missing",
        "vcs_check": "missing",
        "vcs_missing": True,
        "platform_issue": {
            "repo_key": str(repo_key or ""),
            "issue_number": _number,
            "detail_endpoint": f"/api/issues/{_owner_repo}/{_number}",
        },
        "degradation": {
            "read": f"平台台账仍可读：GET /api/issues/{_owner_repo}/{_number}（events + pipeline）",
            "comment": "VCS 侧缺号时不要重试原评论；可使用平台降级评论（allow_platform_fallback=true）",
            "resync": "确认 VCS 侧确实缺号后，由运维/补建任务重新同步该 Issue（VCS 会分配新编号）",
        },
    }


def _owner_repo_from_repo_key(repo_key: str) -> str:
    raw = str(repo_key or "")
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw