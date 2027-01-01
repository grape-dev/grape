import fnmatch
from src.kernel.audit.decorators import audited
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace

from src.kernel.user_ids import has_user_id
from src.kernel.sha_snapshot import MIN_SHA_LEN as _CHECKS_MIN_SHA_LEN
import urllib.parse
import datetime as _dt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Any, Final, Literal

from src.api.deps import get_current_user_or_api_key
from src.api.pipeline_constants import (
    QA_POLICY_BLOCKED_REASON,
    QA_VERDICT_POLICY_BLOCKED,
)
from src.api.auth_caps import (ISSUE_CLOSE, ISSUE_COMMENT, ISSUE_WRITE, PR_COMMENT, PR_CREATE, is_api_key,
                                PR_UPDATE, PR_UNLINK,
                                REPO_MERGE, REPO_READ, auth_type_of,
                                SESSION_TOKEN, SESSION_TOKEN_SCOPE_DENIED, TAKEOVER,
                                USER_SCOPE, has_capability, is_worker_session,
                                has_scope)
from src.api.session_repo_scope import (
    CAP_ARTIFACTS_CLEAN,
    CAP_ISSUES_COMMENT,
    CAP_ISSUES_COMMENT_EDIT,
    CAP_ISSUES_CREATE,
    CAP_ISSUES_UPDATE,
    CAP_LABELS_WRITE,
    CAP_MILESTONES_WRITE,
    CAP_PULLS_COMMENT,
    CAP_PULLS_UNLINK,
    CAP_PULLS_UPDATE,
    CAP_PULLS_WRITE,
    CAP_READ,
    check_session_capability,
    check_session_repo_scope,
)
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.kernel.credential_errors import (
    CredentialErrorCode,
    CredentialFailureLayer,
    attribute_message,
    auth_failure_fields,
    repo_key_label,
)
from src.kernel import config as _kconfig
from src.kernel.config import log
from src.kernel.pat_fallback_notice import (
    reset_notice as _reset_credential_notice,
    take_notice as _take_credential_notice,
)
from src.kernel.url_boundary import separate_bare_url_description
from src.domains.mgmt.user.repo_manager import UpstreamAPIError, UpstreamTimeoutError
from src.kernel.db_errors import DB_ERRORS as _DB_ERRORS
from src.domains.insight.observability.logs import redact as _redact_credentials
from src.domains.runtime import public as _runtime_public
from src.domains.runtime.vcs.providers import (
    translate_inbound,
    translate_query_state,
)
from src.domains.runtime.vcs.providers import _MODULES as _PROVIDER_MODULES
from src.domains.runtime.vcs.comment_id import (
    extract_hex_comment_id,
    is_hex_comment_id,
    normalize_comment_id,
    normalize_comment_record,
    normalize_comment_records,
)

from src.domains.runtime.vcs.git_repo_support import (
    _LABELS_WRITE_ACTION_HINT,
    _LABELS_WRITE_CREDENTIAL_HINTS,
    _LABELS_WRITE_PERMISSION_HINTS,
    _PULL_FILES_MAX_PAGES,
    _PULL_FILES_PAGE_SIZE,
    _PULL_FILE_ADD_HEADER_RE,
    _PULL_FILE_HUNK_RE,
    _PULL_FILE_PATCH_FLAG_KEYS,
    _PULL_FILE_REMOVE_HEADER_RE,
    _PULL_FILE_RENAME_HEADER_RE,
    _PULL_FILE_STATUS_ALIASES,
    _REPO_404_BREAKER_COOLDOWN_S,
    _REPO_404_BREAKER_THRESHOLD,
    _REPO_404_BREAKER_WINDOW_S,
    _REPO_404_STATE_MAX,
    _REPO_PATH_CTX,
    _REPO_PATH_RE,
    _UPSTREAM_LOG_DEDUPER,
    _UPSTREAM_LOG_DEDUPER_LOCK,
    _UPSTREAM_LOG_WINDOW_DEFAULT,
    _authoritative_branch_tip,
    _branch_tip_single,
    _canonical_pull_file_status,
    _compare_envelope_schema,
    _compare_refs_payload,
    _cred_source_of,
    _ident_of,
    _is_labels_write,
    _is_permanent_upstream_status,
    _labels_write_403_error_code,
    _log_upstream_failure,
    _normalize_pull_files_diff,
    _observe_archived,
    _project_pull_files_diff,
    _project_pull_files_status,
    _provider_branch_tip,
    _provider_module,
    _pull_diff_header,
    _pull_file_has_flags,
    _pull_file_is_renamed,
    _pull_file_status_from_diff,
    _pull_file_status_from_flags,
    _pull_files_fetch_all,
    _pull_files_hook,
    _pull_files_payload,
    _pull_head_repo,
    _pull_head_value,
    _pull_stat_is_int,
    _quote_owner_repo,
    _remember_branch_tip,
    _repo_404_note,
    _repo_404_state,
    _repo_case_mismatch_hint,
    _repo_key_for,
    _strip_owner_prefix,
    _upstream_deduper,
    _upstream_log_key,
    _upstream_log_window_seconds,
    _vcs_req,
    _vcs_url,
    resolve_live_pr_head_tip,
)

from src.domains.mgmt.idempotency import (MSG_IDEMPOTENCY_IN_FLIGHT,
                                           MSG_IDEMPOTENCY_KEY_CONFLICT,
                                           IdempotentAPIRoute)
from src.kernel.subgroup_routing import add_subgroup_routes as _add_subgroup_routes
from src.domains.mgmt import approvals as _approvals

_TAKEOVER_ALLOWED_MUTATIONS = (
    ("POST", re.compile(r"/pulls$"), PR_CREATE),
    ("PATCH", re.compile(r"/pulls/[^/]+$"), PR_UPDATE),
    ("POST", re.compile(r"/pulls/[^/]+/comments$"), PR_COMMENT),
    ("PATCH", re.compile(r"/pulls/[^/]+/comments/[^/]+$"), PR_COMMENT),
    ("POST", re.compile(r"/issues/[^/]+/comments$"), ISSUE_COMMENT),
    ("PATCH", re.compile(r"/issues/[^/]+/comments/[^/]+$"), ISSUE_COMMENT),
    ("POST", re.compile(r"/issues$"), ISSUE_WRITE),
    ("POST", re.compile(r"/issues/[^/]+/close$"), ISSUE_CLOSE),
    ("PATCH", re.compile(r"/issues/[^/]+$"), ISSUE_WRITE),
    ("PUT", re.compile(r"/pulls/[^/]+/merge$"), REPO_MERGE),
    # Issue #7704：会话 token 的受控解绑通道——同一任务在本会话仓 unlink 无关 Issue
    # （端点内再校验 PR 归属当前任务与证据/审计，不放开任意 PR 关联删除）。
    ("DELETE", re.compile(r"/pulls/[^/]+/issues/[^/]+$"), PR_UNLINK),
)


def _takeover_mutation_allowed(method: str, path: str, user: dict | None = None) -> bool:
    _m = str(method or "").upper()
    if _m in ("GET", "HEAD", "OPTIONS"):
        return True
    _p = str(path or "")
    for _method, _pat, _scope in _TAKEOVER_ALLOWED_MUTATIONS:
        if _m == _method and _pat.search(_p):
            return has_scope(user, _scope) if user is not None else True
    return False


_WRITE_PERMISSION_BY_PATH = (
    ("POST", re.compile(r"/labels$"), CAP_LABELS_WRITE),
    ("POST", re.compile(r"/milestones$"), CAP_MILESTONES_WRITE),
    ("PATCH", re.compile(r"/milestones/[^/]+$"), CAP_MILESTONES_WRITE),
    ("PUT", re.compile(r"/milestones/[^/]+$"), CAP_MILESTONES_WRITE),
)


def _denied_write_permission(method: str, path: str) -> str:
    _m = str(method or "").upper()
    _p = str(path or "")
    for _method, _pat, _cap in _WRITE_PERMISSION_BY_PATH:
        if _m == _method and _pat.search(_p):
            return _cap
    return ""


def _audit_takeover_write(request: Request, user: dict, result: str) -> None:
    try:
        from src.domains.mgmt import public as _mgmt_public
        _sk = str(user.get("session_key") or "")
        _mgmt_public.log_audit(
            "git_repo_write",
            user_id=user.get("id") or 0,
            operator_id=user.get("id") or 0,
            detail={"repo_key": user.get("repo_key") or "",
                    "session_key": _sk,
                    "task_id": _sk.split(":", 1)[-1],
                    "method": request.method,
                    "path": request.url.path,
                    "result": result,
                    "request_id": request.headers.get("x-request-id", "")})
    except Exception as e:
        log.warning("takeover write audit failed: %s", e)


def _deny_takeover_mutations(request: Request,
                             user: dict = Depends(get_current_user_or_api_key)) -> None:
    if has_capability(user, USER_SCOPE):
        return
    if str(request.method or "").upper() in ("GET", "HEAD", "OPTIONS"):
        if not has_scope(user, REPO_READ):
            _audit_takeover_write(request, user, "denied_read")
            _scope_msg = "会话 token 缺少 repo:read 动作 scope"
            _detail = {
                "code": 403, "error_code": "repo_scope_denied",
                "message": _scope_msg}
            _detail.update(auth_failure_fields(
                403, _scope_msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
            raise HTTPException(status_code=403, detail=_detail)
        return
    if _takeover_mutation_allowed(request.method, request.url.path, user):
        if str(user.get("session_key") or "").startswith("takeover:"):
            try:
                from src.domains.runtime import public as _rt_public
                _task_id = str(user.get("session_key") or "").split(":", 1)[-1]
                if _rt_public.takeover_finish_requested_any(_task_id):
                    _audit_takeover_write(request, user, "denied_finish_pending")
                    raise HTTPException(status_code=403, detail={
                        "code": 403, "error_code": "takeover_finish_pending_read_only",
                        "message": "接管已申请 finish，等待用户确认；确认前不能再写 PR/评论"})
            except HTTPException:
                raise
            except Exception as e:
                log.warning("takeover finish check failed: %s", e)
        _audit_takeover_write(request, user, "allowed")
        return
    _audit_takeover_write(request, user, "denied")
    log.warning(
        "agent_governance_denied method=%s path=%s session_key=%s",
        request.method, request.url.path, user.get("session_key") or "")
    _deny_msg = ("会话 token 只能建 PR/评论/Issue、关本任务 Issue、改本任务 Issue 元数据、"
                 "改本任务 PR 的 title/body；"
                 "merge、patch state、删评论、清 artifacts、建仓库标签需用户级凭据")
    _deny_detail = {
        "code": 403,
        "error_code": "takeover_governance_denied",
        "reason": SESSION_TOKEN_SCOPE_DENIED,
        "required_credential": "user_level",
        "next_step": ("改 PR body/title 请用 `grape git-repo pulls update`（会话 token 已支持，"
                      "限本任务 PR）；关闭/重开 PR、合入、删评论、清 artifacts、建仓库标签"
                      "改由维护者用用户级凭据执行。"),
        "message": _deny_msg,
    }
    _denied_cap = _denied_write_permission(request.method, request.url.path)
    if _denied_cap:
        _deny_detail.update({
            "required_permission": _denied_cap,
            "upgrade_path": _WRITE_UPGRADE_PATH,
            "auth_type": auth_type_of(user),
        })
    _deny_detail.update(auth_failure_fields(
        403, _deny_msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
    raise HTTPException(status_code=403, detail=_deny_detail)


router = APIRouter(prefix="/api/git-repo", tags=["git-repo"], route_class=IdempotentAPIRoute,
                   dependencies=[Depends(_deny_takeover_mutations)])


def _write_idempotency_contract() -> dict:
    return {
        "parameters": [{
            "name": "Idempotency-Key",
            "in": "header",
            "required": False,
            "description": "Optional idempotency key (Issue #2084): with this header a "
                           "duplicate write replays the first response instead of executing "
                           "again; concurrent same-key requests get 409 idempotency_in_flight; "
                           "the same key with a different request body gets 422 "
                           "idempotency_key_conflict. Reuse the same key for retries of the "
                           "same logical operation.",
            "schema": {"type": "string", "maxLength": 255},
        }],
        "responses": {
            "504": {
                "description": "Upstream write timeout - landing state uncertain "
                               "(Issue #1940, server timeout GRAPE_UPSTREAM_TIMEOUT_SECONDS, "
                               "default 25s < client 30s, Issue #2084). Do NOT blind-retry: "
                               "read back first; retry only after confirming the write did not land.",
                "content": {"application/json": {"example": {"detail": {
                    "code": 504, "uncertain": True,
                    "request_id": "<echoed X-Request-ID>",
                    "message": "写请求上游超时，落地状态不确定：先回读核对，已落地禁止重试；"
                               "确认未落地才重试"}}}},
            },
            "409": {
                "description": "A request with the same Idempotency-Key is still in flight "
                                "(Issue #2084): the upstream write executes only once.",
                "content": {"application/json": {"example": {"detail": {
                    "code": 409, "reason": "idempotency_in_flight",
                    "message": MSG_IDEMPOTENCY_IN_FLIGHT}}}},
            },
            "422": {
                "description": "Unprocessable Entity - either request body validation failed, "
                                "or the Idempotency-Key was reused with a different request body "
                                "(Issue #2084: idempotency_key_conflict).",
                "content": {"application/json": {"example": {"detail": {
                    "code": 422, "reason": "idempotency_key_conflict",
                    "message": MSG_IDEMPOTENCY_KEY_CONFLICT}}}},
            },
        },
    }


def _pulls_update_openapi_extra() -> dict:
    _extra = _write_idempotency_contract()
    _extra["x-session-token-write-fields"] = sorted(_AGENT_PR_UPDATABLE_FIELDS)
    _extra["x-session-token-user-only-fields"] = sorted(_AGENT_PR_USER_ONLY_FIELDS)
    return _extra


def _issue_update_openapi_extra() -> dict:
    """`issues update` 契约：幂等键 + 会话 token 的 reopen 审批语义（Issue #6633）。"""
    _extra = _write_idempotency_contract()
    _extra["x-session-token-write-fields"] = ["assignee", "body", "labels", "milestone_id"]
    _extra["x-session-token-user-only-fields"] = ["state"]
    _extra["x-session-token-reopen-approval"] = {
        "states": ["reopen", "open", "opened"],
        "status": "pending_approval",
        "http_status": 202,
        "response_fields": ["request_id", "status", "approved", "approve_url", "expires_at"],
        "approval": ("Issue 归属人或 admin 在 approve_url 确认后，平台以该用户凭据一次性执行 reopen；"
                     "未批准/超时保持 closed，agent 不接触用户令牌。"),
    }
    return _extra


# 完整 sha（40-hex，git object id）：tree 接口直连免存在性预校验（Issue #734）
import re as _re

import json
_FULL_SHA_RE = _re.compile(r"^[0-9a-fA-F]{40}$")

_SUPPORTED_PROVIDERS = set(_PROVIDER_MODULES)


def _tk_session_status(task_id: str) -> str | None:
    return _runtime_public.takeover_session_status_any(task_id)




def _is_supported_provider(provider: str) -> bool:
    return _provider_module(provider) is not None


def _pflag(provider: str, name: str, default=False):
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            _key = name.lower()
            _d = getattr(card, "__dataclass_fields__", None)
            if _d is not None and _key in _d:
                _v = getattr(card, _key, None)
                if _v is not None:
                    return bool(_v)
    except Exception as e:
        log.debug(f"git_repo_api: provider card flag read failed ({provider} {_key}): {e}")
    mod = _provider_module(provider)
    if mod is None:
        return default
    return bool(getattr(mod, name, default))







_UPDATE_STATE_NEUTRAL = {"open", "opened", "reopen", "closed", "close"}

_MILESTONE_ID_INT_HINT = ("'milestone_id' must be an integer milestone number "
                          "(use the `number` field from `grape git-repo milestones`, not the REST internal id)")

_LABELS_ARRAY_HINT = ("'labels' must be an array of strings (e.g. [\"bug\", \"P1\"]); "
                      "a comma-separated string is not accepted, pass a JSON array instead")


_ALLOW_CROSS_ISSUE_DESC = (
    "Explicit opt-in for writing to an Issue/PR whose number differs from the current "
    "task Issue (parent/child/sibling/collaborating issues). Default false keeps the "
    "pre-release consistency guard. When true the guard re-authorizes instead of "
    "bypassing: the session token must belong to this repository and the target Issue "
    "must exist here (probe failure is fail-closed), and the allowed write is recorded "
    "in grape_t_release_guard_cross_issue_audit. Does not change body-anchor semantics for "
    "other issues beyond opting out for this request."
)

_CROSS_REPO_LINK_DESC = (
    "Controlled cross-repository write (Issue #4844). Needed when this request targets an "
    "Issue that lives in a DIFFERENT repository than the session token's repository "
    "(allow_cross_issue only covers same-repo, different-issue writes). Set cross_link=true "
    "to let the server derive the source link (source repo from the session token's "
    "repo_key plus the current task Issue number) and embed it into the written body; "
    "source_repo/source_issue are optional explicit declarations that must MATCH the "
    "session (mismatch is rejected with 403 CROSS_REPO_DENIED). The target Issue existence "
    "is probed in the target repository (fail-closed), and every allowed cross-repo write "
    "is recorded in grape_t_release_guard_cross_issue_audit with source/target repo_key."
)

_CROSS_LINK_FIELD_DESC = (
    "Enable the controlled cross-repository entry for this request and auto-embed the "
    "source link (`owner/repo#N`, derived from the session token's repo_key + current task "
    "Issue) into the written body. Default false."
)

_SOURCE_REPO_FIELD_DESC = (
    "Optional explicit declaration of the source repository (owner/repo or "
    "provider:owner/repo). Must equal the session token's repo_key, otherwise the request "
    "is rejected with 403 CROSS_REPO_DENIED. Presence of this field also enables the "
    "controlled cross-repository entry."
)

_SOURCE_ISSUE_FIELD_DESC = (
    "Optional explicit declaration of the source Issue number (accepts `N` or `#N`). Must "
    "equal the current task Issue when that is resolvable; otherwise 403 CROSS_REPO_DENIED."
)

_EXTERNAL_REVIEW_COMMENT_SOURCE = "external_review"
_COMMENT_SOURCE_FIELD_DESC = (
    "Optional origin of an Issue comment. Default empty keeps the existing behavior (non-chat "
    "system replies are recorded for outbound echo suppression). Set `external_review` only "
    "for external review input written as a user-level identity; bot-authored comments keep "
    "the outbound ledger behavior and are not bypassed."
)


class PRCreateBody(BaseModel):
    title: str = ""
    head: str = ""
    base: str = ""
    body: str = ""
    related_issue_nums: list = []
    auto_close_issues: bool = False
    prune_source_branch: bool = False
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue write",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )
    test_evidence: dict | str | None = None
    allow_base_override: bool = Field(
        False,
        title="Allow base override",
        description="Explicit release override for worker sessions: allows a PR "
                    "whose base differs from the task scene work_branch (e.g. "
                    "release PR targeting main).",
        examples=[True],
    )


class PRUpdateBody(BaseModel):
    title: str = ""
    body: str = ""
    labels: str | list[str] = Field(
        "",
        title="PR labels",
        description="Comma-separated label string or label array. "
                    "GitHub channel forwards an array; GitCode channel forwards a comma-separated string.",
        examples=["bug,P1", ["bug", "P1"]],
    )
    state: str = Field(
        "",
        title="PR state",
        description="New PR state: 'open' or 'closed'. Empty = unchanged. "
                    "Invalid values are rejected with a local 400.",
        examples=["closed", "open"],
    )
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue write",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )


class PRMergeBody(BaseModel):
    merge_method: str = ""
    title: str = ""
    target_base_sha: str = ""
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue merge",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )


class IssueCreateBody(BaseModel):
    title: str
    body: str = ""
    description: str = Field(
        "",
        title="Issue description",
        description="Equivalent to body; description wins when both are provided.",
    )
    assignee: str = ""
    # Issue #7088：企业空间高级 Issue 字段。GitCode 以 issue_severity（优先级 ID
    # 文本）与 issue_type 承载；未声明原生映射的平台显式传值会被拒绝。
    priority: int | None = Field(
        None,
        title="Issue priority",
        description="Explicit enterprise issue priority id (integer >= 1, matching "
                    "the target space's advanced issue settings). Supported on GitCode "
                    "enterprise spaces (forwarded as `issue_severity`); other providers "
                    "reject it with 422 instead of silently keeping their default. "
                    "Omit to leave the provider default.",
        examples=[3],
    )
    issue_type: str = Field(
        "",
        title="Issue type",
        description="Explicit enterprise issue type name (non-empty string matching "
                    "the target space's configured type, e.g. Task-任务). Supported on "
                    "GitCode enterprise spaces (forwarded as `issue_type`); other "
                    "providers reject it with 422. Omit to leave the provider default.",
        examples=["Task-任务"],
    )
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue write",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )
    cross_link: bool = Field(False, title="Controlled cross-repo link",
                             description=_CROSS_LINK_FIELD_DESC, examples=[True])
    source_repo: str = Field("", title="Source repository",
                             description=_SOURCE_REPO_FIELD_DESC,
                             examples=["grape-dev/grape-skills"])
    source_issue: str = Field("", title="Source Issue number",
                              description=_SOURCE_ISSUE_FIELD_DESC, examples=["12042"])


class IssueUpdateBody(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"state": "reopen"}]},
    )

    labels: list[str] | None = Field(
        None,
        title="Issue labels",
        description="Label array of strings (e.g. [\"bug\",\"P1\"]); the only accepted "
                    "update form. Non-array input (including a comma-separated string "
                    "like \"bug,P1\") is rejected with 422 before any upstream write "
                    "(Issue #4323). No update: the field omitted, or null/\"\" (both "
                    "normalized to null), or an empty array []; labels cannot be cleared "
                    "through this field — [] is a no-op, not a wipe. GitHub channel "
                    "forwards the array; GitCode channel joins it into a comma-separated "
                    "string.",
        examples=[["bug", "P1"]],
    )

    @field_validator("labels", mode="before")
    @classmethod
    def _validate_labels_array(cls, v):
        if v is None or v == "":
            return None
        if not isinstance(v, list) or any(not isinstance(_s, str) for _s in v):
            raise ValueError(_LABELS_ARRAY_HINT)
        return v

    assignee: str = ""
    milestone_id: int = Field(
        0,
        title="Milestone id",
        description="Milestone identifier: prefers `id` from `grape git-repo milestones` "
                    "(Issue #1005), and also accepts the legacy `number` for compatibility. "
                    "GitCode resolves it to the upstream `milestone` parameter; "
                    "an unknown/invisible milestone is rejected with 400.",
        examples=[3, 850012],
    )

    @field_validator("milestone_id", mode="before")
    @classmethod
    def _validate_milestone_id(cls, v):
        if v is None or v == "":
            return 0
        if isinstance(v, bool):
            raise ValueError(_MILESTONE_ID_INT_HINT)
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return 0
            try:
                v = int(s)
            except ValueError:
                raise ValueError(_MILESTONE_ID_INT_HINT)
        if not isinstance(v, int):
            raise ValueError(_MILESTONE_ID_INT_HINT)
        if v < 0:
            raise ValueError("'milestone_id' must be a non-negative milestone id or number")
        return v

    state: str = Field(
        "",
        title="Issue state event",
        description="State transition to apply (aligns with GitHub `state_event`): "
                    "accepts only 'reopen' or 'close'. Any other value is rejected by the backend with 400. "
                    "Neutral aliases 'open'/'opened' map to 'reopen', 'closed' maps to 'close' "
                    "(Issue #707: invalid values get a local 400 naming the `state` field).",
        examples=["reopen"],
        json_schema_extra={"enum": ["reopen", "close"]},
    )
    body: str = ""
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue write",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )


class LabelCreateBody(BaseModel):
    name: str
    color: str = "d73a4a"


class MilestoneCreateBody(BaseModel):
    title: str
    description: str = ""
    due_on: str = ""


class MilestoneUpdateBody(BaseModel):
    title: str = ""
    description: str = ""
    due_on: str = ""
    state: str = ""


class CommentBody(BaseModel):
    body: str
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue write",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )
    allow_platform_fallback: bool = Field(
        False,
        title="Allow platform event fallback when the VCS issue is missing",
        description="平台台账有 Issue 但 VCS 侧缺号时，true=评论落平台事件流（degraded），"
                    "false=返回 404 + error_code=VCS_ISSUE_MISSING",
        examples=[True],
    )
    allow_merged_fallback: bool = Field(
        True,
        title="Allow merged-PR comment fallback to the linked Issue",
        description="PR 已合入/关闭导致上游 405 时，true（默认）=改投唯一关联 Issue 评论流并返回 "
                    "degraded=true；false=返回 422 + error_code=pr_comment_channel_closed（fail-closed opt-in）",
        examples=[True],
    )
    cross_link: bool = Field(False, title="Controlled cross-repo link",
                             description=_CROSS_LINK_FIELD_DESC, examples=[True])
    source_repo: str = Field("", title="Source repository",
                             description=_SOURCE_REPO_FIELD_DESC,
                             examples=["grape-dev/grape-skills"])
    source_issue: str = Field("", title="Source Issue number",
                              description=_SOURCE_ISSUE_FIELD_DESC, examples=["12042"])


class IssueCommentCreateBody(CommentBody):
    comment_source: str = Field("", title="Comment source",
                                description=_COMMENT_SOURCE_FIELD_DESC,
                                examples=["external_review"])


def _normalize_labels(value: str | list[str] | None) -> list[str] | str:
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        items = [s.strip() for s in value.split(",")]
    elif isinstance(value, list):
        items = [str(s).strip() for s in value]
    else:
        return ""
    items = [s for s in items if s]
    return items or ""


def _provider_labels(provider: str, value: str | list[str] | None) -> str | list[str]:
    if value is None or value == "":
        return ""
    _mod = _PROVIDER_MODULES.get(provider)
    if getattr(_mod, "LABELS_ARRAY_FORM", False):
        return _normalize_labels(value)
    if isinstance(value, list):
        normalized = _normalize_labels(value)
        return ",".join(normalized) if normalized else ""
    return value


def _pr_comment_endpoint(provider: str) -> str:
    from src.domains.runtime.vcs.platform_card import get_platform_card
    card = get_platform_card(provider)
    return (getattr(card, "pr_comment_endpoint", "") or "pulls")


def _report_slot_precheck(repo_key: str, scope: str, number, body: str) -> dict:
    from src.domains.runtime.report_slot_merge import (
        claim_report_slot, extract_report_marker,
    )
    _key = extract_report_marker(body)
    if not _key:
        return {"kind": "none", "key": "", "info": {}}
    _kind, _info = claim_report_slot(
        repo_key, _key, comment_scope=scope, target_number=number)
    return {"kind": _kind, "key": _key, "info": _info or {}}


def _report_slot_existing_response(slot: dict, body: str, number) -> dict:
    return {
        "id": str((slot.get("info") or {}).get("comment_id") or ""),
        "body": body,
        "number": str(number),
        "idempotent": True,
        "report_slot": slot.get("key", ""),
        "already_published": True,
        "message": "same report idempotency slot already published; existing comment "
                   "reused and no duplicate comment created",
    }


def _report_slot_conflict(slot: dict) -> "HTTPException":
    return HTTPException(status_code=409, detail={
        "code": 409,
        "error_code": "report_slot_in_progress",
        "report_slot": slot.get("key", ""),
        "message": ("another replica is publishing the same report slot; this request "
                    "did not write a duplicate comment — retry after it completes"),
        "retryable": True,
    })


def _report_slot_bind(repo_key: str, slot: dict, comment_id, scope: str, number) -> None:
    if str(slot.get("kind") or "") != "claimed":
        return
    try:
        from src.domains.runtime.report_slot_merge import bind_report_slot
        bind_report_slot(repo_key, slot.get("key", ""), comment_id,
                         comment_scope=scope, target_number=number)
    except Exception as _e:
        log.warning(f"report slot bind failed ({repo_key} key={slot.get('key')}): {_e}")


def _report_slot_release(repo_key: str, slot: dict) -> None:
    if str(slot.get("kind") or "") != "claimed":
        return
    try:
        from src.domains.runtime.report_slot_merge import release_report_slot
        release_report_slot(repo_key, slot.get("key", ""))
    except Exception as _e:
        log.warning(f"report slot release failed ({repo_key} key={slot.get('key')}): {_e}")


_PR_COMMENTS_MAX_PER_PAGE = 100
_PR_COMMENTS_FETCH_CAP = 20


def _pull_comment_numeric_id(obj) -> int | None:
    """从评论对象取合法数字 id（note_id/id/comment_id 数字/纯数字串）。

    Issue #3608/#7497：十六进制 id 不是落库凭据，此处不认。
    """
    return normalize_comment_id(obj) if isinstance(obj, dict) else None


def _normalize_pull_comment(obj):
    return normalize_comment_record(obj, ensure_note_id=True)


def _project_pull_comments(resp):
    return normalize_comment_records(resp, ensure_note_id=True)


def _pr_comment_list_path(p: str, number) -> str:
    """PR comment listing follows the same channel create writes to (github=issues)."""
    _endpoint = _pr_comment_endpoint(p)
    if _endpoint not in ("pulls", "issues"):
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "error_code": "pr_comments_unavailable",
            "reason": "unsupported_pr_comment_endpoint",
            "message": f"PR 评论检索不可用：provider {p} 的评论通道配置非法（{_endpoint!r}）",
        })
    return f"/{_endpoint}/{number}/comments"


def _require_pr_comments_list(resp, p: str, owner: str, repo: str, number):
    if isinstance(resp, list):
        return resp
    _snippet = _redact_upstream_snippet(resp)
    raise HTTPException(status_code=502, detail={
        "code": 502,
        "error_code": "pr_comments_unavailable",
        "reason": "pr_comments_list_unavailable",
        "provider": p,
        "repository": f"{owner}/{repo}",
        "number": number,
        "upstream_type": type(resp).__name__,
        "message": (f"PR 评论检索不可用：provider {p} 返回了非列表响应，"
                    "不能视为该 PR 没有评论"),
        "upstream_snippet": _snippet,
    })


def _pull_comment_sort_key(item: dict) -> tuple:
    ts = item.get("created_at") or item.get("created_on") or item.get("updated_at") or ""
    return (str(ts), _pull_comment_numeric_id(item) or 0)


def _fetch_pull_comments(p: str, owner: str, repo: str, number: int, token: str):
    _cache: dict[int, object] = {}
    _list_path = _pr_comment_list_path(p, number)

    def _page(page_no: int):
        if page_no not in _cache:
            _cache[page_no] = _vcs_req(
                p, "GET", _vcs_url(owner, repo, _list_path,
                                   {"page": page_no,
                                    "per_page": _PR_COMMENTS_MAX_PER_PAGE}, p), token)
        return _cache[page_no]

    def _is_full(page_no: int) -> bool:
        _chunk = _page(page_no)
        return isinstance(_chunk, list) and len(_chunk) >= _PR_COMMENTS_MAX_PER_PAGE

    _first = _page(1)
    if not isinstance(_first, list):
        return _first

    _last = 1
    if _is_full(1):
        _hi = 2
        _probe_cap = 512
        while _is_full(_hi) and _hi <= _probe_cap:
            _hi *= 2
        if _hi > _probe_cap:
            log.warning(f"Issue #3608 PR comments page probe hit {_probe_cap} pages on "
                        f"{owner}/{repo}#{number}; treat page {_hi // 2} as the tail")
            _last = _hi // 2
        else:
            _lo = _hi // 2
            while _lo + 1 < _hi:
                _mid = (_lo + _hi) // 2
                if _is_full(_mid):
                    _lo = _mid
                else:
                    _hi = _mid
            _last = _hi

    _items: list = []
    _seen_ids: set[int] = set()
    _window = _PR_COMMENTS_FETCH_CAP * _PR_COMMENTS_MAX_PER_PAGE
    for _page_no in range(_last, 0, -1):
        _chunk = _page(_page_no)
        if not isinstance(_chunk, list):
            log.warning(f"Issue #3608 PR comments page {_page_no} non-list response "
                        f"({type(_chunk).__name__}) on {owner}/{repo}#{number}; stop paging")
            break
        for _it in _chunk:
            if not isinstance(_it, dict):
                continue
            _id = _pull_comment_numeric_id(_it)
            if _id is not None:
                if _id in _seen_ids:
                    continue
                _seen_ids.add(_id)
            _items.append(_it)
        if len(_items) >= _window:
            if _page_no > 1:
                log.warning(f"Issue #3608 PR comments window capped at {_window} on "
                            f"{owner}/{repo}#{number}: only the newest {_window} comments "
                            f"are returned (older pages omitted)")
            break
    return _items


_SENSITIVE_KEY_HINTS = ("token", "secret", "password", "authorization", "cookie",
                        "api_key", "apikey", "access_key", "private", "signature",
                        "credential", "session")


def _redact_upstream_snippet(resp, limit: int = 400) -> str:
    def _clean(value, depth: int = 0):
        if depth >= 3:
            return "…"
        if isinstance(value, dict):
            return {str(k): ("***" if any(h in str(k).lower() for h in _SENSITIVE_KEY_HINTS)
                             else _clean(v, depth + 1))
                    for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_clean(v, depth + 1) for v in value]
        if isinstance(value, str):
            value = _redact_credentials(value)
            if len(value) > 200:
                return value[:200] + "…"
        return value

    try:
        text = json.dumps(_clean(resp), ensure_ascii=False, default=str)
    except Exception as _e:
        log.warning(f"Issue #3608 upstream snippet serialize failed: {_e}")
        text = _redact_credentials(str(resp))
    return text if len(text) <= limit else text[:limit] + "…"


def _comment_matches_id(comment, comment_id) -> bool:
    if not isinstance(comment, dict):
        return False
    cid = str(comment_id or "").strip()
    if not cid:
        return False
    return any(str(comment.get(k)).strip() == cid
               for k in ("note_id", "id", "comment_id", "id_hex", "node_id",
                         "hex_id", "discussion_id")
               if comment.get(k) is not None)


def _comment_readback_id(resp) -> str:
    """create 响应里可用于回读的 id（优先规范化后的数字 id，其次原始兼容字段）。"""
    if not isinstance(resp, dict):
        return ""
    numeric = normalize_comment_id(resp)
    if numeric is not None:
        return str(numeric)
    for key in ("note_id", "id", "comment_id", "id_hex", "node_id", "hex_id"):
        value = resp.get(key)
        if value is None or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _readback_comment_by_id(p: str, owner: str, repo: str, number, scope: str,
                            comment_id, token: str) -> dict | None:
    cid = str(comment_id or "").strip()
    if not cid:
        return None
    single_base, _ = _comment_scope_paths(p, scope, number)
    try:
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"{single_base}/{cid}", None, p), token)
    except HTTPException as exc:
        if getattr(exc, "status_code", None) in (401, 403):
            raise
        resp = None
    if _comment_matches_id(resp, cid):
        return resp
    try:
        if scope == "pulls":
            items = _fetch_pull_comments(p, owner, repo, int(number), token)
        else:
            items, _ = _fetch_all_issue_comments(owner, repo, number, token, p)
    except HTTPException as exc:
        if getattr(exc, "status_code", None) in (401, 403):
            raise
        return None
    if isinstance(items, list):
        for item in items:
            if _comment_matches_id(item, cid):
                return item
    return None


def _comment_not_persisted_detail(target_object: str, number, comment_id,
                                  fallback: dict | None = None,
                                  upstream=None, http_status: int = 200) -> dict:
    detail = {
        "code": 502,
        "error_code": "comment_not_persisted",
        "verified": False,
        "target_object": target_object,
        "number": number,
        "comment_id": str(comment_id or ""),
        "readback": "failed",
        "http_status": http_status,
        "fallback": fallback or {"used": False},
        "reason": ("上游返回评论 id 但按 id 在写入通道回读不到该评论；"
                   "不能视为发布成功"),
        "message": (f"评论创建未确认落库：{target_object} #{number} 的 comment id="
                    f"{comment_id} 回读不存在。请用评论列表核对后重发。"),
    }
    if upstream is not None:
        detail["upstream_response"] = _redact_upstream_snippet(upstream)
    return detail


def _pull_comment_unverified_detail(resp, target_object: str = "pull_request",
                                    number=None, http_status: int = 200) -> dict:
    if isinstance(resp, dict):
        _seen = "、".join(f"{k}={str(resp.get(k))[:60]!r}"
                         for k in ("note_id", "id") if k in resp)
        _reason = (f"上游 2xx 响应无合法数字 note_id（{_seen or '缺 note_id/id 字段'}）；"
                   f"仅十六进制 id 不能证明评论已落库")
    else:
        _reason = (f"上游 2xx 响应不是 JSON 对象（{type(resp).__name__}），"
                   f"无法取得 note_id")
    _is_issue = target_object == "issue"
    _label = "Issue" if _is_issue else "PR"
    _list_hint = "issues comments list" if _is_issue else "pulls comments list"
    return {
        "code": 502,
        "error_code": "comment_not_persisted",
        "verified": False,
        "target_object": target_object,
        "number": number,
        "comment_id": "",
        "readback": "not_attempted",
        "http_status": http_status,
        "reason": _reason,
        "message": (f"{_label} 评论创建未确认落库：需 note_id 数字，或 id 为数字/纯数字串；"
                    f"请用 {_list_hint} 回读核对，确认未落库后再重发"),
        "upstream_response": _redact_upstream_snippet(resp),
    }


def _pr_cap(p: str, cap: str, default):
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(p)
        if card is not None:
            return getattr(card, cap, default)
    except Exception:
        pass
    return default


def _tree_family(p: str) -> str:
    return _pr_cap(p, "git_tree_family", "v5")


def _pr_labels_via_issues(provider: str) -> bool:
    from src.domains.runtime.vcs.platform_card import get_platform_card
    card = get_platform_card(provider)
    return bool(getattr(card, "pr_labels_via_issues", False))

def _validate_comment_number(number, label: str, provider: str) -> None:
    """Issue #7497: reject non-positive comment targets before any upstream call."""
    if isinstance(number, bool) or number is None:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "invalid_comment_number",
            "message": f"{label} 编号必须是正整数（实际：{number!r}）"})
    if isinstance(number, int):
        if number > 0:
            return
    else:
        text = str(number).strip()
        if text.isdigit() and int(text) > 0:
            return
        if label == "Issue" and _pflag(provider, "ISSUE_IDENT_STR", False):
            return
    raise HTTPException(status_code=400, detail={
        "code": 400, "error_code": "invalid_comment_number",
        "message": f"{label} 编号必须是正整数（实际：{number!r}）"})


def _provider(user: dict = Depends(get_current_user_or_api_key)) -> str:
    """Git provider（gitcode/github）：由认证 token 的 repo_key 前缀派生，不接受调用方参数。

    单一信息源：token 签发时 repo_key 即带前缀（gitcode:/github:），
    不需要也不再接受 X-Git-Provider / provider query——消除双信息源错配
    （见 docs/weekly-02/git-repo-provider-from-token-design.md）。
    """
    from src.kernel.repo_key import parse_repo_key
    p = parse_repo_key(user.get("repo_key") or "")[0] or "gitcode"
    if not _is_supported_provider(p):
        raise HTTPException(status_code=403, detail={"code": 403, "message": f"Git provider 未接入: {p}"})
    return p


import contextvars as _contextvars


def _canonical_repo_path(request: Request, p: str = Depends(_provider)) -> None:
    owner = str(request.path_params.get("owner") or "")
    repo = str(request.path_params.get("repo") or "")
    if not owner or not repo:
        return
    bare_owner = _strip_owner_prefix(p, owner)
    _REPO_PATH_CTX.set((p, bare_owner, repo))
    try:
        from src.kernel.repo_key import parse_repo_key, resolve_repo_key_ci, to_repo_key
        resolved = resolve_repo_key_ci(to_repo_key(f"{bare_owner}/{repo}", p))
        if not resolved:
            return
        _rp, new_owner, new_repo = parse_repo_key(resolved)
        if not new_owner or not new_repo:
            return
        _REPO_PATH_CTX.set((p, new_owner, new_repo))
        if new_owner == bare_owner and new_repo == repo:
            return
        request.path_params["owner"] = (
            f"{p}:{new_owner}" if owner != bare_owner else new_owner)
        request.path_params["repo"] = new_repo
        log.info(f"git-repo path canonicalized: {bare_owner}/{repo} -> {new_owner}/{new_repo}")
    except Exception as e:
        log.debug(f"git-repo path canonicalization skipped ({owner}/{repo}): {e}")




router.dependencies.append(Depends(_canonical_repo_path))


_REPO_BOT_NAMES_CACHE_TTL_S = float(os.environ.get("GRAPE_REPO_BOT_NAMES_CACHE_TTL_S", "60"))
_OWNER_FACT_NEGATIVE_TTL_S = float(os.environ.get("GRAPE_OWNER_FACT_NEGATIVE_TTL_S", "10"))
_bot_names_cache = {"ts": 0.0, "provider": "", "names": []}


class _IdentToken(str):

    ident: str
    source: str
    credential_kind: str
    pat_fallback: object
    user_id: str
    provider: str

    def __new__(cls, token: str, ident: str = "", source: str = ""):
        _obj = super().__new__(cls, token)
        _obj.ident = ident
        _obj.source = source
        _obj.credential_kind = str(getattr(token, "credential_kind", "") or "")
        _obj.pat_fallback = getattr(token, "pat_fallback", None)
        _obj.user_id = str(getattr(token, "user_id", "") or "")
        _obj.provider = str(getattr(token, "provider", "") or "")
        return _obj






def _probe_bot_account_identity(provider: str, username: str) -> dict | None:
    try:
        from src.domains.mgmt.public import get_global_bot_account_identity
        return get_global_bot_account_identity(provider, username)
    except Exception as e:
        log.debug(f"bot account identity probe failed ({provider}/{username}): {e}")
        return None


def _bot_account_usernames(provider: str, owner: str = "") -> list:
    now = time.monotonic()
    if (_bot_names_cache["provider"] == provider
            and now - _bot_names_cache["ts"] <= _REPO_BOT_NAMES_CACHE_TTL_S):
        names = _bot_names_cache["names"]
    else:
        try:
            from src.domains.mgmt.public import get_global_bot_usernames_for
            names = [u for u in (get_global_bot_usernames_for(provider) or []) if u]
        except Exception as e:
            log.debug(f"bot account names resolve failed ({provider}): {e}")
            names = []
        _bot_names_cache.update({"ts": now, "provider": provider, "names": names})
    if not owner:
        return names
    low_owner = str(owner or "").strip().lower()
    if not low_owner:
        return names
    matched = [n for n in names if str(n or "").strip().lower() == low_owner]
    if not matched:
        return []
    records = []
    for name in matched:
        ident = _bot_account_identity_cached(provider, name, now)
        records.append(ident or {"username": name, "id": "", "type": "", "verified": False})
    return records


_bot_identity_cache: dict = {}
_BOT_IDENTITY_CACHE_MAX = max(1, int(os.environ.get("GRAPE_BOT_IDENTITY_CACHE_MAX", "1024")))


def _bot_identity_cache_trim(now: float) -> None:
    for _k in [k for k, (_, exp) in _bot_identity_cache.items() if now >= exp]:
        _bot_identity_cache.pop(_k, None)
    if len(_bot_identity_cache) >= _BOT_IDENTITY_CACHE_MAX:
        _over = len(_bot_identity_cache) - _BOT_IDENTITY_CACHE_MAX + 1
        for _k in sorted(_bot_identity_cache, key=lambda k: _bot_identity_cache[k][1])[:_over]:
            _bot_identity_cache.pop(_k, None)


def _bot_account_identity_cached(provider: str, username: str, now: float):
    key = (str(provider or ""), str(username or "").strip().lower())
    cached = _bot_identity_cache.get(key)
    if cached and now < cached[1]:
        return cached[0]
    ident = _probe_bot_account_identity(provider, username)
    _bot_identity_cache_trim(now)
    _bot_identity_cache[key] = (ident, now + _REPO_BOT_NAMES_CACHE_TTL_S)
    return ident


def _probe_owner_account(provider: str, owner: str, repo: str):
    try:
        from src.domains.mgmt.public import get_owner_account_identity
        return get_owner_account_identity(provider, owner, repo)
    except Exception as e:
        log.debug(f"owner account fact probe failed ({provider}/{owner}/{repo}): {e}")
        return None


def _owner_account_fact(provider: str, owner: str, repo: str):
    now = time.monotonic()
    key = ("owner_fact", str(provider or ""),
           str(owner or "").strip().lower(), str(repo or "").strip().lower())
    cached = _bot_identity_cache.get(key)
    if cached and now < cached[1]:
        return cached[0]
    fact = _probe_owner_account(provider, owner, repo)
    _bot_identity_cache_trim(now)
    ttl = (_REPO_BOT_NAMES_CACHE_TTL_S
           if isinstance(fact, dict) and fact.get("owns_repo") is True
           else _OWNER_FACT_NEGATIVE_TTL_S)
    _bot_identity_cache[key] = (fact, now + ttl)
    return fact


def _owner_guard_facts(provider: str, owner: str, repo: str) -> "tuple[str, bool | None]":
    fact = _owner_account_fact(provider, owner, repo)
    if not isinstance(fact, dict):
        return "", None
    return str(fact.get("id") or ""), fact.get("owns_repo")


def _repo_identity_error_detail(error_code: str, owner: str, repo: str,
                                provider: str = "") -> dict:
    if error_code == "REPO_OWNER_IS_BOT":
        _prov = str(provider or "gitcode")
        return {"code": 400, "error_code": error_code, "reason": error_code,
                "provider": _prov, "owner": owner, "repo": repo,
                "message": (f"repository {owner!r}/{repo!r} is not found under {_prov} account "
                            f"{owner!r}, which is the registered platform bot account"),
                "hint": ("the account has no repository under that name: check the repository "
                         "name first; if the repository exists under another owner, pass its "
                         "real owner instead of the registered bot account"),
                "action": (f"pass the repository's own owner/name (from REPO_FULL_NAME or "
                           f"repo_key, e.g. `--owner {_prov}:<owner> --repo <repo>`); if "
                           f"{owner!r} really owns {repo!r}, point the platform bot at a "
                           f"dedicated bot account: PUT /api/admin/repo-platforms/{_prov}/bot")}

    if error_code == "REPO_IDENTITY_RESERVED_WORD":
        return {"code": 400, "error_code": error_code, "reason": error_code,
                "message": ("REPO_OWNER must be a repository owner, got a reserved API "
                            f"path segment ({owner!r}); derive owner/repo from "
                            "repo_key/repository, not from a Git API path")}
    return {"code": 400, "error_code": error_code, "reason": error_code,
            "message": ("invalid repository full name: owner and repo segments must be "
                        "non-empty and must not contain '/' "
                        f"(owner={owner!r}, repo={repo!r})")}


def _repo_404_breaker_open(ident: str) -> bool:
    if not ident:
        return False
    st = _repo_404_state.get(ident)
    return bool(st and st.get("open_until", 0.0) > time.monotonic())







def _capability_guard(owner: str, repo: str, user: dict, provider: str, capability: str,
                      capability_v2: str = "") -> None:
    check_session_capability(user, _repo_key_for(provider, owner, repo), capability)
    if capability_v2:
        from src.api.authz_pep_guard import guard_repo

        guard_repo(user, capability_v2, owner, repo)



def _is_agent_caller(user: dict | None) -> bool:
    return not has_capability(user, USER_SCOPE)


def _agent_write_error(code: str, message: str, **extra) -> HTTPException:
    detail = {"code": 403, "error_code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=403, detail=detail)


_CROSS_ISSUE_PARAM: Final[str] = "allow_cross_issue"
_CROSS_ISSUE_REQUIRED_ROLE: Final[str] = "same_repo_session_or_maintainer"
_CROSS_ISSUE_REQUIRED_ROLE_DESC: Final[str] = (
    "同仓会话 token（repo_key 与目标仓库一致，目标 Issue 在本仓存在）或维护者用户级凭据"
)


def _cross_issue_actionable(param: str = _CROSS_ISSUE_PARAM,
                            role: str = _CROSS_ISSUE_REQUIRED_ROLE,
                            next_step: str = "") -> dict:
    """Issue #7704：跨单校验失败的可操作字段（参数名 + 所需角色 + 下一步）。"""
    return {
        "param": param,
        "parameter": param,
        "required_role": role,
        "required": _CROSS_ISSUE_REQUIRED_ROLE_DESC,
        "next_step": next_step,
    }


def _agent_issue_state_denied(number) -> HTTPException:
    return _agent_write_error(
        "issue_state_denied",
        f"会话 token 不能通过 PATCH 改 Issue #{number} 的 state：关闭请走专用端点 "
        f"`grape git-repo issues close`；reopen 只能发起人工审批（state=reopen 返回 202 pending_approval）。",
        degradation=f"关闭用 `grape git-repo issues close --owner … --repo … --number {number}`；"
                    f"重开由该 Issue 归属人在 approve_url 确认，平台以用户凭据一次性代执行。")


_REOPEN_DATA_ERRORS = (ImportError, KeyError) + _DB_ERRORS


def _issue_owner_user_id(repo_key: str, number) -> str:
    """Issue 归属人（``issue.user_id``）；无台账行/读失败返回空串。"""
    try:
        from src.domains.runtime.public import read_one_any

        row = read_one_any("issue_owner_context_row", (repo_key, str(number)))
        return str((row[0] if row else "") or "").strip()
    except _REOPEN_DATA_ERRORS as e:
        # 归属读失败保持空串（后续仅 admin 可批），但必须留可诊断告警，避免静默降级。
        log.warning(f"reopen approval: issue owner lookup failed for {repo_key}#{number}: {e}")
        return ""


def _reopen_approve_url(request_id: str) -> str:
    """确认入口：平台 web base 存在时给绝对地址，否则给本服务的详情端点。"""
    base = ""
    try:
        from src.domains.mgmt.public import meta_value

        base = str(meta_value("web_base_url") or "").strip().rstrip("/")
    except (ImportError, AttributeError, TypeError, ValueError) as e:
        log.warning(f"reopen approval: web_base_url lookup failed for {request_id}: {e}")
    path = f"/api/git-repo/reopen-approvals/{request_id}"
    return f"{base}{path}" if base else path


def _request_reopen_approval(user: dict, provider: str, owner: str, repo: str,
                             number, state: str) -> dict:
    """为会话 token 的 reopen 请求登记人工审批单并产出 202 响应体。"""
    from src.kernel.issue_ident import native_issue_number

    repo_key = _repo_key_for(provider, owner, repo)
    rec = _approvals.request(
        repo_key, native_issue_number(number),
        requester_session_key=str(user.get("session_key") or ""),
        requester_user_id=str(user.get("id") or ""),
        owner_user_id=_issue_owner_user_id(repo_key, number),
        reason=f"agent state={state}")
    _issue_number = rec["issue_number"]
    if str(_issue_number).isdigit():
        _issue_number = int(_issue_number)
    return {
        "request_id": rec["request_id"],
        "status": "pending_approval",
        "approved": None,
        "reused": bool(rec.get("reused")),
        "repo_key": rec["repo_key"],
        "issue_number": _issue_number,
        "approve_url": _reopen_approve_url(rec["request_id"]),
        "expires_at": _approvals.expires_iso(rec),
        "message": ("Issue reopen 属治理动作：已登记人工审批，等待该 Issue 归属人（或 admin）"
                    "在 approve_url 确认；批准后平台以用户凭据一次性代执行，agent 不接触用户令牌。"),
    }


def _approval_or_admin(user: dict) -> bool:
    return (has_capability(user, USER_SCOPE)
            or bool(user.get("is_platform_admin"))
            or str(user.get("token_type") or "") == "admin")


def _require_reopen_approver(request: Request) -> dict:
    """确认入口只接受人（JWT / 用户级 API Key / 平台管理员）；会话 token 拒绝。"""
    from src.api.deps import _resolve_user_or_platform_admin

    user = _resolve_user_or_platform_admin(
        request, request.headers.get("authorization"))
    if not _approval_or_admin(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "human_approval_required",
            "message": "Issue reopen 审批需要 Issue 归属人或 admin 的用户级身份，会话 token 不能批准。"})
    return user


def _can_decide_reopen(rec: dict, user: dict) -> bool:
    if bool(user.get("is_platform_admin")) or str(user.get("token_type") or "") == "admin":
        return True
    uid = str(user.get("id") or "")
    owner = str(rec.get("owner_user_id") or "")
    if owner and uid == owner:
        return True
    try:
        from src.domains.mgmt.public import get_repo_admin_identity

        return get_repo_admin_identity(user, str(rec.get("repo_key") or "")) is not None
    except (ImportError, AttributeError, TypeError, ValueError) as e:
        log.warning(
            f"reopen approval: repo admin check failed for request={rec.get('request_id')} "
            f"repo={rec.get('repo_key')} user={user.get('id')}: {e}")
        return False


def _execute_issue_reopen(repo_key: str, number, user: dict) -> dict:
    """以批准人的用户凭据对目标 Issue 执行一次 reopen（admin 无用户凭据时回落到仓库身份）。"""
    from src.kernel.repo_key import parse_repo_key

    provider, owner, repo = parse_repo_key(repo_key)
    if not provider or not owner or not repo:
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "reopen_repo_key_invalid",
            "message": f"审批单 repo_key 无法解析：{repo_key!r}"})
    if has_capability(user, USER_SCOPE):
        token = _repo_token(owner, repo, user, provider)
    else:
        from src.domains.mgmt.public import get_repo_token_with_refresh

        token = get_repo_token_with_refresh(repo_key) or ""
    if not token:
        raise HTTPException(status_code=424, detail={
            "code": 424, "error_code": "CREDENTIAL_NOT_CONFIGURED",
            "message": "批准人未持有该仓库可用凭据，reopen 未能代执行；请人工用用户级凭据重开。"})
    payload = translate_inbound(provider, "issues", "update", {"state": "reopen"},
                                {"owner_repo": f"{owner}/{repo}"})
    if _pflag(provider, "ISSUE_UPDATE_OWNER_PATH"):
        payload.setdefault("repo", repo if _pflag(provider, "ISSUE_BODY_REPO_BARE")
                           else f"{owner}/{repo}")
        pre = _vcs_req(provider, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, provider),
                       token)
        title = str(pre.get("title") or "").strip() if isinstance(pre, dict) else ""
        if not title:
            raise HTTPException(status_code=502, detail={
                "code": 502, "error_code": "reopen_title_readback_failed",
                "message": f"reopen 前读取 Issue #{number} 标题失败，未执行上游写。"})
        payload["title"] = title
    return _vcs_req(provider, "PATCH", _issue_write_url(owner, repo, number, provider),
                    token, payload)


_AGENT_PR_UPDATABLE_FIELDS: Final[frozenset] = frozenset({"title", "body"})
_AGENT_PR_USER_ONLY_FIELDS: Final[frozenset] = frozenset({"labels", "state", "allow_cross_issue"})


# Issue #6633：reopen 人工审批确认入口。刻意不挂 _deny_takeover_mutations（其默认拒绝
# 非 USER_SCOPE 身份）——审批人本身可以是平台 admin，且该路由只接受人。独立 router
# 也不进对外 OpenAPI：确认入口由平台卡片/UI 承接，不在会话 token 的写契约面内。
reopen_approval_router = APIRouter(prefix="/api/git-repo", tags=["git-repo"])


@reopen_approval_router.get("/reopen-approvals/{request_id}")
def get_reopen_approval(request_id: str, user: dict = Depends(_require_reopen_approver)):
    rec = _approvals.get_request(request_id)
    if not rec:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "reopen_approval_not_found", "message": "审批请求不存在。"})
    if not _can_decide_reopen(rec, user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "reopen_approve_forbidden",
            "message": "只有该 Issue 归属人或 admin 可以查看/裁决该审批。"})
    out = dict(rec)
    out["approve_url"] = _reopen_approve_url(request_id)
    out["expires_at"] = _approvals.expires_iso(rec)
    return out


@reopen_approval_router.post("/reopen-approvals/{request_id}/approve")
def approve_reopen(request_id: str, user: dict = Depends(_require_reopen_approver)):
    rec = _approvals.get_request(request_id)
    if not rec:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "reopen_approval_not_found", "message": "审批请求不存在。"})
    if not _can_decide_reopen(rec, user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "reopen_approve_forbidden",
            "message": "只有该 Issue 归属人或 admin 可以批准该 reopen。"})
    try:
        decided = _approvals.decide(request_id, str(user.get("id") or ""), True)
    except _approvals.ReopenApprovalError as e:
        raise HTTPException(status_code=e.status, detail=e.detail())
    if decided.get("already_decided"):
        retryable = (
            decided.get("status") == _approvals.STATUS_APPROVED
            and decided.get("execution_result") == "failed"
            and _approvals.claim_execution_retry(request_id)
        )
        if not retryable:
            return {"request_id": request_id, "status": decided["status"],
                    "approved": decided.get("approved"), "execution_result": decided.get("execution_result") or "",
                    "already_decided": True,
                    "message": "该审批已裁决，一次性消费，不会重复执行。"}
    try:
        resp = _execute_issue_reopen(rec["repo_key"], rec["issue_number"], user)
        detail = str((resp or {}).get("state") or "") if isinstance(resp, dict) else ""
        _approvals.mark_execution(request_id, "succeeded", detail)
        return {"request_id": request_id, "status": "approved", "approved": True,
                "execution_result": "succeeded", "issue_state": detail}
    except HTTPException as e:
        _approvals.mark_execution(request_id, "failed", str(e.detail))
        raise
    except Exception as e:  # noqa: BLE001 - 代执行失败须留痕并转人工
        _approvals.mark_execution(request_id, "failed", str(e))
        raise HTTPException(status_code=502, detail={
            "code": 502, "error_code": "reopen_execution_failed",
            "message": f"审批通过但代执行 reopen 失败，已审计留痕；请人工用用户级凭据重开。{e}"})


@reopen_approval_router.post("/reopen-approvals/{request_id}/deny")
def deny_reopen(request_id: str, user: dict = Depends(_require_reopen_approver)):
    rec = _approvals.get_request(request_id)
    if not rec:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "reopen_approval_not_found", "message": "审批请求不存在。"})
    if not _can_decide_reopen(rec, user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "reopen_approve_forbidden",
            "message": "只有该 Issue 归属人或 admin 可以拒绝该 reopen。"})
    try:
        decided = _approvals.decide(request_id, str(user.get("id") or ""), False)
    except _approvals.ReopenApprovalError as e:
        raise HTTPException(status_code=e.status, detail=e.detail())
    return {"request_id": request_id, "status": decided["status"],
            "approved": bool(decided.get("approved")),
            "already_decided": bool(decided.get("already_decided")),
            "execution_result": decided.get("execution_result") or ""}


def _agent_pull_update_scope_note() -> str:
    _writable = "/".join(sorted(_AGENT_PR_UPDATABLE_FIELDS))
    _user_only = "/".join(sorted(_AGENT_PR_USER_ONLY_FIELDS))
    return (f"Session tokens (tk_) may update {_writable} on the pull request of their own "
            f"task only; {_user_only} are user-level and are rejected with "
            f"`{SESSION_TOKEN_SCOPE_DENIED}`.")


def _agent_pull_state_denied(number) -> HTTPException:
    _writable = "/".join(sorted(_AGENT_PR_UPDATABLE_FIELDS))
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"会话 token 不能通过 PATCH 改 PR #{number} 的 state：受限通道只允许 {_writable}。",
        reason=SESSION_TOKEN_SCOPE_DENIED,
        required_credential="user_level",
        next_step=(f"仅需改 PR #{number} 的 {_writable} 时去掉 state 字段重试；"
                   "关闭/重开 PR 请由维护者用用户级凭据"
                   "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。"))


def _agent_pull_cross_issue_denied(number) -> HTTPException:
    """Issue #6383/#7704：`pulls update` 通道不携带 allow_cross_issue；放行/解绑走专用通道。"""
    _next = (f"合并跨 Issue 关联的 PR #{number} 请用 `grape git-repo pulls merge --number {number} "
             f"--json '{{\"allow_cross_issue\":true}}'`（同仓会话且目标 Issue 在本仓存在即放行并回显审计）；"
             f"解除 PR #{number} 的无关 Issue 关联请用 `grape git-repo pulls issues unlink "
             f"--number {number} --issue_number <N>`；"
             f"仅需改 PR #{number} 的 title/body 时去掉 allow_cross_issue 后重试，"
             "确需用户级操作请由维护者用用户级凭据"
             "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。")
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"会话 token 不能携带 allow_cross_issue 改 PR #{number}：该字段是跨单写入的显式旁路，"
        f"只对用户级凭据开放；会话通道只能改本任务 PR 的 "
        f"{'/'.join(sorted(_AGENT_PR_UPDATABLE_FIELDS))}。",
        reason=SESSION_TOKEN_SCOPE_DENIED,
        required_credential="user_level",
        **_cross_issue_actionable(next_step=_next))


def _agent_pull_foreign_denied(number: int, task_issue: int) -> HTTPException:
    """Issue #6383/#7664：非本任务 PR 拒绝（任务归属校验，非 token 权限不足）。"""
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"PR #{number} 不属于本任务（Issue #{task_issue}）：非本任务 PR（任务归属校验拒绝，"
        f"非 token 权限不足），会话 token 只能更新本任务 PR 的 "
        f"{'/'.join(sorted(_AGENT_PR_UPDATABLE_FIELDS))}。",
        reason="pulls_update_foreign_pr",
        required_credential="user_level",
        next_step=(f"确认 PR #{number} 是否本任务产出（关联 Issue #{task_issue}、由本会话创建，"
                   f"或 head 分支为 feat/issue-{task_issue}）；更改其他 PR 请由维护者用用户级凭据"
                   "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。"))


def _agent_pull_update_denied(number: int, fields: "list[str]") -> HTTPException:
    _names = "/".join(fields)
    _writable = "/".join(sorted(_AGENT_PR_UPDATABLE_FIELDS))
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"会话 token 不能通过 PATCH 改 PR #{number} 的 {_names}：受限通道只允许 {_writable}。",
        reason=SESSION_TOKEN_SCOPE_DENIED,
        required_credential="user_level",
        next_step=(f"仅需改 PR #{number} 的 {_writable} 时去掉 {_names} 字段重试；"
                   f"其余字段请由维护者用用户级凭据"
                   f"（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。"))


def _agent_pull_denied_fields(body) -> "list[str]":
    _fields = set(body.model_dump(exclude_defaults=True))
    _allowed = _AGENT_PR_UPDATABLE_FIELDS | _AGENT_PR_USER_ONLY_FIELDS
    return sorted(_fields - _allowed)


def _is_session_owned_repo(user: dict, owner: str, repo: str) -> bool:
    from src.api import session_repo_scope as _scope
    from src.kernel.repo_key import same_repo_key

    _session = _scope.normalize_repo_key((user or {}).get("repo_key"))
    _target = _scope.normalize_repo_key(f"{owner}/{repo}")
    return bool(_session) and bool(_target) and same_repo_key(_session, _target)


def _agent_pull_ownership_unverifiable(number: int, task_issue: int) -> HTTPException:
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"无法核验 PR #{number} 是否属于本任务（Issue #{task_issue}）：上游 PR 详情暂不可用，"
        "会话 token 的 PR 元数据写按 fail-closed 拒绝。",
        reason="pr_ownership_unverifiable",
        required_credential="user_level",
        next_step=(f"上游恢复后重试；需立即更新时由维护者用用户级凭据"
                   f"（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行，"
                   f"或先让 PR #{number} 显式关联 Issue #{task_issue}。"))


def _agent_pull_ownership_no_task(number: int, context: dict | None = None) -> HTTPException:
    _recognized = list((context or {}).get("recognized") or [])
    _unrecognized = list((context or {}).get("unrecognized") or [])
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"无法确定 PR #{number} 所属任务：本会话没有可用于归属比对的 Issue 锚点"
        f"（已识别的上下文来源：{', '.join(_recognized) or '无'}；"
        f"未识别：{', '.join(_unrecognized) or '无'}），关联仓上的 "
        "PR 元数据写按 fail-closed 拒绝。",
        reason="pr_ownership_no_task_context",
        required_credential="user_level",
        next_step=("在对应的 Issue 会话内发起，或由维护者用用户级凭据"
                   "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行；"
                   "本会话仓的 PR 不受此限制。"),
        context={"recognized": _recognized, "unrecognized": _unrecognized})


def _agent_pull_foreign_denial(user: dict, provider: str, owner: str, repo: str,
                               number: int, pr_detail: dict | None, *,
                               ignore_session_write: bool = False) -> HTTPException | None:
    from src.domains.runtime.vcs.release_guard import resolve_session_write_context

    _session_repo = _is_session_owned_repo(user, owner, repo)
    _session_key = str((user or {}).get("session_key") or "")
    _ctx = resolve_session_write_context(
        user, provider=provider, repo_key=_repo_key_for(provider, owner, repo),
        pr_number=number)
    _anchor = _ctx.get("task_issue") or _ctx.get("injected_issue")
    if _session_repo and (_ctx.get("task_pr") == number
                          or _ctx.get("injected_pr") == number):
        return None
    if not ignore_session_write and _ctx.get("session_pr_write"):
        return None
    _origin = _pr_origin_task(provider, owner, repo, number)
    if _origin and _origin == _session_key:
        return None
    if _anchor and _anchor in _pr_explicit_issue_nums(pr_detail):
        return None
    if not _anchor:
        if _session_repo:
            return None
        log.warning(f"pulls update ownership unverifiable (no issue anchor, "
                    f"fail-closed deny): {owner}/{repo}#{number} "
                    f"context={_ctx.get('unrecognized')}")
        return _agent_pull_ownership_no_task(number, _ctx)
    if pr_detail is None:
        log.warning(f"pulls update ownership unverifiable (upstream detail unavailable, "
                    f"fail-closed deny): {owner}/{repo}#{number} task=#{_anchor}")
        return _agent_pull_ownership_unverifiable(number, _anchor)
    if (_anchor in _pr_carried_issue_nums(pr_detail)
            and _pr_own_issue_num(pr_detail) == _anchor):
        return None
    if _session_repo:
        _head = pr_detail.get("head") if isinstance(pr_detail, dict) else None
        if str((_head or {}).get("ref") or "").strip() == f"feat/issue-{_anchor}":
            return None
    return _agent_pull_foreign_denied(number, _anchor)


def _agent_pull_unlink_denied(number: int, task_issue: int | None = None,
                              param: str = "issue_number") -> HTTPException:
    """Issue #7704：会话 token 只能解除本任务 PR 上的无关 Issue 关联。"""
    _task = f"Issue #{task_issue}" if task_issue else "当前任务"
    _next = (f"先确认 PR #{number} 是否由 {_task} 产出（本会话建单台账 / 任务分支 "
             f"`feat/issue-<N>` / 显式关联 {_task}）；确认后可重试 "
             f"`grape git-repo pulls issues unlink --number {number} --issue_number <N>`；"
             "非本任务 PR 请由维护者用用户级凭据"
             "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。")
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"会话 token 不能解除 PR #{number} 的关联：该 PR 无法证明属于 {_task}，"
        "受控解绑只对本任务 PR 的无关 Issue 开放。",
        reason=SESSION_TOKEN_SCOPE_DENIED,
        required_credential="user_level",
        **_cross_issue_actionable(param=param, next_step=_next))


def _agent_pull_unlink_target_allowed(user: dict, provider: str, owner: str, repo: str,
                                      number: int, pr_detail: dict | None) -> tuple[bool, int | None]:
    """校验 PR 是否属于当前任务（受控解绑条件）；返回 (allowed, task_issue)。"""
    from src.domains.runtime.vcs.release_guard import (
        resolve_session_task_issue,
        resolve_session_write_context,
    )

    session_key = str((user or {}).get("session_key") or "")
    task_issue = resolve_session_task_issue(user)
    _own_repo = _is_session_owned_repo(user, owner, repo)
    if task_issue is None:
        try:
            _ctx = resolve_session_write_context(
                user, provider=provider, repo_key=_repo_key_for(provider, owner, repo),
                pr_number=number)
            task_issue = _issue_int(_ctx.get("task_issue") or _ctx.get("injected_issue"))
            if task_issue is None:
                if _own_repo and (_ctx.get("task_pr") == number
                                  or _ctx.get("injected_pr") == number):
                    return True, None
                return False, None
        except Exception as _e:  # noqa: BLE001 - 归属探测失败按不可证处理
            log.debug(f"pulls unlink context probe skipped: {_e}")
            return False, None
    _origin = _pr_origin_task(provider, owner, repo, number)
    if _origin and _origin == session_key:
        return True, task_issue
    if task_issue in _pr_explicit_issue_nums(pr_detail):
        return True, task_issue
    try:
        _ctx = resolve_session_write_context(
            user, provider=provider, repo_key=_repo_key_for(provider, owner, repo),
            pr_number=number)
        if _own_repo and (_ctx.get("task_pr") == number or _ctx.get("injected_pr") == number):
            return True, task_issue
    except Exception as _e:  # noqa: BLE001 - 归属探测失败继续看分支兜底
        log.debug(f"pulls unlink context probe skipped: {_e}")
    if _own_repo and isinstance(pr_detail, dict):
        _head = pr_detail.get("head") if isinstance(pr_detail.get("head"), dict) else None
        if str((_head or {}).get("ref") or "").strip() == f"feat/issue-{task_issue}":
            return True, task_issue
    return False, task_issue


def _agent_issue_body_append_only(current_body: str, new_body: str) -> None:
    _norm = lambda s: (s or "").replace("\r\n", "\n").rstrip()
    if not _norm(new_body).startswith(_norm(current_body)):
        raise _agent_write_error(
            "issue_body_append_only",
            "会话 token 只能追加 Issue 正文，不能改写或删除既有内容（防止覆盖用户原文）。"
            "需要重写正文时请人工或以用户级凭据执行。",
            degradation="把新增内容追加到正文尾部；重排/删改请人工执行。")


def _agent_self_merge_denied(number, *, pr_kind: str = "normal",
                             reason: str = "self_merge_denied",
                             base_ref: str = "", owner: str = "",
                             repo: str = "") -> HTTPException:
    _pr_kind = str(pr_kind or "normal")
    _reason = str(reason or "self_merge_denied")
    _repo = f"{owner}/{repo}" if owner and repo else ""
    _flow = {
        "mode": "independent_slot",
        "action": "independent_slot_merge",
        "pr_number": number,
        "repository": _repo,
        "target_branch": str(base_ref or ""),
        "pr_kind": _pr_kind,
        "reason": _reason,
        "steps": [
            "将合并动作交给同一 Issue 链路上未创建该 PR 的独立棒位任务（qa/sre 或维护者）",
            f"独立棒位任务核验 PR #{number} 的归属、目标分支与变更后执行 pulls merge",
            "维护者兜底：在仓库 PR 页面人工确认并合并",
        ],
    }
    return _agent_write_error(
        "agent_self_merge_denied",
        f"PR #{number} 由当前任务创建，同一任务不得合并自己产出的 PR（禁止自审自合）。"
        f"合并应由链上的独立棒位（qa/sre）或维护者执行。",
        pr_kind=_pr_kind,
        reason=_reason,
        allowed_fallback="independent_slot",
        fallback_flow=_flow,
        degradation="把合并动作交给独立棒位或维护者；本任务继续做实现/修复。")


def _pr_explicit_issue_nums(pr_detail) -> list[int]:
    _linked = pr_detail.get("issues") if isinstance(pr_detail, dict) else None
    if not isinstance(_linked, list):
        return []
    return [it["number"] for it in _linked
            if isinstance(it, dict) and isinstance(it.get("number"), int) and it["number"] > 0]


def _pr_carried_issue_nums(pr_detail) -> list[int]:
    """PR 结构化关联 Issue 号（issues / inner_issue_nums），不含 head 分支推断。"""
    _nums: list[int] = []
    if not isinstance(pr_detail, dict):
        return _nums
    _linked = pr_detail.get("issues")
    if isinstance(_linked, list):
        for _it in _linked:
            _raw = _it.get("number") if isinstance(_it, dict) else _it
            try:
                _n = int(str(_raw).strip())
            except (TypeError, ValueError):
                _n = 0
            if _n > 0:
                _nums.append(_n)
    from src.domains.runtime.vcs.issue_ref_filter import parse_inner_issue_nums
    _nums.extend(parse_inner_issue_nums(pr_detail.get("inner_issue_nums")))
    return list(dict.fromkeys(_nums))


def _pr_linked_issue_nums(pr_detail) -> list[int]:
    _nums: list[int] = []
    if isinstance(pr_detail, dict):
        _linked = pr_detail.get("issues")
        if isinstance(_linked, list):
            for _it in _linked:
                _n = _it.get("number") if isinstance(_it, dict) else None
                if isinstance(_n, int) and _n > 0:
                    _nums.append(_n)
        if not _nums:
            from src.domains.runtime.vcs.issue_ref_filter import extract_related_issue_nums
            _nums = extract_related_issue_nums(
                str(pr_detail.get("body") or pr_detail.get("description") or ""))
    return list(dict.fromkeys(_nums))


def _dispatch_base_snapshot(repo_key: str, pr_detail) -> str:
    try:
        import json as _json
        from src.domains.runtime import public as _rt_public
        from src.kernel.issue_ident import issue_id_candidates
        from src.kernel.sha_snapshot import (
            target_base_ref_from_payload, target_base_sha_from_payload,
        )
        _issue_nums = _pr_linked_issue_nums(pr_detail)
        if not _issue_nums and isinstance(pr_detail, dict):
            _n = pr_detail.get("number")
            if isinstance(_n, int) and _n > 0:
                _issue_nums = [_n]
        for _num in _issue_nums:
            for _ident in issue_id_candidates(_num):
                if not _ident:
                    continue
                _rows = _rt_public.query_events_any(
                    "seq, payload",
                    where="repo_key=? AND issue_id=? AND event_type=?",
                    params=(repo_key, _ident, "a2a_event"),
                    order_by="seq DESC", limit=10)
                for _seq, _raw in _rows or []:
                    _payload = _raw if isinstance(_raw, dict) else _json.loads(
                        _raw or "{}")
                    if not isinstance(_payload, dict):
                        continue
                    _sha = target_base_sha_from_payload(_payload)
                    if _sha:
                        log.info(f"dispatch base snapshot from ledger "
                                 f"repo={repo_key} seq={_seq} "
                                 f"sha={_sha[:12]} ref="
                                 f"{target_base_ref_from_payload(_payload) or '-'}")
                        return _sha
    except Exception as _e:
        log.debug(f"dispatch base snapshot lookup failed repo={repo_key}: {_e}")
    return ""


def _pr_origin_task(provider: str, owner: str, repo: str, number) -> str:
    try:
        from src.kernel.outbound_ledger import origin_task_of
        return origin_task_of(provider, _repo_key_for(provider, owner, repo),
                              "pr", str(number))
    except Exception as _e:
        log.warning(f"merge self-merge check skipped (ledger lookup failed): {_e}")
        return ""


_PR_KIND_NORMAL = "normal"
_PR_KIND_BACKFILL = "backfill"
_PR_KIND_MERGE_GATE_SOURCE = "merge_gate_source"
_ARTICLE_SRE_SKILL = "article-sre"
_BACKFILL_MERGE_WHITELIST_ENV = "GRAPE_BACKFILL_MERGE_WHITELIST"
_BACKFILL_MERGE_ALLOWED = "pr_merge_backfill_allowed"
_BACKFILL_MERGE_DENIED = "pr_merge_backfill_denied"


def _task_pr_kind_context(session_key: str) -> tuple[str, str]:
    if not session_key:
        return "", ""
    try:
        from src.domains.runtime.public import read_one_any
        _row = read_one_any("task_brief_row", (str(session_key),))
    except Exception as _e:
        log.warning(f"pr_kind task context lookup failed task={session_key}: {_e}")
        return "", ""
    if not _row:
        return "", ""
    if isinstance(_row, dict):
        return str(_row.get("agent_type") or ""), str(_row.get("skill") or "")
    _agent_type = str(_row[1] or "") if len(_row) > 1 else ""
    _skill = str(_row[2] or "") if len(_row) > 2 else ""
    return _agent_type, _skill


def _is_article_sre_identity(user: dict | None) -> bool:
    _sk = str((user or {}).get("session_key") or "").strip()
    if not _sk:
        return False
    _token_agent = str((user or {}).get("agent_type") or "").strip().lower()
    if _token_agent and _token_agent != "sre":
        return False
    _row_agent, _skill = _task_pr_kind_context(_sk)
    _agent = (_row_agent or _token_agent).strip().lower()
    if _agent != "sre":
        return False
    return _skill.strip().lower() == _ARTICLE_SRE_SKILL


def _merge_gate_source_of(provider: str, owner: str, repo: str,
                          session_key: str, base_ref: str) -> bool:
    if not session_key or not base_ref:
        return False
    try:
        from src.kernel.outbound_ledger import merge_gate_source_of
        return merge_gate_source_of(
            provider, _repo_key_for(provider, owner, repo),
            str(session_key), str(base_ref))
    except Exception as _e:
        log.warning(f"merge_gate_source ledger lookup failed: {_e}")
        return False


def _server_pr_kind(user: dict | None, *, provider: str = "",
                    owner: str = "", repo: str = "", base_ref: str = "") -> str:
    if not _is_article_sre_identity(user):
        return _PR_KIND_NORMAL
    _sk = str((user or {}).get("session_key") or "").strip()
    if not (provider and owner and repo and base_ref):
        return _PR_KIND_NORMAL
    if _merge_gate_source_of(provider, owner, repo, _sk, base_ref):
        return _PR_KIND_BACKFILL
    return _PR_KIND_NORMAL


def _pr_kind_of(provider: str, owner: str, repo: str, number) -> str:
    try:
        from src.kernel.outbound_ledger import pr_kind_of
        return str(pr_kind_of(
            provider, _repo_key_for(provider, owner, repo), "pr", str(number)) or ""
        ).strip().lower()
    except Exception as _e:
        log.warning(f"pr_kind ledger lookup failed (fail-closed): {_e}")
        return _PR_KIND_NORMAL


def _backfill_merge_rules() -> list[tuple[list[str], list[str]]]:
    _raw = os.getenv(_BACKFILL_MERGE_WHITELIST_ENV, "")
    _rules: list[tuple[list[str], list[str]]] = []
    for _part in re.split(r"[;\n]", _raw):
        _part = _part.strip()
        if not _part or ":" not in _part:
            continue
        _branches, _files = _part.split(":", 1)
        _bl = [b.strip() for b in _branches.split(",") if b.strip()]
        _fl = [f.strip() for f in _files.split(",") if f.strip()]
        if _bl and _fl:
            _rules.append((_bl, _fl))
    return _rules


def _backfill_base_ref(pr_detail) -> str:
    _base = pr_detail.get("base") if isinstance(pr_detail, dict) else None
    if not isinstance(_base, dict):
        return ""
    return str(_base.get("ref") or "").strip()


def _backfill_file_pattern(filename: str, patterns: list[str]) -> str:
    for _pat in patterns:
        _target = filename if "/" in _pat else os.path.basename(filename)
        if fnmatch.fnmatchcase(_target, _pat):
            return _pat
    return ""


def _backfill_item_paths(item: dict) -> list[str]:
    _new = str((item or {}).get("filename") or "").strip()
    _old = str((item or {}).get("previous_filename")
               or (item or {}).get("old_path")
               or (item or {}).get("old_filename") or "").strip()
    _paths: list[str] = []
    for _p in (_new, _old):
        if _p and _p not in _paths:
            _paths.append(_p)
    return _paths


def _record_backfill_merge_audit(p: str, owner: str, repo: str, number: int,
                                 session_key: str, kind: str, user: dict | None, *,
                                 base_ref: str = "", whitelist_hit: list[str] | None = None,
                                 reason: str = "") -> str:
    _repo_key = f"{owner}/{repo}"
    _ledger_repo_key = _repo_key_for(p, owner, repo)
    _hits = list(whitelist_hit or [])
    _rid = ""
    try:
        from src.kernel.config import request_id_var
        _rid = str(request_id_var.get() or "")
    except Exception:
        _rid = ""
    if _rid == "-":
        _rid = ""
    try:
        from src.kernel.outbound_ledger import record_outbound
        record_outbound(p, _ledger_repo_key, kind, str(number),
                        issue_number=str(number),
                        actor_identity=str((user or {}).get("id") or ""),
                        origin_channel="api",
                        origin_task=str(session_key or ""))
    except Exception as _e:
        log.warning(f"outbound_ledger record ({kind}) failed: {_e}")
    try:
        from src.api.merge_gate import record_gate_log
        record_gate_log(_repo_key, number, "backfill_merge",
                        "allowed" if kind == _BACKFILL_MERGE_ALLOWED else "denied",
                        {"task": str(session_key or ""), "base_ref": base_ref,
                         "whitelist_hit": _hits, "reason": reason, "request_id": _rid})
    except Exception as _e:
        log.warning(f"backfill merge gate log failed {_repo_key}#{number}: {_e}")
    log.info(f"backfill merge {'allowed' if kind == _BACKFILL_MERGE_ALLOWED else 'denied'} "
             f"provider={p} repo={_repo_key} pr={number} base={base_ref or '-'} "
             f"task={session_key} hit={','.join(_hits) or '-'} "
             f"reason={reason or '-'} request_id={_rid or '-'}")
    _ref = f"{kind}:{p}:{_repo_key}:{number}"
    return f"{_ref}:{_rid}" if _rid else _ref


def _evaluate_backfill_merge(owner: str, repo: str, number: int, pr_detail,
                             token: str, p: str, session_key: str,
                             user: dict | None) -> dict:
    _pr_kind = _pr_kind_of(p, owner, repo, number)
    _base_ref = _backfill_base_ref(pr_detail)
    if _pr_kind != _PR_KIND_BACKFILL:
        _reason = "not_merge_gate_source"
        _audit_ref = _record_backfill_merge_audit(
            p, owner, repo, number, session_key, _BACKFILL_MERGE_DENIED, user,
            base_ref=_base_ref, whitelist_hit=[], reason=_reason)
        return {"allowed": False, "whitelist_hit": [], "base_ref": _base_ref,
                "audit_ref": _audit_ref, "reason": _reason,
                "pr_kind": _pr_kind or _PR_KIND_NORMAL, "source": "",
                "allowed_fallback": "independent_slot"}
    _rules = _backfill_merge_rules()
    if not _rules:
        _reason = "whitelist_unconfigured"
        _audit_ref = _record_backfill_merge_audit(
            p, owner, repo, number, session_key, _BACKFILL_MERGE_DENIED, user,
            base_ref=_base_ref, whitelist_hit=[], reason=_reason)
        return {"allowed": False, "whitelist_hit": [], "base_ref": _base_ref,
                "audit_ref": _audit_ref, "reason": _reason,
                "pr_kind": _PR_KIND_BACKFILL, "source": "",
                "allowed_fallback": "independent_slot"}
    _hit: list[str] = []
    _file_patterns: list[str] = []
    for _branches, _files in _rules:
        for _bpat in _branches:
            if not fnmatch.fnmatchcase(_base_ref, _bpat):
                continue
            if _bpat not in _hit:
                _hit.append(_bpat)
            for _fpat in _files:
                if _fpat not in _file_patterns:
                    _file_patterns.append(_fpat)
    _reason = ""
    if not _file_patterns:
        _reason = "base_not_whitelisted"
    else:
        _files: list = []
        _complete = False
        try:
            _files, _hint, _complete = _pull_files_fetch_all(owner, repo, number, p, token)
        except Exception as _e:
            log.warning(f"backfill merge changed files fetch failed "
                        f"{owner}/{repo}#{number}: {_e}")
        if not _complete:
            _reason = "changed_files_unknown"
        elif not _files:
            _reason = "no_changed_files"
        else:
            for _item in _files:
                _paths = _backfill_item_paths(_item)
                if not _paths:
                    _reason = "changed_file_unidentified"
                    break
                for _path in _paths:
                    _fpat = _backfill_file_pattern(_path, _file_patterns)
                    if not _fpat:
                        _reason = f"file_not_whitelisted:{_path}"
                        break
                    if _fpat not in _hit:
                        _hit.append(_fpat)
                if _reason:
                    break
    _allowed = not _reason
    _audit_ref = ""
    if not _allowed:
        _audit_ref = _record_backfill_merge_audit(
            p, owner, repo, number, session_key, _BACKFILL_MERGE_DENIED, user,
            base_ref=_base_ref, whitelist_hit=_hit, reason=_reason)
    return {"allowed": _allowed, "whitelist_hit": _hit, "base_ref": _base_ref,
            "audit_ref": _audit_ref, "reason": _reason, "pr_kind": _PR_KIND_BACKFILL,
            "source": "whitelist" if _allowed else "",
            "allowed_fallback": "independent_slot"}


def _bot_fallback_enabled() -> bool:
    return str(os.getenv("GRAPE_PLATFORM_BOT_FALLBACK", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _is_delegated_agent_caller(user: dict | None) -> bool:
    if not _is_agent_caller(user or {}):
        return False
    if is_takeover_session(user or {}):
        return False
    return str((user or {}).get("agent_type") or "") != "chat"


def _guard_delegated_write_identity(token, user: dict, *, owner: str, repo: str,
                                    provider: str, fields: "list[str]") -> None:
    if not _is_delegated_agent_caller(user):
        return
    if getattr(token, "source", "") != "user":
        return
    _rk = _repo_key_for(provider, owner, repo)
    _sk = str((user or {}).get("session_key") or "")
    log.warning(f"delegated_write.identity_mismatch repo={_rk} "
                f"fields={','.join(fields)} session={_sk}")
    try:
        from src.domains.mgmt import public as _mgmt_public
        _mgmt_public.log_audit(
            "git_repo_delegated_identity_mismatch",
            user_id=(user or {}).get("id") or 0,
            operator_id=(user or {}).get("id") or 0,
            detail={"repo_key": _rk, "provider": provider, "fields": list(fields),
                    "credential_source": "user", "session_key": _sk})
    except Exception as e:
        log.warning(f"delegated_write identity audit failed: {e}")
    raise _agent_write_error(
        "DELEGATED_IDENTITY_MISMATCH",
        "代执行写回（标签/负责人）必须使用绑定的机器人身份；"
        "本次解析到成员个人凭据，已拒绝写回。",
        required_credential="bot",
        next_step="检查该仓库 bot 凭据（仓库 bot 行 / 全局 bot）的配置与有效期后重试；"
                  "不要以成员账号代执行写回。")


def _delegated_write_token(user: dict, owner: str, repo: str, provider: str,
                           fields: "list[str]") -> str:
    token = _repo_token(owner, repo, user, provider,
                        identity="bot" if fields else "")
    if fields:
        _guard_delegated_write_identity(token, user, owner=owner, repo=repo,
                                        provider=provider, fields=fields)
    return token


def _audit_bot_credential(user: dict, repo_key: str, provider: str) -> None:
    try:
        from src.domains.mgmt import public as _mgmt_public
        _sk = str(user.get("session_key") or "")
        _mgmt_public.log_audit(
            "git_repo_bot_credential_used",
            user_id=user.get("id") or 0,
            operator_id=user.get("id") or 0,
            detail={"repo_key": repo_key, "provider": provider,
                    "session_key": _sk,
                    "task_id": _sk.split(":", 1)[-1] if ":" in _sk else "",
                    "agent_type": user.get("agent_type") or "",
                    "credential_source": "bot"})
    except Exception as e:
        log.warning("git-repo bot credential audit failed: %s", e)

def _repo_bot_credential_stage(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.domains.mgmt.repo_bot_status import is_invalid as _is_invalid
        if _is_invalid(repo_key):
            return "expired"
    except Exception as e:
        log.debug(f"git-repo credential stage probe (invalid) failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.db import get_repo_credential_meta as _meta
        _row = _meta(repo_key, "bot")
        if _row and _row.get("undecryptable"):
            return "undecryptable"
    except Exception as e:
        log.debug(f"git-repo credential stage probe (decrypt) failed ({repo_key}): {e}")
    return ""


def _classify_credential_failure(provider: str, repo_key: str, source: str,
                                 resolve_errors: list) -> dict:
    from src.domains.runtime.vcs.token_error import platform_display_name
    _prov = platform_display_name(provider) or provider
    if resolve_errors:
        _err = resolve_errors[0]
        return {
            "code": 502,
            "error_code": "CREDENTIAL_RESOLVE_FAILED",
            "provider": provider,
            "repo_key": repo_key,
            "stage": "resolve_failed",
            "retryable": True,
            "hint": f"{_prov} 仓库 token 解析链路异常（{type(_err).__name__}）",
            "action": (f"服务端故障：按 provider + repo_key（{repo_key}）聚合告警后重试；"
                       f"确认 {_prov} 凭据链路恢复后再执行"),
            "message": f"{provider} 仓库 token 解析失败（{type(_err).__name__}）",
        }
    _stage = _repo_bot_credential_stage(repo_key)
    if _stage:
        _why = ("仓库 bot 凭据已过期" if _stage == "expired"
                else "凭据密文不可解（密钥变更或密文损坏）")
        return {
            "code": 401,
            "error_code": "CREDENTIAL_EXPIRED",
            "provider": provider,
            "repo_key": repo_key,
            "stage": _stage,
            "retryable": False,
            "hint": f"{_prov} {_why}",
            "action": (f"重新绑定仓库 bot token：PUT /api/admin/repo-platforms/{provider}/bot；"
                       f"或重走 OAuth 绑定刷新凭据"),
            "message": f"{provider} 该仓库凭据已失效（{_stage}）",
        }
    return {
        "code": 424,
        "error_code": "CREDENTIAL_NOT_CONFIGURED",
        "provider": provider,
        "repo_key": repo_key,
        "credential_source": source,
        "stage": "not_configured",
        "retryable": False,
        "hint": f"{_prov} 该仓库无可用凭据（无仓库 bot，全局 bot 来源链结论={source}）",
        "action": (f"请在管理面配置仓库 bot：PUT /api/admin/repo-platforms/{provider}/bot，"
                   f"或写 meta global_bot_{provider}_token"),
        "message": (f"{provider} 该仓库无可用凭据（无仓库 bot；路径 A 全局 bot 来源链"
                    f"「平台行 → meta → 种子文件」结论={source}）；"
                    f"请在管理面配置 PUT /api/admin/repo-platforms/{provider}/bot "
                    f"或写 meta global_bot_{provider}_token"),
    }


def _repo_token_identity(provider: str, owner: str, repo: str) -> "tuple[str, str, str]":
    _owner = _strip_owner_prefix(provider, owner)
    from src.kernel.repo_key import validate_owner_repo
    _structure_err = validate_owner_repo(_owner, repo, (), provider=provider)
    if _structure_err:
        log.warning(f"repo_identity.reject_outbound {_structure_err} provider={provider} "
                    f"owner={_owner!r} repo={repo!r} stage=structure")
        raise HTTPException(status_code=400,
                            detail=_repo_identity_error_detail(_structure_err, _owner, repo,
                                                               provider))
    _bot_records = _bot_account_usernames(provider, _owner)
    _owner_id, _owns_repo = (_owner_guard_facts(provider, _owner, repo) if _bot_records
                             else ("", None))
    _ident_err = validate_owner_repo(_owner, repo, _bot_records, provider=provider,
                                     owner_id=_owner_id, owner_owns_repo=_owns_repo)
    if _ident_err:
        log.warning(f"repo_identity.reject_outbound {_ident_err} provider={provider} "
                    f"owner={_owner!r} repo={repo!r} owner_id={_owner_id!r} "
                    f"owns_repo={_owns_repo!r}")
        raise HTTPException(status_code=400,
                            detail=_repo_identity_error_detail(_ident_err, _owner, repo,
                                                               provider))
    _ident = f"{provider}:{_owner}/{repo}"
    if _repo_404_breaker_open(_ident):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND_CIRCUIT_OPEN",
            "reason": "REPO_NOT_FOUND_CIRCUIT_OPEN",
            "message": (f"repository {_ident} repeatedly returned 'Project not found'; "
                        "short circuit is open, retry later")})
    rk = _repo_key_for(provider, _owner, repo)
    return _owner, _ident, rk


def _repo_credential_unavailable_exc(provider: str, repo_key: str,
                                     resolve_errors: list) -> HTTPException:
    if resolve_errors:
        _err = resolve_errors[0]
        log.warning(f"git-repo token resolve failed ({repo_key}, provider={provider}): "
                    f"{type(_err).__name__}: {_err}")
        _detail = _classify_credential_failure(provider, repo_key, "", resolve_errors)
        return HTTPException(status_code=_detail["code"], detail=_detail)
    _source = "none"
    try:
        from src.domains.mgmt.public import global_bot_token_source as _gb_source
        _source = _gb_source(provider) or "none"
    except Exception as _e:
        log.debug(f"git-repo credential source probe failed ({repo_key}): {_e}")
    _detail = _classify_credential_failure(provider, repo_key, _source, [])
    return HTTPException(status_code=_detail["code"], detail=_detail)


def _repo_token(owner: str, repo: str, user: dict, provider: str = "",
                *, identity: str = "") -> str:
    if not _is_supported_provider(provider):
        raise ValueError(f"Git provider 未支持: {provider}")
    _, _ident, rk = _repo_token_identity(provider, owner, repo)
    mod = _provider_module(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    auth_type = str(user.get("auth_type") or "")
    session_kind = str(user.get("session_kind") or "")
    if (not has_capability(user, USER_SCOPE)
            and auth_type not in (SESSION_TOKEN, TAKEOVER)
            and session_kind not in ("worker", TAKEOVER)):
        _type_msg = "Git 仓库接口仅支持会话级临时 token（agent 专用）"
        _type_detail = {
            "code": 403,
            "message": _type_msg,
            "error_code": CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value,
        }
        _type_detail.update(auth_failure_fields(
            403, _type_msg, layer=CredentialFailureLayer.VCS_PROXY.value))
        raise HTTPException(status_code=403, detail=_type_detail)
    if is_takeover_session(user):
        tk_repo = str(user.get("repo_key") or "")
        from src.kernel.repo_key import same_repo_key as _same_rk
        if tk_repo and not _same_rk(tk_repo, rk):
            _mismatch_msg = f"该接管 token 仅限其任务仓库（{tk_repo}），不能操作 {rk}"
            _mismatch_detail = {"code": 403, "message": _mismatch_msg}
            _mismatch_detail.update(auth_failure_fields(
                403, _mismatch_msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
            raise HTTPException(status_code=403, detail=_mismatch_detail)
        try:
            _sess = _tk_session_status(str(user.get("session_key") or "").replace("takeover:", ""))
            if _sess != "active":
                _ended_msg = "接管会话已结束，仓库操作被拒绝"
                _ended_detail = {"code": 403, "message": _ended_msg}
                _ended_detail.update(auth_failure_fields(
                    403, _ended_msg, layer=CredentialFailureLayer.TOKEN_RESOLVE.value))
                raise HTTPException(status_code=403, detail=_ended_detail)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=503, detail={"code": 503, "message": f"接管会话校验失败：{e}"})

    if auth_type_of(user) == SESSION_TOKEN:
        check_session_repo_scope(user, rk)

    _require_bot = str(identity or "").strip().lower() == "bot"
    if (not _require_bot and not has_capability(user, USER_SCOPE)
            and not is_takeover_session(user)
            and user.get("agent_type") != "chat"):
        try:
            from src.kernel.token_resolver import global_bot_identity_required
            _require_bot = bool(global_bot_identity_required(rk))
        except Exception as e:
            _require_bot = True
            log.warning(f"git_repo_api: global bot identity probe failed repo={rk}: {type(e).__name__}: {e}")
    _resolve_errors = []

    def _bot():
        try:
            from src.kernel.token_service import get_bot_identity_token
            _t = get_bot_identity_token(rk) or ""
            if _t:
                return _t
        except Exception as _e:
            _resolve_errors.append(_e)
            log.debug(f"git-repo bot identity token failed ({rk}): {_e}")
        if _require_bot:
            return ""
        try:
            return mod.bot_token(rk) or ""
        except Exception as _e:
            _resolve_errors.append(_e)
            return ""

    def _user():
        try:
            uid = user.get("id") or 0
            username = user.get("username") or ""
            if not username and has_user_id(uid):
                from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
                username = (get_grape_account_by_id(uid) or {}).get("username", "")
            return mod.user_token(username, uid) or ""
        except Exception as _e:
            _resolve_errors.append(_e)
            return ""

    if has_capability(user, USER_SCOPE):
        # 安全门 A：用户级身份（grape_ API Key / Web JWT）先做平台级仓库归属校验——
        # managed_repos 不含目标仓即 403 repo_scope（未到达上游）；tk_/tko_ 不走本分支。
        from src.api.deps import user_manages_repo
        if not user_manages_repo(str(user.get("id") or ""), rk):
            _noown_msg = (f"仓库 {repo_key_label(rk)} 不在你的托管/成员列表，"
                          "用户级凭据不能操作他人仓库")
            _noown_detail = {"code": 403, "error_code": "repo_scope_denied",
                             "message": _noown_msg}
            _noown_detail.update(auth_failure_fields(
                403, _noown_msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
            raise HTTPException(status_code=403, detail=_noown_detail)
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident, "user")
        # 归属校验已在分支入口放行：API Key 本人 token 缺失时回退仓库 bot，
        # 回退只发生在用户自己托管的仓上，并留审计 provenance=bot + repo_key。
        if is_api_key(user):
            tok = _bot()
            if tok:
                _audit_bot_credential(user, rk, provider)
                return _IdentToken(tok, _ident, "user")
        raise HTTPException(status_code=424, detail={
            "code": 424, "error_code": "CREDENTIAL_NOT_CONFIGURED",
            "message": f"用户未配置可用的 {provider} token，无法以本人身份执行该仓库操作"})

    if is_takeover_session(user):
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident, "user")
        raise HTTPException(status_code=424, detail={
            "code": 424, "error_code": "TAKEOVER_USER_TOKEN_REQUIRED",
            "message": "接管会话需要用户本人配置 GitCode token；已禁用 bot PAT 回落"})

    if user.get("agent_type") == "chat":
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident, "user")
        if not _bot_fallback_enabled():
            raise HTTPException(status_code=424, detail={
                "code": 424, "error_code": "PLATFORM_BOT_FALLBACK_DISABLED",
                "message": "平台已关闭 bot PAT 回落；请为用户配置 GitCode token"})
        tok = _bot()
        if tok:
            _audit_bot_credential(user, rk, provider)
            return _IdentToken(tok, _ident, "bot")
    else:
        tok = _bot()
        if tok:
            _audit_bot_credential(user, rk, provider)
            return _IdentToken(tok, _ident, "bot")
        if _require_bot:
            raise _repo_credential_unavailable_exc(provider, rk, _resolve_errors)
        if not _bot_fallback_enabled():
            raise HTTPException(status_code=424, detail={
                "code": 424, "error_code": "PLATFORM_BOT_FALLBACK_DISABLED",
                "message": "平台已关闭 bot PAT 回落；平台自有任务需要显式服务凭据"})
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident, "user")
    raise _repo_credential_unavailable_exc(provider, rk, _resolve_errors)




def _repo_path_hooks(p: str) -> "tuple[Any, str]":
    mod = _provider_module(p)
    if mod is not None and callable(getattr(mod, "tree_url", None)):
        return mod, str(getattr(mod, "API_BASE", "") or "")
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(p)
    except Exception:
        card = None
    if card is not None and str(getattr(card, "dialect", "") or "") == "gitlab":
        from src.domains.runtime.vcs.providers import gitlab as _gl_mod
        return _gl_mod, str(getattr(card, "api_base", "") or "")
    return None, ""


_HOOKS_TREE_MAX_PAGES = 50


def _hooks_paged(hooks, url_fn, p: str, token: str, *args) -> Any:
    per_page = int(getattr(hooks, "_PER_PAGE", 100) or 100)
    _norm = getattr(hooks, "normalize_tree", None)
    out: list = []
    page = 1
    truncated = True
    while page <= _HOOKS_TREE_MAX_PAGES:
        batch = _vcs_req(p, "GET", url_fn(*args, page=page, per_page=per_page), token)
        if not isinstance(batch, list):
            return batch
        out.extend(_norm(batch) if callable(_norm) else batch)
        if len(batch) < per_page:
            truncated = False
            break
        page += 1
    if truncated:
        log.warning(f"hooks/tree listing truncated at {_HOOKS_TREE_MAX_PAGES} pages "
                    f"({len(out)} entries, per_page={per_page})")
    return out


def _issue_write_url(owner: str, repo: str, number, p: str) -> str:
    if _pflag(p, "ISSUE_UPDATE_OWNER_PATH"):
        mod = _provider_module(p)
        if mod is None:
            raise ValueError(f"Git provider 未支持: {p}")
        import urllib.parse
        _o = urllib.parse.quote(_strip_owner_prefix(p, owner), safe="")
        if number is None or str(number) == "":
            return f"{mod.API_BASE}/repos/{_o}/issues"
        return f"{mod.API_BASE}/repos/{_o}/issues/{number}"
    if number is None or str(number) == "":
        return _vcs_url(owner, repo, "/issues", None, p)
    return _vcs_url(owner, repo, f"/issues/{number}", None, p)














_MILESTONE_WRITE_ACTION_HINT = (
    "里程碑写（创建 / 更新里程碑）需要仓库维护者级权限：请仓库维护者在仓库设置中"
    "授予后重试；当前身份一次失败即应转人工，重试或更换 token 均无效"
)

_WRITE_UPGRADE_PATH = (
    "改用用户级凭据：设置 GRAPE_CLI_MODE=USER 且配置 GRAPE_API_TOKEN（用户级 grape_ API Key，"
    "凭据本人需具备仓库维护者权限），或使用 Web 登录 JWT；会话 token (tk_) 走服务端机器人凭据，"
    "机器人无该写权限。"
)
_WRITE_TOKEN_INVALID_HINTS = ("token expired", "token is expired", "expired token",
                              "invalid token", "token not exist", "token invalid")






_WRITE_403_UPGRADABLE_CODES = frozenset({
    "TOKEN_PERMISSION_INSUFFICIENT",
    "REPO_WRITE_PERMISSION_REQUIRED",
    "CREDENTIAL_TYPE_UNSUPPORTED",
})


def _structured_write_403(exc: HTTPException, capability: str, auth_type: str,
                          action_hint: str) -> HTTPException:
    if exc.status_code != 403 or not isinstance(exc.detail, dict):
        return exc
    detail = dict(exc.detail)
    message = str(detail.get("message") or "")
    text = message.lower()
    if any(hint in text for hint in _WRITE_TOKEN_INVALID_HINTS):
        return exc
    if detail.get("error_code", "TOKEN_PERMISSION_INSUFFICIENT") in _WRITE_403_UPGRADABLE_CODES:
        error_code = _labels_write_403_error_code(message)
        detail["error_code"] = error_code
        if error_code == "REPO_WRITE_PERMISSION_REQUIRED" and action_hint \
                and action_hint not in message:
            detail["message"] = f"{message}；{action_hint}"
    if detail.get("error_code") not in _WRITE_403_UPGRADABLE_CODES:
        return exc
    detail["required_permission"] = capability
    detail["upgrade_path"] = _WRITE_UPGRADE_PATH
    detail["auth_type"] = auth_type or ""
    return HTTPException(status_code=exc.status_code, detail=detail)


def _vcs_req(provider: str, method: str, url: str, token: str, body: dict | None = None):
    """按 provider 注册表分发原生 API 调用（新增 provider=加模块）。

    Issue #549/#558：上游 Git 平台返回 >=400 时透传真实状态码与完整 message
    （404 → 404，403 → 403…，不截断），502 仅保留给代理自身故障（连接失败/超时/非上游异常）。

    Issue #3759：上游失败日志按「仓库 + 资源 + 错误码」窗口聚合（默认 60s）。孤儿仓库卡
    （上游已删）此前每小时打 76 条同样 404 WARNING，每条带完整响应体，永不收敛；现在
    窗口内只留首条完整响应 + 计数，并在 message 里写明处置建议。永久失败（4xx 除 429）
    由 `issue_poll_breaker` 在仓储读路径上落仓库级熔断台账，本函数只负责分类与降噪，
    不改对外 HTTP 状态码语义（#549/#558 契约保持）。
    """
    try:
        _mod = _provider_module(provider)
        if _mod is None:
            raise ValueError(f"Git provider 未支持: {provider}")
        return _mod.request(method, url, token, body)
    except HTTPException:
        raise
    except UpstreamAPIError as e:
        # Issue #4343 / PR #2245 C2：读路径 404 属「资源不存在」而非运行故障，但降噪
        # 不能降成零留痕——负缓存只收口 issue 单条读路径，get_repo_info / branches /
        # tree / contents / labels / milestones 仍需要可归因记录。统一走
        # _log_upstream_failure 的「provider+资源+错误码」窗口聚合：窗口内首条完整
        # WARNING（含 permanent/hint），后续折叠为 debug 计数。
        _log_upstream_failure(method, provider, url, e.status_code, str(e))
        # Issue #4087：只对「Project not found」这类身份错位 404 记熔断，ref/文件级 404 不误伤。
        # 归属取自本次 token 携带的 ident（显式传递，不读进程内 ContextVar）。
        if e.status_code == 404 and "project not found" in (e.message or "").lower():
            _repo_404_note(_ident_of(token), url)
        # Issue #6045：archived 特征响应（403 CH.00905403 / 404 Project not found）
        # 归一为结构化错误码 repo_archived，携带 request-id + 恢复指引 + 失败层；
        # 保留上游 HTTP 状态码语义（不把仓库状态故障伪装成代码交付失败）。
        from src.kernel.repo_archive import (build_error_payload, classify as _archive_reason,
                                             FAILURE_LAYER_GIT_REPO_API)
        _arch_reason = _archive_reason(e.status_code, e.message or str(e))
        if _arch_reason:
            _ident = _ident_of(token)
            _pr, _o, _r = ("", "", "")
            try:
                from src.kernel.repo_key import parse_repo_key
                _pr, _o, _r = parse_repo_key(_ident)
            except (TypeError, ValueError) as _e:
                log.debug(f"repo_key parse skipped in archived error path: {_e}")
            _arch_payload = build_error_payload(
                status_code=e.status_code, text=e.message or str(e), headers=e.headers,
                repo=f"{_o}/{_r}" if _o and _r else _ident,
                provider=provider, layer=FAILURE_LAYER_GIT_REPO_API,
                request_id=getattr(e, "request_id", "") or "",
                reason=_arch_reason)
            _observe_archived(_arch_payload, source="git_repo_api",
                              repo_key=_ident, evidence=url)
            raise HTTPException(status_code=e.status_code, detail=_arch_payload)
        # Issue #7713：403 Project not found / 权限撤销归一为 upstream_repo_unavailable，
        # 携带 repo_key / HTTP 状态 / VCS 错误码 / 台账-VCS 不一致标志。
        from src.kernel.upstream_repo import (
            FAILURE_LAYER_GIT_REPO_API,
            build_error_payload as build_upstream_error_payload,
            classify as _upstream_reason,
        )
        from src.domains.runtime.vcs.upstream_repo_runtime import (
            observe_upstream_repo_unavailable,
        )
        _up_reason = _upstream_reason(e.status_code, e.message or str(e))
        if _up_reason:
            _up_ident = _ident_of(token)
            if not _up_ident:
                import re as _re_up
                from src.kernel.repo_key import to_repo_key as _to_rk_up
                _m_up = _re_up.search(r"/repos/([^/]+)/([^/]+)", str(url or ""))
                if _m_up:
                    _up_ident = _to_rk_up(f"{_m_up.group(1)}/{_m_up.group(2)}", provider)
            _up_payload = build_upstream_error_payload(
                status_code=e.status_code, text=e.message or str(e), headers=e.headers,
                repo_key=_up_ident, provider=provider, layer=FAILURE_LAYER_GIT_REPO_API,
                request_id=getattr(e, "request_id", "") or "", reason=_up_reason)
            try:
                observe_upstream_repo_unavailable(
                    _up_ident, source="git_repo_api", payload=_up_payload, evidence=url)
            except Exception as _upe:  # noqa: BLE001 - 观测失败不改变错误语义
                log.warning(f"upstream_repo observe failed source=git_repo_api: {_upe}")
            raise HTTPException(status_code=e.status_code, detail=_up_payload)
        # Issue #7347：写请求的回落重试以 5xx/超时/网络异常告终 —— 这次写**可能已在上游落地**。
        # 首个 403「未被受理」不代表最终状态，若仍按 403 透出会诱导客户端重复提交（重复标签/
        # 重复评论）。按仓库既有写超时契约（Issue #1940/#2084）转 504 + uncertain + request_id
        # + 回读指引；读请求不带该标记、维持原 403（读无副作用）。
        if e.status_code == 403 and getattr(e, "retry_uncertain", False) and method != "GET":
            from src.kernel.config import request_id_var
            _rid = request_id_var.get()
            log.warning(f"git-repo write fallback uncertain: {method} {url.split('?', 1)[0]} "
                        f"retry_error={getattr(e, 'retry_error', '')} "
                        f"retry_status={getattr(e, 'retry_status', 0)}")
            # 归因字段与 403 读路径同源同义（纯增量）：这条是写请求的最坏路径，
            # 若只给「先回读核对」，客户端不知道是谁的凭据出的问题、该去修哪一个。
            _u_ident = _ident_of(token)
            _u_source = _cred_source_of(token)
            _u_detail = {
                "code": 504,
                "uncertain": True,
                "request_id": _rid,
                "fallback_retried": True,
                "fallback_retry_status": getattr(e, "retry_status", 0) or 0,
                "message": "写请求已用同一用户的备用凭据重试，落地状态不确定：先回读核对"
                           "（如 issues comments list），已落地禁止重试；确认未落地才可用新键或原键重试",
            }
            if _u_ident and _u_source in ("user", "bot"):
                try:
                    from src.domains.runtime.vcs.token_error import platform_display_name
                    from src.kernel.account_security import upstream_excerpt as _excerpt_of
                    _u_fields = auth_failure_fields(
                        403, e.message or "",
                        provider_name=platform_display_name(provider),
                        credential_source=_u_source)
                    _u_detail.update({
                        "credential_source": _u_source,
                        "credential_used": "oauth",
                        "provider": provider,
                        "repo_key": _u_ident,
                        "upstream_excerpt": _excerpt_of(e.message or ""),
                        # 用独立键名：本响应主 action 仍是「先回读核对」，
                        # 不能被「补仓库权限」覆盖。
                        "fallback_recovery": _u_fields.get("recovery") or "",
                    })
                except Exception as _ue:  # noqa: BLE001 - 归因失败不改变 504 契约
                    log.debug(f"write fallback uncertain attribution skipped: {_ue}")
            raise HTTPException(status_code=504, detail=_u_detail)
        msg = e.message or f"{provider} API 上游错误 ({e.status_code})"
        # Issue #3397：仓库级 404 且仓登记显示写法不同 → 返回可诊断文案而非裸 404。
        if e.status_code == 404:
            _hint = _repo_case_mismatch_hint()
            if _hint:
                msg = f"{msg}；{_hint}"
        _detail = {"code": e.status_code, "message": msg}
        # Issue #4411：401 按**凭据来源**分流（不是按平台，也不是按仓库归属）。
        # `_repo_token` 的 bot 分支返回仓库维度凭据（Bot Token/PAT）→ 失效后正确
        # 处置是去控制台「仓库设置」更新该仓库凭据；
        # USER_SCOPE／接管／chat 分支返回的是**用户本人凭据**（同样带仓库归属，
        # 但 401 说明本人登录已过期）→ 正确处置是重新登录/重新绑定本人账号，
        # 说成「仓库凭据失效」会把人带向仓库设置里并不存在的配置项。
        # 无来源标注的普通 token（会话/平台库路径）语义保持原样（#4351/#4992 契约）。
        _cred_ident = _ident_of(token)
        _cred_source = _cred_source_of(token)
        if e.status_code == 401 and _cred_source == "user":
            from src.domains.runtime.vcs.token_error import user_token_invalid_msg
            _detail.update({
                "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
                "credential_source": "user",
                "provider": provider,
                "message": user_token_invalid_msg(provider),
            })
        elif e.status_code == 401 and _cred_ident and _cred_source != "user":
            from src.kernel.credential_errors import (
                CredentialErrorCode, credential_error_detail)
            _endpoint = str(url or "").split("?", 1)[0]
            _rc_detail = credential_error_detail(
                CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value,
                provider, repo_key=_cred_ident, endpoint=_endpoint)
            _detail.update({
                "error_code": CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value,
                "credential_source": "bot",
                "repo_key": _cred_ident,
                "provider": provider,
                "endpoint": _endpoint,
                "message": _rc_detail["message"],
            })
        elif e.status_code == 403 and _cred_ident and _cred_source in ("user", "bot"):
            # Issue #7347：403 与上面的 401 同构按**凭据来源**归因。chat 会话（及 USER_SCOPE /
            # 接管分支）带的是用户本人凭据，403 只说明本人账号对该仓无权限；此前 403 止步于
            # TOKEN_PERMISSION_INSUFFICIENT + 仓库凭据恢复指引，把「本人账号无该仓权限」
            # 说成了「机器人令牌无读权限」，用户去仓库设置配 bot token 也修不好。
            # 字段纯增量：status_code 与 message 主体（上游原文）零变更（#549/#558/#4351）。
            from src.kernel.account_security import upstream_excerpt as _excerpt_of
            _endpoint = str(url or "").split("?", 1)[0]
            _detail.update({
                "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
                "credential_source": _cred_source,
                "provider": provider,
                "repo_key": _cred_ident,
                "endpoint": _endpoint,
                "upstream_excerpt": _excerpt_of(e.message or ""),
            })
        elif e.status_code in (401, 403):
            # Issue #4351：写失败必须可归因——401/403 是「凭据在但无权限/已过期」，
            # 与 424 CREDENTIAL_NOT_CONFIGURED（根本没有凭据）区分开。
            # 纯增量字段：上游状态码与 message 语义零变更（#549/#558 契约保持）。
            _detail["error_code"] = "TOKEN_PERMISSION_INSUFFICIENT"
        # Issue #6026：账号安全策略拦截优先于通用 4xx 分类——上游文案命中
        # 「安全策略 / 两步验证 / 第三方绑定 / 邮箱未验证」时给出结构化错误码、
        # 不重试标记、可执行动作与受影响账号，客户端/任务收尾可编程判别。
        _security_blocked = False
        try:
            from src.kernel.account_security import (
                is_account_security_blocked, build_error_detail)
            from src.domains.runtime.vcs.token_error import platform_display_name
            if is_account_security_blocked(e.status_code, msg):
                _asb = build_error_detail(
                    e.status_code, msg,
                    provider_label=platform_display_name(provider))
                _detail.update({
                    "error_code": _asb["error_code"],
                    "retryable": _asb["retryable"],
                    "message": _asb["message"],
                    "action": _asb["action"],
                    "account": _asb["account"],
                    "upstream_excerpt": _asb["upstream_excerpt"],
                })
                _security_blocked = True
        except Exception as _ase:  # noqa: BLE001 - 分类失败保持原 4xx 语义
            log.debug(f"_vcs_req: account security classify skipped: {_ase}")
        # Issue #4992：仅 labels 写路径的 403 再二分原因码（凭据/通道类 vs 身份无写权限），
        # 后者追加可行动提示；非 labels 写 403 与 401 语义保持原样（#4351 契约不回归）。
        # 账号安全策略已归因时不覆盖其 error_code（#6026 优先）。
        if _detail.get("error_code") == "TOKEN_PERMISSION_INSUFFICIENT":
            _error_code = "TOKEN_PERMISSION_INSUFFICIENT"
            if e.status_code == 403 and _is_labels_write(method, url, body):
                _error_code = _labels_write_403_error_code(e.message or "")
                if _error_code == "REPO_WRITE_PERMISSION_REQUIRED":
                    _detail["message"] = f"{msg}；{_LABELS_WRITE_ACTION_HINT}"
            _detail["error_code"] = _error_code
        # Issue #6006：401/403 统一挂失败层 + 可执行恢复指引；裸上游报文（如
        # ``UN_KNOW 403 Forbidden - Unauthorized access``）不得无归因透出——原文保留为
        # 子串（排障/既有断言可读），状态码与 error_code 语义零变更（#549/#558/#4351）。
        # #6026 账号安全拦截已自带 action/retryable，不再叠加 token_resolve recovery。
        if e.status_code in (401, 403) and not _security_blocked:
            # 恢复指引**只有一条生成路径**：auth_failure_recovery 按 credential_source 分流
            # （403×user → 「补本人账号的仓库读权限 / 换绑有权限的本人账号」；401×user 由下面
            # 的既有分支复用 message），不再在本层单独覆盖 recovery（#7347 复审 CS1-18）。
            # provider 前缀统一取用户可见的平台名，与 token_error 的文案口径同源。
            from src.domains.runtime.vcs.token_error import platform_display_name
            _auth_fields = auth_failure_fields(
                e.status_code, e.message or str(e),
                provider_name=platform_display_name(provider),
                credential_source=_cred_source)
            _detail.update(_auth_fields)
            if e.status_code == 401 and _cred_source == "user":
                # 用户本人凭据 401 的处置是重新登录/绑定本人账号（#4411）；token_resolve
                # 的通用 recovery 指向「仓库凭据被上游拒绝」，不能套用到用户凭据上。
                _detail["recovery"] = _detail.get("message") or ""
            else:
                _detail["message"] = attribute_message(
                    _detail.get("message") or msg, _auth_fields)
        raise HTTPException(status_code=e.status_code, detail=_detail)
    except UpstreamTimeoutError as e:
        _log_upstream_failure(method, provider, url, 504, str(e), kind="upstream timeout")
        if method != "GET":
            # 写超时（Issue #1940，#2084 移植）：落地状态不确定 → 504 + uncertain + request_id
            # + 回读核对指引；读超时维持 502（读操作落地态无副作用）。
            from src.kernel.config import request_id_var
            rid = request_id_var.get()
            raise HTTPException(status_code=504, detail={
                "code": 504,
                "uncertain": True,
                "request_id": rid,
                "message": "写请求上游超时，落地状态不确定：先回读核对（如 issues comments list），"
                           "已落地禁止重试；确认未落地才可用新键或原键重试",
            })
        raise HTTPException(status_code=502, detail={"code": 502,
                                                     "message": f"{provider} API 调用失败: {str(e)[:120]}"})
    except Exception as e:
        log.warning(f"Git repo API {method} {url} failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"{provider} API 调用失败: {str(e)[:120]}"})


_SCOPE_SAME_REPO = "same_repo"
_SCOPE_CROSS_REPO = "cross_repo"
_SCOPE_NOT_APPLICABLE = "not_applicable"


def _release_guard_scope_state(user: dict, owner: str, repo: str, provider: str) -> tuple[str, str]:
    if not owner or not repo:
        return _SCOPE_NOT_APPLICABLE, ""
    if (user or {}).get("auth_type") != "session_token":
        return _SCOPE_NOT_APPLICABLE, ""
    scope = str((user or {}).get("repo_key") or "").strip()
    if not scope:
        return _SCOPE_NOT_APPLICABLE, ""
    from src.kernel.repo_key import same_repo_key

    if same_repo_key(scope, _repo_key_for(provider, owner, repo)):
        return _SCOPE_SAME_REPO, scope
    return _SCOPE_CROSS_REPO, scope


def _release_guard_scope_ok(user: dict, owner: str, repo: str, provider: str):
    state, _ = _release_guard_scope_state(user, owner, repo, provider)
    if state == _SCOPE_NOT_APPLICABLE:
        return None
    return state == _SCOPE_SAME_REPO


def _issue_int(value):
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _release_guard_cross_repo(user: dict, *, owner: str, repo: str, provider: str,
                              source_repo: str = "", source_issue: str = "",
                              cross_link: bool = False, task_issue=None) -> dict:
    from src.kernel.repo_key import same_repo_key, to_repo_key

    state, session_repo = _release_guard_scope_state(user, owner, repo, provider)
    target_key = _repo_key_for(provider, owner, repo) if owner and repo else ""
    declared_repo = str(source_repo or "").strip()
    declared_issue = _issue_int(source_issue)
    task_issue_num = _issue_int(task_issue)
    ctx = {
        "requested": bool(cross_link or declared_repo or str(source_issue or "").strip()),
        "state": state,
        "granted": False,
        "source_repo_key": session_repo,
        "target_repo_key": target_key,
        "source_issue": None,
        "reason": "",
    }
    if state != _SCOPE_CROSS_REPO:
        ctx["source_issue"] = declared_issue if declared_issue is not None else task_issue_num
        return ctx
    if not ctx["requested"]:
        ctx["reason"] = "source_not_declared"
        return ctx
    if declared_repo and not same_repo_key(to_repo_key(declared_repo, provider), session_repo):
        ctx["reason"] = "source_repo_mismatch"
        return ctx
    if task_issue_num is None:
        ctx["reason"] = "source_issue_unknown"
        return ctx
    if declared_issue is not None and declared_issue != task_issue_num:
        ctx["reason"] = "source_issue_mismatch"
        return ctx
    ctx["source_issue"] = task_issue_num
    ctx["granted"] = True
    return ctx


def _cross_repo_source_marker(source_repo_key: str, source_issue) -> str:
    from src.kernel.repo_key import from_repo_key

    _orepo = from_repo_key(str(source_repo_key or ""))
    _num = _issue_int(source_issue)
    if not _orepo or _num is None:
        return ""
    return f"`{_orepo}#{_num}`"


def _with_cross_repo_source(text: str, ctx: dict | None) -> str:
    _body = text or ""
    if not ctx or not ctx.get("granted") or ctx.get("state") != _SCOPE_CROSS_REPO:
        return _body
    marker = _cross_repo_source_marker(ctx.get("source_repo_key") or "",
                                       ctx.get("source_issue"))
    if not marker:
        return _body
    if marker in _body:
        return _body
    return (_body + f"\n\n---\n> Source: {marker} — 跨仓归并/转交留痕"
            f"（服务端自动回填来源链接）\n") if _body else (
        f"> Source: {marker} — 跨仓归并/转交留痕（服务端自动回填来源链接）\n")


def _release_guard_issue_exists(owner: str, repo: str, number, user: dict, provider: str) -> bool:
    try:
        _vcs_req(provider, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, provider),
                 _repo_token(owner, repo, user, provider))
    except HTTPException as e:
        if e.status_code == 404:
            return False
        raise
    return True


def _release_guard_reject(user: dict, *, operation: str, target_issue=None, title: str = "",
                          body: str = "", related_issue_nums=None,
                          allow_cross_issue: bool = False,
                          owner: str = "", repo: str = "", provider: str = "",
                          source_repo: str = "", source_issue: str = "",
                          cross_link: bool = False,
                          operation_kind: str = "", target_ident: str = ""):
    reason = ""
    ctx = None
    _override_applied = False
    _override_targets: list[int] = []
    _audit_results: list[dict] = []
    try:
        from src.domains.runtime.vcs.release_guard import (
            REASON_CROSS_REPO, authorize_cross_issue, check_issue_consistency, reason_hint,
            resolve_session_task_issue)

        task_issue = resolve_session_task_issue(user)
        _target_rk = _repo_key_for(provider, owner, repo) if owner and repo else ""
        ctx = _release_guard_cross_repo(
            user or {}, owner=owner, repo=repo, provider=provider,
            source_repo=source_repo, source_issue=source_issue, cross_link=cross_link,
            task_issue=task_issue)
        _cross = ctx.get("state") == _SCOPE_CROSS_REPO
        _granted = bool(ctx.get("granted"))
        _linked_grant = False
        if _cross and not _granted and _target_rk:
            try:
                from src.domains.mgmt.routes.repos import (
                    _session_scene_linked_repo_keys as _scene_linked)
                _linked_grant = _target_rk in (_scene_linked(user or {}) or ())
            except Exception as _lg_e:
                log.debug(f"release guard linked-repo check skipped: {_lg_e}")
        if _linked_grant:
            _granted = True

        if _cross and ctx.get("requested") and not _granted:
            _target_desc = f"Issue #{target_issue}" if target_issue is not None else "新建 Issue"
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "CROSS_REPO_DENIED", "reason": REASON_CROSS_REPO,
                "message": (
                    f"跨仓写入被拒绝：{operation}（{_target_desc}）属于另一个仓库"
                    f"（{_target_rk}），当前会话 token 的仓库作用域为 "
                    f"{ctx.get('source_repo_key') or '-'}；请求声明的来源身份未通过核验"
                    f"（{ctx.get('reason')}）。来源仓由服务端按会话 token 判定，"
                    f"不接受客户端自称，确实来自本任务仓时请传 cross_link=true 或"
                    f" source_repo=<本任务仓> 与 source_issue=<本任务 Issue>。"),
                "hint": reason_hint(REASON_CROSS_REPO),
                **_cross_issue_actionable(next_step=reason_hint(REASON_CROSS_REPO))})
        if _cross and task_issue and target_issue is not None and not _granted:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "CROSS_REPO_DENIED", "reason": REASON_CROSS_REPO,
                "message": (
                    f"跨仓写入被拒绝：{operation} 目标 Issue #{target_issue} 位于另一个仓库"
                    f"（{_target_rk}），当前会话 token 的仓库作用域为 "
                    f"{ctx.get('source_repo_key') or '-'}。allow_cross_issue 只对本仓会话"
                    f"生效；跨仓归并/转交留痕请走受控入口（同一请求体传 cross_link=true）。"),
                "hint": reason_hint(REASON_CROSS_REPO),
                **_cross_issue_actionable(next_step=reason_hint(REASON_CROSS_REPO))})

        _scope_ok = None if ctx.get("state") == _SCOPE_NOT_APPLICABLE else (
            ctx.get("state") == _SCOPE_SAME_REPO)
        _probe = None
        if owner and repo:
            _probe = lambda n: _release_guard_issue_exists(  # noqa: E731
                owner, repo, n, user, provider)
        _use_gate = bool(allow_cross_issue or (_cross and _granted))
        if _use_gate and target_issue is not None:
            _scope_ok = None if ctx.get("state") == _SCOPE_NOT_APPLICABLE else (
                ctx.get("state") == _SCOPE_SAME_REPO)
            _probe = None
            if owner and repo:
                _probe = lambda n: _release_guard_issue_exists(
                    owner, repo, n, user, provider)
            _allow, _msg, _reason = authorize_cross_issue(
                task_issue=task_issue, target_issue=target_issue, scope_ok=_scope_ok,
                issue_exists=_probe, operation=operation,
                session_key=(user or {}).get("session_key") or "",
                repo_key=_target_rk,
                cross_repo=ctx if _cross else None,
                source_repo_key=ctx.get("source_repo_key") or "",
                target_repo_key=_target_rk, audit_sink=_audit_results)
            if not _allow:
                ok, message, reason = False, _msg, _reason
            else:
                _verdict = check_issue_consistency(
                    task_issue=task_issue, target_issue=target_issue, title=title,
                    body=body, related_issue_nums=related_issue_nums,
                    allow_cross_issue=True, operation=operation, with_reason=True)
                ok, message, reason = _verdict[0], _verdict[1], _verdict[2]
                if ok and task_issue and allow_cross_issue:
                    _t = _issue_int(target_issue)
                    if _t is not None and _t != task_issue:
                        _override_targets = [_t]
                        _override_applied = True
        elif (_use_gate and target_issue is None and allow_cross_issue
              and operation_kind == "pulls_merge" and related_issue_nums and task_issue):
            # Issue #7704：PR 无单一 target Issue，原生关联列表不含当前任务 Issue 时，
            # 以列表中的他单为跨单目标逐个走同一授权/存在性探测/审计（与 409 提示参数一致）。
            _rel_nums = list(dict.fromkeys(
                n for n in (_issue_int(x) for x in related_issue_nums) if n is not None))
            _foreign = [n for n in _rel_nums if n != task_issue]
            if _rel_nums and task_issue not in _rel_nums and _foreign:
                ok, message, reason = True, "", ""
                for _n in _foreign:
                    _allow, _msg, _reason = authorize_cross_issue(
                        task_issue=task_issue, target_issue=_n, scope_ok=_scope_ok,
                        issue_exists=_probe, operation=operation,
                        session_key=(user or {}).get("session_key") or "",
                        repo_key=_target_rk,
                        cross_repo=ctx if _cross else None,
                        source_repo_key=ctx.get("source_repo_key") or "",
                        target_repo_key=_target_rk, audit_sink=_audit_results)
                    if not _allow:
                        ok, message, reason = False, _msg, _reason
                        break
                if ok:
                    _verdict = check_issue_consistency(
                        task_issue=task_issue, target_issue=None, title=title,
                        body=body, related_issue_nums=related_issue_nums,
                        allow_cross_issue=True, operation=operation, with_reason=True)
                    ok, message, reason = _verdict[0], _verdict[1], _verdict[2]
                    if ok:
                        _override_targets = _foreign
                        _override_applied = True
            else:
                _verdict = check_issue_consistency(
                    task_issue=task_issue, target_issue=None, title=title,
                    body=body, related_issue_nums=related_issue_nums,
                    allow_cross_issue=True, operation=operation, with_reason=True)
                ok, message, reason = _verdict[0], _verdict[1], _verdict[2]
        else:
            _verdict = check_issue_consistency(
                task_issue=task_issue, target_issue=target_issue, title=title,
                body=body, related_issue_nums=related_issue_nums,
                allow_cross_issue=_use_gate, operation=operation, with_reason=True)
            ok, message, reason = _verdict[0], _verdict[1], _verdict[2]
            if not ok:
                try:
                    from src.domains.runtime.vcs.release_guard import chain_authorized as _chain_auth
                    from src.kernel.repo_key import to_repo_key as _to_rk
                    _chain_ok = _chain_auth(
                        session_key=(user or {}).get("session_key") or "",
                        task_issue=task_issue, target_issue=target_issue,
                        repo_key=_to_rk(f"{owner}/{repo}", provider) if owner and repo else "")
                except Exception as _ca_e:
                    log.warning(f"release guard chain authorization skipped ({operation}): {_ca_e}")
                    _chain_ok = False
                if _chain_ok:
                    try:
                        from src.domains.runtime.vcs.release_guard import (
                            _audit_cross_issue as _audit_chain,
                        )
                        _audit_chain(
                            session_key=(user or {}).get("session_key") or "",
                            task_issue=task_issue, target_issue=target_issue,
                            operation=operation,
                            repo_key=_to_rk(f"{owner}/{repo}", provider) if owner and repo else "")
                    except Exception as _ac_e:
                        log.warning(f"release guard chain audit skipped: {_ac_e}")
                    log.info(f"release guard: same-chain write allowed {operation} "
                             f"task=#{task_issue} target=#{target_issue} (Issue #4933)")
                    return
    except HTTPException:
        raise
    except Exception as _e:
        log.warning(f"release guard skipped ({operation}): {_e}")
        return None
    if not ok:
        log.warning(f"release guard blocked {operation}: {message} "
                    f"(session_key={str((user or {}).get('session_key') or '-')}"
                    f" task_issue={task_issue if task_issue else '-'}"
                    f" target_ident={target_ident or target_issue or '-'})")
        try:
            from src.kernel.release_guard_metrics import observe_blocked as _obs
            _obs(reason, operation=operation, operation_kind=operation_kind,
                 target_ident=target_ident or ("" if target_issue is None
                                               else str(target_issue)))
        except Exception as _me:
            log.debug(f"release guard metrics observe skipped: {_me}")
        _next_step = (
            "确认是父子/关联单协同后，在同一请求体显式传 allow_cross_issue=true"
            "（需同仓会话 token 或维护者用户级凭据，目标 Issue 须在本仓存在）；"
            "pulls merge 可直接用 --json '{\"allow_cross_issue\":true}'，"
            "pulls issues unlink 可解除 PR 的无关 Issue 关联。")
        if reason == "cross_repo":
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "CROSS_REPO_DENIED", "message": message,
                "reason": reason, "hint": reason_hint(reason),
                **_cross_issue_actionable(next_step=_next_step)})
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "ISSUE_ASSERT_MISMATCH", "message": message,
            "reason": reason, "hint": reason_hint(reason),
            **_cross_issue_actionable(next_step=_next_step)})
    if _override_applied:
        ctx = dict(ctx or {})
        ctx["cross_issue_override"] = True
        ctx["cross_issue_targets"] = sorted(set(_override_targets))
        ctx["cross_issue_audit"] = _audit_results
    return ctx if ((_cross and _granted) or _override_applied) else None


@router.get("/{owner}/{repo}", operation_id="gitrepo_repo", summary="Repository info (clone_url/default_branch)", description="Repository metadata from the Git provider: id/name/full_name/default_branch/html_url/clone_url/visibility.")
def get_repo_info(owner: str, repo: str, user: dict = Depends(get_current_user_or_api_key),
                  p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "", None, p), _repo_token(owner, repo, user, p))


@router.get("/{owner}/{repo}/branches", operation_id="gitrepo_branches", summary="List branches", description="Lists repository branches from the Git provider (paged).")
def list_branches(owner: str, repo: str, per_page: int = Query(50, ge=1, le=100),
                  user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/branches", {"per_page": per_page}, p),
                    _repo_token(owner, repo, user, p))


@router.get("/{owner}/{repo}/commits", operation_id="gitrepo_commits", summary="Commit history (optional sha/ref filter)", description="Lists repository commit history from the Git provider. Optional sha query filters by branch/tag/commit sha (e.g. weekly-10); omitted = default branch (backward compatible). Nonexistent ref passes through the upstream 404 (Issue #734 semantics).")
def list_commits(owner: str, repo: str, per_page: int = Query(20, ge=1, le=100),
                 sha: str = Query("", description="分支名/tag/commit sha，空=默认分支"),
                 user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    params = {"per_page": per_page}
    if sha:
        params["sha"] = sha
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits", params, p),
                    _repo_token(owner, repo, user, p))


@router.get("/{owner}/{repo}/compare", operation_id="gitrepo_compare",
            summary="Compare two refs (per-commit files + range diff)",
            description="Compares `base...head` (provider compare: commits reachable from head "
                        "but not base, from the merge base to head) and returns the isolated "
                        "changes of each commit in that range plus the cumulative range diff. "
                        "Issue #4561: `commits[]` is the per-commit view — each commit keeps its "
                        "provider fields (sha/author/committer/commit; top-level `message` is "
                        "mirrored from commit.message) and gains `files` (the exact commits files "
                        "shape: filename/status/additions/deletions, `patch.diff` bare diff text "
                        "plus top-level `diff` alias, `diff_unavailable_reason` when no diff is "
                        "available), `files_total`, `files_truncated` (provider per-commit cap: "
                        "GitCode 100, GitHub 300, default 300), and `diff` (that commit's unified "
                        "diff) / `diff_size`. Top-level `files` is the cumulative changed-file set "
                        "across the whole range (normalized the same way) and top-level `diff` is "
                        "their aggregated unified diff — this is range-cumulative like pulls "
                        "files/pulls diff, so use `commits[].files` / `commits[].diff` to isolate "
                        "one commit instead of subtracting cumulative diffs. `base` and `head` are "
                        "required refs (branch/tag/sha); a trailing `^` on base resolves that ref's "
                        "first parent commit locally before comparing (so `base=<sha>^&head=<sha>` "
                        "covers a single commit; a root commit returns 422 `compare_base_no_parent`). "
                        "`page`/`per_page` paginate `commits` only (default page=1, per_page=20, "
                        "max 100) over the provider's returned commit list: "
                        "`total_commits`/`omitted_commits`/`has_more` describe that accessible list, "
                        "and per-commit details are fetched only for the current page, with bounded "
                        "concurrency (at most 8 upstream reads in flight). Provider dialects are "
                        "adapted (GitLab uses `/projects/:id/repository/compare?from=&to=` with "
                        "`diffs` normalized to `files`, and per-commit files from "
                        "`/repository/commits/:sha/diff`; GitCode requests `show_diff=true` and "
                        "falls back to a single-commit compare when detail lists only filenames). "
                        "`ahead_by`/`behind_by`/`status` echo the provider comparison; when "
                        "`ahead_by` exceeds the returned commits, the commit list (250) or file list "
                        "(provider cap) reaches the provider cap, or the upstream compare response "
                        "reports `truncated`, `truncated=true` (never a silent complete claim), and "
                        "`head_sha` is not guessed from a truncated commit list. Upstream errors such as "
                        "a nonexistent ref pass through (404 etc., never 200 empty); malformed refs "
                        "(empty/dot/`..`/whitespace) return local 422 before any upstream call.",
            openapi_extra=_compare_envelope_schema())
def compare_refs(owner: str, repo: str,
                 base: str = Query(..., description="Base ref (branch/tag/sha); trailing '^' resolves the first parent commit."),
                 head: str = Query(..., description="Head ref (branch/tag/sha)."),
                 page: int = Query(1, ge=1, description="页码（1-based，按 commits 切页）"),
                 per_page: int = Query(20, ge=1, le=100,
                                       description="每页提交数（默认 20，上限 100）"),
                 user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    token = _repo_token(owner, repo, user, p)
    return _compare_refs_payload(owner, repo, base, head, page, per_page, token, p)


@router.get("/{owner}/{repo}/tree", operation_id="gitrepo_tree", summary="Repository tree (single-level; GitHub recursive)", description="Repository directory tree. Single-level (default) resolves ref existence then proxies git/trees/{sha}; depth=recursive is GitHub-only (GitCode rejects it). ref empty resolves the default branch; nonexistent ref returns 404 (Issue #734).")
def get_repo_tree(owner: str, repo: str, ref: str = Query("", description="分支/引用，空=默认分支"),
                  depth: str = Query("single", description="single(单层，默认)/recursive(递归，仅 GitHub)"),
                  user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    depth = (depth or "single").strip().lower()
    ref = (ref or "").strip()

    _hooks, _api_base = _repo_path_hooks(p)
    if _hooks is not None:
        if not ref:
            ref = _default_ref(p, owner, repo, user)
        _recursive = depth == "recursive"
        if _recursive and not getattr(_hooks, "TREE_RECURSIVE", False):
            raise HTTPException(status_code=400, detail={"code": 400,
                "message": f"该平台（{p}）暂不支持递归树，请用单层或 Git 仓库等效接口"})
        return _hooks_paged(_hooks, getattr(_hooks, "tree_url"), p, _repo_token(owner, repo, user, p),
                            _api_base, owner, repo, ref, _recursive)

    if depth != "recursive":
        if not ref:
            ref = _default_ref(p, owner, repo, user)
        if _tree_family(p) == "github_api" and "/" not in ref:
            return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{ref}", None, p),
                            _repo_token(owner, repo, user, p))
        if _tree_family(p) != "github_api" and _FULL_SHA_RE.fullmatch(ref):
            return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{ref}", None, p),
                            _repo_token(owner, repo, user, p))
        _sha = _ref_to_tree_sha(p, owner, repo, ref, user)
        if not _sha:
            raise HTTPException(status_code=404,
                                detail={"code": 404, "message": f"ref not found: {ref}"})
        ref = _sha
        log.info(f"gitrepo_tree: ref resolved -> tree sha {ref}")
        return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{ref}", None, p),
                        _repo_token(owner, repo, user, p))
    if _tree_family(p) != "github_api":
        raise HTTPException(status_code=400, detail={"code": 400,
            "message": f"该平台（{p}）暂不支持递归树：recursive 返回破碎树（丢失 blob），请用单层或 Git 仓库等效接口"})
    if not ref:
        ref = _default_ref(p, owner, repo, user)
    _tree_sha = _github_tree_sha(owner, repo, ref, user)
    return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{_tree_sha}", {"recursive": "1"}, p),
                    _repo_token(owner, repo, user, p))
def _tree_sha_from_commit(data) -> str:
    _c = None
    if isinstance(data, list):
        _c = data[0] if data else None
    elif isinstance(data, dict):
        _c = data
    if not isinstance(_c, dict):
        return ""
    _tree = (_c.get("commit") or {}).get("tree") if isinstance(_c.get("commit"), dict) else None
    if not isinstance(_tree, dict):
        _tree = _c.get("tree")
    if isinstance(_tree, dict):
        return str(_tree.get("sha") or "").strip()
    return ""


def _ref_to_tree_sha(p: str, owner: str, repo: str, ref: str, user: dict,
                     token: str = "", tree_only: bool = False) -> str | None:
    if _tree_family(p) == "github_api":
        return _github_tree_sha(owner, repo, ref, user, token=token,
                                tree_only=tree_only)
    try:
        _tok = token or _repo_token(owner, repo, user, p)
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits", {"sha": ref, "per_page": 1}, p),
                        _tok)
        _tree = _tree_sha_from_commit(data)
        if _tree:
            return _tree
        _c = data[0] if isinstance(data, list) and data else data if isinstance(data, dict) else None
        if not tree_only and isinstance(_c, dict) and _c.get("sha"):
            return _c["sha"]
        log.info(f"gitrepo_tree: ref not found via commits lookup: {ref}")
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve tree sha failed for ref={ref}: {e}")
    return None


def _commit_tree_sha(p: str, owner: str, repo: str, sha: str, token: str) -> str:
    sha = str(sha or "").strip()
    if not sha:
        return ""
    try:
        _mod = _provider_module(p)
        _commit_path = getattr(_mod, "commit_tree_path", None)
        if callable(_commit_path):
            data = _vcs_req(p, "GET", _vcs_url(owner, repo,
                                               _commit_path(sha), None, p), token)
            return _tree_sha_from_commit(data)
        return _ref_to_tree_sha(p, owner, repo, sha, None, token=token,
                                tree_only=True) or ""
    except Exception as e:
        log.warning(f"landed_sha: commit tree lookup failed {owner}/{repo}@{sha[:12]}: {e!r}")
        return ""


def _github_tree_sha(owner: str, repo: str, ref: str, user: dict,
                     token: str = "", tree_only: bool = False) -> str:
    try:
        _tok = token or _repo_token(owner, repo, user, "github")
        data = _vcs_req("github", "GET", _vcs_url(owner, repo, f"/commits/{ref}", {"per_page": 1}, "github"),
                        _tok)
        _tree = _tree_sha_from_commit(data)
        if _tree:
            return _tree
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve github tree sha failed: {e}")
    if tree_only:
        return ""
    return ref


def _commit_relation(p: str, owner: str, repo: str, landed_sha: str, head_sha: str,
                     token: str) -> str:
    from src.kernel.landed_sha import (
        RELATION_DIVERGED,
        RELATION_HEAD_IN_LANDED,
        RELATION_LANDED_IN_HEAD,
    )
    from src.kernel.sha_snapshot import same_commit

    landed = str(landed_sha or "").strip()
    head = str(head_sha or "").strip()
    if not landed or not head:
        return ""
    try:
        data = _vcs_req(p, "GET",
                        _vcs_url(owner, repo, f"/compare/{landed}...{head}", None, p), token)
    except Exception as e:
        log.warning(f"landed_sha: compare relation failed {owner}/{repo} "
                    f"{landed[:12]}...{head[:12]}: {e!r}")
        return ""
    if not isinstance(data, dict):
        return ""
    ahead, behind = data.get("ahead_by"), data.get("behind_by")
    if isinstance(ahead, int) and isinstance(behind, int):
        if ahead > 0 and behind == 0:
            return RELATION_LANDED_IN_HEAD
        if behind > 0 and ahead == 0:
            return RELATION_HEAD_IN_LANDED
        if ahead == 0 and behind == 0:
            return ""
        return RELATION_DIVERGED
    status = str(data.get("status") or "").strip().lower()
    if status == "ahead":
        return RELATION_LANDED_IN_HEAD
    if status == "behind":
        return RELATION_HEAD_IN_LANDED
    if status == "diverged":
        return RELATION_DIVERGED
    merge_base = data.get("merge_base_commit")
    if isinstance(merge_base, dict):
        merge_base = merge_base.get("sha") or merge_base.get("id")
    merge_base = str(merge_base or "").strip()
    if merge_base:
        if same_commit(merge_base, landed):
            return RELATION_LANDED_IN_HEAD
        if same_commit(merge_base, head):
            return RELATION_HEAD_IN_LANDED
        return RELATION_DIVERGED
    return ""


def _norm_contents_path(path: str) -> str:
    return "/".join(s for s in (path or "").strip().split("/") if s not in ("", "."))


def _contents_get(p: str, owner: str, repo: str, path: str, ref: str, token: str):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + path, {"ref": ref}, p), token)


def _is_empty_listing(data) -> bool:
    return isinstance(data, list) and not data


_CONTENTS_NOTE_HEADER = "X-Grape-Contents-Note"


def _contents_note(path: str, exists: bool | None) -> str:
    _hp = urllib.parse.quote(path, safe="/")
    if exists:
        return (f"empty-directory: {_hp} exists on the ref but its listing is empty; "
                "Git trees normally keep no empty directory - check the ref/path")
    return (f"listing-empty: {_hp} returned no entries for both path forms and the "
            "existence probe could not complete (upstream error) - result undetermined")


def _validate_contents_ref(p: str, owner: str, repo: str, ref: str, user: dict) -> str:
    ref = (ref or "").strip()
    if not ref or _FULL_SHA_RE.fullmatch(ref):
        return ref, None
    _sha = _ref_to_tree_sha(p, owner, repo, ref, user)
    if not _sha:
        raise HTTPException(status_code=404, detail=_vcs_404_detail(
            404, f"ref not found: {ref}", owner, repo, ref))
    return ref, _sha


_CONTENTS_REF_NOT_FOUND = "ref_not_found"
_CONTENTS_PATH_NOT_IN_REF = "path_not_in_ref"
_CONTENTS_TYPE_MISMATCH = "type_mismatch"


def _default_ref_lookup(p: str, owner: str, repo: str, user: dict) -> str | None:
    try:
        if _tree_family(p) == "github_api":
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, "", None, p), _repo_token(owner, repo, user, p))
            if isinstance(data, dict) and data.get("default_branch"):
                return data["default_branch"]
        else:
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/branches", {"per_page": 1}, p),
                            _repo_token(owner, repo, user, p))
            if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("name"):
                return data[0]["name"]
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve default ref failed: {e}")
    return None


def _default_ref(p: str, owner: str, repo: str, user: dict) -> str:
    try:
        _hooks_mod, _ = _repo_path_hooks(p)
        if _tree_family(p) == "github_api" or _hooks_mod is not None:
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, "", None, p), _repo_token(owner, repo, user, p))
            if isinstance(data, dict) and data.get("default_branch"):
                return data["default_branch"]
        if _hooks_mod is not None:
            return "main"
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/branches", {"per_page": 1}, p),
                        _repo_token(owner, repo, user, p))
        if isinstance(data, list) and data and data[0].get("name"):
            return data[0]["name"]
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve default ref failed: {e}")
    return "main"


def _contents_404(error_code: str, message: str, owner: str, repo: str, ref: str,
                  path: str):
    raise HTTPException(status_code=404, detail=_vcs_404_detail(
        404, message, owner, repo, ref, path, error_code=error_code))


def _contents_ref_probe(p: str, owner: str, repo: str, ref: str,
                        user: dict) -> tuple[str, str | None]:
    try:
        if _tree_family(p) == "github_api":
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/commits/{ref}", {"per_page": 1}, p),
                            _repo_token(owner, repo, user, p))
        else:
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits", {"sha": ref, "per_page": 1}, p),
                            _repo_token(owner, repo, user, p))
    except HTTPException as e:
        log.warning(f"gitrepo_contents: ref probe HTTP {e.status_code} for ref={ref}")
        return ("missing", None) if e.status_code == 404 else ("unknown", None)
    except Exception as e:
        log.warning(f"gitrepo_contents: ref probe failed for ref={ref}: {e}")
        return ("unknown", None)
    if isinstance(data, list):
        commit = data[0] if data else None
    elif isinstance(data, dict):
        commit = data
    else:
        commit = None
    if commit is None:
        return ("missing", None)
    if not isinstance(commit, dict):
        return ("unknown", None)
    commit_obj = commit.get("commit")
    tree = commit_obj.get("tree") if isinstance(commit_obj, dict) else None
    tree_sha = tree.get("sha") if isinstance(tree, dict) else None
    return ("exists", tree_sha or commit.get("sha") or None)


def _contents_tree_entries(p: str, owner: str, repo: str, sha: str, user: dict) -> list | None:
    try:
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{sha}", None, p),
                        _repo_token(owner, repo, user, p))
    except Exception as e:
        log.warning(f"gitrepo_contents: tree lookup failed sha={sha}: {e}")
        return None
    entries = data.get("tree") if isinstance(data, dict) else data
    return entries if isinstance(entries, list) else None


def _contents_path_locate(p: str, owner: str, repo: str, root_sha: str, path: str,
                          user: dict) -> tuple[str, str | None, str]:
    segs = [s for s in (path or "").split("/") if s]
    if not segs:
        return ("tree", root_sha, "")
    sha = root_sha
    for i, seg in enumerate(segs):
        entries = _contents_tree_entries(p, owner, repo, sha, user)
        if entries is None:
            return ("unknown", None, "")
        entry = next((e for e in entries if isinstance(e, dict)
                      and (e.get("name") == seg or e.get("path") == seg)), None)
        if entry is None:
            return ("absent", None, "")
        kind = entry.get("type")
        if i == len(segs) - 1:
            if kind == "tree":
                return ("tree", entry.get("sha") or None, "")
            if kind in ("blob", "commit"):
                return ("blob", entry.get("sha") or None, "")
            return ("unknown", None, "")
        if kind != "tree":
            return ("blocked", None, "/".join(segs[:i + 1]))
        sha = entry.get("sha")
        if not sha:
            return ("unknown", None, "")
    return ("unknown", None, "")


def _contents_dir_listing(p: str, owner: str, repo: str, dir_sha: str, dir_path: str,
                          user: dict) -> list | None:
    entries = _contents_tree_entries(p, owner, repo, dir_sha, user)
    if not entries:
        return None
    out = []
    for e in entries:
        if not isinstance(e, dict) or not e.get("name"):
            continue
        name = e["name"]
        out.append({"name": name,
                    "path": f"{dir_path}/{name}" if dir_path else name,
                    "type": "dir" if e.get("type") == "tree" else "file",
                    "sha": e.get("sha") or ""})
    return sorted(out, key=lambda item: item["name"]) if out else None


def _contents_fill_empty_listing(p: str, owner: str, repo: str, path: str, ref: str,
                                 user: dict, data):
    if not isinstance(data, list) or data:
        return data
    norm_path = (path or "").strip("/")
    req_ref = (ref or "").strip()
    eff_ref = req_ref or _default_ref_lookup(p, owner, repo, user)
    if not eff_ref:
        return data
    status, root_sha = _contents_ref_probe(p, owner, repo, eff_ref, user)
    if status != "exists" or not root_sha:
        return data
    if norm_path:
        try:
            retried = _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + norm_path + "/",
                                                  {"ref": ref} if (ref or "").strip() else None, p),
                               _repo_token(owner, repo, user, p))
            if isinstance(retried, list) and retried:
                return retried
        except HTTPException:
            pass
        except Exception:
            pass
    state, sha, blocked_at = _contents_path_locate(p, owner, repo, root_sha, norm_path, user)
    if state == "tree" and sha:
        return _contents_dir_listing(p, owner, repo, sha, norm_path, user) or data
    if state == "absent" and norm_path:
        _contents_404(_CONTENTS_PATH_NOT_IN_REF, f"path not found in ref '{eff_ref}': {norm_path}",
                      owner, repo, eff_ref, path or "")
    if state == "blocked":
        _contents_404(_CONTENTS_TYPE_MISMATCH,
                      f"path traverses file '{blocked_at}' in ref '{eff_ref}', "
                      f"not a directory: {norm_path}", owner, repo, eff_ref, path or "")
    return data


def _contents_passthrough(upstream: HTTPException, owner: str, repo: str, ref: str,
                          path: str) -> HTTPException:
    detail = dict(upstream.detail) if isinstance(upstream.detail, dict) else {
        "message": str(upstream.detail)}
    detail.setdefault("code", upstream.status_code)
    detail.update({"owner": owner, "repo": repo, "ref": ref, "path": path})
    return HTTPException(status_code=upstream.status_code, detail=detail)


def _contents_fetch(p: str, owner: str, repo: str, path: str, ref: str, user: dict):
    _hooks, _api_base = _repo_path_hooks(p)
    if _hooks is not None:
        if not (ref or "").strip():
            ref = _default_ref(p, owner, repo, user)
        _token = _repo_token(owner, repo, user, p)
        try:
            data = _vcs_req(p, "GET", getattr(_hooks, "file_url")(_api_base, owner, repo, path or "", ref), _token)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            return _hooks_paged(_hooks, getattr(_hooks, "dir_url"), p, _token,
                                _api_base, owner, repo, path or "", ref)
        _norm = getattr(_hooks, "normalize_file", None)
        return _norm(data, path or "") if callable(_norm) else data
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + (path or ""), {"ref": ref}, p),
                    _repo_token(owner, repo, user, p))


def _contents_resolve_or_404(p: str, owner: str, repo: str, path: str, ref: str, user: dict):
    req_ref = (ref or "").strip()
    req_path = path or ""
    norm_path = req_path.strip("/")
    _probe_state: tuple[str, str | None] = ("unknown", None)
    if req_ref:
        try:
            _req_ref_v, _probe_sha = _validate_contents_ref(p, owner, repo, req_ref, user)
            _probe_state = ("exists", _probe_sha)
        except HTTPException as e:
            if e.status_code == 404:
                if isinstance(e.detail, dict):
                    e.detail.setdefault("ref", req_ref)
                    e.detail.setdefault("path", req_path)
                raise
            if e.status_code == 403:
                raise
            log.warning(f"gitrepo_contents: ref precheck HTTP {e.status_code} for ref={req_ref}")
        except Exception as e:
            log.warning(f"gitrepo_contents: ref precheck failed for ref={req_ref}: {e}")
    try:
        data = _contents_fetch(p, owner, repo, path, ref, user)
    except HTTPException as e:
        if e.status_code != 404:
            raise
        upstream = e
    else:
        return _contents_fill_empty_listing(p, owner, repo, norm_path, ref, user, data)

    eff_ref = req_ref or _default_ref_lookup(p, owner, repo, user)
    if not eff_ref:
        raise _contents_passthrough(upstream, owner, repo, req_ref, req_path)
    if req_ref and _probe_state[0] == "exists":
        status, root_sha = _probe_state
    else:
        status, root_sha = _contents_ref_probe(p, owner, repo, eff_ref, user)
    if status == "unknown":
        raise _contents_passthrough(upstream, owner, repo, eff_ref, req_path)
    if status == "missing":
        if req_ref:
            _contents_404(_CONTENTS_REF_NOT_FOUND, f"ref not found: {req_ref}",
                          owner, repo, req_ref, req_path)
        raise _contents_passthrough(upstream, owner, repo, eff_ref, req_path)

    state, _sha, blocked_at = ("unknown", None, "")
    if root_sha:
        state, _sha, blocked_at = _contents_path_locate(
            p, owner, repo, root_sha, norm_path, user)
    if state == "unknown":
        raise _contents_passthrough(upstream, owner, repo, eff_ref, req_path)
    if state == "tree":
        if norm_path != req_path:
            try:
                retry = _contents_fetch(p, owner, repo, norm_path, ref, user)
            except HTTPException:
                raise _contents_passthrough(upstream, owner, repo, eff_ref, req_path)
            return _contents_fill_empty_listing(p, owner, repo, norm_path, eff_ref, user, retry)
        raise _contents_passthrough(upstream, owner, repo, eff_ref, req_path)
    if state == "blob":
        _contents_404(_CONTENTS_TYPE_MISMATCH,
                      f"path is a file in ref '{eff_ref}', not a directory: {norm_path}",
                      owner, repo, eff_ref, req_path)
    if state == "blocked":
        _contents_404(_CONTENTS_TYPE_MISMATCH,
                      f"path traverses file '{blocked_at}' in ref '{eff_ref}', "
                      f"not a directory: {norm_path}", owner, repo, eff_ref, req_path)
    if norm_path:
        _contents_404(_CONTENTS_PATH_NOT_IN_REF, f"path not found in ref '{eff_ref}': {norm_path}",
                      owner, repo, eff_ref, req_path)
    raise _contents_passthrough(upstream, owner, repo, eff_ref, req_path)


@router.get("/{owner}/{repo}/contents", operation_id="gitrepo_contents_root", summary="Repository contents: root directory listing", description="Repository root directory listing (empty path returns the GitCode root array). On upstream 404 the response keeps HTTP 404 and detail.code=404 but adds detail.error_code distinguishing ref_not_found / path_not_in_ref / type_mismatch, echoing the effective ref and requested path; indeterminate causes pass the upstream 404 through unchanged (Issue #3317). An empty upstream array is re-resolved via the single-level tree so entries are never silently dropped (Issue #9768).")
def list_root_contents(owner: str, repo: str, ref: str = Query("", description="分支/引用"),
                       user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    return _contents_resolve_or_404(p, owner, repo, "", ref, user)


@router.get("/{owner}/{repo}/contents/{path:path}", operation_id="gitrepo_contents", summary="Repository contents: dir listing or file content (base64)", description="Repository contents via the Git provider: empty/root or directory returns an entry list; a file returns base64 content. On upstream 404 the response keeps HTTP 404 and detail.code=404 but adds detail.error_code distinguishing ref_not_found / path_not_in_ref / type_mismatch, echoing the effective ref and requested path; indeterminate causes pass the upstream 404 through unchanged (Issue #3317). Directory listing behaves the same with or without a trailing slash, and an empty upstream array is re-resolved via the single-level tree so entries are never silently dropped (Issue #9768).")
def get_file_content(owner: str, repo: str, path: str = "", ref: str = Query("", description="分支/tag/commit SHA；空=默认分支"), response: Response = None,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _data = _contents_resolve_or_404(p, owner, repo, path, ref, user)
    if isinstance(_data, list) and not _data and response is not None:
        _np = (path or "").strip("/")
        if _np:
            _rr = (ref or "").strip()
            _exists = None
            try:
                _er = _rr or _default_ref_lookup(p, owner, repo, user)
                if _er:
                    _st, _rsha = _contents_ref_probe(p, owner, repo, _er, user)
                    if _st == "exists" and _rsha:
                        _s2, _, _ = _contents_path_locate(p, owner, repo, _rsha, _np, user)
                        _exists = (_s2 == "tree")
            except Exception:
                _exists = None
            response.headers[_CONTENTS_NOTE_HEADER] = _contents_note(_np, _exists)
    return _data


@router.get("/{owner}/{repo}/labels", operation_id="gitrepo_labels_list", summary="List labels", description="Lists repository labels.")
def list_labels(owner: str, repo: str, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/labels", None, p), _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/labels", operation_id="gitrepo_labels_create", summary="Create label", description="Creates a repository label (name required, color optional).", openapi_extra=_write_idempotency_contract())
@audited
def create_label(owner: str, repo: str, body: LabelCreateBody, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_LABELS_WRITE)
    _color = (body.color or "").strip().lstrip("#")
    if _pflag(p, "LABEL_COLOR_PREFIX_HASH"):
        _color = f"#{_color}"
    try:
        return _vcs_req(p, "POST", _vcs_url(owner, repo, "/labels", None, p), _repo_token(owner, repo, user, p),
                        {"name": body.name, "color": _color})
    except HTTPException as e:
        raise _structured_write_403(e, CAP_LABELS_WRITE, auth_type_of(user), _LABELS_WRITE_ACTION_HINT)


_MILESTONE_STATE_MAP = {"active": "open", "opened": "open", "closed": "closed"}


def _milestone_state_value(obj) -> str:
    """Return the normalized milestone state (open/closed), or '' when missing/invalid."""
    if not isinstance(obj, dict):
        return ""
    raw = str(obj.get("state") or "").strip().lower()
    if not raw:
        return ""
    normalized = str(_MILESTONE_STATE_MAP.get(raw, raw)).strip().lower()
    return normalized if normalized in ("open", "closed") else ""


def _milestone_id_from_url(url):
    if not isinstance(url, str):
        return None
    m = _re.search(r"/milestones/(\d+)(?:[/?#]|$)", url)
    return int(m.group(1)) if m else None


def _normalize_milestone_states(data):
    if isinstance(data, list):
        return [_normalize_milestone_states(item) for item in data]
    if isinstance(data, dict):
        out = dict(data)
        if "state" in out:
            out["state"] = _MILESTONE_STATE_MAP.get(str(out["state"]).lower(), out["state"])
        if out.get("id") is None:
            _mid = _milestone_id_from_url(out.get("url"))
            if _mid is not None:
                out["id"] = _mid
        return out
    return data


_MILESTONES_MAX_PER_PAGE = 100

_MILESTONE_FETCH_MAX_PAGES = 21
_MILESTONE_SCAN_MAX_PAGES = 10


def _fetch_gitcode_milestones(owner: str, repo: str, user: dict, p: str, want=None,
                              want_id: bool = False):
    items = []
    prev_page = None
    for page in range(1, _MILESTONE_FETCH_MAX_PAGES + 1):
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/milestones",
                                           {"state": "all", "per_page": _MILESTONES_MAX_PER_PAGE,
                                            "page": page}, p),
                        _repo_token(owner, repo, user, p))
        if not isinstance(data, list) or not data:
            break
        if data == prev_page:
            break
        prev_page = data
        items.extend(_normalize_milestone_states(data))
        if want is not None and (
                _milestone_by_number(items, want) is not None
                or (want_id and _milestone_by_id(items, want) is not None)):
            break
    return items
def _resolve_gitcode_milestone(milestones, milestone_id):
    try:
        want = int(milestone_id)
    except (TypeError, ValueError):
        return None
    for m in milestones:
        if not isinstance(m, dict) or m.get("id") is None:
            continue
        try:
            if int(m.get("id")) == want:
                return m
        except (TypeError, ValueError):
            continue
    for m in milestones:
        if not isinstance(m, dict) or m.get("number") is None:
            continue
        try:
            if int(m.get("number")) == want:
                return m
        except (TypeError, ValueError):
            continue
    return None


def _normalize_issue_milestone(resp):
    if isinstance(resp, dict) and isinstance(resp.get("milestone"), dict):
        out = dict(resp)
        out["milestone"] = _normalize_milestone_states(resp["milestone"])
        return out
    return resp


def _gitcode_milestone_number_exists(owner: str, repo: str, number: int,
                                     user: dict, p: str) -> tuple[bool, list[int]]:
    token = _repo_token(owner, repo, user, p)
    found = False
    numbers: list[int] = []
    prev_page = None
    for page in range(1, _MILESTONE_SCAN_MAX_PAGES + 1):
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/milestones",
                                           {"state": "all", "page": page,
                                            "per_page": _MILESTONES_MAX_PER_PAGE}, p), token)
        if not isinstance(data, list) or not data:
            break
        if data == prev_page:
            break
        prev_page = data
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                n = int(item.get("number"))
            except (TypeError, ValueError):
                continue
            if n not in numbers:
                numbers.append(n)
            if n == number:
                found = True
    return found, numbers

_DATE_ONLY_RE = _re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _same_milestone_number(a, b) -> bool:
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


def _milestone_id_needs_canonicalization(item) -> bool:
    if not isinstance(item, dict):
        return False
    _id = item.get("id")
    _number = item.get("number")
    if _id is None:
        return True
    return _number is not None and _same_milestone_number(_id, _number)


def _canonicalize_created_milestone(owner: str, repo: str, data, user: dict, p: str):
    out = _normalize_milestone_states(data)
    if not _milestone_id_needs_canonicalization(out):
        return out
    _number = out.get("number")
    if _number is None:
        return out
    try:
        items = _fetch_gitcode_milestones(owner, repo, user, p)
    except Exception as e:
        log.warning(f"milestones create: canonicalize id via list failed: {e}")
        return out
    for item in items:
        if isinstance(item, dict) and _same_milestone_number(item.get("number"), _number):
            return item
    return out




_DATE_HEAD_RE = _re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ](.+))?$")


def _milestone_due_on_invalid(provider: str, due: str) -> HTTPException:
    return HTTPException(status_code=400, detail={
        "code": 400,
        "message": (f"'{provider}' 里程碑 due_on 格式非法：{due!r}。仅支持 'YYYY-MM-DD' "
                    f"或 ISO8601 日期时间（如 \"2026-11-30\" / "
                    f"\"2026-11-30T00:00:00Z\"，GitCode 取日期部分归一、不做时区换算）；不接受 "
                    f"\"2026/11/30\" 等非 ISO 分隔格式或非法日历日期。")})


def _validate_milestone_due_on(provider: str, due: str) -> str:
    m = _DATE_HEAD_RE.match(due)
    if not m:
        raise _milestone_due_on_invalid(provider, due)
    date_part, time_part = m.group(1), m.group(2)
    try:
        _dt.date.fromisoformat(date_part)
    except ValueError:
        raise _milestone_due_on_invalid(provider, due)
    if time_part:
        try:
            _dt.datetime.fromisoformat(due.replace("Z", "+00:00"))
        except ValueError:
            raise _milestone_due_on_invalid(provider, due)
    return date_part


def _milestone_by_number(milestones, number):
    target = str(number)
    for m in milestones:
        if not isinstance(m, dict) or m.get("number") is None:
            continue
        if str(m.get("number")) == target:
            return m
    return None


def _milestone_due_day(value) -> str:
    s = str(value or "").strip()
    return s[:10] if len(s) >= 10 else s


def _milestone_by_id(milestones, milestone_id):
    if milestone_id is None:
        return None
    try:
        want = int(milestone_id)
    except (TypeError, ValueError):
        return None
    for m in milestones:
        if not isinstance(m, dict) or m.get("id") is None:
            continue
        try:
            if int(m.get("id")) == want:
                return m
        except (TypeError, ValueError):
            continue
    return None


def _backfill_milestone_payload(number: int, payload: dict, current, *,
                                needs_full: bool, preserve_state: bool):
    """Backfill GitCode PATCH required fields / preserved state from the read-back milestone."""
    if current is None:
        missing = []
        if needs_full and "title" not in payload:
            missing.append("title")
        if needs_full and "due_on" not in payload:
            missing.append("due_on")
        if preserve_state:
            missing.append("state")
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": (f"更新里程碑 #{number} 需回填 {'/'.join(missing)}，"
                        f"但读回未找到该里程碑（已删除或当前身份不可见）；"
                        f"无法补齐上游 PATCH 字段。")})
    if needs_full and "title" not in payload:
        title = str(current.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"更新里程碑 #{number} 需回填 title，但读回 title 为空"
                            f"（上游数据异常）；无法补齐上游 PATCH 必填字段。")})
        payload["title"] = title
    if needs_full and "due_on" not in payload:
        current_due = str(current.get("due_on") or "").strip()
        if not current_due:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"更新里程碑 #{number} 需回填 due_on，但读回 due_on 为空"
                            f"（该里程碑从未设置截止日）；请显式传 due_on。")})
        payload["due_on"] = current_due
    if not preserve_state:
        return None
    state = _milestone_state_value(current)
    if not state:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": (f"更新里程碑 #{number} 需回填 state 以保留既有状态，"
                        f"但读回 state={current.get('state')!r} 缺失或非法；"
                        f"无法保证省略 state 不改动状态，请检查该里程碑或显式传 state。")})
    payload["state"] = state
    return state


def _verify_milestone_writeback(owner: str, repo: str, user: dict, p: str,
                                resp, target_due: str, *, number=None,
                                expected_state=None):
    if (not isinstance(resp, dict) or "error" in resp
            or not _pflag(p, "MILESTONE_VERIFY_READBACK")):
        return resp
    check_due = bool(target_due and _pflag(p, "MILESTONE_DUE_ON_REQUIRED"))
    if target_due and not _pflag(p, "MILESTONE_DUE_ON_REQUIRED") and not resp.get("due_on"):
        log.warning(f"milestone due_on 回显缺失（{p}）且非回读校验平台：保留写入响应")
    if not check_due and not expected_state:
        return resp
    resp_state = _milestone_state_value(resp)
    state_ok = not expected_state or resp_state == expected_state
    due_ok = (not check_due or bool(
        resp.get("due_on")
        and _milestone_due_day(resp.get("due_on")) == _milestone_due_day(target_due)))
    if state_ok and due_ok:
        return resp
    num = number if number is not None else resp.get("number")
    if num is None:
        return resp
    items = _milestone_readback(owner, repo, user, p, num,
                               purpose="milestone 写后回读校验失败")
    found = _locate_milestone(items, num)
    if found is None:
        log.warning(f"milestone 写后回读未命中 #{num}（{p} {owner}/{repo}，"
                    f"请求 due_on={target_due!r} state={expected_state!r}）：保留写入响应")
        return resp
    if expected_state:
        got_state = _milestone_state_value(found)
        if got_state != expected_state:
            raise HTTPException(status_code=422, detail={
                "code": 422,
                "message": (f"里程碑 #{num} 的 state 未保持：请求省略 state 时应保留 "
                            f"{expected_state!r}，回读 {got_state!r}。上游返回成功但回读 state "
                            f"与写入前不一致（上游可能将省略的 state 重置为 open）；"
                            f"已显式报错，避免静默改变里程碑状态。")})
    if check_due:
        got = found.get("due_on")
        if _milestone_due_day(got) != _milestone_due_day(target_due):
            raise HTTPException(status_code=422, detail={
                "code": 422,
                "message": (f"里程碑 #{num} 的 due_on 未落库：请求 {target_due!r}，"
                            f"回读 {got!r}。上游返回成功但回读 due_on 与请求不一致"
                            f"（可能静默忽略或读回滞后；已显式报错，避免误以为排期已生效）。")})
    merged = dict(resp)
    merged.update(found)
    return merged


def _milestone_readback(owner: str, repo: str, user: dict, p: str, number,
                        *, purpose: str):
    try:
        _single = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/milestones/{number}", None, p),
                           _repo_token(owner, repo, user, p))
        if isinstance(_single, dict) and (_single.get("number") is not None or _single.get("id") is not None):
            return [_single]
        if isinstance(_single, list) and _single:
            return _single
    except HTTPException as e:
        if e.status_code != 404:
            raise
    except Exception as _e:
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": f"{purpose}（#{number}，上游不可用）：{_e}"})
    try:
        return _fetch_gitcode_milestones(owner, repo, user, p, want=number)
    except HTTPException:
        raise
    except Exception as _e:
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": f"{purpose}（#{number}，上游不可用）：{_e}"})


def _locate_milestone(items, number):
    return _milestone_by_number(items, number)

def _milestone_due_on(provider: str, due_on: str, *, required: bool = False) -> str:
    due = (due_on or "").strip()
    if not due:
        if required and _pflag(provider, "MILESTONE_DUE_ON_REQUIRED"):
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"'{provider}' 创建里程碑必须提供 due_on（到期日）：该上游 due_on "
                            f"不可为空（空值返回 400 \"due_on must not be empty\"）；"
                            f"GitHub 可省略（due_on 可选）。示例：\"2026-12-31\"。")})
        return ""
    date_part = _validate_milestone_due_on(provider, due)
    if _pflag(provider, "MILESTONE_DUE_DATE_ONLY"):
        return date_part
    if _pflag(provider, "MILESTONE_DUE_TIME_ONLY"):
        return due if len(due) > 10 else f"{date_part}T00:00:00Z"
    return due


_MILESTONES_FETCH_PER_PAGE = 100
_MILESTONES_FETCH_MAX_PAGES = 20


def _milestones_envelope_schema() -> dict:
    return {"responses": {"200": {"content": {"application/json": {"schema": {"oneOf": [
        {"type": "object", "properties": {
            "milestones": {"type": "array", "items": {}},
            "total": {"type": "integer"},
            "page": {"type": "integer"},
            "per_page": {"type": "integer"},
            "has_more": {"type": "boolean"}}},
        {"type": "array", "items": {}},
    ]}}}}}}


@router.get("/{owner}/{repo}/milestones", operation_id="gitrepo_milestones",
            summary="List milestones",
            description="Lists repository milestones (state filter: open/closed/all). "
                        "Issue #2082 paging (semantics unified with issues_list/issues_mine): "
                        "page is 1-based; per_page defaults to 20, is clamped to a max of 100 "
                        "and 0 means explicit full list. The server fetches all upstream pages "
                        "(per_page=100 each) and slices locally, so `total`/`has_more` reflect "
                        "the full filtered set — long lists are no longer silently truncated. "
                        "Default response is the envelope {milestones, total, page, per_page, "
                        "has_more}; `shape=array` keeps the legacy top-level array (full list) "
                        "for one compatibility version. "
                        "Optional title filter narrows by milestone title (server-side). "
                        "Returned items' `state` field is normalized to open/closed "
                        "(upstream `active`/`opened` is mapped to `open`).",
            openapi_extra=_milestones_envelope_schema())
def list_milestones(owner: str, repo: str, state: str = Query("all",
                    description="Filter: open/closed/all (upstream rejects other values)"),
                    page: int = Query(1, ge=1, description="页码（1-based）"),
                    per_page: int = Query(20, ge=0, description="每页条数；默认 20；0=显式全量；上限 100，超限夹取"),
                    shape: str = Query("envelope", pattern="^(array|envelope)$",
                                       description="出参形态：envelope={milestones,total,page,per_page,has_more}（默认）；"
                                                   "array=顶层数组全量（兼容期逃生口，jq '.[]' 直接可用）"),
                    title: str = Query("", description="Optional filter by milestone title"),
                    user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    token = _repo_token(owner, repo, user, p)
    page = max(1, int(page))
    per_page = max(0, min(int(per_page), _MILESTONES_FETCH_PER_PAGE))
    items: list = []
    for page_no in range(1, _MILESTONES_FETCH_MAX_PAGES + 1):
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/milestones",
                                           {"state": state, "page": page_no,
                                            "per_page": _MILESTONES_FETCH_PER_PAGE}, p),
                        token)
        if not isinstance(data, list):
            break
        items.extend(data)
        if len(data) < _MILESTONES_FETCH_PER_PAGE:
            break
    else:
        log.warning(f"gitrepo_milestones: upstream fetch hit page cap "
                    f"({_MILESTONES_FETCH_MAX_PAGES}) for {owner}/{repo}")
    if title:
        _tl = title.strip().lower()
        items = [it for it in items if _tl in str((it or {}).get("title") or "").lower()]
    items = _normalize_milestone_states(items)
    if shape == "array":
        return items
    total = len(items)
    if per_page <= 0:
        return {"milestones": items, "total": total, "page": 1, "per_page": 0, "has_more": False}
    window = items[(page - 1) * per_page: page * per_page]
    has_more = (page - 1) * per_page + len(window) < total
    return {"milestones": window, "total": total, "page": page, "per_page": per_page,
            "has_more": has_more}


@router.post("/{owner}/{repo}/milestones", operation_id="gitrepo_milestones_create", summary="Create milestone", description="Creates a repository milestone (title required; due_on is REQUIRED on GitCode/Gitee and optional on GitHub; due_on accepts YYYY-MM-DD or ISO8601 datetime — non-ISO input rejected locally with a readable 400). Provider passthrough, returns the created milestone with id; returned `state` is normalized to open/closed (active→open).", openapi_extra=_write_idempotency_contract())
@audited
def create_milestone(owner: str, repo: str, body: MilestoneCreateBody,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_MILESTONES_WRITE)
    due_on = _milestone_due_on(p, body.due_on, required=True)
    payload = {k: v for k, v in
               {"title": body.title, "description": body.description,
                "due_on": due_on}.items() if v != ""}
    try:
        data = _vcs_req(p, "POST", _vcs_url(owner, repo, "/milestones", None, p),
                        _repo_token(owner, repo, user, p), payload)
    except HTTPException as e:
        raise _structured_write_403(e, CAP_MILESTONES_WRITE, auth_type_of(user),
                                    _MILESTONE_WRITE_ACTION_HINT)
    if (_pflag(p, "MILESTONE_DUE_ON_REQUIRED") and isinstance(data, dict)
            and not data.get("due_on") and due_on):
        _num = data.get("number")
        if _num is None:
            _num = data.get("id")
        if _num is None:
            _num = _milestone_id_from_url(data.get("url"))
        if _num is not None:
            try:
                items = _milestone_readback(owner, repo, user, p, _num,
                                            purpose="milestone due_on 回读校验失败")
                created = _locate_milestone(items, _num) if items else None
                if isinstance(created, dict):
                    if created.get("due_on"):
                        data = {**data, "due_on": created["due_on"]}
                    elif due_on:
                        raise HTTPException(status_code=422, detail={
                            "code": 422,
                            "message": (f"里程碑 #{_num} 的 due_on 未落库：请求 {due_on!r}，"
                                        f"回读 {created.get('due_on')!r}。上游返回成功但未持久化"
                                        f"（静默忽略）；已显式报错，避免误以为排期已生效。")})
                else:
                    log.warning(f"milestone due_on 回读未命中 #{_num}（{p} {owner}/{repo}）：保留写入响应")
            except HTTPException as e:
                if e.status_code == 502:
                    log.warning(f"gitrepo_milestones: create due_on readback unavailable "
                                f"for {owner}/{repo} milestone #{_num}: {e.detail}")
                else:
                    raise
            except Exception as e:
                log.warning(f"gitrepo_milestones: create due_on readback failed "
                            f"for {owner}/{repo} milestone {_num}: {e}")
    if _pflag(p, "MILESTONE_CREATE_RESOLVE_ID"):
        return _canonicalize_created_milestone(owner, repo, data, user, p)
    return _normalize_milestone_states(data)


@router.patch("/{owner}/{repo}/milestones/{number}", operation_id="gitrepo_milestones_update", summary="Update milestone", description="Updates a repository milestone by number (title/description/due_on/state; empty fields are not passed through). Partial updates are supported: on upstreams whose PATCH requires non-empty title AND due_on (GitCode only — live-fire evidence; Gitee/GitHub do not declare that constraint), missing fields are automatically backfilled from a read-back of the current milestone, so passing only due_on (or any subset of fields) no longer triggers upstream 400 'title must not be empty' / 'due_on must not be empty'. On providers that declare state preservation (GitCode), a non-empty update omitting `state` reads the current state back (same read-back as field backfill), normalizes it to open/closed (active/opened→open) and sends it explicitly so upstream does not reset a closed milestone to open; missing/invalid read-back state fails closed with 400, while empty payloads and explicit `state` keep their previous behavior. due_on accepts 'YYYY-MM-DD' or an ISO8601 datetime (GitCode normalizes to the date part as supplied, no timezone conversion; GitHub keeps the datetime); non-ISO input and invalid calendar dates are rejected locally with a readable 400. After writing, on providers with read-back verification declared from live evidence (GitCode/GitHub) the milestone is read back to confirm due_on was persisted (upstream silent-ignore → 422; read-back upstream failure → 502, the write may have succeeded) and the response returns the persisted due_on; when `state` was omitted the persisted state is verified on the same read-back and a mismatch returns 422; `state` is normalized to open/closed (active→open).", openapi_extra=_write_idempotency_contract())
@audited
def update_milestone(owner: str, repo: str, number: int, body: MilestoneUpdateBody,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_MILESTONES_WRITE)
    due_on = _milestone_due_on(p, body.due_on)
    payload = {k: v for k, v in
               {"title": body.title, "description": body.description,
                "due_on": due_on, "state": body.state}.items() if v != ""}
    preserve_state = (bool(payload) and "state" not in payload
                      and _pflag(p, "MILESTONE_UPDATE_PRESERVE_STATE"))
    needs_full = bool(payload) and _pflag(p, "MILESTONE_UPDATE_FULL_REQUIRED") and (
        "title" not in payload or "due_on" not in payload)
    preserved_state = None
    if needs_full or preserve_state:
        items = _milestone_readback(owner, repo, user, p, number,
                                    purpose=f"{p} PATCH 里程碑读回失败（update_milestone）")
        current = _locate_milestone(items, number) if items else None
        preserved_state = _backfill_milestone_payload(
            number, payload, current, needs_full=needs_full, preserve_state=preserve_state)
    try:
        data = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/milestones/{number}", None, p),
                        _repo_token(owner, repo, user, p), payload)
    except HTTPException as e:
        raise _structured_write_403(e, CAP_MILESTONES_WRITE, auth_type_of(user),
                                    _MILESTONE_WRITE_ACTION_HINT)
    data = _verify_milestone_writeback(owner, repo, user, p, data, due_on, number=number,
                                       expected_state=preserved_state)
    return _normalize_milestone_states(data)



def _env_number(name: str, default, cast):
    _raw = (os.environ.get(name) or "").strip()
    if not _raw:
        return default
    try:
        _v = cast(_raw)
    except (TypeError, ValueError):
        log.warning(f"ignoring invalid {name}={_raw!r}, fallback to {default}")
        return default
    return _v if _v > 0 else default


_ISSUES_LIST_CACHE_TTL = _env_number("GRAPE_GITREPO_ISSUES_CACHE_TTL", 300.0, float)
_ISSUES_LIST_CACHE_MAX = _env_number("GRAPE_GITREPO_ISSUES_CACHE_MAX", 512, int)
_issues_list_cache: dict[tuple, tuple[float, Any]] = {}
_issues_list_cache_lock = threading.Lock()


def _issues_cache_scope(user: dict) -> str:
    if str(user.get("agent_type") or "") == "chat":
        return f"chat:{user.get('id') or 0}:{user.get('username') or ''}"
    return "bot"


def _issues_cache_key(provider: str, owner: str, repo: str, state: str,
                      page: int, per_page: int, scope: str) -> tuple:
    return (provider, (owner or "").lower(), (repo or "").lower(),
            state, page, per_page, scope)


def _issues_cache_get(key: tuple):
    if _ISSUES_LIST_CACHE_TTL <= 0:
        return None
    with _issues_list_cache_lock:
        entry = _issues_list_cache.get(key)
        if not entry:
            return None
        if entry[0] <= time.monotonic():
            _issues_list_cache.pop(key, None)
            return None
        return entry[1]


def _issues_cache_put(key: tuple, value):
    if _ISSUES_LIST_CACHE_TTL <= 0 or not isinstance(value, (list, dict)):
        return None
    try:
        _raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return None
    with _issues_list_cache_lock:
        if len(_issues_list_cache) >= max(16, _ISSUES_LIST_CACHE_MAX):
            for _k in list(_issues_list_cache)[: max(4, _ISSUES_LIST_CACHE_MAX // 4)]:
                _issues_list_cache.pop(_k, None)
        _issues_list_cache[key] = (time.monotonic() + _ISSUES_LIST_CACHE_TTL, _raw)
    return _raw


def clear_git_repo_issues_cache() -> int:
    with _issues_list_cache_lock:
        _n = len(_issues_list_cache)
        _issues_list_cache.clear()
    return _n


@router.get("/{owner}/{repo}/issues", operation_id="gitrepo_issues_list", summary="List issues", description="Lists repository issues (state open/closed/all filter, paged).")
def list_issues(owner: str, repo: str, state: str = Query("open"),
                page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=100),
                user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    state = translate_query_state(p, state)
    _token = _repo_token(owner, repo, user, p)
    _key = _issues_cache_key(p, owner, repo, state, page, per_page, _issues_cache_scope(user))
    _hit = _issues_cache_get(_key)
    if _hit is not None:
        return Response(content=_hit, media_type="application/json")
    _data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/issues",
                                        {"state": state, "page": page, "per_page": per_page}, p),
                     _token)
    _raw = _issues_cache_put(_key, _data)
    if _raw is not None:
        return Response(content=_raw, media_type="application/json")
    return _data


@router.post("/{owner}/{repo}/issues", status_code=201, operation_id="gitrepo_issues_create", summary="Create issue", description="Creates an issue (title/body/assignee/priority/issue_type). `priority` is an enterprise priority id (integer >= 1) and `issue_type` an enterprise type name (non-empty string); both are supported where the provider declares a native mapping (GitCode enterprise spaces, forwarded as `issue_severity`/`issue_type`) and are rejected with 422 on other providers instead of silently keeping the default. After creation the issue is read back: a requested field that did not persist returns 422 with the created issue number (read-back unavailable only logs a warning). Idempotent merge: when an incoming ticket matches an existing open issue, the existing Issue object is returned (201) with extra fields `created=false`, `merged=true`, `merged_into`, `matched_by`, `merge_note_posted`.", openapi_extra=_write_idempotency_contract())
def create_issue(owner: str, repo: str, body: IssueCreateBody, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    # Issue #7088：字段先归一/校验，未声明原生映射的平台在写前拒绝，避免静默默认值。
    from src.domains.runtime.vcs.issue_create_fields import (
        IssueFieldError, issue_body_not_applied_detail, issue_field_not_applied_detail,
        normalize_issue_body, prepare_issue_create_fields, verify_issue_create_result)
    try:
        _priority, _issue_type, _native_fields = prepare_issue_create_fields(
            p, body.priority, body.issue_type)
    except IssueFieldError as _field_err:
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "error_code": _field_err.code,
            "field": _field_err.field,
            "message": str(_field_err),
        })
    # Issue #372 §30: issue body 追加 grape-auto-comment 标记
    _capability_guard(owner, repo, user, p, CAP_ISSUES_CREATE)
    _body = (body.description or body.body or "")
    _guard_ctx = _release_guard_reject(user, operation="issues create", body=_body,
                                       operation_kind="issues_create",
                                       allow_cross_issue=body.allow_cross_issue,
                                       owner=owner, repo=repo, provider=p,
                                       source_repo=body.source_repo,
                                       source_issue=body.source_issue,
                                       cross_link=body.cross_link)
    _body = _with_cross_repo_source(_body, _guard_ctx)
    _intake_rk = _repo_key_for(p, owner, repo)
    # CS3-02: _write_token must be assigned before the _merged readback block
    # that references it (A14 idempotent merge path).
    _delegated_fields = (["assignee"]
                         if (_is_delegated_agent_caller(user) and body.assignee) else [])
    _write_token = _delegated_write_token(user, owner, repo, p, _delegated_fields)
    from src.domains.runtime.issue_intake import handle_incoming_ticket
    _transfer_markers = bool(
        body.cross_link or body.source_repo or body.source_issue
        or "## 父任务" in _body)
    _merged = handle_incoming_ticket(
        _intake_rk, body.title, _body, user,
        transfer_markers=_transfer_markers, shape="issue")
    if _merged:
        # A14: preserve 201 + Issue object contract for idempotent merge.
        # Read back the existing issue and attach merge metadata as extra fields.
        _merged_num = _merged.get("number") or _merged.get("issue_number")
        try:
            _merged_resp = _vcs_req(
                p, "GET", _vcs_url(owner, repo, f"/issues/{_merged_num}", None, p),
                _write_token)
            if isinstance(_merged_resp, dict):
                _merged_resp["created"] = False
                _merged_resp["merged"] = True
                _merged_resp["merged_into"] = _merged.get("merged_into")
                _merged_resp["matched_by"] = _merged.get("matched_by", "")
                _merged_resp["merge_note_posted"] = _merged.get("merge_note_posted", False)
                return _merged_resp
        except Exception as _me:
            log.warning(f"create_issue: merged issue readback failed "
                        f"{owner}/{repo}#{_merged_num}: {_me}")
        # A14: readback failed — raise attributable error instead of returning
        # a non-Issue envelope that breaks the 201 + Issue object contract.
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "error_code": "merged_issue_readback_failed",
            "message": f"Issue #{_merged_num} was merged but could not be read back",
            "merged_into": _merged.get("merged_into"),
            "matched_by": _merged.get("matched_by", ""),
        })
    if _body and "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    neutral = {"title": body.title, "body": _body, "assignee": body.assignee}
    payload = translate_inbound(p, "issues", "create", neutral, {"owner_repo": f"{owner}/{repo}"})
    payload.update(_native_fields)
    # P1（fixw11）：create 套用 gitee v5 owner-path 契约（与 update 同款机制，
    # 复用 _issue_write_url/ISSUE_UPDATE_OWNER_PATH+ISSUE_BODY_REPO_BARE 能力位，
    # 勿另造）：POST /repos/{owner}/issues（路径无 repo 段，恒 404 'project or
    # enterprise' 的 repo 路径形态废弃），body 必带 repo=仓名（gitee 纯仓名 /
    # gitcode 历史全称，与 update 端点同派生）。
    if _pflag(p, "ISSUE_UPDATE_OWNER_PATH"):
        payload.setdefault("repo", repo if _pflag(p, "ISSUE_BODY_REPO_BARE") else f"{owner}/{repo}")
        _url = _issue_write_url(owner, repo, None, p)
    else:
        _url = _vcs_url(owner, repo, "/issues", None, p)
    resp = _vcs_req(p, "POST", _url, _write_token, payload)
    # Issue #7088：上游可能 200 静默忽略字段 → 写后回读是唯一可信判据。先算出
    # 不一致，但要等台账入账后再抛 422：已建单必须可按号对账，不能脱离台账。
    _want_readback = bool(_native_fields) or bool(normalize_issue_body(_body))
    _verification = None
    _rb_num = None
    if _want_readback:
        if isinstance(resp, dict):
            _rb_num = resp.get("number") or resp.get("iid") or resp.get("id")
        if _rb_num in (None, ""):
            log.warning(f"create_issue readback skipped (no issue number) "
                        f"{owner}/{repo} provider={p}")
        else:
            def _read_issue():
                return _vcs_req(
                    p, "GET", _vcs_url(owner, repo, f"/issues/{_rb_num}", None, p),
                    _write_token)

            def _compensate_body():
                _comp_payload = translate_inbound(
                    p, "issues", "update", {"body": _body},
                    {"owner_repo": f"{owner}/{repo}"})
                if _pflag(p, "ISSUE_UPDATE_OWNER_PATH"):
                    _comp_payload.setdefault(
                        "repo", repo if _pflag(p, "ISSUE_BODY_REPO_BARE")
                        else f"{owner}/{repo}")
                    _comp_payload.setdefault("title", body.title)
                _vcs_req(p, "PATCH", _issue_write_url(owner, repo, _rb_num, p),
                         _write_token, _comp_payload)

            _verification = verify_issue_create_result(
                _rb_num, sent_body=_body, priority=_priority, issue_type=_issue_type,
                read_issue=_read_issue, update_body=_compensate_body,
                warn=lambda _msg: log.warning(
                    f"create_issue {_msg} {owner}/{repo} provider={p}"))
    # Issue #453 代发台账（S12 写入点1）：建 Issue 入账，webhook 回流按编号对账
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        _rk = _repo_key_for(p, owner, repo)
        _cid = extract_content_id(resp, "issue")
        record_outbound(p, _rk, "issue", _cid, issue_number=_cid,
                        content_hash=content_hash_md5(_body))
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_issue) failed: {_e}")
    if _verification and _verification.field_problem:
        raise HTTPException(
            status_code=422,
            detail=issue_field_not_applied_detail(
                _rb_num, _verification.field_problem))
    if _verification and _verification.body_problem:
        raise HTTPException(
            status_code=422,
            detail=issue_body_not_applied_detail(
                _rb_num, _verification.body_problem,
                compensated=_verification.body_compensated))
    return resp


def _platform_issue_sync_gap(owner: str, repo: str, number, provider: str) -> dict | None:
    try:
        from src.domains.runtime.vcs.issue_sync_gap import platform_issue_row
        from src.domains.runtime.routes.issues import _repo_keys_of

        repo_key = _repo_key_for(provider, owner, repo)
        row = platform_issue_row(_repo_keys_of(owner, repo) or [repo_key], number)
    except Exception as exc:
        log.warning(f"git-repo issues sync-gap check failed {owner}/{repo}#{number}: {exc}")
        return None
    if not row:
        return None
    return {"repo_key": str(row.get("repo_key") or repo_key), "row": row}


def _vcs_issue_missing_exception(exc: HTTPException, gap: dict, number) -> HTTPException:
    from src.domains.runtime.vcs.issue_sync_gap import sync_gap_detail
    from src.kernel.upstream_repo import (
        FAILURE_LAYER_GIT_REPO_API,
        REASON_VCS_ISSUE_MISSING,
        UPSTREAM_REPO_UNAVAILABLE,
        UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE,
        build_error_payload,
        failure_enrichment,
    )

    detail = dict(exc.detail or {}) if isinstance(exc.detail, dict) else {"message": str(exc.detail or "")}
    _repo_key = str(gap.get("repo_key") or "")
    _gap = sync_gap_detail(_repo_key, number)
    detail.update(_gap)
    _enrich = failure_enrichment(
        detail.get("message") or "", error_code=UPSTREAM_REPO_UNAVAILABLE,
        reason=REASON_VCS_ISSUE_MISSING, http_status=exc.status_code,
        vcs_error_code=_gap.get("vcs_error_code") or "VCS_ISSUE_MISSING",
        ledger_vcs_mismatch=True, repo_key=_repo_key,
        failure_layer=FAILURE_LAYER_GIT_REPO_API)
    _payload = build_error_payload(
        status_code=exc.status_code, text=str(detail.get("message") or ""),
        repo_key=_repo_key, layer=FAILURE_LAYER_GIT_REPO_API,
        reason=REASON_VCS_ISSUE_MISSING,
        vcs_error_code="VCS_ISSUE_MISSING", platform_issue_exists=True,
        ledger_vcs_mismatch=True, issue_number=number)
    detail.update(_enrich)
    detail["error_code"] = _gap["error_code"]
    detail["error_type"] = UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE
    detail["upstream_repo_unavailable"] = True
    detail["failure_category"] = UPSTREAM_REPO_UNAVAILABLE
    detail["canonical_error_code"] = UPSTREAM_REPO_UNAVAILABLE
    detail["diagnostic"] = _payload["diagnostic"]
    detail["patch_delivery"] = _payload["patch_delivery"]
    detail["message"] = (
        f"平台台账存在 Issue #{number}，但代码托管平台侧无此 Issue（平台/VCS 同步缺口）；"
        f"判定 error_code={_gap['error_code']}（上游仓库不可用），不要按「Issue 不存在」重试"
    )
    detail.setdefault("code", exc.status_code)
    return HTTPException(status_code=exc.status_code, detail=detail, headers=exc.headers)


def _record_platform_fallback_comment(owner: str, repo: str, number, body_text: str,
                                      user: dict, provider: str,
                                      repo_key: str | None = None) -> int:
    from datetime import datetime, timezone
    from src.domains.runtime.event_store import append_event

    repo_key = repo_key or _repo_key_for(provider, owner, repo)
    _actor = str((user or {}).get("username") or (user or {}).get("login") or "unknown")
    _ts = datetime.now(timezone.utc).isoformat()
    _seq = int(append_event(
        repo_key=repo_key,
        event_type="issue_comment",
        title=f"平台降级评论: Issue #{number}",
        issue_id=f"#{number}",
        agent_type="",
        source="platform_fallback",
        actor=_actor,
        summary=body_text,
        payload={
            "comment_body": body_text,
            "issue_number": str(number),
            "degraded": True,
            "degraded_from": "vcs_issue_missing",
            "vcs_check": "missing",
            "time": _ts,
        },
        status="completed",
    ) or 0)
    if _seq <= 0:
        raise RuntimeError(
            f"platform fallback comment write failed: append_event seq={_seq} "
            f"({repo_key}#{number})")
    return _seq


@router.get("/{owner}/{repo}/issues/{number}", operation_id="gitrepo_issues_get", summary="Get issue", description="Returns a single issue.")
def get_issue(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
              p: str = Depends(_provider)):
    _reset_credential_notice()
    from src.domains.runtime.vcs import issue_poll_breaker as _breaker
    from src.kernel.repo_key import to_repo_key as _trk
    _caller_rk = _trk(f"{owner}/{repo}", p)
    try:
        _backoff_status = _breaker.caller_backoff_status(
            _caller_rk, operation="issue_read")
    except Exception:
        _backoff_status = None
    if _backoff_status:
        raise HTTPException(
            status_code=_backoff_status,
            detail={"code": _backoff_status,
                    "message": ("upstream permanently failed for this credential; "
                                "request short-circuited during caller backoff")})
    try:
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p), _repo_token(owner, repo, user, p))
    except HTTPException as _exc:
        if _exc.status_code == 404:
            _gap = _platform_issue_sync_gap(owner, repo, number, p)
            if _gap:
                raise _vcs_issue_missing_exception(_exc, _gap, number)
        if _is_permanent_upstream_status(_exc.status_code):
            try:
                _breaker.note_caller_error(_caller_rk, _exc.status_code,
                                           operation="issue_read")
            except Exception:
                pass
        raise
    try:
        _breaker.note_caller_recovery(_caller_rk, operation="issue_read")
    except Exception:
        pass
    if isinstance(resp, dict):
        try:
            from src.domains.runtime.issues_center import (
                rewrite_pending_attachment_urls, _ATTACH_SYNC_URL_EXPIRES)
            for _k in ("body", "description"):
                _txt = resp.get(_k)
                if isinstance(_txt, str) and "pending/" in _txt:
                    resp[_k] = rewrite_pending_attachment_urls(
                        _txt, owner, repo, number, expires=_ATTACH_SYNC_URL_EXPIRES)
        except Exception as _e:
            log.warning(f"issue body pending-link rewrite failed {owner}/{repo}#{number}: {_e}")
    return _attach_credential_notice(_normalize_issue_milestone(resp), user, p, owner, repo)


@router.patch("/{owner}/{repo}/issues/{number}", operation_id="gitrepo_issues_update", summary="Update an issue", description="Updates an issue (labels/assignee/milestone/state/body). GitCode: milestone_id prefers the milestone `id` and also accepts `number` (Issue #1005); the resolved milestone is sent upstream as `milestone`, PATCH auto-fills required repo/title. GitHub: milestone_id maps to the upstream `milestone` field (milestone number). The milestone is pre-validated before write and the existing value is preserved/rolled back on failure; success is read-back verified and echoed. Failure semantics are distinguishable instead of a generic 502: 400 when the milestone does not exist / is not visible, 403 when the caller lacks permission, 422 when upstream accepted the PATCH but ignored the milestone. Read-back verification is response-shape independent: a 200 with an empty body, an array body or an error envelope is verified against the read-back issue as well, so a silently-ignored milestone can never come back as 200 (Issue #3613). Upstream real failures still return 5xx.", openapi_extra=_issue_update_openapi_extra())
@audited
def update_issue(owner: str, repo: str, number: int | str, body: IssueUpdateBody,
                 user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_ISSUES_UPDATE)
    _body = body.body or ""
    _release_guard_reject(user, operation=f"issues update #{number}", target_issue=number,
                          operation_kind="issues_update", target_ident=str(number),
                          body=_body, allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    # 端到端全 AI：agent 只能改元数据 + 追加正文；state 变更与正文改写在本端点拒绝
    # （关闭走 /issues/{n}/close 专用端点）；reopen 改为登记人工审批，不再裸 403。
    _is_agent = _is_agent_caller(user)
    _state_in = str(body.state or "").strip().lower()
    if _is_agent and _state_in:
        if _state_in in ("reopen", "open", "opened"):
            _extra = set(body.model_dump(exclude_defaults=True)) - {"state", "allow_cross_issue"}
            if _extra:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "reopen_approval_exclusive",
                    "message": f"reopen 审批请求只接受 state 字段，不能同时携带 {sorted(_extra)}；"
                               "元数据请另发一次 PATCH。"})
            from src.domains.runtime.vcs.release_guard import resolve_session_task_issue
            from src.kernel.issue_ident import native_issue_number

            _task_issue = resolve_session_task_issue(user)
            _same_issue = (_task_issue is not None
                           and str(native_issue_number(number)) == str(_task_issue))
            if not _same_issue:
                raise _agent_issue_state_denied(number)
            try:
                _approval_body = _request_reopen_approval(user, p, owner, repo, number, _state_in)
            except _approvals.ReopenApprovalError as e:
                raise HTTPException(status_code=e.status, detail=e.detail())
            return Response(
                content=json.dumps(_approval_body, ensure_ascii=False),
                status_code=202, media_type="application/json")
        raise _agent_issue_state_denied(number)
    _delegated = _is_delegated_agent_caller(user)
    _delegated_fields = [name for name, val in (("labels", body.labels),
                                                ("assignee", body.assignee))
                         if _delegated and val]
    _pre_issue = None
    if _body:
        try:
            _pre_issue = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                                  _repo_token(owner, repo, user, p))
        except HTTPException:
            raise
        except Exception as _e:
            log.warning(f"issue body readback (update_issue #{number}) failed: {_e}")
            _pre_issue = None
        if isinstance(_pre_issue, dict) and _pre_issue.get("body") == _body:
            _body = ""
        if _is_agent and _body:
            if not isinstance(_pre_issue, dict) or "body" not in _pre_issue:
                raise _agent_write_error(
                    "issue_body_readback_required",
                    f"会话 token 追加正文前必须能读回 Issue #{number} 的当前正文（本次读回失败），"
                    f"无法校验「只追加」，已拒绝。可稍后重试，或改为只写元数据。",
                    degradation="重试；持续失败请人工以用户级凭据写正文。")
            _agent_issue_body_append_only(str(_pre_issue.get("body") or ""), _body)
    if _body and "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    _state = body.state or ""
    if _state:
        _state = str(_state).strip().lower()
        if _state not in _UPDATE_STATE_NEUTRAL:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"'state': input must in [reopen, close] "
                           f"(aliases: open, opened, closed are accepted and mapped)"})
    neutral = {
        "labels": _provider_labels(p, body.labels),
        "assignee": body.assignee,
        "milestone_id": body.milestone_id or None,
        "state": _state,
        "body": _body,
    }
    payload = translate_inbound(p, "issues", "update", neutral, {"owner_repo": f"{owner}/{repo}"})
    _want_milestone = bool(body.milestone_id)
    _resolved_milestone = None
    _resolved_number = None
    if _pflag(p, "MILESTONE_ID_RESOLVE_TO_NUMBER") and _want_milestone:
        _milestones = _fetch_gitcode_milestones(owner, repo, user, p, want=body.milestone_id, want_id=True)
        _resolved_milestone = _resolve_gitcode_milestone(_milestones, body.milestone_id)
        if _resolved_milestone is None:
            _available = []
            for _m in _milestones:
                if not isinstance(_m, dict) or _m.get("number") is None:
                    continue
                _n = str(_m.get("number"))
                if _n not in _available:
                    _available.append(_n)
            _avail_txt = ", ".join(_available[:20]) or "无"
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"milestone_id={body.milestone_id} 不存在：可访问的里程碑列表中未找到 "
                           f"id/number 匹配项（里程碑已删除或当前身份无权限查看）。"
                           f"合法取值来源为 `grape git-repo milestones` 返回的 `id`（优先）或 `number` 字段。"
                           f"当前仓库可用 number: {_avail_txt}"})
        try:
            _resolved_number = int(_resolved_milestone.get("number"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail={
                "code": 422,
                "message": f"milestone_id={body.milestone_id} 匹配到里程碑但缺少可用 number，无法写上游 PATCH"})
        payload["milestone"] = _resolved_number
    _owner_path = _pflag(p, "ISSUE_UPDATE_OWNER_PATH")
    if _owner_path and (_want_milestone or "title" not in payload):
        payload.setdefault("repo", repo if _pflag(p, "ISSUE_BODY_REPO_BARE") else f"{owner}/{repo}")
        if _pre_issue is None:
            try:
                _pre_issue = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                                      _repo_token(owner, repo, user, p))
            except HTTPException:
                raise
            except Exception as _e:
                raise HTTPException(status_code=502, detail={
                    "code": 502,
                    "message": f"{p} PATCH 必填 title 回取失败（update_issue #{number}）：{_e}"})
        if "title" not in payload:
            _title = str(_pre_issue.get("title") or "").strip() if isinstance(_pre_issue, dict) else ""
            if not _title:
                raise HTTPException(status_code=502, detail={
                    "code": 502,
                    "message": f"{p} PATCH 必填 title 回取为空（update_issue #{number}），无法补齐必填字段"})
            payload["title"] = _title
    _before_ms_num = None
    if _pflag(p, "MILESTONE_ID_RESOLVE_TO_NUMBER") and _want_milestone:
        _before_ms = _pre_issue.get("milestone") if isinstance(_pre_issue, dict) else None
        _before_raw = _before_ms.get("number") if isinstance(_before_ms, dict) else _before_ms
        try:
            _before_ms_num = int(_before_raw) if _before_raw is not None else None
        except (TypeError, ValueError):
            _before_ms_num = None
    _write_token = _delegated_write_token(user, owner, repo, p, _delegated_fields)
    resp = _vcs_req(p, "PATCH", _issue_write_url(owner, repo, number, p),
                    _write_token, payload)
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        _rk = _repo_key_for(p, owner, repo)
        if _body:
            record_outbound(p, _rk, "issue_edit", str(number),
                            issue_number=str(number), content_hash=content_hash_md5(_body))
        else:
            record_outbound(p, _rk, "issue_meta", str(number), issue_number=str(number))
    except Exception as _e:
        log.warning(f"outbound_ledger record (update_issue) failed: {_e}")
    try:
        from src.domains.runtime.vcs.api_client import invalidate_issue_readback
        invalidate_issue_readback(_repo_key_for(p, owner, repo), number)
    except Exception as _e:
        log.debug(f"issue readback cache invalidate (update_issue #{number}) skipped: {_e}")
    _upstream_err = resp.get("error") if isinstance(resp, dict) else None
    if _want_milestone and _pflag(p, "MILESTONE_VERIFY_READBACK"):
        try:
            _after = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                              _repo_token(owner, repo, user, p))
        except HTTPException:
            raise
        except Exception as _e:
            raise HTTPException(status_code=502, detail={
                "code": 502,
                "message": f"milestone 回读校验失败（update_issue #{number}，上游不可用）：{_e}"})
        _ms = _after.get("milestone") if isinstance(_after, dict) else None
        _ms_raw = _ms.get("number") if isinstance(_ms, dict) else _ms
        try:
            _ms_num = int(_ms_raw) if _ms_raw is not None else None
        except (TypeError, ValueError):
            _ms_num = None
        _target = _resolved_number if _pflag(p, "MILESTONE_ID_RESOLVE_TO_NUMBER") else body.milestone_id
        if _ms_num != _target:
            _cur = _ms_num if _ms_num is not None else "空"
            _rollback_note = ""
            if _pflag(p, "MILESTONE_ID_RESOLVE_TO_NUMBER") and _before_ms_num is not None and _ms_num != _before_ms_num:
                _rollback_ok = False
                try:
                    _vcs_req(p, "PATCH", _issue_write_url(owner, repo, number, p),
                             _repo_token(owner, repo, user, p),
                             {"repo": repo if _pflag(p, "ISSUE_BODY_REPO_BARE") else f"{owner}/{repo}",
                              "title": payload.get("title", ""), "milestone": _before_ms_num})
                    _rollback_ok = True
                except Exception as _re:
                    log.warning(f"milestone rollback (update_issue #{number}) failed: {_re}")
                    _rollback_note = f"；回滚原 milestone={_before_ms_num} 失败"
                if _rollback_ok:
                    try:
                        _rolled = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                                           _repo_token(owner, repo, user, p))
                        _rolled_ms = _rolled.get("milestone") if isinstance(_rolled, dict) else None
                        _rolled_raw = _rolled_ms.get("number") if isinstance(_rolled_ms, dict) else _rolled_ms
                        try:
                            _rolled_num = int(_rolled_raw) if _rolled_raw is not None else None
                        except (TypeError, ValueError):
                            _rolled_num = None
                    except Exception as _re:
                        log.warning(f"milestone rollback readback (update_issue #{number}) failed: {_re}")
                        _rollback_note = (f"；已请求回滚为原 milestone={_before_ms_num}，"
                                          f"但回读确认失败，未确认恢复")
                    else:
                        if _rolled_num == _before_ms_num:
                            _rollback_note = f"；已回滚为原 milestone={_before_ms_num}"
                        else:
                            _rolled_txt = _rolled_num if _rolled_num is not None else "空"
                            _rollback_note = (f"；回滚原 milestone={_before_ms_num} 后回读仍为 "
                                              f"{_rolled_txt}，原值未恢复")
            raise HTTPException(status_code=422, detail={
                "code": 422,
                "message": f"milestone_id={body.milestone_id} 未生效（上游忽略）：上游 PATCH 返回 200 但回读校验 "
                           f"milestone={_cur}（与请求不一致——新值可能被上游静默忽略）。"
                           f"合法取值来源为 `grape git-repo milestones` 返回的 `id`（优先）或 `number` 字段"
                           f"{_rollback_note}"
                           + (f"；上游 PATCH 响应携带 error: {_upstream_err}" if _upstream_err else "")})
        resp = dict(resp) if isinstance(resp, dict) else {"milestone": None}
        resp["milestone"] = _normalize_milestone_states(_ms)
        if _upstream_err:
            resp["warnings"] = [
                f"上游 PATCH 响应携带 error（{_upstream_err}），"
                f"但回读校验 milestone 已与请求一致，以回读为准"]
    return resp


@router.post("/{owner}/{repo}/issues/{number}/close", operation_id="gitrepo_issues_close", summary="Close issue", description="Closes an issue on the Git provider. Provider-adapted: GitHub PATCH state=closed; GitCode PATCH state=close with the required repo/title (title auto-fetched). Returns the updated issue, or 502 if the provider does not apply the close.", openapi_extra=_write_idempotency_contract())
@audited
def close_issue(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_ISSUES_UPDATE, "repo.issue.close")
    _release_guard_reject(user, operation=f"issues close #{number}", target_issue=number,
                          operation_kind="issues_close", target_ident=str(number),
                          owner=owner, repo=repo, provider=p)
    if _is_agent_caller(user):
        log.info(
            "agent issue close: repo=%s issue=%s agent_type=%s task=%s",
            f"{owner}/{repo}", number, str((user or {}).get("agent_type") or ""),
            str((user or {}).get("session_key") or ""))
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient(p, _repo_token(owner, repo, user, p), owner, repo)
    resp = client.close_issue(number)
    if isinstance(resp, dict) and resp.get("error"):
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"关闭 Issue 失败: {resp.get('error')}"})
    return resp


_COMMENTS_FETCH_PER_PAGE = 100
_COMMENTS_FETCH_MAX_PAGES = 20


def _comments_envelope_schema() -> dict:
    return {"responses": {"200": {"content": {"application/json": {"schema": {"oneOf": [
        {"type": "object", "properties": {
            "comments": {"type": "array", "items": {}},
            "total": {"type": "integer"},
            "page": {"type": "integer"},
            "per_page": {"type": "integer"},
            "has_more": {"type": "boolean"},
            "truncated": {"type": "boolean",
                          "description": "true = 上游翻页触顶 20 页×100 条，集合可能不完整"},
            "credential_source": {"type": "string",
                                  "description": "本次原本使用的凭据域（user=用户本人凭据）"},
            "credential_used": {"type": "string",
                                "description": "实际生效的凭据域（oauth=同账号登录授权）"},
            "provider": {"type": "string"},
            "repo_key": {"type": "string"},
            "recovery": {"type": "string",
                         "description": "给人看的一句话，agent 原样转述即可，勿改写归因"}}},
        {"type": "array", "items": {}},
    ]}}}}}}


_COMMENTS_PAGE_SHAPE_ERROR = (
    "上游 issue comments 返回了非数组形态（错误包络/契约漂移）。为避免把上游错误"
    "静默当成「该 Issue 无评论」（total=0 与真的无评论不可区分），此处显式报错。")


def _iter_issue_comment_pages(owner: str, repo: str, number: "int | str", token: str,
                              p: str):
    prev_page = None
    for page_no in range(1, _COMMENTS_FETCH_MAX_PAGES + 1):
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}/comments",
                                           {"page": page_no,
                                            "per_page": _COMMENTS_FETCH_PER_PAGE}, p), token)
        if not isinstance(data, list):
            raise HTTPException(status_code=502, detail={
                "code": 502, "message": _COMMENTS_PAGE_SHAPE_ERROR,
                "upstream_type": type(data).__name__})
        if not data or data == prev_page:
            return
        prev_page = data
        yield page_no, data
        if len(data) < _COMMENTS_FETCH_PER_PAGE:
            return


def _fetch_all_issue_comments(owner: str, repo: str, number: "int | str", token: str,
                              p: str) -> "tuple[list, bool]":
    items: list = []
    truncated = False
    for page_no, data in _iter_issue_comment_pages(owner, repo, number, token, p):
        items.extend(data)
        if page_no == _COMMENTS_FETCH_MAX_PAGES and len(data) >= _COMMENTS_FETCH_PER_PAGE:
            truncated = True
    if truncated:
        log.warning(f"gitrepo_issues_comments_list: upstream fetch hit page cap "
                    f"({_COMMENTS_FETCH_MAX_PAGES}) for {owner}/{repo}#{number}; "
                    f"response flags truncated=true")
    return items, truncated


def _attach_credential_notice(payload, user, p: str, owner: str, repo: str):
    if not isinstance(payload, dict):
        return payload
    _notice = _take_credential_notice((user or {}).get("id"), p, f"{p}:{owner}/{repo}")
    return {**payload, **_notice} if _notice else payload


@router.get("/{owner}/{repo}/issues/{number}/comments", operation_id="gitrepo_issues_comments_list",
            summary="List issue comments",
            description="Lists comments on an issue. "
                        "Issue #4092 paging (semantics unified with issues_list/issues_mine/"
                        "gitrepo_milestones): page is 1-based; per_page defaults to 20, is clamped "
                        "to a max of 100 and 0 means explicit full list. The server fetches all "
                        "upstream pages (per_page=100 each) and slices locally, so `total`/"
                        "`has_more` reflect the full set — long comment chains are no longer "
                        "silently truncated. When upstream paging hits the safety cap "
                        "(20 pages × 100) the envelope carries `truncated=true` (total/has_more "
                        "then describe only the fetched subset). Default response is the envelope "
                        "{comments, total, page, per_page, has_more, truncated}; `shape=array` "
                        "keeps the legacy top-level array "
                        "(full list) for one compatibility version. Item order is the upstream "
                        "default (GitCode/GitHub: creation ascending), so the newest comment is the "
                        "last item of the last page — stable for 'latest' determination. A "
                        "non-array upstream shape is reported as 502 (never silently degraded to "
                        "an empty comment list). Issue #7497: each item's `id` is a numeric JSON "
                        "integer matching `comments create`; the original hex id (if any) is kept "
                        "in `id_hex`. The issue number must be a positive integer (non-positive "
                        "returns 400 before any upstream call).",
            openapi_extra=_comments_envelope_schema())
def list_issue_comments(owner: str, repo: str, number: int | str,
                        page: int = Query(1, ge=1, description="页码（1-based）"),
                        per_page: int = Query(20, ge=0,
                                              description="每页条数；默认 20；0=显式全量；上限 100，超限夹取"),
                        shape: str = Query("envelope", pattern="^(array|envelope)$",
                                           description="出参形态：envelope={comments,total,page,per_page,has_more,truncated}（默认）；"
                                                       "array=顶层数组全量（兼容期逃生口，jq '.[]' 直接可用）"),
                        user: dict = Depends(get_current_user_or_api_key),
                        p: str = Depends(_provider)):
    """Issue #4092：issue 评论分页（终结「单次固定 20 条且无 total」的定位困难）。

    - 上游逐页拉全量 → total/has_more 基于全量集合（不静默截断）
    - per_page=0 → 显式全量（逃生口）；超 100 夹取 100（不 400，防流水线中断）
    - shape=array → 顶层数组全量（兼容期，既有 `jq '.[]'` 消费方零回归）
    """
    _validate_comment_number(number, "Issue", p)
    _reset_credential_notice()      # #7347：请求入口清空，防线程复用时上一请求的提示串场
    items, truncated = _fetch_all_issue_comments(owner, repo, number,
                                                 _repo_token(owner, repo, user, p), p)
    items = normalize_comment_records(items)
    if shape == "array":
        return items
    page = max(1, int(page))
    per_page = max(0, min(int(per_page), _COMMENTS_FETCH_PER_PAGE))
    total = len(items)
    if per_page <= 0:
        _payload = {"comments": items, "total": total, "page": 1, "per_page": 0,
                    "has_more": False, "truncated": truncated}
        return _attach_credential_notice(_payload, user, p, owner, repo)
    window = items[(page - 1) * per_page: page * per_page]
    has_more = (page - 1) * per_page + len(window) < total
    _payload = {"comments": window, "total": total, "page": page, "per_page": per_page,
                "has_more": has_more, "truncated": truncated}
    return _attach_credential_notice(_payload, user, p, owner, repo)


def _comment_id_candidates(comment: dict) -> "set[str]":
    return {str(comment.get(k)) for k in ("id", "comment_id")
            if comment.get(k) is not None and str(comment.get(k)) != ""}


def _normalize_issue_ref(value) -> str:
    ref = str(value if value is not None else "").strip()
    if ref.startswith("#"):
        ref = ref[1:]
    return str(int(ref)) if ref.isdigit() else ref


def _comment_issue_ref(comment: dict) -> "str | None":
    if not isinstance(comment, dict):
        return None
    for key in ("issue_url", "issue_html_url"):
        url = comment.get(key)
        if isinstance(url, str) and url.strip():
            tail = url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
            if tail.isdigit():
                return str(int(tail))
    raw = comment.get("issue_number")
    if raw is not None and str(raw).strip():
        return _normalize_issue_ref(raw)
    nested = comment.get("issue")
    if isinstance(nested, dict) and nested.get("number") is not None:
        return _normalize_issue_ref(nested.get("number"))
    return None


@router.get("/{owner}/{repo}/issues/{number}/comments/{comment_id}",
            operation_id="gitrepo_issues_comments_get",
            summary="Get single issue comment by id",
            description="Reads one issue comment by comment id (Issue #4092). Preferred path is "
                        "the upstream flat endpoint /issues/comments/{id}; that endpoint is "
                        "repository-scoped, so the result is accepted only when its issue "
                        "attribution (issue_url tail / issue_number / issue.number) matches "
                        "{number}. Otherwise (mismatch, or the provider returns no attribution "
                        "field) the proxy walks this issue's comment pages until the id matches — "
                        "so an id can be located on any provider without string-matching bodies, "
                        "and an id belonging to another issue of the same repo is never returned "
                        "as this issue's comment. 404 when the id is not on this issue (message "
                        "names the id and the issue; if it belongs to another issue, that number "
                        "is named); permission errors (401/403) are passed through unchanged. "
                        "A non-array upstream comment page is reported as 502.")
def get_issue_comment(owner: str, repo: str, number: int | str, comment_id: str,
                      user: dict = Depends(get_current_user_or_api_key),
                      p: str = Depends(_provider)):
    """Issue #4092：按 comment id 精读单条评论（id 级取证 / 回执去重）。

    ① 扁平单条端点优先（一次调用，但仅当归属可证明且等于 {number} 时采信）；
    ② 平台不提供（404/405/501）、归属不匹配或无归属字段 → 回退本 Issue 逐页扫描
    （与 comments list 同口径，任何 provider 都能按 id 定位）；
    ③ 仍未命中 → 404 带 id；若扁平端点证明该 id 属于同仓其它 Issue，文案点名该 Issue。
    权限类错误（401/403 等）直接透传，不回退成 404。
    """
    _validate_comment_number(number, "Issue", p)
    target_ref = _normalize_issue_ref(number)
    token = _repo_token(owner, repo, user, p)
    flat_comment = None
    try:
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/comments/{comment_id}",
                                           None, p), token)
    except HTTPException as e:
        if getattr(e, "status_code", 0) not in (404, 405, 501):
            raise
    else:
        if isinstance(resp, dict) and str(comment_id) in _comment_id_candidates(resp):
            flat_comment = resp
            if _comment_issue_ref(resp) == target_ref:
                return normalize_comment_record(resp)  # 归属可证明且属于本 Issue → 一次命中
            # 归属不匹配 / 无归属字段 → 不采信（扁平端点是仓库范围的），走本 Issue 扫描
    for _page_no, data in _iter_issue_comment_pages(owner, repo, number, token, p):
        for item in data:
            if isinstance(item, dict) and str(comment_id) in _comment_id_candidates(item):
                return normalize_comment_record(item)
    other_ref = _comment_issue_ref(flat_comment) if flat_comment else None
    if other_ref and other_ref != target_ref:
        raise HTTPException(status_code=404, detail={
            "code": 404,
            "message": f"comment id={comment_id} 属于 Issue #{other_ref}，不在 Issue #{number} 上"
                       f"（扁平端点按仓库范围返回，已按归属拒绝）。"})
    raise HTTPException(status_code=404, detail={
        "code": 404,
        "message": f"Issue #{number} 上不存在 comment id={comment_id}（已回退逐页扫描全部评论）。"
                   f"核对 id 可用 `grape git-repo issues comments list --owner {owner} "
                   f"--repo {repo} --number {number} --per_page 100` 逐页遍历定位。"})


@router.post("/{owner}/{repo}/issues/{number}/comments", operation_id="gitrepo_issues_comments_create",
             summary="Create issue comment",
             description="Creates a comment on an issue (body required). Issue #7497: the response `id` retains its original (hex string) form for backward compatibility; the numeric id is in `note_id` (use it for update/delete); `id_hex` is an alias for the hex id. The issue number must be a positive integer (non-positive/non-numeric returns 400 with a readable message before any upstream call).",
             openapi_extra=_write_idempotency_contract())
@audited
def create_issue_comment(owner: str, repo: str, number: int | str, body: IssueCommentCreateBody,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _validate_comment_number(number, "Issue", p)
    # Issue #2225 P1（QA 裁定 11-16）：评论正文落上游前过一致性断言——目标 Issue 或正文
    # 主语锚点与当前会话任务不一致（暂存被覆写）→ 409 且无线上写入。讨论区 chat 会话
    # 代发的用户真实回复不经断言（resolve 对 chat fail-open）。
    _capability_guard(owner, repo, user, p, CAP_ISSUES_COMMENT)
    _guard_ctx = _release_guard_reject(user, operation=f"issues comment #{number}",
                                       target_issue=number,
                                       operation_kind="issues_comment", target_ident=str(number),
                                       body=body.body or "",
                                       allow_cross_issue=body.allow_cross_issue,
                                       owner=owner, repo=repo, provider=p,
                                       source_repo=body.source_repo,
                                       source_issue=body.source_issue,
                                       cross_link=body.cross_link)
    _comment_body = separate_bare_url_description(
        _with_cross_repo_source(body.body or "", _guard_ctx))
    _token = _repo_token(owner, repo, user, p)
    _slot_repo_key = _repo_key_for(p, owner, repo)
    _report_slot = _report_slot_precheck(_slot_repo_key, "issues", number, _comment_body)
    if _report_slot["kind"] == "published":
        return _report_slot_existing_response(_report_slot, _comment_body, number)
    if _report_slot["kind"] == "in_progress":
        raise _report_slot_conflict(_report_slot)
    try:
        resp = _vcs_req(p, "POST", _vcs_url(owner, repo, f"/issues/{number}/comments", None, p),
                        _token, {"body": _comment_body})
    except HTTPException as _exc:
        _report_slot_release(_slot_repo_key, _report_slot)
        if _exc.status_code == 404:
            _gap = _platform_issue_sync_gap(owner, repo, number, p)
            if _gap:
                if body.allow_platform_fallback:
                    try:
                        _seq = _record_platform_fallback_comment(
                            owner, repo, number, _comment_body, user, p,
                            repo_key=_gap.get("repo_key"))
                    except Exception as _fe:
                        log.warning(
                            f"issues comment platform fallback failed {owner}/{repo}#{number}: {_fe}")
                        raise HTTPException(status_code=502, detail={
                            "code": 502,
                            "error_code": "PLATFORM_FALLBACK_COMMENT_FAILED",
                            "message": "VCS 侧缺号且平台降级评论写入失败，请稍后重试"})
                    from src.domains.runtime.vcs.issue_sync_gap import (
                        ERROR_CODE_VCS_ISSUE_MISSING)
                    return {
                        "id": _seq,
                        "body": body.body,
                        "degraded": True,
                        "storage": "platform_event",
                        "vcs_check": "missing",
                        "vcs_missing": True,
                        "error_code": ERROR_CODE_VCS_ISSUE_MISSING,
                        "platform_event_seq": _seq,
                        "message": "VCS 侧缺号：评论已降级写入平台事件流（未发到 GitCode）",
                    }
                raise _vcs_issue_missing_exception(_exc, _gap, number)
        raise
    _comment_id = _comment_readback_id(resp)
    if not _comment_id:
        _report_slot_release(_slot_repo_key, _report_slot)
        raise HTTPException(status_code=502,
                            detail=_pull_comment_unverified_detail(resp, "issue", number))
    _readback = _readback_comment_by_id(p, owner, repo, number, "issues",
                                        _comment_id, _token)
    if _readback is None:
        log.warning(f"Issue #6584 issue comment create readback failed on "
                    f"{owner}/{repo}#{number} id={_comment_id}")
        _report_slot_release(_slot_repo_key, _report_slot)
        raise HTTPException(status_code=502, detail=_comment_not_persisted_detail(
            "issue", number, _comment_id, fallback={"used": False,
                                                    "target_object": "issue"},
            upstream=resp))
    # Issue #453 代发台账（S12 写入点1）：评论入账，webhook 回流按评论 ID 对账。
    # 写侧语义净化（issue-comment-resume-outbound-ledger-fix-design.md §2.2）：台账本质是「系统自回帖
    # 回声抑制」。讨论区经 chat agent 会话（agent_type=chat，_repo_token 解析为**用户 token**）代发的评论
    # 是用户真实回复（正遭受 awaiting_input 恢复所需），必须留回声 → 不记账；devops 事件 agent
    # （agent_type≠chat，bot token 仓库身份）系统回帖 → 记账。git-repo API 仅接受 tk_ 会话 token
    # （_repo_token 403 非 session），故无 jwt/api_key 分支。
    _normalized_resp = resp if isinstance(resp, dict) else resp
    if isinstance(resp, dict) and normalize_comment_id(resp) is None:
        _rb_numeric = normalize_comment_id(_readback)
        if _rb_numeric is not None:
            _normalized_resp = dict(resp)
            _raw_id = _normalized_resp.get("id")
            if is_hex_comment_id(_raw_id):
                _normalized_resp["id_hex"] = _raw_id
            _normalized_resp["note_id"] = _rb_numeric
            # A14 B1: keep original id (hex string) — do NOT override with numeric.
    _normalized_resp = normalize_comment_record(_normalized_resp)
    _canonical_id = str(normalize_comment_id(_normalized_resp) or _comment_id)
    _declared_source = str(getattr(body, "comment_source", "") or "").strip().lower()
    _token_source = str(getattr(_token, "source", "") or "")
    _external_review = (_declared_source == _EXTERNAL_REVIEW_COMMENT_SOURCE
                        and _token_source == "user")
    _record_outbound = user.get("agent_type") != "chat"
    _rk_audit = _repo_key_for(p, owner, repo)
    _actor_audit = user.get("username") or ""
    if _declared_source == _EXTERNAL_REVIEW_COMMENT_SOURCE and not _external_review:
        log.warning(f"outbound_ledger.external_review_ignored repo={_rk_audit} "
                    f"issue=#{number} comment={_canonical_id} token_source={_token_source or 'unknown'} "
                    f"agent_type={user.get('agent_type') or ''} actor={_actor_audit}")
    if _external_review:
        log.info(f"outbound_ledger.external_review_accepted repo={_rk_audit} "
                 f"issue=#{number} comment={_canonical_id} token_source=user "
                 f"auth_type={user.get('auth_type') or ''} session={user.get('session_key') or ''} "
                 f"actor={_actor_audit}")
    if _record_outbound and not _external_review:
        try:
            from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
            _rk = _repo_key_for(p, owner, repo)
            record_outbound(p, _rk, "issue_comment", extract_content_id(_normalized_resp, "issue_comment"),
                            issue_number=str(number), content_hash=content_hash_md5(_comment_body),
                            actor_identity=user.get("username") or "")
        except Exception as _e:
            log.warning(f"outbound_ledger record (create_issue_comment) failed: {_e}")
    return _normalized_resp


@router.patch("/{owner}/{repo}/issues/{number}/comments/{comment_id}", operation_id="gitrepo_issues_comments_update",
              summary="Updates an issue comment",
              description="Updates an issue comment body by comment id (body required). Issue #3821: mirrors the pulls comment update self-correction capability. "
                          "comment_id accepts the numeric note_id (recommended) or the hex id returned by the create/list response (compat form, resolved to note_id server-side); other forms return a readable 422.")
@audited
def update_issue_comment(owner: str, repo: str, number: int | str, comment_id: str, body: CommentBody,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _validate_comment_number(number, "Issue", p)
    _capability_guard(owner, repo, user, p, CAP_ISSUES_COMMENT_EDIT)
    _guard_ctx = _release_guard_reject(user, operation=f"issues comment #{number}",
                                       target_issue=number,
                                       operation_kind="issues_comment", target_ident=str(number),
                                       body=body.body or "",
                                       allow_cross_issue=body.allow_cross_issue,
                                       owner=owner, repo=repo, provider=p,
                                       source_repo=body.source_repo,
                                       source_issue=body.source_issue,
                                       cross_link=body.cross_link)
    _comment_body = separate_bare_url_description(
        _with_cross_repo_source(body.body or "", _guard_ctx))
    _token = _repo_token(owner, repo, user, p)
    note_id = _resolve_comment_note_id(p, owner, repo, number, comment_id, _token, scope="issues")
    return _vcs_req(p, "PATCH",
                    _vcs_url(owner, repo, _comment_write_subpath(p, "issues", note_id, number), None, p),
                    _token, {"body": _comment_body})


@router.delete("/{owner}/{repo}/issues/{number}/comments/{comment_id}", operation_id="gitrepo_issues_comments_delete",
               summary="Delete issue comment",
               description="Deletes an issue comment by comment id. Issue #3821: mirrors the pulls comment delete self-correction capability. "
                           "comment_id accepts the numeric note_id or the hex id returned by the create/list response; other forms return a readable 422.")
@audited
def delete_issue_comment(owner: str, repo: str, number: int | str, comment_id: str,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _validate_comment_number(number, "Issue", p)
    _capability_guard(owner, repo, user, p, CAP_ISSUES_COMMENT_EDIT)
    _token = _repo_token(owner, repo, user, p)
    note_id = _resolve_comment_note_id(p, owner, repo, number, comment_id, _token, scope="issues")
    return _vcs_req(p, "DELETE",
                    _vcs_url(owner, repo, _comment_write_subpath(p, "issues", note_id, number), None, p),
                    _token)


@router.get("/{owner}/{repo}/pulls", operation_id="gitrepo_pulls_list", summary="List pull requests", description="Lists repository pull requests (state filter, paged).")
def list_pulls(owner: str, repo: str, state: str = Query("open"),
               page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=100),
               user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/pulls",
                                        {"state": state, "page": page, "per_page": per_page}, p),
                    _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/pulls", operation_id="gitrepo_pulls_create", summary="Create pull request", description="Creates a pull request (title/head/base). Provider-adapted: gitcode inner_issue_nums; github Closes #N body.", openapi_extra=_write_idempotency_contract())
@audited
def create_pull(owner: str, repo: str, body: PRCreateBody, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_WRITE)
    _body = body.body or ""
    related = list(body.related_issue_nums or [])
    _explicit_related = list(related)
    _release_guard_reject(user, operation="pulls create", title=body.title or "",
                          operation_kind="pulls_create",
                          body=_body, related_issue_nums=related,
                          allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    # Issue #7714：coding 建 PR 基线校验——base 必须等于所属场景 work_branch；
    # 不匹配在触达上游前拒绝（无线上 PR 写入），返回结构化错误供 Agent 回退修正。
    try:
        from src.domains.runtime.vcs.pr_base_guard import check_pr_base
        _base_guard = check_pr_base(
            _repo_key_for(p, owner, repo), body.base, user,
            allow_base_override=bool(body.allow_base_override))
        if not _base_guard.get("ok"):
            try:
                from src.domains.mgmt.public import log_audit as _bg_audit
                _bg_audit(
                    "pr_base_work_branch_rejected",
                    user_id=(user or {}).get("id", 0),
                    operator_id=(user or {}).get("id", 0),
                    detail={"repo_key": _repo_key_for(p, owner, repo),
                            "base": _base_guard.get("actual_base") or "",
                            "expected_base": _base_guard.get("expected_base") or "",
                            "task_issue": _base_guard.get("task_issue") or 0},
                )
            except Exception as _bg_ae:  # noqa: BLE001 - audit failure never allows write
                log.debug(f"pr base guard audit skipped: {_bg_ae}")
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "error_code": _base_guard.get("error_code"),
                "reason": "base_work_branch_mismatch",
                "message": (
                    f"建 PR 被拒绝：base '{_base_guard.get('actual_base') or ''}' "
                    f"与所属场景 work_branch "
                    f"'{_base_guard.get('expected_base') or ''}' 不一致；"
                    f"请改用 base='{_base_guard.get('expected_base')}' 重新创建 PR"),
                "expected_base": _base_guard.get("expected_base") or "",
                "actual_base": _base_guard.get("actual_base") or "",
                "task_issue": _base_guard.get("task_issue"),
            })
    except HTTPException:
        raise
    except Exception as _bg_e:  # noqa: BLE001 - guard dependency failure fails open
        log.warning(f"pr base guard skipped (pulls create {owner}/{repo}): {_bg_e}")
    # Issue #4439：写入 body == 入参 body，不再追加 grape-auto-comment 标记。
    # Issue #728：自动关联走上下文过滤层——调用方未显式传 related_issue_nums 且

    if body.test_evidence:
        from src.domains.runtime.engine.test_evidence import (
            merge_report_section, render_report_section,
        )
        _body = merge_report_section(
            _body, render_report_section(body.test_evidence, audience="pr"))
    from src.domains.runtime.vcs.issue_ref_filter import extract_declarative_issue_nums
    _declarative_refs = extract_declarative_issue_nums(_body)
    if not related and _body:
        related = list(_declarative_refs)
    _close_issues = _explicit_related or _declarative_refs
    _auto_close = body.auto_close_issues
    _auto_close_explicit = "auto_close_issues" in getattr(body, "model_fields_set", set())
    _qa_failures: list[dict] = []
    _qa_rk = ""
    if related:
        try:
            from src.domains.runtime.qa_gate import collect_qa_failures

            _qa_rk = _repo_key_for(p, owner, repo)
            _qa_failures = collect_qa_failures(_qa_rk, related)
            if _qa_failures:
                _auto_close = False
                for _f in _qa_failures:
                    log.info(f"qa gate: force auto_close_issues=false "
                             f"{_qa_rk}/#{_f['issue']} "
                             f"(qa seq={_f['info'].get('event_seq')})")
        except Exception as _e:
            log.warning(f"qa gate: create_pull check failed (fail-open) "
                        f"{owner}/{repo}: {_e}")
    if (_pflag(p, "CLOSING_REFS_AUTO_CLOSE_DEFAULT")
            and not _qa_failures and not _auto_close_explicit):
        _auto_close = True
    _defer_auto_close = bool(
        _auto_close and related and _pflag(p, "AUTO_CLOSE_ISSUES_AT_CREATE"))
    neutral = {
        "title": body.title,
        "head": body.head,
        "base": body.base,
        "body": _body,
        "related_issue_nums": related,
        "auto_close_issues": False if _defer_auto_close else _auto_close,
        "prune_source_branch": body.prune_source_branch,
    }
    payload = translate_inbound(p, "pulls", "create", neutral,
                                {"owner_repo": f"{owner}/{repo}",
                                 "close_issue_nums": _close_issues})
    _pull_url = _vcs_url(owner, repo, "/pulls", None, p)
    _pull_tok = _repo_token(owner, repo, user, p)
    try:
        resp = _vcs_req(p, "POST", _pull_url, _pull_tok, payload)
    except HTTPException as _he:
        if _he.status_code != 403:
            raise
        if (isinstance(getattr(_he, "detail", None), dict)
                and str(_he.detail.get("error_code") or "")
                == "upstream_repo_unavailable"):
            raise
        _ut = ""
        try:
            _mod_fb = _provider_module(p)
            if _mod_fb is not None:
                _uname = str(user.get("username") or "")
                _uid = user.get("id") or ""
                if not _uname and has_user_id(_uid):
                    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
                    _uname = (get_grape_account_by_id(_uid) or {}).get("username", "")
                _ut = _mod_fb.user_token(_uname, _uid) or ""
        except Exception as _ue:
            log.debug(f"create_pull: user-token fallback resolve failed: {_ue}")
        if not _ut or _ut == _pull_tok:
            log.warning(f"create_pull: bot token 403 for {owner}/{repo} and no user token to fall back to")
            raise
        log.warning(f"create_pull: bot token 403 for {owner}/{repo}, retrying as task initiator identity")
        resp = _vcs_req(p, "POST", _pull_url, _ut, payload)
    if isinstance(resp, dict) and isinstance(resp.get("e2e_issues"), list):
        from src.domains.runtime.vcs.issue_ref_filter import extract_e2e_issue_nums

        _expected = {int(n) for n in (_explicit_related or related)
                     if str(n).lstrip("#").isdigit()}
        _unexpected = [n for n in extract_e2e_issue_nums(resp.get("e2e_issues"))
                       if n not in _expected]
        if _unexpected:
            resp["unexpected_related_issues"] = _unexpected
            log.warning(f"pulls create {owner}/{repo}: platform linked unexpected "
                        f"issues {_unexpected} beyond request scope {sorted(_expected)}")
    if _qa_failures and _qa_rk:
        try:
            from src.domains.runtime.qa_gate import annotate_qa_failures
            from src.kernel.outbound_ledger import extract_content_id

            _pr_s = str(extract_content_id(resp, "issue") or "").strip()
            _pr_num = int(_pr_s) if _pr_s.isdigit() else 0
            annotate_qa_failures(_qa_rk, _qa_failures, pr_number=_pr_num)
        except Exception as _e:
            log.warning(f"qa gate: create_pull annotation failed (fail-open) "
                        f"{owner}/{repo}: {_e}")
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        _pr_kind = _server_pr_kind(
            user, provider=p, owner=owner, repo=repo,
            base_ref=str(body.base or "").strip())
        record_outbound(p, _repo_key_for(p, owner, repo), "pr", extract_content_id(resp, "issue"),
                        issue_number=extract_content_id(resp, "issue"),
                        origin_task=str((user or {}).get("session_key") or ""),
                        content_hash=content_hash_md5(_body) if _body else "",
                        pr_kind=_pr_kind)
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_pull) failed: {_e}")
    if _defer_auto_close:
        try:
            from src.kernel.outbound_ledger import extract_content_id as _ecid
            from src.kernel.repo_key import to_repo_key as _to_rk
            from src.domains.runtime.pr_issue_auto_close import register_pending_close

            _pr_s = str(_ecid(resp, "issue") or "").strip()
            if _pr_s.isdigit():
                register_pending_close(_to_rk(f"{owner}/{repo}", p), int(_pr_s), _close_issues)
            else:
                log.warning(f"pr auto-close: create_pull response missing PR number "
                            f"{owner}/{repo}, defer registration skipped")
        except Exception as _e:
            log.warning(f"pr auto-close: defer registration failed (fail-open) "
                        f"{owner}/{repo}: {_e}")
    return resp




def _pull_base_ref(detail: dict) -> str:
    base = detail.get("base")
    if isinstance(base, dict):
        ref = str(base.get("ref") or base.get("label") or base.get("branch") or "").strip()
        if ref:
            return ref
    return str(detail.get("target_branch") or detail.get("base_ref") or "").strip()




def _attach_pull_flat_refs(detail: dict, provider: str = "github") -> dict:
    identity = _pull_branch_fields(detail, provider)
    return {**detail, **identity,
            "head_sha": str(identity.get("sha") or "").strip(),
            "base_sha": str(identity.get("base_sha") or "").strip(),
            "head_ref": str(identity.get("source_branch") or "").strip(),
            "base_ref": str(identity.get("target_branch") or "").strip()}




def _pull_branch_fields(detail: dict, provider: str = "github") -> dict:
    from src.domains.runtime.vcs.providers import pull_identity_fields
    return pull_identity_fields(provider, detail)




def _pull_head_context(owner: str, repo: str, number, token: str, p: str,
                       detail: dict | None = None):
    from src.domains.runtime.vcs.pr_resync import head_sync_fields

    _rk = f"{p}:{owner}/{repo}"
    d = detail
    if not isinstance(d, dict):
        try:
            from src.domains.runtime.vcs.pr_resync import cached_pull_context
            _cached = cached_pull_context(_rk, number)
        except Exception:
            _cached = None
        if _cached:
            return _cached
        try:
            d = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        except Exception as e:
            log.warning(f"pr_resync: pull detail fetch failed for head context "
                        f"owner={owner} repo={repo} number={number} "
                        f"provider={p} {e!r}")
            return None
    if not isinstance(d, dict):
        return None
    head_ref, recorded_sha = _pull_head_value(d)
    if not head_ref:
        return None
    head_owner, head_name = _pull_head_repo(d, owner, repo)
    tip = _authoritative_branch_tip(head_owner, head_name, head_ref, token, p)
    if tip is None:
        return {"head_ref": head_ref, "base_ref": _pull_base_ref(d),
                "head_repo": f"{head_owner}/{head_name}",
                "recorded_sha": recorded_sha, "remote_sha": "",
                "branch_exists": True, "unknown": True, "stale": {}}
    stale = head_sync_fields(recorded_sha, tip.get("sha", ""), head_ref,
                             bool(tip.get("exists")), tip.get("source", ""))
    ctx = {"head_ref": head_ref, "base_ref": _pull_base_ref(d),
           "head_repo": f"{head_owner}/{head_name}",
           "recorded_sha": recorded_sha, "remote_sha": str(tip.get("sha") or ""),
           "branch_exists": bool(tip.get("exists")), "unknown": False,
           "stale": stale, "source": tip.get("source", "")}
    try:
        from src.domains.runtime.vcs.pr_resync import remember_pull_context
        remember_pull_context(_rk, number, ctx)
    except Exception as _e:
        log.debug(f"pr_resync: cache pull context skipped: {_e}")
    return ctx




def _pull_compare(owner: str, repo: str, ctx: dict, token: str, p: str):
    base = str(ctx.get("base_ref") or "").strip()
    head = str(ctx.get("remote_sha") or ctx.get("head_ref") or "").strip()
    if not base or not head:
        return None
    try:
        cmp = _vcs_req(p, "GET",
                       _vcs_url(owner, repo, f"/compare/{base}...{head}", None, p), token)
    except Exception as e:
        _num = str(ctx.get("number") or "").strip()
        log.warning(f"pull compare degraded {owner}/{repo}#{_num} "
                    f"({base}...{head}): {e!r}")
        return None
    return cmp if isinstance(cmp, dict) else None


def _pull_files_via_compare(owner: str, repo: str, ctx: dict, token: str, p: str):
    cmp = _pull_compare(owner, repo, ctx, token, p)
    if cmp and isinstance(cmp.get("files"), list):
        return cmp.get("files")
    return None


def _pr_read_precheck(owner: str, repo: str, number, user: dict, p: str,
                      operation: str):
    from src.domains.runtime.vcs import issue_poll_breaker as _breaker
    from src.domains.runtime.vcs import pr_read_ledger as _prl

    _rk = _repo_key_for(p, owner, repo)
    _caller = _prl.caller_subject(user, provider=p, owner=owner, repo=repo)
    try:
        _status, _st = _prl.blocked_pr_read(_rk, number, _caller, operation)
    except Exception:
        _status, _st = None, {}
    if _status:
        _missing = str(_st.get("status") or "") == _prl.PR_STATUS_MISSING
        _detail = {
            "code": _status,
            "error_code": "PR_MISSING" if _missing else "PR_READ_BACKOFF",
            "reason": "pr_missing" if _missing else "pr_read_backoff",
            "resource": "pull_request",
            "pr_number": str(number),
            "message": ("PR resource marked missing; polling stops until reset/rebind"
                        if _missing else
                        "PR resource permanently missing; request short-circuited "
                        "during resource backoff"),
        }
        _headers = {"X-Grape-PR-Missing": "1"} if _missing else None
        raise HTTPException(status_code=_status, detail=_detail, headers=_headers)
    try:
        _backoff_status = _breaker.caller_backoff_status(
            _rk, operation="issue_read")
    except Exception:
        _backoff_status = None
    if _backoff_status:
        raise HTTPException(
            status_code=_backoff_status,
            detail={"code": _backoff_status,
                    "message": ("upstream permanently failed for this credential; "
                                "request short-circuited during caller backoff")})
    return _rk, _caller


def _pr_read_note_failure(rk: str, number, caller: str, operation: str,
                          status_code):
    try:
        from src.domains.runtime.vcs import pr_read_ledger as _prl
        if _prl.is_resource_absence_status(status_code):
            _prl.note_pr_failure(rk, number, caller, operation, status_code)
            return
    except Exception:
        return
    try:
        _code = int(status_code)
    except (TypeError, ValueError):
        return
    if _code in (401, 403, 422):
        try:
            from src.domains.runtime.vcs import issue_poll_breaker as _breaker
            _breaker.note_caller_error(rk, _code, operation="issue_read")
        except Exception:
            log.debug(f"pulls read failure note skipped (caller metric) {rk}#{number}")


def _pr_read_note_recovery(rk: str, number, caller: str, operation: str) -> None:
    try:
        from src.domains.runtime.vcs import pr_read_ledger as _prl
        _prl.note_pr_recovery(rk, number, caller, operation)
    except Exception as _rec_e:
        log.debug(f"pulls read recovery note skipped {rk}#{number}: {_rec_e}")
    try:
        from src.domains.runtime.vcs import issue_poll_breaker as _breaker
        _breaker.note_caller_recovery(rk, operation="issue_read")
    except Exception as _rec_e:
        log.debug(f"pulls read caller recovery skipped {rk}#{number}: {_rec_e}")



@router.get("/{owner}/{repo}/pulls/{number}", operation_id="gitrepo_pulls_get", summary="Get pull request", description="Returns a single pull request. Issue #2324: attaches merge_readiness, the shared combined merge judgement (mergeable && can_merge_check && approval_reviewers_required_passed) also used by the pre-merge check. Issue #6022: changed_files/additions/deletions are backfilled from pulls files when the provider omits them (GitCode does not return change stats on /pulls/{number}); the total follows the same rule as pulls files (provider total first, otherwise the fully paged count). When upstream genuinely has no total (2000-file page cap, GitLab overflow=true, unrecognizable shape) or the files fetch fails, the fields are explicit null — never a silent 0. A null `pulls files._pagination.changed_files` only means that single page cannot determine the total; this endpoint's paged count is the authoritative value in that case. Issue #6032: the per-provider response dialect is normalized by the provider hook before this route reads it, so both endpoints share one neutral shape. Issue #5204: when the recorded head.sha differs from the remote head branch tip (branch deleted and re-created), head.sha is re-synced to the remote tip and a `stale` warning block is attached instead of silently returning the old snapshot. Issue #7696: source_branch/target_branch/web_url are always present on the response, derived from the upstream PR object (head.ref/base.ref/html_url, with provider-native source_branch/target_branch/web_url fallback) so get is isomorphic with the three fields pulls create returns; each field is an explicit null (never an empty string) when upstream omits it. Issue #8177: sha is also always present on the response (head.sha/sha, with GitLab diff_refs.head_sha fallback), normalized together with source_branch/target_branch/web_url through the provider inbound mapping so get matches list/create; an omitted upstream value is an explicit null. Issue #7549: resource-level 404/410 backoff by (repo, PR, caller, operation); 200 clears it, pr_missing short-circuits with X-Grape-PR-Missing until reset/rebind.")
def get_pull(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
             p: str = Depends(_provider)):
    _token = _repo_token(owner, repo, user, p)
    _rk, _caller = _pr_read_precheck(owner, repo, number, user, p, "get_pull")
    try:
        _detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token)
    except HTTPException as _exc:
        _pr_read_note_failure(_rk, number, _caller, "get_pull", _exc.status_code)
        raise
    _pr_read_note_recovery(_rk, number, _caller, "get_pull")
    if isinstance(_detail, dict):
        _detail = _backfill_pull_stats(_detail, owner, repo, number, user, p)
        try:
            from src.kernel.landed_sha import event_landed_fields
            _landed = event_landed_fields({"pull_request": _detail})
            if _landed.get("landed_sha"):
                _detail = {**_detail, **_landed}
        except Exception as _le:
            log.warning(f"Issue #7171 pulls get landed_sha enrich skipped "
                        f"{owner}/{repo}#{number}: {_le}")
        try:
            from src.domains.runtime.vcs.pr_resync import (
                apply_head_sync, mark_head_unresolved)
            _ctx = _pull_head_context(owner, repo, number, _token, p, detail=_detail)
            if _ctx and not _ctx.get("unknown"):
                _detail = apply_head_sync(_detail, _ctx.get("remote_sha", ""),
                                          _ctx.get("head_ref", ""),
                                          bool(_ctx.get("branch_exists")),
                                          _ctx.get("source", ""))
                if _detail.get("head_sha_refreshed"):
                    _detail = _refresh_mergeable_after_head_sync(
                        owner, repo, number, _token, p, _detail, _ctx)
            else:
                _detail = mark_head_unresolved(_detail)
        except Exception as _e:
            _detail = mark_head_unresolved(_detail)
            log.warning(f"pulls get head resync skipped {owner}/{repo}#{number}: {_e}")
        from src.api.merge_readiness import evaluate_merge_readiness

        _detail = {**_detail, "merge_readiness": evaluate_merge_readiness(_detail, p)}
        _detail = _attach_pull_flat_refs(_detail, p)
    return _detail


def _refresh_mergeable_after_head_sync(owner: str, repo: str, number, token: str,
                                       p: str, detail: dict, ctx: dict) -> dict:
    remote = str(ctx.get("remote_sha") or "")
    try:
        _fresh = _vcs_req(p, "GET",
                          _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
    except Exception as _e:
        log.warning(f"pulls get mergeable re-read skipped {owner}/{repo}#{number}: {_e}")
        return detail
    if not isinstance(_fresh, dict):
        return detail
    _fresh_head = _pull_head_value(_fresh)[1]
    if remote and _fresh_head and _fresh_head == remote:
        _merged = dict(detail)
        for key in ("mergeable", "can_merge_check", "mergeable_state",
                    "approval_reviewers"):
            if key in _fresh:
                _merged[key] = _fresh[key]
        _merged["mergeable_source"] = "provider_refreshed"
        return _merged
    _merged = dict(detail)
    _merged["mergeable_source"] = "provider_snapshot_stale"
    return _merged


@router.post("/{owner}/{repo}/pulls/{number}/refresh", operation_id="gitrepo_pulls_refresh", summary="Refresh pull request metadata",
             description="Issue #5204: non-destructive explicit refresh. Re-reads the pull request, re-syncs head.sha to the remote head branch tip when the recorded sha is stale (same-name branch deleted and re-created, first push, force-push), recomputes merge_readiness, and returns the refreshed detail plus a `refresh` block describing what changed. Use it when an automatic push-driven resync was missed.")
@audited
def refresh_pull(owner: str, repo: str, number: int, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    _token = _repo_token(owner, repo, user, p)
    _capability_guard(owner, repo, user, p, CAP_READ)
    _detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token)
    if not isinstance(_detail, dict):
        return _detail
    from src.domains.runtime.vcs.pr_resync import apply_head_sync

    _ctx = _pull_head_context(owner, repo, number, _token, p, detail=_detail)
    _before = dict(_ctx.get("stale") or {}) if _ctx else {}
    _commits_refreshed = False
    _commits = None
    if _ctx and not _ctx.get("unknown"):
        _detail = apply_head_sync(_detail, _ctx.get("remote_sha", ""),
                                  _ctx.get("head_ref", ""),
                                  bool(_ctx.get("branch_exists")),
                                  _ctx.get("source", ""))
        if _detail.get("head_sha_refreshed"):
            _detail = _refresh_mergeable_after_head_sync(
                owner, repo, number, _token, p, _detail, _ctx)
            _cmp = _pull_compare(owner, repo, _ctx, _token, p)
            if _cmp and isinstance(_cmp.get("commits"), list):
                _commits = _cmp.get("commits")
                _commits_refreshed = True
    from src.api.merge_readiness import evaluate_merge_readiness

    _detail = {**_detail, "merge_readiness": evaluate_merge_readiness(_detail, p)}
    _refreshed = bool(_detail.get("head_sha_refreshed"))
    _detail["refresh"] = {
        "refreshed": _refreshed,
        "head_ref": (_ctx or {}).get("head_ref", ""),
        "recorded_head_sha": (_ctx or {}).get("recorded_sha", ""),
        "remote_head_sha": (_ctx or {}).get("remote_sha", ""),
        "head_stale_before": _before,
        "head_sha": (_detail.get("head") or {}).get("sha", ""),
        "commits_refreshed": _commits_refreshed,
        "commits": _commits,
        "trigger": "manual",
    }
    log.info(f"pulls refresh {owner}/{repo}#{number}: refreshed={_refreshed} "
             f"stale={bool(_before)} head={(_detail.get('head') or {}).get('sha', '')[:12]}")
    return _detail


def _materialize_allowed_roots() -> list:
    """物化目标目录白名单（Issue #6807）：工作区 + 临时目录，可用 env 追加。

    服务端按请求里的 `dir` 落盘，不能成为任意路径写原语；只允许平台工作区与本机
    临时目录，运维需要额外根目录时用 ``GRAPE_MATERIALIZE_ROOTS``（os.pathsep 分隔）。
    """
    roots: list = []
    raw = (os.environ.get("GRAPE_MATERIALIZE_ROOTS") or "").strip()
    if raw:
        roots.extend(p for p in raw.split(os.pathsep) if p.strip())
    roots.append(getattr(_kconfig, "WORKSPACE_DIR", "") or "")
    import tempfile
    roots.append(tempfile.gettempdir())
    out = []
    for r in roots:
        if not r:
            continue
        try:
            out.append(os.path.realpath(os.path.expanduser(r)))
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning(f"materialize: ignoring invalid allowed root {r!r}: {exc}")
    return out


def _materialize_dir_guard(raw_dir: str) -> str:
    raw = str(raw_dir or "").strip()
    if not raw:
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "materialize_dir_invalid",
            "message": "dir is required and must be an absolute path"})
    if not os.path.isabs(raw):
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "materialize_dir_invalid",
            "message": "dir must be an absolute path supplied by the caller"})
    target = os.path.realpath(os.path.expanduser(raw))
    if not target:
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "materialize_dir_invalid",
            "message": "dir must be an absolute path supplied by the caller"})
    for root in _materialize_allowed_roots():
        if target == root or target.startswith(root + os.sep):
            if target == root:
                raise HTTPException(status_code=422, detail={
                    "code": 422, "error_code": "materialize_dir_invalid",
                    "message": "dir must be a subdirectory, not a materialize root"})
            return target
    raise HTTPException(status_code=403, detail={
        "code": 403, "error_code": "materialize_dir_outside_roots",
        "message": ("dir is outside the allowed materialize roots; set "
                    "GRAPE_MATERIALIZE_ROOTS on the server to extend them"),
        "dir": target})


@router.post("/{owner}/{repo}/pulls/{number}/materialize", operation_id="gitrepo_pulls_materialize",
             summary="Materialize PR head tree",
             description=("Issue #6807: materializes the PR head tree to a writable directory without "
                          "depending on any workspace gitdir being writable. `sha` defaults to the current "
                          "pulls get head.sha; `dir` is required and must be under a server materialize "
                          "root. Each written file is verified against its git blob id; `content_verified` "
                          "is false when any entry could not be materialized or was skipped, and no tree "
                          "is exported in that case. Writes the tree, a detached `.git/HEAD` pointing at "
                          "the reviewed commit, and a manifest; returns the file count, content digest and "
                          "the `git rev-parse HEAD` metadata sha. The live PR head is re-read and any drift "
                          "is reported (head_drift/live_head_sha)."))
@audited
def materialize_pull(owner: str, repo: str, number: int,
                     sha: str = Query("", description="PR head sha; empty resolves via pulls get"),
                     dir: str = Query(..., description="target writable directory (absolute)"),
                     user: dict = Depends(get_current_user_or_api_key),
                     p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_WRITE)
    _capability_guard(owner, repo, user, p, CAP_READ)
    _token = _repo_token(owner, repo, user, p)
    _sha = (sha or "").strip()
    if not _sha:
        _detail = _vcs_req(p, "GET",
                           _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token)
        _sha = str(((_detail or {}).get("head") or {}).get("sha") or "").strip()
    if not _sha:
        raise HTTPException(status_code=422, detail={
            "code": 422, "error_code": "pr_head_unresolved",
            "message": "pulls get returned an empty head.sha; pass sha explicitly"})
    target = _materialize_dir_guard(dir)
    from src.domains.runtime.engine.repogit import materialize_delivery_tree
    res = materialize_delivery_tree(_repo_key_for(p, owner, repo), _sha, target,
                                    token=_token, pr_number=str(number))
    if not res.get("ok") or not res.get("content_verified"):
        _why = (res.get("reason") or ("tree_not_content_verified"
                                      if res.get("ok") else "unknown"))
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "materialize_failed",
            "message": "materialize failed: " + str(_why),
            **res})
    log.info(f"pulls materialize {owner}/{repo}#{number}: sha={_sha[:12]} "
             f"dir={target} files={res.get('files')} "
             f"measured={str(res.get('measured_sha') or '')[:12]}")
    return res


@router.patch("/{owner}/{repo}/pulls/{number}", operation_id="gitrepo_pulls_update", summary="Update pull request",
              description=("Updates a pull request (title/body/labels/state). `state` accepts open/closed and "
                           "is forwarded to the provider PATCH body (empty = unchanged); providers without "
                           "state semantics keep returning the unchanged pull request. "
                           + _agent_pull_update_scope_note()),
              openapi_extra=_pulls_update_openapi_extra())
@audited
def update_pull(owner: str, repo: str, number: int, body: PRUpdateBody,
                user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_UPDATE)
    _body = body.body or ""
    _is_agent = _is_agent_caller(user)
    _state = (body.state or "").strip().lower()
    if _is_agent:
        _denied_fields = _agent_pull_denied_fields(body)
        if _denied_fields:
            raise _agent_pull_update_denied(number, _denied_fields)
        if body.allow_cross_issue:
            raise _agent_pull_cross_issue_denied(number)
        if _state:
            raise _agent_pull_state_denied(number)
        if "labels" in body.model_dump(exclude_defaults=True):
            raise _agent_pull_update_denied(number, ["labels"])
    _pr_detail = None
    if _is_agent:
        _pr_detail = _fetch_pull_detail(owner, repo, number, p,
                                        _repo_token(owner, repo, user, p))
    _release_guard_reject(user, operation=f"pulls update #{number}", title=body.title or "",
                          operation_kind="pulls_update", target_ident=str(number),
                          body=_body, related_issue_nums=_pr_linked_issue_nums(_pr_detail),
                          allow_cross_issue=False if _is_agent else body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    if _is_agent:
        _foreign = _agent_pull_foreign_denial(user, p, owner, repo, number, _pr_detail)
        if _foreign is not None:
            raise _foreign
    _labels = _provider_labels(p, body.labels)
    _via_issues = _pr_labels_via_issues(p)
    _gh_labels = _labels if _via_issues else ""
    if _state and _state not in ("open", "closed"):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"invalid state '{body.state}' (open/closed)"})
    payload = {k: v for k, v in {"title": body.title, "body": _body,
                                  "state": _state,
                                  "labels": "" if _via_issues else _labels}.items() if v != ""}
    resp = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/pulls/{number}", None, p),
                    _repo_token(owner, repo, user, p), payload)
    if _gh_labels != "":
        _labels_resp = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                                _repo_token(owner, repo, user, p), {"labels": _gh_labels})
        if isinstance(resp, dict) and isinstance(_labels_resp, dict):
            resp = {**resp, "labels": _labels_resp.get("labels", _gh_labels)}
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        _rk = _repo_key_for(p, owner, repo)
        _hash = content_hash_md5(_body) if _body else ""
        record_outbound(p, _rk, "pr", str(number),
                        issue_number=str(number), content_hash=_hash)
        record_outbound(p, _rk, "pr_write", f"{number}:{_hash}",
                        issue_number=str(number), content_hash=_hash,
                        origin_task=str((user or {}).get("session_key") or ""))
    except Exception as _e:
        log.warning(f"outbound_ledger record (update_pull) failed: {_e}")
    return resp


@router.delete("/{owner}/{repo}/pulls/{number}/issues/{issue_number}", operation_id="gitrepo_pulls_issues_unlink",
               summary="Unlink issue from pull request",
               description="Removes the PR-Issue association (Issue #728). Explicit dual path params: PR number + issue number. "
                           "GitCode: verifies the association exists (GET PR issues list) before rewriting inner_issue_nums via PATCH; "
                           "missing association is an idempotent no-op returning unlinked=false. "
                           "GitHub: no native PR-Issue association store, always an idempotent no-op.")
@audited
def unlink_pull_issue(owner: str, repo: str, number: int, issue_number: int,
                      user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_UNLINK)
    _token = _repo_token(owner, repo, user, p)
    if not _pflag(p, "PR_ISSUE_LINK_NATIVE"):
        return {"unlinked": False, "pr_number": number, "issue_number": issue_number,
                "reason": f"provider {p} has no native PR-Issue association "
                          f"(PR_ISSUE_LINK_NATIVE=false)"}
    pr = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token)
    _task_issue = None
    if _is_agent_caller(user):
        # Issue #7704：会话 token 的受控 unlink 通道——仅限本会话仓且 PR 可证明属于本任务。
        if not is_worker_session(user) or not _is_session_owned_repo(user, owner, repo):
            raise _agent_pull_unlink_denied(number, _task_issue)
        _allowed, _task_issue = _agent_pull_unlink_target_allowed(
            user, p, owner, repo, number, pr)
        if not _allowed:
            raise _agent_pull_unlink_denied(number, _task_issue)
    _issues = pr.get("issues") if isinstance(pr, dict) else None
    _nums = [it.get("number") for it in _issues
             if isinstance(it, dict) and isinstance(it.get("number"), int)] if isinstance(_issues, list) else []
    if issue_number not in _nums:
        return {"unlinked": False, "pr_number": number, "issue_number": issue_number,
                "reason": "association not found"}
    _remaining = [n for n in _nums if n != issue_number]
    _inner = ",".join(f"{owner}/{repo}#{n}" for n in _remaining)
    resp = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token,
                    {"inner_issue_nums": _inner})
    try:
        from src.kernel.outbound_ledger import record_outbound
        record_outbound(p, _repo_key_for(p, owner, repo), "pr", str(number),
                        issue_number=str(issue_number))
    except Exception as _e:
        log.warning(f"outbound_ledger record (unlink_pull_issue) failed: {_e}")
    _result = {"unlinked": True, "pr_number": number, "issue_number": issue_number,
               "remaining_issue_nums": _remaining, "pr": resp}
    if _task_issue and issue_number != _task_issue:
        _unlink_audited = False
        try:
            from src.domains.runtime.vcs.release_guard import _audit_cross_issue
            _unlink_audited = bool(_audit_cross_issue(
                session_key=str((user or {}).get("session_key") or ""),
                task_issue=_task_issue, target_issue=issue_number,
                operation=f"pulls unlink #{number} issue #{issue_number}",
                repo_key=_repo_key_for(p, owner, repo)))
        except Exception as _ue:  # noqa: BLE001 - 审计失败不阻断解绑结果
            log.warning(f"release guard unlink audit failed: {_ue}")
        _result["controlled_unlink"] = True
        _result["task_issue"] = _task_issue
        _result["cross_issue_audit"] = [{
            "target_issue": issue_number, "recorded": _unlink_audited}]
    return _result


def _fetch_pull_detail(owner: str, repo: str, number: int, p: str,
                       token: str) -> dict | None:
    try:
        _detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        return _detail if isinstance(_detail, dict) else None
    except Exception as _e:
        log.warning(f"qa gate: pull detail fetch failed (fail-open) "
                    f"{owner}/{repo}#{number}: {_e}")
        return None


def _pr_own_issue_num(pr_detail) -> int:
    if not isinstance(pr_detail, dict):
        return 0
    _ref, _ = _pull_head_value(pr_detail)
    _m = _re.search(r"feat/issue-(\d+)", _ref or "")
    return int(_m.group(1)) if _m else 0


def _pre_merge_landed_sha_gate(owner: str, repo: str, number: int, p: str,
                               token: str, repo_key: str,
                               pr_detail: dict | None = None) -> tuple[str, dict]:
    from src.kernel.landed_sha import (
        MODE_BLOCK,
        evaluate_source_snapshot,
        merge_landed_mode,
        source_snapshot_fields,
    )
    from src.kernel.landed_sha_metrics import observe_source_snapshot
    from src.api.merge_gate import record_gate_log

    _head_ref, _recorded_head_sha = _pull_head_value(pr_detail or {})
    _head_owner, _head_name = _pull_head_repo(pr_detail or {}, owner, repo)
    _source_tip = (_authoritative_branch_tip(_head_owner, _head_name, _head_ref,
                                             token, p)
                   if _head_ref else None)
    _source_tip_sha = str((_source_tip or {}).get("sha") or "")
    _source_snapshot = evaluate_source_snapshot(
        _recorded_head_sha, _source_tip_sha, _head_ref)
    _head_at_merge_sha = str(_source_snapshot.get("basis") or _recorded_head_sha or "")
    _landed_mode = merge_landed_mode()
    _snapshot_fields = source_snapshot_fields(_source_snapshot)
    _snapshot_mismatch = bool(_source_snapshot.get("mismatch"))
    _snapshot_unresolved = bool(_source_snapshot.get("unknown"))
    observe_source_snapshot(_snapshot_mismatch, _snapshot_unresolved)
    if _snapshot_mismatch or (_landed_mode == MODE_BLOCK and _snapshot_unresolved):
        _snapshot_decision = "blocked" if _landed_mode == MODE_BLOCK else "alarmed"
        record_gate_log(repo_key, number, "pre_merge_landed_sha",
                        _snapshot_decision, _snapshot_fields)
        log.warning(f"Issue #7171 source snapshot {_snapshot_decision} "
                    f"{owner}/{repo}#{number}: "
                    f"recorded_head={(_recorded_head_sha or '-')[:12]} "
                    f"source_tip={(_source_tip_sha or '-')[:12]} "
                    f"reason={_source_snapshot.get('reason') or '-'} "
                    f"mode={_landed_mode}")
        if _landed_mode == MODE_BLOCK:
            _snapshot_reason = _source_snapshot.get("reason") or ""
            if _snapshot_unresolved:
                _snapshot_msg = (
                    f"merge blocked by landed-sha snapshot gate (Issue #7171): "
                    f"无法解析源分支 tip（{(_source_tip_sha or '-')[:12]}），"
                    f"不能确认落树基准，请确认分支存在/接口可用后重新发起")
            else:
                _snapshot_msg = (
                    f"merge blocked by landed-sha snapshot gate (Issue #7171): "
                    f"PR 记录的 head {(_recorded_head_sha or '-')[:12]} 与发起时刻"
                    f"源分支 tip {(_source_tip_sha or '-')[:12]} 不一致；"
                    f"落树可能不是当前 head 的内容，请核对/重推后用最新 tip 重新发起")
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": _snapshot_msg,
                "gate": {"phase": "pre_merge_landed_sha",
                         "reason": _snapshot_reason,
                         **_snapshot_fields}})
    return _head_at_merge_sha, _snapshot_fields


def _pre_merge_qa_gate(owner: str, repo: str, number: int, p: str, token: str,
                       repo_key: str, pr_detail: dict | None = None,
                       detail_loaded: bool = False) -> None:
    from src.api.merge_gate import record_gate_log
    from src.domains.runtime.qa_gate import (
        annotate_qa_failures,
        collect_qa_gate_blockers,
    )
    from src.domains.runtime.vcs.issue_ref_filter import (
        extract_declarative_issue_nums,
    )
    from src.kernel.sha_snapshot import same_commit

    _failures: list[dict] = []
    _policy_blocks: list[dict] = []
    _current_head = ""
    try:
        _pr = pr_detail if detail_loaded else _fetch_pull_detail(
            owner, repo, number, p, token)
        if isinstance(_pr, dict) and (
                str(_pr.get("state") or "").strip().lower() == "merged"
                or _pr.get("merged_at")):
            log.info(f"qa gate: pr {owner}/{repo}#{number} already merged, skip gate")
            return
        _pr_body = ""
        _rel_nums: list[int] = []
        if isinstance(_pr, dict):
            _pr_body = str(_pr.get("body") or _pr.get("description") or "")
            _linked = _pr.get("issues")
            if isinstance(_linked, list):
                for _it in _linked:
                    _n = _it.get("number") if isinstance(_it, dict) else None
                    if isinstance(_n, int) and _n > 0:
                        _rel_nums.append(_n)
            _, _current_head = _pull_head_value(_pr)
        if not _rel_nums:
            _own = _pr_own_issue_num(_pr)
            if _own:
                _rel_nums.append(_own)
            elif _pr_body:
                _rel_nums.extend(extract_declarative_issue_nums(_pr_body))
        _rel_nums = list(dict.fromkeys(_rel_nums))
        if _rel_nums:
            _qa_rk_rel = _repo_key_for(p, owner, repo)
            _gate_res = collect_qa_gate_blockers(_qa_rk_rel, _rel_nums) or {}
            _failures = _gate_res.get("failures") or []
            _policy_blocks = _gate_res.get("policy_blocks") or []
    except Exception as _e:
        log.warning(f"qa gate: merge pre-check failed (fail-open) {owner}/{repo}#{number}: {_e}")
        return
    if not _failures and not _policy_blocks:
        return
    _qa_rk = _repo_key_for(p, owner, repo)
    _blocking: list[dict] = []
    _stale: list[dict] = []
    for _f in _failures:
        _info = _f.get("info") or {}
        _reviewed = str(_info.get("reviewed_head") or "").strip()
        if not _reviewed or not _current_head:
            _stale.append({"issue": _f["issue"], "seq": _info.get("event_seq"),
                           "reviewed_head": _reviewed, "current_head": _current_head,
                           "stale": "unknown"})
        elif not same_commit(_reviewed, _current_head):
            _stale.append({"issue": _f["issue"], "seq": _info.get("event_seq"),
                           "reviewed_head": _reviewed, "current_head": _current_head,
                           "stale": "head_mismatch"})
        else:
            _blocking.append(_f)
    if _stale:
        record_gate_log(repo_key, number, "pre_merge_qa", "stale_passed",
                        {"stale_issues": _stale})
        log.info(f"qa gate: stale qa conclusion not blocking merge "
                 f"{owner}/{repo}#{number}: reviewed_head="
                 f"{_stale[0]['reviewed_head'] or '-'} current_head="
                 f"{_current_head or '-'} issues="
                 f"{[s['issue'] for s in _stale]}")
    if not _blocking:
        if _policy_blocks:
            _pb_first = _policy_blocks[0]
            _pb_info = _pb_first.get("info") or {}
            _pb_ids = ", ".join(f"#{f['issue']}" for f in _policy_blocks)
            record_gate_log(repo_key, number, "pre_merge_qa", "policy_blocked", {
                "policy_blocked_issues": [f["issue"] for f in _policy_blocks],
                "issue": _pb_first.get("issue"),
                "event_seq": _pb_info.get("event_seq"),
                "reason_code": _pb_info.get("reason_code") or QA_POLICY_BLOCKED_REASON,
                "verdict": QA_VERDICT_POLICY_BLOCKED,
                "reviewed_head": _pb_info.get("reviewed_head") or "",
                "current_head": _current_head or "",
            })
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": (
                    f"merge blocked by QA policy gate: latest qa conclusion for "
                    f"issue(s) {_pb_ids} is platform policy_blocked, not a QA "
                    f"review failure; no valid QA conclusion exists, so coding "
                    f"remediation is not the fix. Inspect policy audit, fix the "
                    f"blocked prompt/command input and rerun QA before merge. "
                    f"reason: {QA_POLICY_BLOCKED_REASON}"),
                "issue_number": _pb_first.get("issue"),
                "verdict": QA_VERDICT_POLICY_BLOCKED,
                "seq": _pb_info.get("event_seq"),
                "reviewed_head": _pb_info.get("reviewed_head") or "",
                "current_head": _current_head or "",
                "stale": False,
                "next_step": "inspect_policy_audit_and_rerun_qa",
                "gate": {
                    "phase": "pre_merge_qa",
                    "reason": QA_VERDICT_POLICY_BLOCKED,
                    "policy_blocked_issues": [f["issue"] for f in _policy_blocks],
                    "reason_code": _pb_info.get("reason_code") or QA_POLICY_BLOCKED_REASON,
                    "next_step": "inspect_policy_audit_and_rerun_qa",
                },
            })
        return
    _failures = _blocking
    annotate_qa_failures(_qa_rk, _failures, pr_number=number)
    _first = _failures[0]
    _reviewed_head = str((_first.get("info") or {}).get("reviewed_head") or "").strip()
    _verdict_source = str((_first.get("info") or {}).get("verdict_source") or "")
    _hit_terms = [str(_h) for _h in ((_first.get("info") or {}).get("hit_terms") or [])]
    _hit_text = f", hit: {', '.join(_hit_terms)}" if _hit_terms else ""
    record_gate_log(repo_key, number, "pre_merge_qa", "blocked",
                    {"qa_failed": {"issue": _first["issue"],
                                   "event_seq": _first["info"].get("event_seq"),
                                   "status": _first["info"].get("status"),
                                   "verdict_source": _verdict_source,
                                   "hit_terms": _hit_terms,
                                   "reviewed_head": _reviewed_head,
                                   "current_head": _current_head},
                     "qa_failed_issues": [f["issue"] for f in _failures]})
    _all_ids = ", ".join(f"#{f['issue']}" for f in _failures)
    _sha_text = (f"reviewed_head={_reviewed_head or '-'} "
                 f"current_head={_current_head or '-'}")
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "message": (f"merge blocked by QA gate (Issue #1739): latest qa conclusion "
                    f"is fail for issue(s) {_all_ids} "
                    f"(seq={_first['info'].get('event_seq')}, "
                    f"source={_verdict_source or '-'}{_hit_text}); {_sha_text}; "
                    f"fix and re-run qa before merge. If the conclusion is actually a "
                    f"pass, qa can declare it explicitly in the conclusion text with "
                    f"verdict=PASS or in the structured output with verdict=pass. reason: "
                    f"{(_first['info'].get('reason') or '')[:200]}"),
        "reason": "qa_gate_fail",
        "issue_number": _first["issue"],
        "seq": _first["info"].get("event_seq"),
        "verdict_source": _verdict_source,
        "hit_terms": _hit_terms,
        "reviewed_head": _reviewed_head,
        "current_head": _current_head,
        "stale": False,
        "verdict": "fail",
        "gate": {"phase": "pre_merge_qa", "issue": _first["issue"],
                 "issues": [f["issue"] for f in _failures],
                 "event_seq": _first["info"].get("event_seq"),
                 "status": _first["info"].get("status"),
                 "verdict_source": _verdict_source,
                 "hit_terms": _hit_terms,
                 "reviewed_head": _reviewed_head,
                 "current_head": _current_head}})


_REBASE_CONFLICT_SHA_RE = _re.compile(r'commit\s+"([0-9a-f]{7,40})"')
_REBASE_MERGE_SUGGESTION = ("同步目标分支并解决冲突后重试，或改用常规合并（merge_method=merge）")


def _merge_upstream_message(exc: HTTPException) -> str:
    _d = getattr(exc, "detail", None)
    if isinstance(_d, dict):
        return str(_d.get("message") or "")
    return "" if _d is None else str(_d)


def _classify_rebase_merge_failure(message: str) -> tuple[bool, list[str]]:
    _low = (message or "").lower()
    if "rebase" not in _low:
        return False, []
    if "conflict" not in _low and "conflicting" not in _low:
        return False, []
    _commits: list[str] = []
    for _sha in _REBASE_CONFLICT_SHA_RE.findall(message or ""):
        if _sha not in _commits:
            _commits.append(_sha)
    return True, _commits


def _rebase_merge_failure(exc: HTTPException, owner: str, repo: str,
                          number: int) -> HTTPException:
    _upstream = _merge_upstream_message(exc)
    _status = int(getattr(exc, "status_code", 0) or 0) or 502
    _is_conflict, _commits = _classify_rebase_merge_failure(_upstream)
    if _is_conflict:
        _reason = "rebase_conflict"
        _sha_text = "、".join(_commits) if _commits else "上游未给出"
        _message = (f"变基冲突：rebase 合入失败，PR 与目标分支存在无法自动解决的冲突"
                    f"（冲突提交: {_sha_text}）。建议：{_REBASE_MERGE_SUGGESTION}。")
    else:
        _reason = "rebase_failed"
        _message = ("变基失败：rebase 合入未成功（未识别为冲突类原因）。"
                    "建议：确认 PR 可合入状态与分支保护设置后重试，"
                    "或改用常规合并（merge_method=merge）；"
                    "上游原始信息见 upstream_message。")
    log.warning(f"merge_pull rebase failure classified as {_reason} "
                f"{owner}/{repo}#{number} (status={_status}, "
                f"conflict_commits={_commits}): {_upstream}")
    return HTTPException(status_code=_status, detail={
        "code": _status,
        "message": _message,
        "reason": _reason,
        "conflict_commits": _commits,
        "suggestion": _REBASE_MERGE_SUGGESTION,
        "upstream_message": _upstream,
    })


def _merge_terminal_verdict(p: str, owner: str, repo: str, number: int,
                            pr_detail) -> str:
    from src.domains.runtime.pipeline.verdict_comment import (
        VERDICT_MERGED, VERDICT_PASS, verdict_from_qa)
    try:
        from src.domains.runtime.qa_gate import latest_qa_event
        _rk = _repo_key_for(p, owner, repo)
        _seen = False
        for _issue in _pr_linked_issue_nums(pr_detail):
            _info = latest_qa_event(_rk, _issue)
            if not _info:
                continue
            _seen = True
            if verdict_from_qa(_info.get("status", ""), _info.get("result", ""),
                               _info.get("structured")) != VERDICT_PASS:
                return VERDICT_MERGED
        if _seen:
            return VERDICT_PASS
    except Exception as _e:
        log.warning(f"Issue #6584 merge terminal verdict lookup failed "
                    f"{owner}/{repo}#{number}: {_e}")
    return VERDICT_MERGED


def _verdict_comment_failure(stage: str, reason: str, detail_text: str, *,
                             confirmed: bool = False, **extra) -> dict:
    """终裁评论失败结构化回执：合入已成功，失败只影响终裁评论写入。

    ``confirmed=True`` 表示响应提示评论可能已创建（缺数字 id / 回读不到），
    状态未确认，文案用“未确认”；``confirmed=False`` 表示创建请求本身失败（确定未写入）。
    """
    _action = "确认" if confirmed else "写入"
    _out = {"ok": False, "stage": stage, "reason": reason,
            "merge_succeeded": True, "affects_merge": False,
            "message": (f"PR 已合入成功；仅终裁评论未{_action}：{detail_text}"
                        f"（不影响合并成功）")}
    _out.update(extra)
    return _out


def _post_merge_verdict_comment(p: str, owner: str, repo: str, number: int,
                                reviewed_head: str, merge_head: str, token: str,
                                verdict: str | None = None) -> dict:
    from src.domains.runtime.pipeline.verdict_comment import (
        VERDICT_PASS, build_verdict_body)
    _reviewed = str(reviewed_head or "").strip()
    _merged = str(merge_head or "").strip()
    if not _reviewed or not _merged:
        return _verdict_comment_failure(
            "identity", "missing_verdict_heads", "reviewed_head/merge_head 为空",
            reviewed_head=_reviewed, merge_head=_merged)
    body = build_verdict_body(number, str(verdict or "").strip() or VERDICT_PASS,
                              _reviewed, _merged)
    primary_scope = _pull_comment_primary_scope(p)
    comments_path = f"/{_pr_comment_endpoint(p)}/{number}/comments"
    can_fallback = _pr_comment_endpoint(p) != "issues"
    target_scope = primary_scope
    target_number = number
    fallback = {"used": False, "target_object": "pull_request", "number": number}
    try:
        resp = _vcs_req(p, "POST", _vcs_url(owner, repo, comments_path, None, p),
                        token, {"body": body})
    except HTTPException as exc:
        status = getattr(exc, "status_code", None)
        if not (can_fallback and status in (404, 405)):
            return _verdict_comment_failure(
                "create", "verdict_comment_create_failed",
                f"创建失败：{str(getattr(exc, 'detail', exc))[:400]}",
                http_status=status, fallback=fallback)
        _linked, _lookup_status, _lookup_err = _resolve_pull_linked_issue(
            p, owner, repo, number, token)
        if _lookup_err is not None:
            return _verdict_comment_failure(
                "fallback_lookup", "verdict_comment_linked_issue_unresolved",
                "PR 详情读取失败，fail-closed，未写入终裁评论",
                http_status=status, lookup_status=_lookup_status, fallback=fallback)
        if _linked is None:
            return _verdict_comment_failure(
                "fallback_lookup", "verdict_comment_no_linked_issue",
                "无唯一关联 Issue，禁止回退到 /issues/{PR 号}/comments",
                http_status=status, fallback=fallback)
        target_scope = "issues"
        target_number = _linked
        fallback_path = f"/issues/{_linked}/comments"
        fallback = {"used": True, "from": "pull_request", "to": "issue",
                    "target_object": "issue", "number": _linked,
                    "http_status": status, "cross_issue": True}
        log.warning(f"Issue #6584/#6615 merge verdict comment {status} on {comments_path} "
                    f"→ explicit cross-object fallback to {fallback_path}")
        try:
            resp = _vcs_req(p, "POST", _vcs_url(owner, repo, fallback_path, None, p),
                            token, {"body": body})
        except HTTPException as exc2:
            return _verdict_comment_failure(
                "create_fallback", "verdict_comment_fallback_failed",
                f"回退写入失败：{str(getattr(exc2, 'detail', exc2))[:400]}",
                http_status=getattr(exc2, "status_code", None), fallback=fallback)
    comment_id = _pull_comment_numeric_id(resp)
    if comment_id is not None:
        try:
            from src.kernel.outbound_ledger import record_outbound
            record_outbound(p, _repo_key_for(p, owner, repo), "issue_comment",
                            str(comment_id), issue_number=str(target_number),
                            origin_channel="api")
        except Exception as _le:
            log.warning(f"outbound_ledger record (merge verdict comment) failed: {_le}")
    if comment_id is None:
        return _verdict_comment_failure(
            "identity", "unverified_comment_id",
            "上游合入后评论响应缺少数字 note_id", confirmed=True,
            upstream_response=_redact_upstream_snippet(resp), fallback=fallback)
    readback = _readback_comment_by_id(p, owner, repo, target_number, target_scope,
                                       comment_id, token)
    if readback is None:
        return _verdict_comment_failure(
            "readback", "verdict_comment_not_persisted",
            "评论已返回 id 但按 id 回读不到，写入状态未确认", confirmed=True,
            comment_id=str(comment_id), fallback=fallback)
    return {"ok": True, "comment_id": str(comment_id),
            "target_scope": target_scope, "fallback": fallback}


@router.put("/{owner}/{repo}/pulls/{number}/merge", operation_id="gitrepo_pulls_merge",
            summary="Merge pull request",
            description="Merges a pull request; returns {merged, sha} plus Issue #7171 landed_sha consistency fields (landed_sha/head_sha_at_merge/recorded_head_sha/source_branch_tip_sha/landed_sha_status/landed_sha_mismatch/landed_sha_reason). The merge initiation re-reads the source branch tip as the landing basis instead of the PR-recorded head.sha; a stale recorded head is recorded as head_snapshot_stale (alarm by default, block when GRAPE_MERGE_LANDED_SHA_MODE=block). Post-merge the landed commit is compared to the head at merge time: commit-graph containment marks content inclusion, a landed commit that is an ancestor of head (older snapshot) sets landed_sha_mismatch=true and is logged, and differing trees alone stay unverified because merge/squash/rebase commits built on an advanced base carry that base in their tree. PR head.sha is NOT the landed content — downstream must check landed_sha. Optional body: merge_method (merge/squash/rebase, default merge) and title (custom merge commit title), passed through to the provider merge endpoint. Upstream failures (e.g. 405 not mergeable) return the upstream status code with the full error message. Issue #2492: merge_method=rebase failures are classified — a rebase conflict returns a Chinese structured detail (reason=rebase_conflict, conflict_commits, suggestion, upstream_message) and any other rebase failure returns a Chinese fallback hint (reason=rebase_failed), both keeping the upstream status code and the raw message in detail.upstream_message; merge/squash failures keep the upstream message untouched. WARNING (live-fire evidence 2026-11-13): an empty body is a REAL merge — GitCode PUT /pulls/{n}/merge with no fields merged the PR with upstream defaults ({merged: true}); there is no dry-run on this endpoint. For a same-task backfill PR that passes the controlled channel (Issue #7276), the response additionally carries a backfill field {allowed, whitelist_hit[], audit_ref}; the controlled channel is gated by env GRAPE_BACKFILL_MERGE_WHITELIST (branch-glob:file-glob,... rules separated by ';' or newline; empty/unset means every same-task self-merge is still denied).")
@audited
def merge_pull(owner: str, repo: str, number: int, body: PRMergeBody | None = None,
               user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_WRITE, "repo.pull_request.merge")
    _payload = None
    if body is not None:
        _filtered = {k: v for k, v in
                     {"merge_method": (body.merge_method or "").strip(),
                      "title": (body.title or "").strip()}.items() if v}
        _payload = _filtered or None
    _token = _repo_token(owner, repo, user, p)
    from src.api.merge_gate import run_merge_gate, run_post_merge_gate, record_gate_log
    _repo_key = f"{owner}/{repo}"
    _pr_detail = _fetch_pull_detail(owner, repo, number, p, _token)
    # 端到端全 AI：agent 合并先过「本链绑定 + 禁止自审自合」两道，再走既有门禁
    # （QA 结论 / merge readiness / 冲突标记扫描对人机一致生效，不因放开权限而放宽）。
    _guard_ctx = None
    _backfill_info = None
    _session_key = ""
    if _is_agent_caller(user):
        _guard_ctx = _release_guard_reject(user, operation=f"pulls merge #{number}",
                              operation_kind="pulls_merge", target_ident=str(number),
                              related_issue_nums=_pr_linked_issue_nums(_pr_detail),
                              allow_cross_issue=bool(body and body.allow_cross_issue),
                              owner=owner, repo=repo, provider=p)
        _session_key = str((user or {}).get("session_key") or "")
        _origin = _pr_origin_task(p, owner, repo, number)
        if _origin and _origin == _session_key:
            _backfill_info = _evaluate_backfill_merge(
                owner, repo, number, _pr_detail, _token, p, _session_key, user)
            if not _backfill_info.get("allowed"):
                raise _agent_self_merge_denied(
                    number,
                    pr_kind=_backfill_info.get("pr_kind") or _PR_KIND_NORMAL,
                    reason=_backfill_info.get("reason") or "self_merge_denied",
                    base_ref=(_backfill_info.get("base_ref")
                              or _backfill_base_ref(_pr_detail)),
                    owner=owner, repo=repo)
        if not _origin:
            log.warning("agent merge without ledger origin_task (legacy/external PR): "
                        f"repo={owner}/{repo} pr={number} "
                        f"task={(user or {}).get('session_key') or ''}")
    _base_info = {"ref": "", "sha": ""}
    _base = (_pr_detail or {}).get("base") if isinstance(_pr_detail, dict) else None
    if isinstance(_base, dict):
        _base_info = {"ref": _base.get("ref") or "", "sha": _base.get("sha") or ""}
    _head_at_merge_sha, _snapshot_fields = _pre_merge_landed_sha_gate(
        owner, repo, number, p, _token, _repo_key, pr_detail=_pr_detail)
    _pre_merge_qa_gate(owner, repo, number, p, _token, _repo_key,
                       pr_detail=_pr_detail, detail_loaded=True)
    from src.api.merge_readiness import (
        BLOCKING_VERDICTS,
        TERMINAL_VERDICTS,
        UNKNOWN,
        evaluate_merge_readiness,
    )

    _target_base_sha = str(getattr(body, "target_base_sha", "") or "").strip()
    if not _target_base_sha:
        _target_base_sha = _dispatch_base_snapshot(_repo_key, _pr_detail)
    _readiness = evaluate_merge_readiness(
        _pr_detail, p, target_base_sha=_target_base_sha)
    if _readiness.get("verdict") in BLOCKING_VERDICTS:
        record_gate_log(_repo_key, number, "pre_merge_readiness", "blocked", _readiness)
        if _readiness.get("verdict") in TERMINAL_VERDICTS:
            _gate_message = (f"merge blocked by merge readiness gate (Issue #8237): "
                             f"PR {_readiness.get('label')}（verdict="
                             f"{_readiness.get('verdict')}），无需再次合入")
        else:
            _gate_message = (f"merge blocked by merge readiness gate (Issue #2324): "
                             f"{_readiness.get('summary')}")
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": _gate_message,
            "gate": {"phase": "pre_merge_readiness",
                     "verdict": _readiness.get("verdict"),
                     "missing": _readiness.get("missing", []),
                     "warnings": _readiness.get("warnings", [])}})
    if _readiness.get("verdict") == UNKNOWN:
        log.warning(f"merge readiness unknown {owner}/{repo}#{number}: "
                    f"{_readiness.get('warnings')}")
    _gate = run_merge_gate(owner, repo, number, p, _token)
    if _gate.get("decision") == "blocked":
        record_gate_log(_repo_key, number, "pre_merge", "blocked", _gate)
        _files = ", ".join(f"{_p}({_n})" for _p, _n in (_gate.get("hard_hits") or {}).items())
        _msg = (f"merge blocked by conflict-marker gate (Issue #752): "
                f"unresolved merge conflict markers found in PR changed files: {_files}")
        try:
            from src.kernel.outbound_ledger import record_outbound
            record_outbound(p, _repo_key_for(p, owner, repo), "pr_merge_blocked", str(number),
                            issue_number=str(number), origin_channel="api")
        except Exception as _le:
            log.warning(f"outbound_ledger record (pr_merge_blocked) failed: {_le}")
        try:
            _trace_body = (f"[Grape] merge blocked: unresolved conflict markers in PR files: {_files}. "
                           f"Manual fix required before merge. (Issue #752)")
            _ep = _pr_comment_endpoint(p)
            _trace_path = f"/{_ep}/{number}/comments"
            _vcs_req(p, "POST", _vcs_url(owner, repo, _trace_path, None, p), _token,
                     {"body": _trace_body})
        except Exception as _ce:
            log.warning(f"merge gate block-trace PR comment failed: {_ce}")
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": _msg,
            "gate": {"phase": "pre_merge", "hard_hits": _gate.get("hard_hits", {}),
                     "soft_hits": _gate.get("soft_hits", {})}})
    if _gate.get("decision") == "warned":
        record_gate_log(_repo_key, number, "pre_merge", "warned", _gate)
        log.warning(f"merge gate soft warning {owner}/{repo}#{number}: "
                    f"{_gate.get('soft_hits')}")
    else:
        record_gate_log(_repo_key, number, "pre_merge", _gate.get("decision", "passed"), _gate)
    try:
        resp = _vcs_req(p, "PUT", _vcs_url(owner, repo, f"/pulls/{number}/merge", None, p),
                        _token, _payload)
    except HTTPException as _merge_exc:
        if (_payload or {}).get("merge_method") == "rebase":
            raise _rebase_merge_failure(_merge_exc, owner, repo, number)
        raise
    if _backfill_info is not None and _backfill_info.get("allowed"):
        _backfill_info["audit_ref"] = _record_backfill_merge_audit(
            p, owner, repo, number, _session_key, _BACKFILL_MERGE_ALLOWED, user,
            base_ref=str(_backfill_info.get("base_ref") or ""),
            whitelist_hit=list(_backfill_info.get("whitelist_hit") or []))
    _merge_sha = resp.get("sha") or "" if isinstance(resp, dict) else ""
    from src.kernel.landed_sha import (
        RELATION_HEAD_IN_LANDED,
        RELATION_LANDED_IN_HEAD,
        STATUS_UNKNOWN,
        STATUS_UNVERIFIED,
        evaluate_landed,
    )
    from src.kernel.landed_sha_metrics import observe_landed_status

    _landed_eval = evaluate_landed(str(_merge_sha or ""), _head_at_merge_sha)
    _landed_tree_sha = ""
    _head_tree_sha = ""
    _landed_relation = ""
    if _landed_eval.get("landed_sha_status") == STATUS_UNVERIFIED:
        _landed_relation = _commit_relation(p, owner, repo, str(_merge_sha or ""),
                                            _head_at_merge_sha, _token)
        if _landed_relation not in (RELATION_HEAD_IN_LANDED, RELATION_LANDED_IN_HEAD):
            _landed_tree_sha = _commit_tree_sha(p, owner, repo, str(_merge_sha or ""), _token)
            _head_tree_sha = _commit_tree_sha(p, owner, repo, _head_at_merge_sha, _token)
        _landed_eval = evaluate_landed(str(_merge_sha or ""), _head_at_merge_sha,
                                       _landed_tree_sha, _head_tree_sha,
                                       relation=_landed_relation)
    _landed_fields = {**_landed_eval, **_snapshot_fields}
    _landed_status = _landed_eval.get("landed_sha_status")
    if _landed_eval.get("landed_sha_mismatch"):
        _landed_decision = "alarmed"
    elif _landed_status in (STATUS_UNVERIFIED, STATUS_UNKNOWN):
        _landed_decision = _landed_status
    else:
        _landed_decision = "passed"
    record_gate_log(_repo_key, number, "post_merge_landed_sha", _landed_decision,
                    _landed_fields)
    observe_landed_status(_landed_status or "", _landed_decision)
    if _landed_eval.get("landed_sha_mismatch"):
        log.warning(f"Issue #7171 landed_sha mismatch {owner}/{repo}#{number}: "
                    f"landed={str(_merge_sha or '-')[:12]} "
                    f"head_at_merge={(_head_at_merge_sha or '-')[:12]} "
                    f"landed_tree={(_landed_tree_sha or '-')[:12]} "
                    f"head_tree={(_head_tree_sha or '-')[:12]}")
    elif _landed_eval.get("landed_sha_status") in (STATUS_UNVERIFIED, STATUS_UNKNOWN):
        log.info(f"Issue #7171 landed_sha {_landed_eval.get('landed_sha_status')} "
                 f"{owner}/{repo}#{number}: landed={str(_merge_sha or '-')[:12]} "
                 f"head_at_merge={(_head_at_merge_sha or '-')[:12]} "
                 f"reason={_landed_eval.get('landed_sha_reason')}")
    _reviewed_head = ""
    _detail_head = (_pr_detail or {}).get("head") if isinstance(_pr_detail, dict) else None
    if isinstance(_detail_head, dict):
        _reviewed_head = str(_detail_head.get("sha") or "")
    try:
        _verdict_comment = _post_merge_verdict_comment(
            p, owner, repo, number, _reviewed_head, str(_merge_sha or ""), _token,
            verdict=_merge_terminal_verdict(p, owner, repo, number, _pr_detail))
    except Exception as _vc_e:  # noqa: BLE001 - 合入已完成，评论异常不得回滚/遮蔽回执
        _verdict_comment = _verdict_comment_failure(
            "exception", "verdict_comment_exception", str(_vc_e)[:400])
    if not _verdict_comment.get("ok"):
        log.warning(f"Issue #6584 merge verdict comment failed {owner}/{repo}#{number}: "
                    f"{_verdict_comment}")
    if isinstance(resp, dict):
        resp = {**resp, "verdict_comment": _verdict_comment}
    _post = run_post_merge_gate(owner, repo, number, p, _token,
                                _base_info.get("ref", ""), _base_info.get("sha", ""),
                                _merge_sha)
    _post_decision = "alarmed" if _post.get("decision") in ("blocked", "warned") \
        else _post.get("decision", "passed")
    record_gate_log(_repo_key, number, "post_merge", _post_decision, _post)
    if _post_decision == "alarmed":
        log.warning(f"merge gate post-merge alarm {owner}/{repo}#{number}: "
                    f"hard={_post.get('hard_hits')} soft={_post.get('soft_hits')}")
    try:
        from src.kernel.outbound_ledger import record_outbound
        _merge_gate_source = bool(
            _is_agent_caller(user) and _session_key
            and _is_article_sre_identity(user))
        record_outbound(
            p, _repo_key_for(p, owner, repo), "pr_merge", str(number),
            issue_number=str(number),
            origin_task=_session_key if _merge_gate_source else "",
            content_hash=str(_base_info.get("ref") or "")
            if _merge_gate_source else "",
            pr_kind=_PR_KIND_MERGE_GATE_SOURCE if _merge_gate_source else "")
    except Exception as _e:
        log.warning(f"outbound_ledger record (merge_pull) failed: {_e}")
    if isinstance(resp, dict):
        resp = {**resp, **_landed_fields}
        if _backfill_info:
            resp = {**resp, "backfill": _backfill_info}
        if _guard_ctx and _guard_ctx.get("cross_issue_override"):
            resp = {**resp,
                    "cross_issue_override": True,
                    "cross_issue_targets": list(_guard_ctx.get("cross_issue_targets") or []),
                    "cross_issue_audit": list(_guard_ctx.get("cross_issue_audit") or [])}
    return resp


@router.get("/{owner}/{repo}/pulls/{number}/comments", operation_id="gitrepo_pulls_comments_list",
            summary="List PR comments",
            description="Lists PR comments (paged). Issue #3608: page/per_page (per_page clamped to 100, never 422) "
                        "plus order=asc|desc. Default order=desc returns the newest page first, so a comment just "
                        "created on a long (>20) PR can be read back; order=asc keeps the legacy oldest-first "
                        "paging passthrough (only explicitly supplied page/per_page are sent upstream, so a bare "
                        "order=asc keeps the provider's own default window). Issue #7497: listing follows the "
                        "provider's create-time PR comment channel (GitHub uses the issues channel, so created PR "
                        "comments are locatable); when the channel is unavailable a structured 502 "
                        "pr_comments_unavailable is returned instead of a silent empty list. Each item's `id` and "
                        "`note_id` are numeric JSON integers (same as comments create), with the original hex id "
                        "kept in `id_hex` (and legacy `node_id`/`hex_id`). The PR number must be a positive integer "
                        "(non-positive returns 400 before any upstream call).")
def list_pull_comments(owner: str, repo: str, number: int, request: Request,
                       page: int = Query(1, ge=1, description="页码（1-based）；order=desc 时为「最新页」起点"),
                       per_page: int = Query(20, ge=1,
                                             description=f"每页条数；默认 20；上限 {_PR_COMMENTS_MAX_PER_PAGE}，超限夹取"),
                       order: Literal["asc", "desc"] = Query("desc",
                                                             description="asc=旧行为（升序分页透传）；"
                                                                         "desc=按时间倒序（默认，回读最新评论）"),
                       user: dict = Depends(get_current_user_or_api_key),
                       p: str = Depends(_provider)):
    _validate_comment_number(number, "PR", p)
    _per_page = min(per_page, _PR_COMMENTS_MAX_PER_PAGE)
    if order == "desc" and os.environ.get("GRAPE_PR_COMMENTS_ORDER_DEFAULT", "desc").strip().lower() == "asc":
        order = "asc"
    _token = _repo_token(owner, repo, user, p)
    _list_path = _pr_comment_list_path(p, number)
    if order == "asc":
        _params: dict = {}
        if "page" in request.query_params:
            _params["page"] = page
        if "per_page" in request.query_params:
            _params["per_page"] = _per_page
        _resp = _vcs_req(p, "GET", _vcs_url(owner, repo, _list_path,
                                            _params or None, p), _token)
        _resp = _require_pr_comments_list(_resp, p, owner, repo, number)
        return _project_pull_comments(_resp)
    # Issue #3608：默认倒序——本地按时间排序后再切片。上游（gitcode/gitee/github）PR 评论
    # 列表不提供通用的排序参数，逐页拉全量（每页 100，安全上限 20 页）后倒序是最小闭环；
    # 逐页短页终止，避免依赖上游 total/静默钳制（同 #1076 判末页口径）。
    collected = _fetch_pull_comments(p, owner, repo, number, _token)
    collected = _require_pr_comments_list(collected, p, owner, repo, number)
    collected = _project_pull_comments(collected)
    ordered = sorted(collected, key=_pull_comment_sort_key, reverse=True)
    return ordered[(page - 1) * _per_page: page * _per_page]


def _pr_comment_channel_closed_detail(number: int, *, linked_number: int | None,
                                      lookup_status: int | None, lookup_err: Exception | None,
                                      fallback_requested: bool) -> dict:
    detail = {
        "code": 422,
        "upstream_status": 405,
        "degraded": False,
        "comment_target": {"used": False, "target_object": "pull_request", "number": number},
    }
    if lookup_err is not None:
        status, code = "lookup_failed", "pr_comment_linked_issue_unresolved"
        detail["lookup_status"] = lookup_status
        detail["message"] = (f"PR #{number} comment returned 405 (PR merged/closed); "
                             "PR comment NOT written. PR detail fetch failed, so the linked "
                             "Issue could not be resolved.")
        detail["next_step"] = ("Retry once PR detail is available, or open the PR page to find "
                               "the linked Issue and comment there.")
    elif linked_number is None:
        status, code = "none", "pr_comment_no_linked_issue"
        detail["message"] = (f"PR #{number} comment returned 405 (PR merged/closed); "
                             "PR comment NOT written. No unambiguous linked Issue was found; "
                             "/issues/{number}/comments is not a valid redirect because PR and "
                             "Issue number spaces are independent.")
        detail["next_step"] = ("Record the conclusion outside the closed PR channel (e.g. task "
                               "result); there is no linked Issue that can receive this comment.")
    else:
        status, code = "resolved", "pr_comment_channel_closed"
        detail["linked_issue"] = linked_number
        detail["comment_target"]["suggested_issue"] = linked_number
        detail["message"] = (f"PR #{number} comment returned 405 (PR merged/closed); "
                             f"PR comment NOT written. Linked Issue #{linked_number} can still "
                             "receive the comment.")
        if fallback_requested:
            detail["next_step"] = f"Comment on linked Issue #{linked_number} directly."
        else:
            detail["next_step"] = (f"Comment on linked Issue #{linked_number}, or retry with "
                                   "allow_merged_fallback=true to restore the automatic fallback "
                                   "(degraded=true / comment_target).")
    detail["linked_issue_status"] = status
    detail["linked_issue_error_code"] = code
    detail["error_code"] = code if fallback_requested else "pr_comment_channel_closed"
    detail["reason"] = detail["error_code"]
    # Issue #7007: a 405 is a decided terminal state, not a transient 422; reconciliation
    # degrades to the linked Issue comment or the local ledger instead of retrying the PR
    # comment, which can never succeed on this channel.
    detail["error_class"] = "not_commentable"
    detail["not_commentable"] = True
    detail["retryable"] = False
    detail["degrade_to"] = ["linked_issue_comment", "local_ledger"]
    return detail


@router.post("/{owner}/{repo}/pulls/{number}/comments", operation_id="gitrepo_pulls_comments_create", summary="Create PR comment",
             description="Creates a PR comment (body required). Issue #585: the GitHub provider routes this through "
                         "POST /issues/{number}/comments (a PR is an issue; that endpoint only needs body), because "
                         "GitHub's /pulls/{n}/comments is the inline review comment endpoint which requires "
                         "commit_id/path/line and returns 422 for body-only payloads. GitCode keeps /pulls/{n}/comments. "
                         "Issue #754: GitCode 405 (PR already merged, not reviewable) can fall back to the "
                         "PR's linked Issue comments channel. Issue #7056 A14: that fallback is on by default (backward compatible); "
                         "pass allow_merged_fallback=false to fail closed with 422 + "
                         "error_code=pr_comment_channel_closed (explicit 'PR comment NOT written', plus the "
                         "linked Issue number when resolvable). With the default (true) the response "
                         "carries degraded=true / degraded_reason=pr_merged_405 and comment_target.used=true. "
                         "Issue #6615/#7726: the fallback resolves the "
                         "unique linked Issue from the structured signals the provider returns "
                         "(issues/inner_issue_nums when present), the issue-N source branch, "
                         "declarative/URL links in title, body and PR comments (same-number "
                         "explicit links kept), bare #N in body and PR comments ignored as "
                         "background references, and a bare #N in the title kept unless equal "
                         "to the PR's own number; "
                         "unresolved/ambiguous link returns 422 "
                         "pr_comment_no_linked_issue (or pr_comment_linked_issue_unresolved when the PR detail "
                         "lookup itself fails) without writing to a same-number Issue. "
                         "Issue #3608: the 2xx upstream response is accepted only with a verifiable numeric note_id "
                         "(note_id numeric, or id numeric / digit-only string). A hex-only id is NOT proof of "
                         "persistence (update/delete with it returns 422) and now fails with 502 + reason + redacted "
                         "upstream snippet instead of a silent success; read back with pulls comments list before "
                         "Issue #7497: the response `id` retains its original (hex string) form "
                         "for backward compatibility; the numeric id is in `note_id` (use it for "
                         "update/delete); `id_hex` (plus legacy `node_id`/`hex_id`) is an alias "
                         "for the hex id. "
                         "The PR number must be a positive integer (non-positive returns 400 before any "
                         "upstream call).")
@audited
def create_pull_comment(owner: str, repo: str, number: int, body: CommentBody,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _validate_comment_number(number, "PR", p)
    # Issue #372 R4.1: PR 评论同样追加标记
    _capability_guard(owner, repo, user, p, CAP_PULLS_COMMENT)
    _body = separate_bare_url_description(body.body or "")
    _release_guard_reject(user, operation=f"pulls comment #{number}", body=body.body or "",
                          operation_kind="pulls_comment", target_ident=str(number),
                          allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    if "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    _slot_repo_key = _repo_key_for(p, owner, repo)
    _report_slot = _report_slot_precheck(_slot_repo_key, "pulls", number, _body)
    if _report_slot["kind"] == "published":
        return _report_slot_existing_response(_report_slot, _body, number)
    if _report_slot["kind"] == "in_progress":
        raise _report_slot_conflict(_report_slot)
    _comments_path = f"/{_pr_comment_endpoint(p)}/{number}/comments"
    _can_fallback = _pr_comment_endpoint(p) != "issues"
    _token = _repo_token(owner, repo, user, p)
    _primary_scope = _pull_comment_primary_scope(p)
    _target_scope = _primary_scope
    _fallback_info = {"used": False, "target_object": "pull_request", "number": number}
    _ledger_issue = str(number)
    _readback_number = number
    try:
        resp = _vcs_req(p, "POST", _vcs_url(owner, repo, _comments_path, None, p),
                        _token, {"body": _body})
    except HTTPException as _e:
        _status = getattr(_e, "status_code", None)
        if _can_fallback and _status == 405:
            # Issue #754: GitCode merged/closed PR POST /pulls/{n}/comments returns 405.
            # Issue #6615/#7726: PR and Issue number spaces are independent; 405 fallback must
            # first resolve the linked Issue (structured signals, declarative/URL links in
            # title/body/comments, same-number explicit links kept; bare #N excluded), then
            # write to the unique linked Issue; no link or ambiguous -> fail-closed, never use
            # PR number as Issue number.
            # Issue #6584: track cross-object fallback in _target_scope + _fallback_info.
            # Issue #7056 A14: the fallback is on by default (backward compatible).
            # Pass allow_merged_fallback=false to fail closed with 422 + the closed
            # PR comment channel (and the linked Issue that can still take the comment)
            # instead of silently writing to another object.
            _linked_number, _lookup_status, _lookup_err = _resolve_pull_linked_issue(
                p, owner, repo, number, _token, source_issue=body.source_issue)
            if not body.allow_merged_fallback:
                log.warning(f"Issue #7056 PR comment 405 closed-channel fail-closed "
                            f"{owner}/{repo}#{number} linked_issue={_linked_number} "
                            f"lookup_status={_lookup_status} "
                            f"lookup_failed={_lookup_err is not None}")
                raise HTTPException(status_code=422, detail=_pr_comment_channel_closed_detail(
                    number, linked_number=_linked_number, lookup_status=_lookup_status,
                    lookup_err=_lookup_err, fallback_requested=False))
            if _lookup_err is not None:
                log.warning(f"PR comment 405 fallback aborted: pulls get failed "
                            f"pr={number} lookup_status={_lookup_status}")
                _report_slot_release(_slot_repo_key, _report_slot)
                raise HTTPException(status_code=422, detail=_pr_comment_channel_closed_detail(
                    number, linked_number=None, lookup_status=_lookup_status,
                    lookup_err=_lookup_err, fallback_requested=True)) from _lookup_err
            if _linked_number is None:
                log.warning(f"PR comment 405 fallback aborted: no unambiguous "
                            f"linked issue pr={number}")
                _report_slot_release(_slot_repo_key, _report_slot)
                raise HTTPException(status_code=422, detail=_pr_comment_channel_closed_detail(
                    number, linked_number=None, lookup_status=None,
                    lookup_err=None, fallback_requested=True))
            _fallback_path = f"/issues/{_linked_number}/comments"
            _ledger_issue = str(_linked_number)
            _readback_number = _linked_number
            _target_scope = "issues"
            _fallback_info = {"used": True, "from": "pull_request", "to": "issue",
                              "target_object": "issue", "number": _linked_number,
                              "http_status": 405, "cross_issue": True,
                              "degraded": True, "reason": "pr_merged_405"}
            log.warning(f"Issue #754/#6584 PR comment 405 on {_comments_path} "
                        f"-> fallback to {_fallback_path} "
                        f"(pr={number} linked_issue={_linked_number})")
            resp = _vcs_req(p, "POST", _vcs_url(owner, repo, _fallback_path, None, p),
                            _token, {"body": _body})
        else:
            _report_slot_release(_slot_repo_key, _report_slot)
            raise
    _comment_id = _pull_comment_numeric_id(resp)
    _target_object = "pull_request" if _target_scope == "pulls" else "issue"
    if _comment_id is None:
        log.warning(f"Issue #3608 PR comment create unverified on {owner}/{repo}#{number}: "
                    f"no numeric note_id in upstream response")
        _report_slot_release(_slot_repo_key, _report_slot)
        raise HTTPException(status_code=502,
                            detail=_pull_comment_unverified_detail(
                                resp, _target_object, _readback_number))
    _readback = _readback_comment_by_id(p, owner, repo, _readback_number, _target_scope,
                                        _comment_id, _token)
    if _readback is None:
        log.warning(f"Issue #6584 PR comment create readback failed on "
                    f"{owner}/{repo}#{_readback_number} id={_comment_id} scope={_target_scope}")
        _report_slot_release(_slot_repo_key, _report_slot)
        raise HTTPException(status_code=502, detail=_comment_not_persisted_detail(
            _target_object, _readback_number, _comment_id,
            fallback=_fallback_info, upstream=resp))
    if _fallback_info.get("used"):
        resp = {**resp, "comment_target": _fallback_info, "degraded": True,
                "degraded_reason": "pr_merged_405"}
    resp = _normalize_pull_comment(resp)
    # Issue #453 台账（S29-G1，网关 PR 端点族补全）：PR 评论入账——系统内部发 PR 评论
    # 走 event_pipeline 裸 urllib 路径（已入账），此网关端点原先漏账，仅剩外部 API 调用者
    # 的理论路径无台账防线。回流按 note_hook_pr 评论 ID 对账；系统内部 QA 回帖 PR 的
    # note_hook_pr 回声即命中。best-effort 不阻断。
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        _rk = _repo_key_for(p, owner, repo)
        _cid = extract_content_id(resp, "issue_comment")
        _hash = content_hash_md5(_body)
        _origin = str((user or {}).get("session_key") or "")
        record_outbound(p, _rk, "issue_comment", _cid,
                        issue_number=_ledger_issue, origin_task=_origin,
                        content_hash=_hash)
        if not _fallback_info.get("used"):
            _pr_detail = _fetch_pull_detail(owner, repo, number, p, _token)
            _owned = _agent_pull_foreign_denial(
                user, p, owner, repo, number, _pr_detail,
                ignore_session_write=True) is None
            if _owned:
                record_outbound(p, _rk, "pr_write", _cid,
                                issue_number=str(number), origin_task=_origin,
                                content_hash=_hash)
            else:
                log.info(f"outbound_ledger skip pr_write (comment, PR not session-owned): "
                         f"{owner}/{repo}#{number}")
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_pull_comment) failed: {_e}")
    return resp


def _first_digit_id(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    rid = obj.get("id")
    if isinstance(rid, bool):
        return None
    if isinstance(rid, int):
        return str(rid)
    if isinstance(rid, str) and rid.isdigit():
        return rid
    return None





def _resolve_hex_note_id_in_scope(p: str, owner: str, repo: str, number: int | str,
                                  cid: str, token: str, scope: str) -> str | None:
    single_base, list_path = _comment_scope_paths(p, scope, number)
    try:
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"{single_base}/{cid}", None, p), token)
        note_id = _first_digit_id(resp)
        if note_id:
            return note_id
    except HTTPException as e:
        if e.status_code in (401, 403):
            raise
        log.warning(f"Issue #3821 {scope} hex comment_id single lookup failed ({cid}): {e.detail}")
    try:
        items = _vcs_req(p, "GET", _vcs_url(owner, repo, list_path, None, p), token)
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                _keys = {str(it.get("id") or "").lower(),
                         str(it.get("discussion_id") or "").lower()}
                if cid.lower() in _keys:
                    note_id = _first_digit_id(it)
                    if note_id:
                        return note_id
    except HTTPException as e:
        log.warning(f"Issue #3821 {scope} hex comment_id list fallback failed ({cid}): {e.detail}")
    return None


def _resolve_comment_note_id(p: str, owner: str, repo: str, number: int | str,
                             comment_id: str, token: str, scope: str = "pulls") -> str:
    cid = _normalize_comment_id_or_422(comment_id)
    if cid.isdigit():
        return cid
    if not _pflag(p, "PR_COMMENT_ID_HEX"):
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "message": f"comment_id={cid} 非法：{p} 的评论 id 为数字 note_id，不接受十六进制 id"})
    note_id = _resolve_hex_note_id_in_scope(p, owner, repo, number, cid, token, scope)
    if note_id:
        return note_id
    raise HTTPException(status_code=422, detail={
        "code": 422,
        "message": f"comment_id={cid} 无法解析为 {scope} note_id：该 id 在 {scope} 评论通道不存在或形态不匹配；"
                   f"请改用列表响应中的数字 note_id（update --comment_id 支持数字 note_id 与 create 响应的十六进制 id）"})


def _comment_write_subpath(p: str, scope: str, note_id: str, number: int | str) -> str:
    if scope == "issues":
        if _pflag(p, "ISSUE_COMMENT_FLAT_PATH", True):
            return f"/issues/comments/{note_id}"
        return f"/issues/{number}/comments/{note_id}"
    if _pflag(p, "PR_COMMENT_FLAT_PATH", True):
        return f"/pulls/comments/{note_id}"
    return f"/pulls/{number}/comments/{note_id}"


def _comment_scope_paths(p: str, scope: str, number: int | str) -> tuple[str, str]:
    if scope == "issues":
        list_path = f"/issues/{number}/comments"
        single_base = "/issues/comments" if _pflag(p, "ISSUE_COMMENT_FLAT_PATH", True) else list_path
        return single_base, list_path
    list_path = f"/pulls/{number}/comments"
    single_base = "/pulls/comments" if _pflag(p, "PR_COMMENT_FLAT_PATH", True) else list_path
    return single_base, list_path


def _pull_comment_primary_scope(p: str) -> str:
    return "issues" if _pr_comment_endpoint(p) == "issues" else "pulls"


def _resolve_pull_linked_issue(p: str, owner: str, repo: str, number: int,
                               token: str,
                               source_issue="") -> tuple[int | None, int | None, Exception | None]:
    """解析 PR 评论回退的唯一关联 Issue，供终裁与创建两入口复用。

    终裁在评论写入返回 404/405 时调用，创建在返回 405 时调用；取 PR 原始详情与 PR
    评论后交给 ``_fallback_linked_issue`` 分级优先级解析（显式合法 source_issue >
    结构化硬证据 > 标题/正文/评论引用），避免任一处自行实现导致口径分叉；
    评论读取失败降级为仅按详情/标题解析。返回 ``(linked, lookup_status, lookup_error)``：
    ``lookup_error`` 非空表示详情读取失败；``linked`` 为空且无错误表示无唯一关联 Issue
    （fail-closed）。
    """
    try:
        _pr_detail = _vcs_req(
            p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
    except HTTPException as exc:
        return None, getattr(exc, "status_code", None), exc
    from src.domains.runtime.vcs.issue_ref_filter import _fallback_linked_issue
    _comments = None
    try:
        _fetched = _fetch_pull_comments(p, owner, repo, number, token)
        if isinstance(_fetched, list):
            _comments = _fetched
        else:
            log.warning(f"PR comment fallback linked-issue comments unavailable "
                        f"{owner}/{repo}#{number}: {str(_fetched)[:160]}")
    except Exception as _ce:  # noqa: BLE001 - 评论读取失败降级为仅按详情/标题解析
        log.warning(f"PR comment fallback linked-issue comments fetch failed "
                    f"{owner}/{repo}#{number}: {_ce}")
    return _fallback_linked_issue(_pr_detail, _comments,
                                  source_issue=source_issue), None, None


def _normalize_comment_id_or_422(comment_id: str) -> str:
    import re
    cid = (comment_id or "").strip()
    if not cid:
        raise HTTPException(status_code=422, detail={"code": 422, "message": "comment_id 不能为空"})
    if cid.isdigit():
        return cid
    if not re.fullmatch(r"[0-9a-fA-F]+", cid) or not re.search(r"[a-fA-F]", cid):
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "message": "comment_id 非法：仅支持 note_id（数字，推荐）或 create 响应返回的十六进制 id（兼容形态）"})
    return cid


def _resolve_pull_comment_target(p: str, owner: str, repo: str, number: int,
                                 comment_id: str, token: str) -> tuple[str, str]:
    cid = _normalize_comment_id_or_422(comment_id)
    primary = _pull_comment_primary_scope(p)
    if cid.isdigit():
        return cid, primary
    if not _pflag(p, "PR_COMMENT_ID_HEX"):
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "message": f"comment_id={cid} 非法：{p} 的评论 id 为数字 note_id，不接受十六进制 id"})
    secondary = "issues" if primary == "pulls" else "pulls"
    for scope in (primary, secondary):
        note_id = _resolve_hex_note_id_in_scope(p, owner, repo, number, cid, token, scope)
        if note_id:
            return note_id, scope
    raise HTTPException(status_code=422, detail={
        "code": 422,
        "message": f"comment_id={cid} 无法解析为 note_id：issue/pulls 评论通道均未命中该 id；"
                   f"请改用列表响应中的数字 note_id（update --comment_id 支持数字 note_id 与 create 响应的十六进制 id）"})


def _resolve_pull_comment_note_id(p: str, owner: str, repo: str, number: int,
                                  comment_id: str, token: str) -> str:
    return _resolve_pull_comment_target(p, owner, repo, number, comment_id, token)[0]


def _is_note_type_mismatch_400(exc: HTTPException) -> bool:
    if getattr(exc, "status_code", None) != 400:
        return False
    detail = getattr(exc, "detail", None)
    msg = str(detail.get("message") or "") if isinstance(detail, dict) else str(detail or "")
    _m = msg.lower()
    return "note type" in _m and "not correct" in _m


def _write_pull_comment_note(p: str, method: str, owner: str, repo: str, number: int,
                             note_id: str, token: str, scope: str,
                             body: dict | None = None):
    scopes = [scope]
    if _pflag(p, "PR_COMMENT_ID_HEX"):
        _secondary = "issues" if scope == "pulls" else "pulls"
        if _secondary != scope:
            scopes.append(_secondary)
    for _i, _scope in enumerate(scopes):
        _sub = _comment_write_subpath(p, _scope, note_id, number)
        try:
            return _vcs_req(p, method, _vcs_url(owner, repo, _sub, None, p), token, body)
        except HTTPException as _e:
            if _i == len(scopes) - 1 or not _is_note_type_mismatch_400(_e):
                raise
            log.warning(f"Issue #3821 {method} {_sub} note type mismatch "
                        f"→ fallback {_comment_write_subpath(p, scopes[_i + 1], note_id, number)}")
    raise AssertionError("unreachable")


@router.patch("/{owner}/{repo}/pulls/{number}/comments/{comment_id}", operation_id="gitrepo_pulls_comments_update",
              summary="Update PR comment",
              description="Updates a PR comment body by comment id (body required). Issue #563: CLI self-correction for mis-sent PR comments. "
                          "Issue #623 contract: comment_id accepts the numeric note_id (recommended) or the hex id returned by the create/list comment "
                          "response (compat form, auto-mapped to note_id server-side); other forms return 422. "
                          "Issue #3821: routes to the same note channel used at create time (/pulls note vs /issues note for merged-PR fallback).")
@audited
def update_pull_comment(owner: str, repo: str, number: int, comment_id: str, body: CommentBody,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _validate_comment_number(number, "PR", p)
    _capability_guard(owner, repo, user, p, CAP_PULLS_COMMENT)
    _token = _repo_token(owner, repo, user, p)
    note_id, scope = _resolve_pull_comment_target(p, owner, repo, number, comment_id, _token)
    return _write_pull_comment_note(p, "PATCH", owner, repo, number, note_id, _token, scope,
                                    {"body": separate_bare_url_description(body.body or "")})


@router.delete("/{owner}/{repo}/pulls/{number}/comments/{comment_id}", operation_id="gitrepo_pulls_comments_delete", summary="Delete PR comment", description="Deletes a PR comment by comment id. Issue #563: CLI self-correction for mis-sent PR comments. comment_id accepts the numeric note_id or the hex id returned by the create/list response (gitcode/gitee: resolved to note_id server-side before DELETE; hex is rejected by those upstreams). Issue #3821: routes to the same note channel used at create time (/pulls note vs /issues note for merged-PR fallback).")
@audited
def delete_pull_comment(owner: str, repo: str, number: int, comment_id: str,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _validate_comment_number(number, "PR", p)
    _capability_guard(owner, repo, user, p, CAP_PULLS_COMMENT)
    _token = _repo_token(owner, repo, user, p)
    note_id, scope = _resolve_pull_comment_target(p, owner, repo, number, comment_id, _token)
    return _write_pull_comment_note(p, "DELETE", owner, repo, number, note_id, _token, scope)



_PULL_STAT_FIELDS = ("changed_files", "additions", "deletions")

_PULL_STATS_CACHE: dict = {}
_PULL_STATS_CACHE_LOCK = threading.Lock()
_PULL_STATS_FETCH_LOCKS: dict = {}
_PULL_STATS_FETCH_LOCKS_MAX_DEFAULT = 64
_PULL_STATS_CACHE_MAX = 256
_PULL_STATS_CACHE_TTL_DEFAULT = 600.0
_PULL_STATS_FAIL_TTL_DEFAULT = 15.0


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return max(0.0, float(raw)) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _pull_stats_cache_ttl() -> float:
    return _env_float("GRAPE_PULL_STATS_CACHE_TTL_S", _PULL_STATS_CACHE_TTL_DEFAULT)


def _pull_stats_fail_ttl() -> float:
    return _env_float("GRAPE_PULL_STATS_FAIL_TTL_S", _PULL_STATS_FAIL_TTL_DEFAULT)


def _pull_stats_fetch_locks_max() -> int:
    raw = os.environ.get("GRAPE_PULL_STATS_FETCH_LOCKS_MAX")
    try:
        return max(1, int(raw)) if raw not in (None, "") else _PULL_STATS_FETCH_LOCKS_MAX_DEFAULT
    except (TypeError, ValueError):
        return _PULL_STATS_FETCH_LOCKS_MAX_DEFAULT




def _pull_file_stat_sum(files: list, key: str):
    vals = [item[key] for item in files if isinstance(item, dict) and _pull_stat_is_int(item.get(key))]
    if vals:
        return sum(vals)
    return 0 if not files else None


def _pull_page_total(files: list, pagination: dict, page: int, per_page: int):
    total = pagination.get("changed_files")
    if _pull_stat_is_int(total):
        return total
    if page == 1 and len(files) != per_page:
        return len(files)
    return None








def _pull_stats_from_files(owner: str, repo: str, number: int | str, p: str, token: str) -> dict:
    files, hint, complete = _pull_files_fetch_all(owner, repo, number, p, token)
    if not complete:
        return {"changed_files": hint, "additions": None, "deletions": None}
    changed = hint if hint is not None else len(files)
    return {"changed_files": changed,
            "additions": _pull_file_stat_sum(files, "additions"),
            "deletions": _pull_file_stat_sum(files, "deletions")}


def _pull_stats_cache_key(owner: str, repo: str, number, p: str, detail: dict,
                          user: dict | None = None) -> str:
    head = detail.get("head")
    sha = str(((head or {}).get("sha") if isinstance(head, dict) else "") or "").strip()
    if not sha or sha.lower() in ("none", "null"):
        return ""
    scope = _issues_cache_scope(user or {})
    return (f"{p}:{(owner or '').lower()}/{(repo or '').lower()}#{number}"
            f"@{sha}:{scope}")


def _pull_stats_cached(key: str):
    if not key:
        return None
    now = time.time()
    with _PULL_STATS_CACHE_LOCK:
        hit = _PULL_STATS_CACHE.get(key)
        if hit is None:
            return None
        stats, expires_at = hit
        if expires_at < now:
            _PULL_STATS_CACHE.pop(key, None)
            return None
        return dict(stats)


def _pull_stats_cache_store(key: str, stats: dict, ttl: float, *, keep_complete: bool = False) -> bool:
    if not key or ttl <= 0:
        return False
    now = time.time()
    with _PULL_STATS_CACHE_LOCK:
        if keep_complete:
            cur = _PULL_STATS_CACHE.get(key)
            if cur is not None:
                cur_stats, cur_expires_at = cur
                if cur_expires_at >= now and not any(
                        cur_stats.get(k) is None for k in _PULL_STAT_FIELDS):
                    return False
        if len(_PULL_STATS_CACHE) >= _PULL_STATS_CACHE_MAX:
            now = time.time()
            for k in list(_PULL_STATS_CACHE):
                if _PULL_STATS_CACHE.get(k, (None, 0.0))[1] < now:
                    _PULL_STATS_CACHE.pop(k, None)
            if len(_PULL_STATS_CACHE) >= _PULL_STATS_CACHE_MAX:
                _PULL_STATS_CACHE.clear()
        _PULL_STATS_CACHE[key] = (dict(stats), now + ttl)
        return True


def _pull_stats_cache_put(key: str, stats: dict) -> None:
    if any(stats.get(k) is None for k in _PULL_STAT_FIELDS):
        return
    _pull_stats_cache_store(key, stats, _pull_stats_cache_ttl())


def _pull_stats_fail_put(key: str, stats: dict) -> None:
    _pull_stats_cache_store(key, stats, _pull_stats_fail_ttl(), keep_complete=True)


def _pull_stats_fetch_lock(key: str):
    if not key:
        return None
    with _PULL_STATS_CACHE_LOCK:
        lock = _PULL_STATS_FETCH_LOCKS.get(key)
        if lock is None:
            limit = _pull_stats_fetch_locks_max()
            if len(_PULL_STATS_FETCH_LOCKS) >= limit:
                for stale in list(_PULL_STATS_FETCH_LOCKS)[: max(1, len(_PULL_STATS_FETCH_LOCKS) - limit + 1)]:
                    _PULL_STATS_FETCH_LOCKS.pop(stale, None)
            lock = threading.Lock()
            _PULL_STATS_FETCH_LOCKS[key] = lock
        return lock


def _pull_stats_fetch_and_cache(owner: str, repo: str, number, p: str, user: dict, key: str) -> dict:
    try:
        stats = _pull_stats_from_files(owner, repo, number, p, _repo_token(owner, repo, user, p))
    except Exception as e:
        log.warning(f"pull stats backfill failed (degrade to null) {owner}/{repo}#{number}: {e}")
        stats = {k: None for k in _PULL_STAT_FIELDS}
        try:
            _pull_stats_fail_put(key, stats)
        except Exception as ce:
            log.warning(f"pull stats negative cache write failed {owner}/{repo}#{number}: {ce}")
        return stats
    try:
        _pull_stats_cache_put(key, stats)
    except Exception as e:
        log.warning(f"pull stats cache write failed {owner}/{repo}#{number}: {e}")
    return stats


def _backfill_pull_stats(detail: dict, owner: str, repo: str, number: int | str,
                         user: dict, p: str) -> dict:
    missing = [k for k in _PULL_STAT_FIELDS if not _pull_stat_is_int(detail.get(k))]
    if not missing:
        return detail
    key = _pull_stats_cache_key(owner, repo, number, p, detail, user)
    stats = _pull_stats_cached(key)
    if stats is None:
        lock = _pull_stats_fetch_lock(key)
        if lock is None:
            stats = _pull_stats_fetch_and_cache(owner, repo, number, p, user, key)
        else:
            with lock:
                stats = _pull_stats_cached(key)
                if stats is None:
                    stats = _pull_stats_fetch_and_cache(owner, repo, number, p, user, key)
    return {**detail, **{k: stats.get(k) for k in missing}}


def _pull_files_normalize(resp, *, p: str, page: int = 1,
                          per_page: int = _PULL_FILES_PAGE_SIZE) -> dict:
    files, pagination, truncated = _pull_files_payload(resp, provider=p)
    known = files is not None
    files = files or []
    changed = None if (truncated or not known) else _pull_page_total(
        files, pagination, page, per_page)
    out = {"page": page, "per_page": per_page, "changed_files": changed}
    out.update({k: v for k, v in pagination.items() if k not in out})
    return {"files": files, "_pagination": out}




























@router.get("/{owner}/{repo}/pulls/{number}/files", operation_id="gitrepo_pulls_files", summary="List PR changed files",
            description="Lists files changed in a pull request. Issue #585: page/per_page pass through to the provider "
                        "(GitHub default per_page=30 silently truncated large PRs; default here is per_page=100). "
                        "For changed_files>100 PRs, page through manually; tree --depth recursive is a fallback for huge PRs. "
                        "Issue #731: file diff content is always normalized to the unified field path .patch.diff; "
                        "top-level .diff (if returned by the provider) is merged into .patch.diff. "
                        "Issue #750: doubly JSON-encoded patch strings are inner-decoded, so .patch.diff "
                        "is always a bare diff text string (single json.loads downstream). "
                        "Issue #6022: the response shape is always `{files: [], _pagination: {...}}` for every provider "
                        "(GitHub's top-level array is wrapped here; GitLab /merge_requests/{iid}/changes `changes[]` is "
                        "unpacked into file objects). `_pagination` always carries page/per_page/changed_files, where "
                        "`_pagination.changed_files` is the authoritative total only when it is actually knowable: the "
                        "provider's own total, or a short first page (end of stream). On a full first page, any page>1, "
                        "an unrecognizable upstream shape, or a GitLab `overflow=true` (change set truncated upstream) it "
                        "is explicit null — never the page's item count, never a silent 0. pulls get backfills its "
                        "changed_files/additions/deletions from this endpoint by paging through with the same total rule, "
                        "so pulls get.changed_files == pulls files._pagination.changed_files whenever the latter is "
                        "non-null; when it is null the single page cannot determine the total — use pulls get instead. "
                        "Issue #6032: provider dialects (GitLab /changes entry fields, unpaged single-shot set, "
                        "truncation flag) are normalized inside the provider module hook; this route only recognizes "
                        "neutral shapes (top-level array / {files: [...], _pagination: {...}}). "
                        "Issue #6112: every file entry carries a status. Provider-supplied values "
                        "(including unchanged/copied) are preserved; when omitted, status is inferred from "
                        "authoritative patch flags (new_file/deleted_file/renamed_file) first, then rename "
                        "markers and diff headers. Inference never returns unchanged.")
def list_pull_files(owner: str, repo: str, number: int, page: int = Query(1, ge=1),
                    per_page: int = Query(100, ge=1, le=100),
                    user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider),
                    response: Response = None):
    _token = _repo_token(owner, repo, user, p)
    _ctx = None
    try:
        _ctx = _pull_head_context(owner, repo, number, _token, p)
    except Exception as _e:
        log.warning(f"pulls files head precheck skipped {owner}/{repo}#{number}: {_e}")
        _ctx = None
    resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/files",
                                       {"page": page, "per_page": per_page}, p), _token)
    _stale = dict((_ctx or {}).get("stale") or {})
    if _stale and _stale.get("head_stale_reason") == "head_sha_mismatch":
        _fresh = _pull_files_via_compare(owner, repo, _ctx or {}, _token, p)
        if _fresh is not None:
            resp = _fresh
            _stale["diff_refreshed"] = True
        else:
            _stale["diff_refreshed"] = False
    out = _pull_files_normalize(resp, p=p, page=page, per_page=per_page)
    out["files"] = _project_pull_files_status(
        _project_pull_files_diff(_normalize_pull_files_diff(out["files"])))
    if _stale and response is not None:
        response.headers["X-PR-Head-Stale"] = "true"
        response.headers["X-PR-Head-Stale-Reason"] = str(
            _stale.get("head_stale_reason") or "")
        response.headers["X-PR-Recorded-Head-Sha"] = str(
            _stale.get("recorded_head_sha") or "")
        response.headers["X-PR-Remote-Head-Sha"] = str(
            _stale.get("remote_head_sha") or "")
        if "diff_refreshed" in _stale:
            response.headers["X-PR-Diff-Refreshed"] = (
                "true" if _stale.get("diff_refreshed") else "false")
    if _stale:
        log.info(f"pulls files head stale {owner}/{repo}#{number}: "
                 f"reason={_stale.get('head_stale_reason')} "
                 f"diff_refreshed={_stale.get('diff_refreshed')}")
    return out


class ArtifactCleanBody(BaseModel):
    dry_run: bool = Field(
        True,
        title="Dry run",
        description="When true (default) only reports what would be deleted plus the guard "
                    "impact; no upstream DELETE is issued.",
    )
    ref: str = Field("", title="Branch/tag/sha", description="Defaults to the repo default branch.")
    message: str = Field("", title="Commit message", description="Optional cleanup commit message.")


@router.post("/{owner}/{repo}/issues/{number}/artifacts/clean",
             operation_id="gitrepo_issue_artifacts_clean",
             summary="Precheck and clean docs/issue-N artifacts (Issue #996)",
             description="Lists `docs/issue-N/*`, runs the committed-guard impact precheck, and only "
                         "when no guard script references the paths deletes them via the contents "
                         "API. `dry_run` defaults to true, so a plain call reports impact and "
                         "deletions without touching the repo. Guard hits always skip deletion "
                         "(never bypassed). Failures are returned per path, not swallowed.")
@audited
def clean_issue_artifacts_endpoint(owner: str, repo: str, number: int | str, body: ArtifactCleanBody | None = None,
                                   user: dict = Depends(get_current_user_or_api_key),
                                   p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_ARTIFACTS_CLEAN)
    body = body or ArtifactCleanBody(dry_run=True, ref='', message='')
    from src.domains.runtime.engine.cleanup import ArtifactScope, precheck_issue_artifacts
    from src.domains.runtime.vcs.guard_impact import delete_issue_artifacts

    token = _repo_token(owner, repo, user, p)
    ref = (body.ref or "").strip() or _default_ref(p, owner, repo, user)
    scope = ArtifactScope(repo_key=_repo_key_for(p, owner, repo), ref=ref,
                          issue_number=number, token=token, provider=p)
    pre = precheck_issue_artifacts(scope)
    paths = pre.get("paths") or []
    out = {"issue": number, "ref": ref, "paths": paths, "guard_impact": pre.get("guard_impact"),
           "deleted": [], "skipped": [], "failed": [], "dry_run": bool(body.dry_run)}
    if not paths:
        return out
    impact = pre.get("guard_impact") or {}
    if impact.get("breaking"):
        out["skipped"] = paths
        log.warning(f"artifact clean skipped (guard hit) repo={owner}/{repo} issue={number} "
                    f"scripts={impact.get('scripts')}")
        return out
    if body.dry_run:
        return out
    result = delete_issue_artifacts(scope.repo_key, ref, pre.get("targets") or [], token=token,
                                    provider=p, message=body.message)
    out["deleted"] = result.get("deleted") or []
    out["failed"] = result.get("failed") or []
    if out["failed"]:
        out["guard_impact"] = None
    return out





def _vcs_404_detail(code: str, message: str, owner: str, repo: str, ref: str,
                    path: str | None = None, error_code: str | None = None) -> dict:
    detail = {"code": code, "message": message, "owner": owner, "repo": repo, "ref": ref}
    if path is not None:
        detail["path"] = path
    if error_code is not None:
        detail["error_code"] = error_code
    return detail


_GITCODE_ACTIONS_API_BASE = "https://api.gitcode.com/api/v8"
_ACTIONS_RUNS_PER_PAGE = 100
_ACTIONS_RUNS_SCAN_MAX_PAGES: int = 10
_ACTIONS_RUNS_SCAN_PER_PAGE: int = 100
# Git SHA-1 hex digest is 40 chars (git object format); MIN_SHA_LEN (7) is the
# repository-wide abbreviated-sha minimum. Numeric-PR candidates keep the
# existing 1..9 digit upper bound; both are shared by regexes and comparisons.
_CHECKS_SHA_HEX_MAX_LEN = 40
_CHECKS_PR_NUMBER_MAX_DIGITS = 9
_CHECKS_SHA_LIKE_RE = re.compile(
    rf"[0-9a-fA-F]{{{_CHECKS_MIN_SHA_LEN},{_CHECKS_SHA_HEX_MAX_LEN}}}")
_CHECKS_PR_NUMBER_RE = re.compile(rf"[0-9]{{1,{_CHECKS_PR_NUMBER_MAX_DIGITS}}}")

_CHECK_STATUS_MAP = {
    "RUNNING": ("in_progress", None),
    "QUEUED": ("queued", None),
    "PENDING": ("queued", None),
    "WAITING": ("queued", None),
    "PAUSED": ("in_progress", None),
    "SUSPEND": ("in_progress", None),
    "COMPLETED": ("completed", "success"),
    "SUCCESS": ("completed", "success"),
    "FAILED": ("completed", "failure"),
    "FAILURE": ("completed", "failure"),
    "CANCELED": ("completed", "cancelled"),
    "CANCELLED": ("completed", "cancelled"),
    "IGNORED": ("completed", "skipped"),
    "SKIPPED": ("completed", "skipped"),
}


def _checks_404(code: str, message: str, owner: str, repo: str, ref: str):
    raise HTTPException(status_code=404,
                        detail=_vcs_404_detail(code, message, owner, repo, ref))


@dataclass(frozen=True)
class _ChecksTargetContext:
    owner: str
    repo: str
    ref: str
    token: str = field(repr=False)
    target_sha: str = ""
    ref_kind: str = ""


_CHECKS_WORKFLOWS_CACHE_TTL_DEFAULT = 60.0  # rationale: docs/issue-5151/pending-values.md; 来源=五源登记：<undecided: needs workflows-probe hit-rate/staleness measurement>
_CHECKS_WORKFLOWS_CACHE_MAX_DEFAULT = 256  # rationale: docs/issue-5151/pending-values.md; 来源=五源登记：<undecided: needs workflows-probe memory-budget measurement>
_CHECKS_WORKFLOWS_CACHE_MIN_CAPACITY = 16  # rationale: docs/issue-5151/pending-values.md; 来源=五源登记：<undecided: needs workflows-probe memory-budget measurement>
_CHECKS_WORKFLOWS_CACHE_EVICT_MIN = 4  # rationale: docs/issue-5151/pending-values.md; 来源=五源登记：<undecided: needs workflows-probe memory-budget measurement>
_CHECKS_WORKFLOWS_CACHE_EVICT_DIVISOR = 4  # rationale: docs/issue-5151/pending-values.md; 来源=五源登记：<undecided: needs workflows-probe memory-budget measurement>
_CHECKS_WORKFLOWS_CACHE_TTL = _env_number(
    "GRAPE_GITREPO_CHECK_WORKFLOWS_CACHE_TTL", _CHECKS_WORKFLOWS_CACHE_TTL_DEFAULT, float)
_CHECKS_WORKFLOWS_CACHE_MAX = _env_number(
    "GRAPE_GITREPO_CHECK_WORKFLOWS_CACHE_MAX", _CHECKS_WORKFLOWS_CACHE_MAX_DEFAULT, int)
_checks_workflows_cache: dict[tuple, tuple[float, int | None]] = {}
_checks_workflows_cache_lock = threading.Lock()
_CHECKS_WORKFLOWS_CACHE_MISS = object()


def _checks_workflows_cache_get(key: tuple):
    if _CHECKS_WORKFLOWS_CACHE_TTL <= 0:
        return _CHECKS_WORKFLOWS_CACHE_MISS
    with _checks_workflows_cache_lock:
        entry = _checks_workflows_cache.get(key)
        if not entry:
            return _CHECKS_WORKFLOWS_CACHE_MISS
        if entry[0] <= time.monotonic():
            _checks_workflows_cache.pop(key, None)
            return _CHECKS_WORKFLOWS_CACHE_MISS
        return entry[1]


def _checks_workflows_cache_put(key: tuple, value: int | None) -> None:
    if _CHECKS_WORKFLOWS_CACHE_TTL <= 0:
        return
    with _checks_workflows_cache_lock:
        if len(_checks_workflows_cache) >= max(
                _CHECKS_WORKFLOWS_CACHE_MIN_CAPACITY, _CHECKS_WORKFLOWS_CACHE_MAX):
            _evict = max(
                _CHECKS_WORKFLOWS_CACHE_EVICT_MIN,
                _CHECKS_WORKFLOWS_CACHE_MAX // _CHECKS_WORKFLOWS_CACHE_EVICT_DIVISOR)
            for _k in list(_checks_workflows_cache)[:_evict]:
                _checks_workflows_cache.pop(_k, None)
        _checks_workflows_cache[key] = (time.monotonic() + _CHECKS_WORKFLOWS_CACHE_TTL, value)


def clear_git_repo_checks_workflows_cache() -> int:
    with _checks_workflows_cache_lock:
        _n = len(_checks_workflows_cache)
        _checks_workflows_cache.clear()
    return _n


def _gitcode_actions_workflow_count(ctx: _ChecksTargetContext) -> int | None:
    key = ("gitcode", (ctx.owner or "").lower(), (ctx.repo or "").lower())
    cached = _checks_workflows_cache_get(key)
    if cached is not _CHECKS_WORKFLOWS_CACHE_MISS:
        return cached
    try:
        data = _vcs_req("gitcode", "GET",
                        _gitcode_actions_url(ctx.owner, ctx.repo, "/actions/workflows",
                                             {"per_page": 1}), ctx.token)
    except HTTPException as e:
        log.warning(f"gitrepo_checks_list: actions workflows probe unavailable "
                    f"(status={getattr(e, 'status_code', None)}) for {ctx.owner}/{ctx.repo}")
        _checks_workflows_cache_put(key, None)
        return None
    count = data["total_count"] if (isinstance(data, dict)
                                    and isinstance(data.get("total_count"), int)) else None
    _checks_workflows_cache_put(key, count)
    return count


def _gitcode_actions_url(owner: str, repo: str, subpath: str, params: dict | None = None) -> str:
    import urllib.parse
    url = (f"{_GITCODE_ACTIONS_API_BASE}/repos/"
           f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}{subpath}")
    if params:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "", [])})
        if q:
            url += "?" + q
    return url


def _ref_to_commit_sha(p: str, owner: str, repo: str, ref: str, token: str) -> str | None:
    data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits", {"sha": ref, "per_page": 1}, p), token)
    if isinstance(data, list):
        if data and isinstance(data[0], dict):
            return data[0].get("sha") or None
        return None
    if isinstance(data, dict):
        return data.get("sha") or None
    return None


def _commit_sha_or_404(provider: str, owner: str, repo: str, ref: str, token: str) -> str:
    ref = (ref or "").strip()
    try:
        sha = _ref_to_commit_sha(provider, owner, repo, ref, token)
    except HTTPException as e:
        if getattr(e, "status_code", None) == 404:
            _checks_404("ref_not_found", f"ref not found: {ref}", owner, repo, ref)
        raise
    if not sha:
        _checks_404("ref_not_found", f"ref not found: {ref}", owner, repo, ref)
    return sha


def _commit_sha_soft(provider: str, ctx: _ChecksTargetContext) -> str | None:
    try:
        return _ref_to_commit_sha(provider, ctx.owner, ctx.repo, ctx.ref, ctx.token)
    except HTTPException as e:
        if getattr(e, "status_code", None) == 404:
            return None
        raise


def _looks_pull_request_number(ref: str) -> bool:
    return bool(_CHECKS_PR_NUMBER_RE.fullmatch((ref or "").strip()))


def _checks_pull_head_sha(ctx: _ChecksTargetContext) -> str | None:
    try:
        data = _vcs_req("gitcode", "GET",
                        _vcs_url(ctx.owner, ctx.repo, f"/pulls/{ctx.ref}", None, "gitcode"),
                        ctx.token)
    except HTTPException as e:
        if getattr(e, "status_code", None) == 404:
            return None
        raise
    head = data.get("head") if isinstance(data, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    return (str(sha).strip() or None) if sha else None


def _run_identity(run: dict) -> str:
    if not isinstance(run, dict):
        return ""
    for key in ("workflow_run_id", "run_id", "id"):
        value = run.get(key)
        if value not in (None, ""):
            return f"{key}:{value}"
    return json.dumps(run, sort_keys=True, default=str)


def _run_head_sha(run: dict) -> str:
    if not isinstance(run, dict):
        return ""
    for key in ("head_sha", "head_commit_sha", "commit_sha", "sha"):
        v = run.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    for key in ("head_commit", "head", "commit"):
        obj = run.get(key)
        if isinstance(obj, dict):
            v = obj.get("sha") or obj.get("id")
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _sha_matches(run_sha: str, target_sha: str) -> bool:
    _a = (run_sha or "").strip().lower()
    _b = (target_sha or "").strip().lower()
    if not _a or not _b:
        return False
    if _a == _b:
        return True
    _short, _long = (_a, _b) if len(_a) <= len(_b) else (_b, _a)
    return len(_short) >= _CHECKS_MIN_SHA_LEN and _long.startswith(_short)


def _map_actions_check(raw_status) -> tuple[str, str | None]:
    key = str(raw_status or "").strip().upper()
    if key in _CHECK_STATUS_MAP:
        return _CHECK_STATUS_MAP[key]
    if key:
        return (key.lower(), None)
    return ("unknown", None)


def _actions_check_entry(run: dict, job: dict | None, head_sha: str | None = None) -> dict:
    job = job or {}
    status, conclusion = _map_actions_check(job.get("status") or run.get("status"))
    details_url = (job.get("html_url") or run.get("html_url")
                   or job.get("url") or run.get("url") or "")
    return {
        "id": job.get("id") or run.get("workflow_run_id"),
        "name": job.get("name") or run.get("workflow_name") or "",
        "status": status,
        "conclusion": conclusion,
        "details_url": details_url or "",
        "message": job.get("message") or "",
        "workflow_name": run.get("workflow_name") or "",
        "run_id": run.get("workflow_run_id"),
        "run_number": run.get("run_number"),
        "job_id": job.get("id"),
        "head_sha": head_sha or _run_head_sha(run),
        "start_time": job.get("start_time") or run.get("start_time"),
        "end_time": job.get("end_time") or run.get("end_time"),
    }


def _resolve_checks_target(ctx: _ChecksTargetContext) -> _ChecksTargetContext:
    target_sha: str | None = None
    resolved_via_pull = False
    if _looks_pull_request_number(ctx.ref):
        target_sha = _commit_sha_soft("gitcode", ctx)
        if not target_sha:
            target_sha = _checks_pull_head_sha(ctx)
            if target_sha:
                resolved_via_pull = True
            else:
                _checks_404("ref_not_found", f"ref not found: {ctx.ref}",
                            ctx.owner, ctx.repo, ctx.ref)
    if not target_sha:
        target_sha = _commit_sha_or_404("gitcode", ctx.owner, ctx.repo, ctx.ref, ctx.token)
    if resolved_via_pull:
        return replace(ctx, target_sha=target_sha, ref_kind="pull_request")
    is_sha_prefix = (bool(_CHECKS_SHA_LIKE_RE.fullmatch(ctx.ref))
                     and target_sha.lower().startswith(ctx.ref.lower()))
    return replace(ctx, target_sha=target_sha,
                   ref_kind="sha" if is_sha_prefix else "branch")


def _scan_actions_runs(ctx: _ChecksTargetContext) -> dict[str, Any]:
    runs: list = []
    seen_run_keys: set[str] = set()
    prev_page_keys: frozenset[str] | None = None
    scan_truncated = False
    upstream_runs: int | None = None
    scanned_runs = 0
    scanned_pages = 0
    observed_page_size = 0
    stop_reason = "none"
    for _page_no in range(1, _ACTIONS_RUNS_SCAN_MAX_PAGES + 1):
        try:
            data = _vcs_req("gitcode", "GET",
                           _gitcode_actions_url(ctx.owner, ctx.repo, "/actions/runs",
                                                 {"per_page": _ACTIONS_RUNS_PER_PAGE,
                                                  "page": _page_no}), ctx.token)
        except HTTPException as e:
            if getattr(e, "status_code", None) == 404 and _page_no > 1:
                stop_reason = "last_page_404"
                break
            if getattr(e, "status_code", None) == 404:
                _checks_404("checks_unavailable",
                            f"GitCode Actions 通道不可用或未启用（ref 已解析存在）: {ctx.ref}",
                            ctx.owner, ctx.repo, ctx.ref)
            raise
        items = data.get("workflow_runs") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(items, list):
            items = []
        scanned_pages = _page_no
        if upstream_runs is None and isinstance(data, dict) and isinstance(data.get("total_count"), int):
            upstream_runs = data["total_count"]
        if not items:
            stop_reason = "empty_page"
            break
        page_keys = frozenset(_run_identity(r) for r in items if isinstance(r, dict))
        if page_keys and prev_page_keys is not None and page_keys == prev_page_keys:
            stop_reason = "duplicate_page"
            if upstream_runs is None or scanned_runs < upstream_runs:
                scan_truncated = True
            break
        prev_page_keys = page_keys
        scanned_runs += len(items)
        observed_page_size = max(observed_page_size, len(items))
        for r in items:
            if not isinstance(r, dict):
                continue
            _key = _run_identity(r)
            if _key in seen_run_keys:
                continue
            seen_run_keys.add(_key)
            if _sha_matches(_run_head_sha(r), ctx.target_sha):
                runs.append(r)
        if len(items) < observed_page_size:
            if upstream_runs is None or scanned_runs >= upstream_runs:
                stop_reason = "short_page"
                break
    else:
        scan_truncated = True
        stop_reason = "page_cap"
        log.warning(f"gitrepo_checks_list: actions runs scan hit page cap "
                    f"({_ACTIONS_RUNS_SCAN_MAX_PAGES}) for {ctx.owner}/{ctx.repo} ref={ctx.ref} "
                    f"scanned_runs={scanned_runs} upstream_runs={upstream_runs}")
    scan_incomplete = (not scan_truncated and upstream_runs is not None
                       and scanned_runs < upstream_runs)
    return {
        "runs": runs,
        "truncated": scan_truncated,
        "incomplete": scan_incomplete,
        "upstream_runs": upstream_runs,
        "scanned_runs": scanned_runs,
        "scanned_pages": scanned_pages,
        "observed_page_size": observed_page_size,
        "stop_reason": stop_reason,
    }


def _collect_check_runs(ctx: _ChecksTargetContext, runs: list) -> list[dict]:
    check_runs: list[dict] = []
    for run in runs:
        rid = run.get("workflow_run_id")
        jobs: list = []
        try:
            jobs_resp = _vcs_req("gitcode", "GET",
                                 _gitcode_actions_url(ctx.owner, ctx.repo,
                                                     f"/actions/runs/{rid}/jobs"),
                                 ctx.token)
            jobs = jobs_resp.get("jobs") if isinstance(jobs_resp, dict) else []
        except HTTPException as e:
            if getattr(e, "status_code", None) != 404:
                raise
            jobs = []
        if isinstance(jobs, list) and jobs:
            check_runs.extend(_actions_check_entry(run, j, ctx.target_sha)
                              for j in jobs if isinstance(j, dict))
        else:
            check_runs.append(_actions_check_entry(run, None, ctx.target_sha))
    return check_runs


def _empty_checks_diagnosis(ctx: _ChecksTargetContext,
                            scan: dict[str, Any]) -> tuple[str, int | None, str]:
    upstream_runs = scan["upstream_runs"]
    scanned_runs = scan["scanned_runs"]
    scanned_pages = scan["scanned_pages"]
    stop_reason = scan["stop_reason"]
    if scan["truncated"]:
        if stop_reason == "page_cap":
            return ("scan_truncated", None,
                    (f"runs scan hit page cap ({_ACTIONS_RUNS_SCAN_MAX_PAGES}) before covering "
                     f"upstream total_count ({upstream_runs}); result may be incomplete"))
        return ("scan_truncated", None,
                (f"runs scan stopped at {stop_reason} after {scanned_runs} run(s) before "
                 f"covering upstream total_count ({upstream_runs}); result may be incomplete"))
    if scan["incomplete"]:
        return ("scan_incomplete", None,
                (f"scanned {scanned_runs} run(s) but upstream reported total_count "
                 f"{upstream_runs} (stop={stop_reason}); scan ended before covering the "
                 f"reported total — cannot conclude this commit has no checks"))
    if upstream_runs == 0:
        upstream_workflows = _gitcode_actions_workflow_count(ctx)
        if upstream_workflows == 0:
            return ("no_actions_workflows", upstream_workflows,
                    ("repository has no GitCode Actions workflows (workflows=0, runs=0): "
                     "CI checks are not observable through this channel for any commit — "
                     "wire the repo CI to GitCode Actions, or verify CI in its actual system"))
        if upstream_workflows is None:
            return ("workflows_probe_unavailable", upstream_workflows,
                    ("runs channel answered 0 runs but the workflows probe was unavailable: "
                     "cannot tell whether the repo has no workflows or has workflows with "
                     "no runs yet; this commit has no checks in the runs channel, and the "
                     "workflows dimension is unknown (not a runs-channel query failure)"))
        return ("no_actions_runs", upstream_workflows,
                (f"repository has GitCode Actions workflows={upstream_workflows} but no "
                 f"runs yet: this commit has no checks"))
    return ("no_checks_for_sha", None,
            (f"scanned {scanned_runs} run(s) across {scanned_pages} page(s); none target "
             f"head_sha {ctx.target_sha} — this commit has no checks (channel OK)"))


def _build_checks_diagnostics(ctx: _ChecksTargetContext, check_runs: list[dict],
                              scan: dict[str, Any]) -> dict:
    if not check_runs:
        reason, upstream_workflows, message = _empty_checks_diagnosis(ctx, scan)
    else:
        reason, upstream_workflows = "ok", None
        if scan["truncated"]:
            message = (f"runs scan truncated (stop={scan['stop_reason']}); matched checks are "
                       f"returned but the scan may be incomplete")
        elif scan["incomplete"]:
            message = (f"matched {len(scan['runs'])} run(s) but scan ended at "
                       f"{scan['scanned_runs']}/{scan['upstream_runs']} "
                       f"(stop={scan['stop_reason']}); returned checks may be incomplete")
        else:
            message = ""
    return {
        "channel": "gitcode_actions",
        "reason": reason,
        "upstream_runs": scan["upstream_runs"],
        "upstream_workflows": upstream_workflows,
        "scanned_runs": scan["scanned_runs"],
        "scanned_pages": scan["scanned_pages"],
        "observed_page_size": scan["observed_page_size"],
        "matched_runs": len(scan["runs"]),
        "truncated": bool(scan["truncated"]),
        "scan_incomplete": bool(scan["incomplete"]),
        "stop_reason": scan["stop_reason"],
        "message": message,
    }


def _gitcode_checks_for_sha(owner: str, repo: str, ref: str, token: str) -> dict:
    ref = (ref or "").strip()
    ctx = _resolve_checks_target(
        _ChecksTargetContext(owner=owner, repo=repo, ref=ref, token=token))
    scan = _scan_actions_runs(ctx)
    check_runs = _collect_check_runs(ctx, scan["runs"])
    diagnostics = _build_checks_diagnostics(ctx, check_runs, scan)
    out = {
        "total_count": len(check_runs),
        "check_runs": check_runs,
        "provider": "gitcode",
        "source": "actions",
        "head_sha": ctx.target_sha,
        "ref": ctx.ref,
        "ref_kind": ctx.ref_kind,
        "diagnostics": diagnostics,
    }
    if diagnostics["truncated"]:
        out["scan_truncated"] = True
    if diagnostics["scan_incomplete"]:
        out["scan_incomplete"] = True
    return out


@router.get("/{owner}/{repo}/commits/{ref:path}/check-runs", operation_id="gitrepo_checks_list",
            summary="List commit check runs (CI checks)",
            description="Lists CI check runs for a commit ref/head sha (read-only; Issue #2035; Issue #5151: PR head sha/branch/PR-number queries resolve to the PR head's check runs instead of returning an empty list). "
                        "GitHub: passthrough of the native `GET /repos/{owner}/{repo}/commits/{ref}/check-runs` "
                        "(response shape = GitHub check-runs: total_count + check_runs[]{name,status,conclusion,details_url,...}). "
                        "GitCode: no native check-runs API — adapted from the Actions v8 API "
                        "(runs filtered by head_sha + per-run jobs), mapped to the same field semantics: "
                        "conclusion=failure (e.g. secret-scan failed) is distinguishable from status=in_progress "
                        "(checks still running). Degradation semantics are explicit and never silently empty: "
                        "404 detail.code=ref_not_found (ref does not exist), 404 checks_unavailable "
                        "(Actions channel unavailable for the repo), 403 passthrough (no permission), "
                        "200 total_count=0 (channel OK, this commit simply has no checks). "
                        "Prefer the PR head sha as ref (from `git-repo pulls get`) — on the GitCode "
                        "channel every ref (branch names, slash refs, full 40-hex and abbreviated "
                        ">=7-hex commit shas) is existence-verified and resolved to its head commit "
                        "sha: non-existent refs (including well-formed but fake shas) → 404 "
                        "ref_not_found, matching GitHub-native behavior. Issue #4216: a pure-numeric "
                        "ref is resolved as a commit/branch first and only falls back to a PR number "
                        "(through `/pulls/{n}` to the PR head sha, ref_kind=pull_request) when no "
                        "commit/branch matches — a numeric branch name is not silently shadowed by a "
                        "same-number PR; runs are matched against the head sha field dialect "
                        "(head_sha / sha / head_commit.sha, case-insensitive, >=7-char prefix) and "
                        "the runs scan is terminated by the observed page capacity (an upstream that "
                        "caps per_page below the requested page size no longer ends the scan early), "
                        "with the upstream total_count used only as a completeness cross-check "
                        "(scanned < total → scan_incomplete, never a false 'no checks' conclusion); "
                        "a 404 on page 2+ is treated as the last page. Repeated pages (an upstream "
                        "that ignores pagination) are detected and duplicate runs are deduplicated by "
                        "run id; such a scan is marked truncated unless the first page already covered "
                        "upstream total_count. A short page is treated as the last page only when the "
                        "upstream total_count is covered or unknown — otherwise the scan continues. "
                        "Every response carries `ref_kind` and `diagnostics` "
                        "(channel/reason/upstream_runs/upstream_workflows/scanned_runs/scanned_pages/"
                        "observed_page_size/matched_runs/truncated/scan_incomplete/stop_reason/message): "
                        "reason=ok (checks found), no_checks_for_sha (runs scanned, none for this "
                        "commit), no_actions_workflows "
                        "(the repo has no GitCode Actions workflows at all — CI is not observable "
                        "through this channel), no_actions_runs (workflows exist but no runs yet), "
                        "workflows_probe_unavailable (runs channel answered 0 but the workflows probe "
                        "is unreachable — the workflows dimension is unknown, not faked as 0), "
                        "scan_truncated (the scan hit the page cap or stopped at a repeated page "
                        "before covering upstream total_count; result may be incomplete), scan_incomplete "
                        "(scan ended before covering the upstream total_count; inconclusive); probe "
                        "values that cannot be determined are null, never fabricated. The workflows "
                        "probe is diagnostic-only: its 404/403/5xx degrade to null and never turn a "
                        "successful 200 empty result into an error (the checks/runs channel itself "
                        "still passes 403/5xx through).")
def list_check_runs(owner: str, repo: str, ref: str,
                    user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    token = _repo_token(owner, repo, user, p)
    if _pflag(p, "CHECK_RUNS_NATIVE"):
        _cref = ref
        if _pflag(p, "CHECK_RUNS_RESOLVE_SHA"):
            _cref = _commit_sha_or_404(p, owner, repo, ref, token)
        return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/commits/{_cref}/check-runs", None, p), token)
    if _pflag(p, "CHECK_RUNS_VIA_ACTIONS"):
        return _gitcode_checks_for_sha(owner, repo, ref, token)
    _checks_404("checks_unavailable",
                f"{p} 未声明 check-runs 通道（CHECK_RUNS_NATIVE / CHECK_RUNS_VIA_ACTIONS 均为假）",
                owner, repo, ref)


@router.get("/{owner}/{repo}/commits/{ref:path}/status", operation_id="gitrepo_statuses_list",
            summary="List commit statuses (combined)",
            description="Lists commit statuses (combined status) for a commit ref/head sha (read-only; Issue #2035). "
                        "GitHub: passthrough of the native `GET /repos/{owner}/{repo}/commits/{ref}/status` "
                        "(combined: {state, total_count, sha, statuses[]{state,context,target_url,description,...}}; "
                        "a commit with no statuses returns 200 with total_count=0). "
                        "GitCode: passthrough of the Gitea-lineage combined status path "
                        "(`/api/v5/repos/{owner}/{repo}/commits/{sha}/status`) after resolving the ref "
                        "to a commit sha — every ref (branch names, slash refs, and full 40-hex shas) "
                        "is existence-verified, so non-existent refs (including well-formed but fake "
                        "shas) → 404 ref_not_found. "
                        "Degradation semantics are explicit and distinguishable: 404 detail.code=ref_not_found "
                        "(ref does not exist), 404 statuses_unavailable (no status records or the platform has no "
                        "status channel for this repo — verified against a resolved ref), 403 passthrough (no "
                        "permission). Never silently returns an empty list to mask upstream errors.")
def list_commit_statuses(owner: str, repo: str, ref: str,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    token = _repo_token(owner, repo, user, p)
    if not _pflag(p, "STATUS_NATIVE"):
        _checks_404("statuses_unavailable",
                    f"{p} 无 commit status 通道（能力位 STATUS_NATIVE=false）", owner, repo, ref)
    _ref = (ref or "").strip()
    if _pflag(p, "STATUS_RESOLVE_SHA"):
        _ref = _commit_sha_or_404(p, owner, repo, _ref, token)
    try:
        return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/commits/{_ref}/status", None, p), token)
    except HTTPException as e:
        if getattr(e, "status_code", None) != 404:
            raise
        _d = getattr(e, "detail", None)
        _up_msg = str(_d.get("message", "")) if isinstance(_d, dict) else str(_d or "")
        log.warning(f"gitrepo_statuses_list: upstream 404 for {owner}/{repo} ref={_ref} "
                    f"({p}): {_up_msg}")
        _checks_404("statuses_unavailable",
                    f"{p} commit status 通道不可用或该提交无 status 记录: {_ref}",
                    owner, repo, ref)

class ReviewSkillDocBody(BaseModel):
    name: str = ""
    path: str = ""
    content: str = ""


class ReviewConclusionBody(BaseModel):
    text: str
    sources: list[str] = Field(default_factory=list)


class ReviewMaterialsBody(BaseModel):
    issue_number: int = Field(..., gt=0, description="Issue number to aggregate materials for")
    pr_number: int | None = Field(None, gt=0, description="PR number; present means the chain contains a PR")
    event_seq: int | None = Field(None, gt=0, description="Event seq; auto-resolved when omitted on a PR chain")
    skills: list[ReviewSkillDocBody] = Field(default_factory=list,
                                             description="Skill docs already loaded by the caller")
    conclusions: list[ReviewConclusionBody] = Field(default_factory=list,
                                                    description="Review conclusions; each must declare sources")


def _discover_review_event_seq(repo_key: str, issue_number: int, pr_number: int) -> int | None:
    try:
        from src.domains.runtime.event_store import find_latest_qa_event_by_pr
        hit = find_latest_qa_event_by_pr(repo_key, pr_number)
        if hit and hit.get("seq"):
            return int(hit["seq"])
    except Exception as exc:
        log.debug(f"review-materials qa event lookup failed ({repo_key}#{pr_number}): {exc}")
    try:
        brief = _runtime_public.latest_event_brief(repo_key, f"#{int(issue_number)}")
        if brief and brief.get("seq"):
            return int(brief["seq"])
    except Exception as exc:
        log.debug(f"review-materials latest event lookup failed ({repo_key}#{issue_number}): {exc}")
    return None


@router.post("/{owner}/{repo}/review-materials", operation_id="gitrepo_review_materials",
             summary="Collect review materials (issue/PR/event/skill)",
             description="Issue #5416: aggregates the four review material classes in one call. "
                         "A chain containing pr_number additionally pulls PR comments and event detail "
                         "(payload/result/agent_logs); missing classes become explicit prompts; every "
                         "supplied conclusion must declare its material source and is rendered with a "
                         "source annotation. Chains without pr_number keep the issue+skill behavior and "
                         "do not call the PR/event paths.")
@audited
def collect_review_materials_endpoint(owner: str, repo: str, body: ReviewMaterialsBody,
                                      user: dict = Depends(get_current_user_or_api_key),
                                      p: str = Depends(_provider)):
    from src.domains.runtime.review_materials import (
        SOURCE_LABELS,
        ReviewMaterialError,
        build_conclusions,
        collect_review_materials,
        render_review_report,
    )
    from src.kernel.repo_key import to_repo_key

    token = _repo_token(owner, repo, user, p)
    _capability_guard(owner, repo, user, p, CAP_READ)
    repo_key = to_repo_key(f"{owner}/{repo}", p)
    issue_number = int(body.issue_number)
    pr_number = int(body.pr_number) if body.pr_number is not None else None
    event_seq = int(body.event_seq) if body.event_seq is not None else None
    if pr_number is not None and event_seq is None:
        event_seq = _discover_review_event_seq(repo_key, issue_number, pr_number)

    def _issue_detail():
        return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{issue_number}", None, p), token)

    def _issue_comments():
        items, _truncated = _fetch_all_issue_comments(owner, repo, issue_number, token, p)
        return items

    def _pr_detail():
        return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{pr_number}", None, p), token)

    def _pr_comments():
        return _fetch_pull_comments(p, owner, repo, int(pr_number), token)

    def _event_detail():
        if not event_seq:
            return None
        from src.domains.runtime.routes.events import get_event_detail
        return get_event_detail(int(event_seq), user)

    bundle = collect_review_materials(
        repository=f"{owner}/{repo}",
        issue_number=issue_number,
        pr_number=pr_number,
        event_seq=event_seq,
        fetch_issue_detail=_issue_detail,
        fetch_issue_comments=_issue_comments,
        fetch_pr_detail=_pr_detail if pr_number is not None else None,
        fetch_pr_comments=_pr_comments if pr_number is not None else None,
        fetch_event_detail=_event_detail if pr_number is not None else None,
        skill_docs=[one.model_dump() for one in body.skills],
    )
    try:
        conclusions = build_conclusions([one.model_dump() for one in body.conclusions])
    except ReviewMaterialError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": exc.code,
            "message": exc.message,
        })
    payload = bundle.to_dict()
    payload["source_labels"] = dict(SOURCE_LABELS)
    payload["conclusions"] = [one.to_dict() for one in conclusions]
    payload["report_markdown"] = render_review_report(bundle, conclusions)
    return payload



_add_subgroup_routes(router, variants=(("/-", "_separated_namespace"), ("", "_namespace")))
