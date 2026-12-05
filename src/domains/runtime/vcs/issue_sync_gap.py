"""Issue #6086：平台台账 ↔ VCS Issue 同步缺口的单一裁决与降级语义。

背景：平台 `issue` 台账里可能存在一张卡片（如 #468），而代码托管平台（GitCode/
GitHub/Gitee）仓库侧并没有对应 Issue。此时 `grape git-repo issues get` /
`comments create` 直接 404，调用方无法区分「Issue 真的不存在」与「平台/VCS 同步
缺口」，Issue 链路因此不可读、不可回帖。

本模块给出**唯一裁决**，供 issues detail 与 git-repo 读/写入口复用：

- ``exists``：平台台账有，且 VCS 侧核验存在；
- ``vcs_missing``：平台台账有，但 VCS 侧明确 404（同步缺口 / VCS 侧已删除）；
- ``platform_missing``：平台台账也没有（普通 404）；
- ``unknown``：VCS 侧无法核验（无 token / 网络 / 仓库级熔断），fail-open。

核验结论会回写 ``issue.vcs_exists`` / ``issue.vcs_checked_at``，使后续
``issues list/detail`` 的 ``vcs_check`` 与本次判定一致（不会每次重复打上游）。
"""
from __future__ import annotations

from typing import Optional

from src.kernel.config import log

STATUS_EXISTS = "exists"
STATUS_VCS_MISSING = "vcs_missing"
STATUS_PLATFORM_MISSING = "platform_missing"
STATUS_UNKNOWN = "unknown"

#: 可机读错误码：平台台账有、VCS 侧无（与真正的 404 issue_not_found 区分）。
ERROR_CODE_VCS_ISSUE_MISSING = "VCS_ISSUE_MISSING"


def _normalize_repo_keys(repo_keys) -> list[str]:
    if isinstance(repo_keys, str):
        return [repo_keys] if repo_keys else []
    return [str(rk) for rk in (repo_keys or []) if rk]


def platform_issue_row(repo_keys, issue_number) -> Optional[dict]:
    """按候选 repo_key 顺序找平台台账行；找不到返回 None。

    候选键通常来自仓库别名（gitcode/github 镜像），找到的第一行即权威判定输入。
    """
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
    """已核验台账行的 vcs_check（ok=核验存在 / missing=核验 VCS 侧无）。"""
    return "missing" if not row.get("vcs_exists", True) else "ok"


def _persist_state(row: dict, state: str) -> None:
    """把 VCS 核验结论回写台账（幂等）；unknown 不回写。"""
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
    """单条 VCS 存在性核验（exists/missing/unknown）。"""
    try:
        from src.domains.runtime.pipeline.event_pipeline import fetch_issue_via_vcs

        state, _ = fetch_issue_via_vcs(repo_key, issue_number)
        # fetch_issue_via_vcs 的契约是 exists / missing / unknown（"missing" 表示
        # VCS 明确 404），本模块把「平台有、VCS 无」命名为 vcs_missing。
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
    """裁决平台台账 vs VCS 侧存在性，返回统一快照。

    返回字段：
      status        exists / vcs_missing / platform_missing / unknown
      repo_key      命中的台账 repo_key（未命中为空）
      row           台账快照（未命中为 None）
      vcs_check     ok / missing / unavailable（issues detail/list 对外字段）
      vcs_exists    台账布尔投影（未命中时 True，保持 fail-open 默认）
      vcs_checked_at 台账核验时间戳（未命中为空）
      probed        本次是否真的打了 VCS 核验

    ``probe=False`` 时只读台账已有结论（未核验 → unavailable），供高频读路径使用。
    """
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
    """构造可机读的同步缺口说明（供 404 detail 复用）。"""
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
    """``provider:owner/repo`` → ``owner/repo``；解析失败原样返回。"""
    raw = str(repo_key or "")
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw