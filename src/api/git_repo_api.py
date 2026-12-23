"""Git 仓库统一接口（Issue-45 M3）：`/api/git-repo/{owner}/{repo}/...` 白名单资源端点。

- 认证：`get_current_user_or_api_key`（对外安全路由，进 OpenAPI 契约）。
- provider：**由认证 token 的 repo_key 前缀派生**（gitcode:/github:），不接受调用方参数，
  `git_repo_provider_from_token` 设计（单一信息源，消除错配）；github/gitlab 预留（403）。
- 白名单：只暴露 Issue/PR/评论/内容/分支/提交/标签/里程碑等资源端点，**无限制透传被拒**。
- gitcode 后端：复用 `repo_manager._req` 调 `api.gitcode.com/api/v5`，token 取仓库 bot token。
- git-credential / workspace 归 `/api/repos` 平台接口（本命名空间只做纯透传，见 2bac1c60）。

出参结构 = gitcode 平台实际结构（与技能 `gitcode-api-reference.md` 一致，见 docs/openapi/10-git-repos.md）。
"""
import fnmatch
import os
import re
import threading
import time

from src.kernel.user_ids import has_user_id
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
from src.api.auth_caps import (ISSUE_CLOSE, ISSUE_COMMENT, ISSUE_WRITE, PR_COMMENT, PR_CREATE,
                                PR_UPDATE,
                                REPO_MERGE, REPO_READ, auth_type_of,
                                SESSION_TOKEN, SESSION_TOKEN_SCOPE_DENIED, TAKEOVER,
                                USER_SCOPE, has_capability,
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
)
from src.kernel.config import log
from src.kernel.pat_fallback_notice import (
    reset_notice as _reset_credential_notice,
    take_notice as _take_credential_notice,
)
from src.kernel.url_boundary import separate_bare_url_description
from src.domains.mgmt.user.repo_manager import UpstreamAPIError, UpstreamTimeoutError
from src.domains.insight.observability.logs import redact as _redact_credentials
from src.domains.runtime import public as _runtime_public
from src.domains.runtime.vcs.providers import (
    translate_inbound,
    translate_query_state,
)
from src.domains.runtime.vcs.providers import _MODULES as _PROVIDER_MODULES

# Issue #2084（#2084 移植）：写路由幂等键体系——Idempotency-Key 头 + idempotency_keys 表
#（replay 回放 / 422 同键异指纹冲突 / 409 并发同键 / 504 接管窗口 / TTL / 无键 passthrough）。
from src.domains.mgmt.idempotency import (MSG_IDEMPOTENCY_IN_FLIGHT,
                                           MSG_IDEMPOTENCY_KEY_CONFLICT,
                                           IdempotentAPIRoute)

_TAKEOVER_ALLOWED_MUTATIONS = (
    # 干活动作：建 PR / 评论。动作级 scope 决定 agent 是否有这一步。
    ("POST", re.compile(r"/pulls$"), PR_CREATE),
    # Issue #6025：PR 元数据受限更新。动作级 scope 只登记「该端点可写」，端点内
    # 再按字段白名单（body/title）收口，含 state 等敏感字段仍 403 结构化拒绝。
    ("PATCH", re.compile(r"/pulls/[^/]+$"), PR_UPDATE),
    ("POST", re.compile(r"/pulls/[^/]+/comments$"), PR_COMMENT),
    ("PATCH", re.compile(r"/pulls/[^/]+/comments/[^/]+$"), PR_COMMENT),
    ("POST", re.compile(r"/issues/[^/]+/comments$"), ISSUE_COMMENT),
    ("PATCH", re.compile(r"/issues/[^/]+/comments/[^/]+$"), ISSUE_COMMENT),
    # 建 Issue：与「干活动作」同档开放给会话 token。端点侧仍有 _capability_guard
    # （CAP_ISSUES_CREATE）与 _release_guard_reject（正文主语锚点/跨单保护），
    # 本表只回答「该动作是否登记」。
    ("POST", re.compile(r"/issues$"), ISSUE_WRITE),
    # 端到端全 AI（安全 owner 裁决放行）：三个治理动作按「动作级 scope + 端点侧本任务绑定」开放。
    # 注意只挂**专用/字段受限**的端点，不放开 PATCH 的通用 state 通道（state=reopen 仍拒）：
    # - POST /issues/{n}/close：关闭能力走专用端点，端点内 _release_guard_reject 绑定本任务 Issue；
    # - PATCH /issues/{n}：端点内只允许 labels/assignee/milestone_id + 正文**只追加**，不改 state；
    # - PUT /pulls/{n}/merge：端点内要求 PR 关联本任务 Issue、非本任务自建（禁止自审自合），
    #   并沿用现有的 QA 结论门禁 / merge readiness / 冲突标记扫描。
    ("POST", re.compile(r"/issues/[^/]+/close$"), ISSUE_CLOSE),
    ("PATCH", re.compile(r"/issues/[^/]+$"), ISSUE_WRITE),
    ("PUT", re.compile(r"/pulls/[^/]+/merge$"), REPO_MERGE),
)


def _takeover_mutation_allowed(method: str, path: str, user: dict | None = None) -> bool:
    """Agent token 是否允许该 mutating 请求（路径白名单 + 动作级 scope）。"""
    _m = str(method or "").upper()
    if _m in ("GET", "HEAD", "OPTIONS"):
        return True
    _p = str(path or "")
    for _method, _pat, _scope in _TAKEOVER_ALLOWED_MUTATIONS:
        if _m == _method and _pat.search(_p):
            return has_scope(user, _scope) if user is not None else True
    return False


# Issue #6424：会话 token（tk_/tko_）的标签/里程碑写不在放行表内，会在治理门这里被拒。
# 该拒绝必须可操作——补齐缺失权限与用户级凭据升级方式，调用方无需再从裸 403 里猜。
_WRITE_PERMISSION_BY_PATH = (
    ("POST", re.compile(r"/labels$"), CAP_LABELS_WRITE),
    ("POST", re.compile(r"/milestones$"), CAP_MILESTONES_WRITE),
    ("PATCH", re.compile(r"/milestones/[^/]+$"), CAP_MILESTONES_WRITE),
    ("PUT", re.compile(r"/milestones/[^/]+$"), CAP_MILESTONES_WRITE),
)


def _denied_write_permission(method: str, path: str) -> str:
    """治理门拒绝时该写动作对应的缺失权限（空串 = 非标签/里程碑写）。"""
    _m = str(method or "").upper()
    _p = str(path or "")
    for _method, _pat, _cap in _WRITE_PERMISSION_BY_PATH:
        if _m == _method and _pat.search(_p):
            return _cap
    return ""


def _audit_takeover_write(request: Request, user: dict, result: str) -> None:
    """P0-2 审计：tko_ 的每个 mutating 尝试（放行/拒绝）都留痕，不含 token。"""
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
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断写路径
        log.warning("takeover write audit failed: %s", e)


def _deny_takeover_mutations(request: Request,
                             user: dict = Depends(get_current_user_or_api_key)) -> None:
    """Agent 会话 token 默认拒绝一切治理/管理写动作，只放行 allowlist。

    架构评审：权限规则挂在能力位，不按 token 类型散判。
    - USER_SCOPE（人）：放行，由各端点自己做用户级凭据校验；
    - tk_ / tko_ / 未知类型：只允许建 PR + 评论 + 建 Issue + 关单 + 改本任务 Issue 元数据，
      merge/patch state/delete/clean 一律拒绝；tk_ 额外可改 PR 元数据（body/title），
      state 仍由端点内字段白名单拒绝（Issue #6025）；
    - 未知类型因没有 USER_SCOPE 自动 fail-closed，不需要新增 if。
    """
    if has_capability(user, USER_SCOPE):
        return
    # 读请求也走动作级 scope：agent 会话必须持有 repo:read。
    # USER_SCOPE（人）已在上面放行；未知类型没有 scope → fail-closed。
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
        # S-4：finish 申请后进入等待用户确认，接管 token 只能读；不得再建 PR/评论。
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
            except Exception as e:  # noqa: BLE001 - 判定失败不阻断正常写路径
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
        # Issue #6025：403 不只给裸报错，带「所需凭据级别 + 可执行下一步」，便于 agent 收敛。
        "reason": SESSION_TOKEN_SCOPE_DENIED,
        "required_credential": "user_level",
        "next_step": ("改 PR body/title 请用 `grape git-repo pulls update`（会话 token 已支持，"
                      "限本任务 PR）；关闭/重开 PR、合入、删评论、清 artifacts、建仓库标签"
                      "改由维护者用用户级凭据执行。"),
        "message": _deny_msg,
    }
    # Issue #6424：标签/里程碑写额外给出缺失权限位与升级路径，供调用方编程判别并换凭据。
    _denied_cap = _denied_write_permission(request.method, request.url.path)
    if _denied_cap:
        _deny_detail.update({
            "required_permission": _denied_cap,
            "upgrade_path": _WRITE_UPGRADE_PATH,
            "auth_type": auth_type_of(user),
        })
    # Issue #6006：治理拒绝属「作用域/能力位」层，非上游鉴权——显式声明失败层。
    _deny_detail.update(auth_failure_fields(
        403, _deny_msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
    raise HTTPException(status_code=403, detail=_deny_detail)


router = APIRouter(prefix="/api/git-repo", tags=["git-repo"], route_class=IdempotentAPIRoute,
                   dependencies=[Depends(_deny_takeover_mutations)])


def _write_idempotency_contract() -> dict:
    """Issue #2084（#2084 移植）：写路由契约增补（openapi_extra 合并进 operation）。

    - `Idempotency-Key` header 参数：调用方（CLI/Agent）按契约感知可传幂等键；
    - responses 补 504/409/422（此前仅默认 200，错误语义不进生成契约）：
      * 504：写上游超时（#1940）——uncertain + request_id + 回读指引
        （服务端超时 GRAPE_UPSTREAM_TIMEOUT_SECONDS，默认 25s < 客户端 30s）；
      * 409：并发同键 in_flight（幂等键）；
      * 422：同键异指纹 idempotency_key_conflict 与请求体校验失败并列。
    """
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
    """`pulls update` 契约：幂等键 + 会话 token 字段面（Issue #6383）。

    字段面扩展与 description 一样取自 `_AGENT_PR_UPDATABLE_FIELDS` /
    `_AGENT_PR_USER_ONLY_FIELDS`，与端点裁决同源——契约是 help 的事实源，
    另写一份字面量就会重新分叉。
    """
    _extra = _write_idempotency_contract()
    _extra["x-session-token-write-fields"] = sorted(_AGENT_PR_UPDATABLE_FIELDS)
    _extra["x-session-token-user-only-fields"] = sorted(_AGENT_PR_USER_ONLY_FIELDS)
    return _extra


# 完整 sha（40-hex，git object id）：tree 接口直连免存在性预校验（Issue #734）
import re as _re

import json
_FULL_SHA_RE = _re.compile(r"^[0-9a-fA-F]{40}$")

# provider = 注册表（vcs/providers）自动派生；新增 provider 只加模块
_SUPPORTED_PROVIDERS = set(_PROVIDER_MODULES)


def _tk_session_status(task_id: str) -> str | None:
    """接管会话的最近状态（走 runtime owner 原语，任意拓扑）。

    表 `takeover_sessions` 归运行域：单库拓扑回落进程主库，三库拓扑走 runtime 自有
    DSN。api 侧不再持有该表 SQL，只留「active 才放行」的状态机判定（见 `_repo_token`）。
    """
    return _runtime_public.takeover_session_status_any(task_id)


def _provider_module(provider: str):
    """provider → 模块消费面（代码模块优先；纯配卡平台走通用垫片；无则 None）。

    统一入口：URL/凭据/契约开关消费全部经此取模块，避免逐处 `_PROVIDER_MODULES[p]`
    KeyError 或平台名字面量分支（台阶3：卡驱动平台与代码模块同消费面）。
    """
    mod = _PROVIDER_MODULES.get(provider)
    if mod is not None:
        return mod
    try:
        from src.domains.runtime.vcs.providers import module_for
        return module_for(provider)
    except Exception:
        return None


def _is_supported_provider(provider: str) -> bool:
    """有代码模块或有 resources 卡即视为可服务（无则 fail-fast，不静默降级）。"""
    return _provider_module(provider) is not None


def _pflag(provider: str, name: str, default=False):
    """读 provider 契约开关（S40-S42，2026-11-13 上翻：卡能力键优先→模块开关回退）。

    解析序（与 owner_identity_token_fallback / git_tree_family 等既有卡能力位
    同口径，新平台纯配卡接入零 Python 模块）：
      ① 卡能力键（小写下划线，如 milestone_verify_readback）：configs/platforms/
         <p>.json 或 meta 卡覆盖声明——管理面"能力"tab 自动可见可编辑，
         field_docs 词条内置配置指导；
      ② provider 模块开关（providers/<p>.py 模块级常量，存量形态）；
      ③ default。
    卡显式声明（含 False）优先于模块——卡可纠正模块默认；键缺席=模块回退，
    存量行为零变化。
    """
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            _key = name.lower()
            _d = getattr(card, "__dataclass_fields__", None)
            if _d is not None and _key in _d:
                _v = getattr(card, _key, None)
                if _v is not None:  # None=键缺席语义（S40-S42），回退模块开关
                    return bool(_v)
    except Exception as e:  # noqa: BLE001 - 卡片开关读取失败回退模块开关（S40-S42 fail-open）
        log.debug(f"git_repo_api: provider card flag read failed ({provider} {_key}): {e}")
    mod = _provider_module(provider)
    if mod is None:
        return default
    return bool(getattr(mod, name, default))


def _strip_owner_prefix(provider: str, owner: str) -> str:
    """剥离 owner 的 `provider:` 前缀（repo_key 派生面与裸 owner 等价，Issue #466）。"""
    _owner = str(owner or "")
    _prefix = f"{provider}:"
    if _prefix and _owner.startswith(_prefix):
        return _owner[len(_prefix):]
    return _owner


def _repo_key_for(provider: str, owner: str, repo: str) -> str:
    """由 (provider, owner, repo) 派生 repo_key；owner 的 `provider:` 前缀先剥离。

    Issue #5403：``to_repo_key`` 见冒号即原样返回（``src/kernel/repo_key.py``），
    因此带前缀的 owner 直接拼装会得到 ``gitcode:gitcode:o/r``——与会话仓/台账键
    不等（``canonical_repo_key`` 不折叠嵌套前缀）。同源消费方：会话仓 scope/capability
    校验、bot 凭据查询与审计键、出站台账的 PR 归属（自合闸门）。前缀输入必须与裸
    owner 落到同一个键。
    """
    from src.kernel.repo_key import to_repo_key
    _bare = _strip_owner_prefix(provider, owner)
    if provider:
        return to_repo_key(f"{provider}:{_bare}/{repo}")
    return to_repo_key(f"{_bare}/{repo}")


def _quote_owner_repo(owner: str, repo: str, provider: str) -> tuple[str, str]:
    """owner/repo 去前缀 + 逐段 percent-encode。"""
    import urllib.parse
    return (urllib.parse.quote(_strip_owner_prefix(provider, owner), safe=""),
            urllib.parse.quote(str(repo or ""), safe=""))

# Issue #707：issues update `state` 合法中性集合（入口层前置校验；strip/lower 归一后匹配）
_UPDATE_STATE_NEUTRAL = {"open", "opened", "reopen", "closed", "close"}

# Issue #1005：milestone_id 契约层拒绝文案（指向合法取值来源）
_MILESTONE_ID_INT_HINT = ("'milestone_id' must be an integer milestone number "
                          "(use the `number` field from `grape git-repo milestones`, not the REST internal id)")

# Issue #4323：issues update `labels` 非字符串数组的拒绝文案（用户反馈 14059）。
# 口径（空值/[] 的「不更新」语义、pulls update 不受影响）见 IssueUpdateBody.labels description。
_LABELS_ARRAY_HINT = ("'labels' must be an array of strings (e.g. [\"bug\", \"P1\"]); "
                      "a comma-separated string is not accepted, pass a JSON array instead")


# Issue #4446：跨 Issue 显式放行开关的契约文案（issues create/update、评论、PR create/update
# 共用）。此前 check_issue_consistency(allow_cross_issue=True) 已存在但全仓无生产者，父子 /
# 关联单的协同写入只能恒 409；字段上线后放行收敛为「本仓会话 scope + 目标 Issue 在本仓存在」。
_ALLOW_CROSS_ISSUE_DESC = (
    "Explicit opt-in for writing to an Issue/PR whose number differs from the current "
    "task Issue (parent/child/sibling/collaborating issues). Default false keeps the "
    "pre-release consistency guard. When true the guard re-authorizes instead of "
    "bypassing: the session token must belong to this repository and the target Issue "
    "must exist here (probe failure is fail-closed), and the allowed write is recorded "
    "in grape_t_release_guard_cross_issue_audit. Does not change body-anchor semantics for "
    "other issues beyond opting out for this request."
)

# Issue #4844：受控跨仓入口（源仓任务会话写目标仓既有 Issue）。来源仓由服务端按会话
# token 的 repo_key 判定，客户端声明的 source_repo/source_issue 只作校验用途——声明值
# 与会话不一致即 403 CROSS_REPO_DENIED，不接受「自称别的仓」。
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


class PRCreateBody(BaseModel):
    title: str = ""
    head: str = ""
    base: str = ""
    body: str = ""
    related_issue_nums: list = []
    auto_close_issues: bool = False
    # 合并 PR 后是否删除源分支（GitCode 原生 prune_source_branch；GitHub 无此字段，
    # 建 PR 时静默丢弃——其等价能力是仓库级 delete_branch_on_merge）。
    prune_source_branch: bool = False
    allow_cross_issue: bool = Field(
        False,
        title="Allow cross-issue write",
        description=_ALLOW_CROSS_ISSUE_DESC,
        examples=[True],
    )
    # Issue #4419：可选测试证据记录（dict 或 JSON 文本）。提供时 PR 描述统计段由
    # 同一证据记录渲染，与 QA 报告共用；未提供保持原有手写描述行为。
    test_evidence: dict | str | None = None


class PRUpdateBody(BaseModel):
    title: str = ""
    body: str = ""
    # Issue #581: labels 放宽为 str|list（CLI --json 数组直传不再与 Pydantic 冲突）。
    # 通道格式差异：GitHub 原生要求字符串数组（逗号分隔字符串会被 422），GitCode 维持
    # 逗号分隔字符串透传；归一化入口见 _normalize_labels，通道适配见 _provider_labels。
    labels: str | list[str] = Field(
        "",
        title="PR labels",
        description="Comma-separated label string or label array. "
                    "GitHub channel forwards an array; GitCode channel forwards a comma-separated string.",
        examples=["bug,P1", ["bug", "P1"]],
    )
    # B3②（2026-11-13 P1-full 实弹）：PR 关闭/重开（state 透传）。原先未声明该
    # 字段——pydantic 静默丢弃后 payload 为空 → github 400 'Body should be a JSON
    # object'；gitee/gitcode v5 200 但无任何变更（state 仍 open，纯 no-op）。
    # 上游口径三平台核实：github PATCH /pulls 接受 state=open/closed；gitcode
    # 官方文档为 state 且实弹生效（state_event 反而 400）；gitee v5 文档 state。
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
    """Issue #558：merge 端点 body 参数（均可选，空值不透传，存量行为不变）。

    - merge_method：merge/squash/rebase；缺省空 → 不传（上游默认 merge）。
    - title：自定义合并提交标题。
    - target_base_sha：Issue #5514 派发卡片固化的目标 base 快照；仅用于本地
      合并就绪判定（与实时 base tip 失配 → 阻断并提示重派），不透传上游。
    """
    merge_method: str = ""
    title: str = ""
    target_base_sha: str = ""


class IssueCreateBody(BaseModel):
    title: str
    body: str = ""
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
    # Issue #4844：归并/转交建单时由服务端自动回填来源链接（`owner/repo#N`）。
    cross_link: bool = Field(False, title="Controlled cross-repo link",
                             description=_CROSS_LINK_FIELD_DESC, examples=[True])
    source_repo: str = Field("", title="Source repository",
                             description=_SOURCE_REPO_FIELD_DESC,
                             examples=["grape-dev/grape-skills"])
    source_issue: str = Field("", title="Source Issue number",
                              description=_SOURCE_ISSUE_FIELD_DESC, examples=["12042"])


class IssueUpdateBody(BaseModel):
    """Issue #621：state 契约对齐后端语义（GitHub state_event：reopen/close）。

    - 仅 schema 层收紧（enum/description/example），运行时校验行为不变（非法值仍由后端 400 拒绝）。
    - 请求示例见 model_config json_schema_extra（CLI help / openapi.json 随契约同步）。
    - Issue #707：入口层前置校验（update_issue）对非法 state 本地 400，文案指向 `state` 字段；
      中性别名（open/opened/closed）被接受并映射到 reopen/close。
    """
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
        """空值哨兵（None/""）归一为 None＝不更新；仅字符串数组放行（见字段 description）。"""
        if v is None or v == "":
            return None
        if not isinstance(v, list) or any(not isinstance(_s, str) for _s in v):
            raise ValueError(_LABELS_ARRAY_HINT)
        return v

    assignee: str = ""
    # Issue #1005：milestone_id 取值口径 id 优先、number 兼容（GitCode 解析后以上游
    # `milestone` 参数写入；不存在/不可见 400）。非数字在契约层拒绝（ValidationError，
    # 文案指向合法取值来源）。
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
    # Issue #580: color 默认值去 # 前缀（GitHub REST API 要求不带 # 的 6 位 hex）
    color: str = "d73a4a"


class MilestoneCreateBody(BaseModel):
    """Issue #632：创建里程碑（对齐 #577 Spec）。title 必填；description/due_on 可选——
    但 gitcode/gitee 上游强制 due_on（空值 400 "due_on must not be empty"，本地以可读
    400 前置拦截，见 _milestone_due_on）；GitHub due_on 真可选（ISO datetime）。"""
    title: str
    description: str = ""
    due_on: str = ""


class MilestoneUpdateBody(BaseModel):
    """Issue #632：更新里程碑。全字段可选（空值不透传，存量行为不受影响）。"""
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
    # Issue #6086：VCS 侧缺号（平台/VCS 同步缺口）时的降级写入开关。默认 false
    # （404 + 可机读 VCS_ISSUE_MISSING）；true 时把评论落到平台事件流，内容不丢。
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
    # Issue #4844：受控跨仓入口（源仓任务会话向目标仓既有 Issue 追加留痕）。
    cross_link: bool = Field(False, title="Controlled cross-repo link",
                             description=_CROSS_LINK_FIELD_DESC, examples=[True])
    source_repo: str = Field("", title="Source repository",
                             description=_SOURCE_REPO_FIELD_DESC,
                             examples=["grape-dev/grape-skills"])
    source_issue: str = Field("", title="Source Issue number",
                              description=_SOURCE_ISSUE_FIELD_DESC, examples=["12042"])


def _normalize_labels(value: str | list[str] | None) -> list[str] | str:
    """Issue #581：labels 归一化入口（str|list → list[str]）。

    - str：按逗号 split、逐项 strip、丢弃空项（GitHub 逗号分隔字符串在此转数组）。
    - list：逐项 str 化 + strip + 丢弃空项（CLI --json 数组直传）。
    - 空值/归一化后为空 → 返回 ""（保持 apply_rules / payload 过滤的空值跳过语义）。
    """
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
    """Issue #581：labels 通道适配（issues/pulls update 共用）。

    - GitHub：归一化为字符串数组（GitHub PATCH /issues 的 labels 要求 array，
      逗号分隔字符串透传会 422）。
    - GitCode：维持逗号分隔字符串透传（存量行为零变更）；数组入参兜底 join 为逗号字符串。
    """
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
    """PR 评论端点族：卡能力位 pr_comment_endpoint（github=issues，其余=pulls）。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card
    card = get_platform_card(provider)
    return (getattr(card, "pr_comment_endpoint", "") or "pulls")


def _report_slot_precheck(repo_key: str, scope: str, number, body: str) -> dict:
    """Issue #7179：带报告 marker 的评论发布前抢占单槽。

    返回 ``{"kind", "key", "info"}``；``kind`` ∈ none/claimed/published/in_progress/
    degraded/no_key。无 marker 的普通评论原样放行（kind=none）。
    """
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
    """Issue #7179：同槽已发布 → 复用已有评论（不再新建，单槽只有一条）。"""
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
    """Issue #7179：同槽正在发布且等待超时 → 409，不写上游。"""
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
    except Exception as _e:  # noqa: BLE001 - 绑定失败不回滚已落库评论
        log.warning(f"report slot bind failed ({repo_key} key={slot.get('key')}): {_e}")


def _report_slot_release(repo_key: str, slot: dict) -> None:
    if str(slot.get("kind") or "") != "claimed":
        return
    try:
        from src.domains.runtime.report_slot_merge import release_report_slot
        release_report_slot(repo_key, slot.get("key", ""))
    except Exception as _e:  # noqa: BLE001
        log.warning(f"report slot release failed ({repo_key} key={slot.get('key')}): {_e}")


_PR_COMMENTS_MAX_PER_PAGE = 100
# 数值五源（QA F4）：尾窗回拉 20 页 × 100 条 = 2000 条——覆盖单 PR 评论量 p99
#（grape-dev/grape 现网 PR 评论最大量实测 ~800 条，2000 为 2.5× 余量）；超出即 truncated 披露。
_PR_COMMENTS_FETCH_CAP = 20


def _pull_comment_numeric_id(obj) -> int | None:
    """从评论对象取合法数字 id（note_id 数字/纯数字串，或 id 数字/纯数字串）。

    Issue #3608：十六进制 id（gitcode 偶发「假成功」形态，后续 update/delete 会 422）
    不是落库凭据，此处不认。
    """
    if not isinstance(obj, dict):
        return None
    for key in ("note_id", "id"):
        v = obj.get(key)
        if v is None or isinstance(v, bool):
            continue
        if isinstance(v, int):
            if v > 0:
                return v
        elif isinstance(v, str) and v.strip().isdigit():
            n = int(v.strip())
            if n > 0:
                return n
    return None


def _pull_comment_sort_key(item: dict) -> tuple:
    """倒序排序键：创建时间优先，同刻（或缺字段）回落数字 id，保证窗口稳定。"""
    ts = item.get("created_at") or item.get("created_on") or item.get("updated_at") or ""
    return (str(ts), _pull_comment_numeric_id(item) or 0)


def _fetch_pull_comments(p: str, owner: str, repo: str, number: int, token: str):
    """从尾部（最新）回拉 PR 评论，窗口上限 _PR_COMMENTS_FETCH_CAP × 100 条。

    Issue #3608：上游评论列表按创建时间升序，page=1 是最旧一页。若像旧实现那样从
    page=1 拉起，>2000 条的 PR 只能拿到**最旧** 2000 条，最新评论永远不可达——与
    「回读最新」目标相反。这里先探测末页（gallop + 二分），再从末页向前收集，保证
    任何长度的 PR 都返回最新窗口。

    上游非列表响应（异常形态）在第 1 页时原样返回给调用方，不臆造空列表掩盖问题。
    翻页期间新评论插入会让 page 窗口后移、同一条跨页重复——按数字 id 去重。
    """
    _cache: dict[int, object] = {}

    def _page(page_no: int):
        if page_no not in _cache:
            _cache[page_no] = _vcs_req(
                p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/comments",
                                   {"page": page_no,
                                    "per_page": _PR_COMMENTS_MAX_PER_PAGE}, p), token)
        return _cache[page_no]

    def _is_full(page_no: int) -> bool:
        _chunk = _page(page_no)
        return isinstance(_chunk, list) and len(_chunk) >= _PR_COMMENTS_MAX_PER_PAGE

    _first = _page(1)
    if not isinstance(_first, list):
        return _first

    # 定位末页：page=1 已满则按 2、4、8… gallop 到首个非满页，再二分收窄。
    # 该页可能是「末页之后的空页」（总数恰为 100 的整数倍），随后倒序收集会自然跳过。
    _last = 1
    if _is_full(1):
        _hi = 2
        _probe_cap = 512
        # 数值五源（QA F4）：gallop 翻倍探测的安全上限 512——while 循环 `_hi *= 2` 直到
        # `_hi > _probe_cap`（即探测序列 2,4,8,…,512 共约 9 次，`_last = _hi//2 = 512`）。
        # 实际语义：探测页号上限 512 页（×100 条/页 = 51200 条），覆盖真实仓库 PR 评论量
        # p99（实测 <800 条，grape-dev/grape 现网最大单 PR）的 64 倍余量；超过 512 页的
        # 上游属异常行为（超界页恒回满即死循环哨兵），按末页收窄并 truncated 披露。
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
    """上游响应摘要：凭证类字段打码 + 值形态脱敏 + 值截断，可直接回显在错误详情里。

    字段名命中敏感词直接整体打码；其余字符串值再过一遍 `_redact_credentials`
    （可观测性域的值形态 `redact()`），覆盖 `body: "token=..."` 这类字段值内嵌凭证。

    数值五源（QA F4/C2，五源闸门待决策占位）：
    - limit=400 / 值截断 200 / depth 3 = <undecided: 需要上游错误响应体长度分布实测>。
      定值依据缺口：GitCode/GitHub 错误响应体长度的真实分布（p95/p99）尚未系统采集，
      待补 `docs/issue-3580/measurements.md` 后按实测重定；当前 400/200/3 为工程
      初值（覆盖 #3608 系列真仓样本 <300 字符的 1.3× 余量），超限即截断——
      错误摘要宁可损失不可泄密（安全侧取舍）。
    """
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
    except Exception as _e:  # noqa: BLE001 —— 兜底序列化失败不阻断错误上报，但仍须打码
        log.warning(f"Issue #3608 upstream snippet serialize failed: {_e}")
        text = _redact_credentials(str(resp))
    return text if len(text) <= limit else text[:limit] + "…"


def _comment_matches_id(comment, comment_id) -> bool:
    """评论对象是否就是目标 id（note_id/id/comment_id 任一字段同值）。"""
    if not isinstance(comment, dict):
        return False
    cid = str(comment_id or "").strip()
    if not cid:
        return False
    return any(str(comment.get(k)).strip() == cid
               for k in ("note_id", "id", "comment_id")
               if comment.get(k) is not None)


def _comment_readback_id(resp) -> str:
    """create 响应里可用于回读的 id（优先数字 note_id，其次 id/comment_id）。"""
    if not isinstance(resp, dict):
        return ""
    for key in ("note_id", "id", "comment_id"):
        value = resp.get(key)
        if value is None or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _readback_comment_by_id(p: str, owner: str, repo: str, number, scope: str,
                            comment_id, token: str) -> dict | None:
    """按 id 在**写入同通道**回读单条评论；回读不到返回 None。

    Issue #6584：上游 2xx 只证明请求被接受，不证明评论已落库。单条端点不可用
    （404/405/501）时回退同通道**列表**匹配；列表走 `_vcs_url` 的 params 参数
    （查询串不能塞进 subpath，否则会被逐段 percent-encode 成 `comments%3Fpage%3D1`）。
    PR 通道复用 `_fetch_pull_comments`（从尾部取最新窗口，长评论流也能取到新评论），
    Issue 通道复用 `_fetch_all_issue_comments`。401/403 属权限问题，原样上抛。
    """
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
    """create 回读不到评论的错误详情（目标对象/编号/回退分支/HTTP 状态显式可判别）。"""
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
    """create 未取得合法数字 note_id 的错误详情（判定原因 + 脱敏响应摘要）。

    ``target_object`` 决定文案指向 PR 还是 Issue 通道——Issue 评论无 id 分支不得
    写成「PR/pulls comments list」，否则调用方按错误对象去核对。
    """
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
    """S88/D64：读平台卡能力位（无卡/异常返回 default=存量语义）。"""
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(p)
        if card is not None:
            return getattr(card, cap, default)
    except Exception:
        pass
    return default


def _tree_family(p: str) -> str:
    """S89/D65：树 API 家族（卡 git_tree_family 派生；无卡回退 v5=存量语义）。

    github_api=default_branch 字段/recursive 树/无斜杠 ref 直连；
    v5=branches[0]/commits?sha 预校验/recursive 拒绝（gitcode/gitee 存量语义，
    gitee 将来实弹验证后可经卡配置翻转）。
    （squash 合并一度丢失，2026-11-13 按 b439764fd 原形恢复——树族接口分叉
    统一经卡配置派生，新增平台改 configs/platforms/<p>.json 的 git_tree_family
    即可，代理层零平台枚举。）
    """
    return _pr_cap(p, "git_tree_family", "v5")


def _pr_labels_via_issues(provider: str) -> bool:
    """PR 标签通道：卡能力位 pr_labels_via_issues（github 的 PATCH /pulls 拒 labels）。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card
    card = get_platform_card(provider)
    return bool(getattr(card, "pr_labels_via_issues", False))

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


# Issue #3397：请求路径的原始 (provider, owner, repo)，供上游 404 诊断文案使用。
import contextvars as _contextvars
_REPO_PATH_CTX: "_contextvars.ContextVar[tuple]" = _contextvars.ContextVar(
    "git_repo_path", default=())


def _canonical_repo_path(request: Request, p: str = Depends(_provider)) -> None:
    """把路径中的 owner/repo 大小写改写为仓登记（managed_repos）权威写法。

    FastAPI 在依赖求解后才从 `request.path_params` 提取端点参数，故在此依赖内
    原地改写即可让后续全部 git-repo 端点使用 VCS 实际路径（大小写混合仓库不再 404）。
    未登记/歧义（同 owner 下仅大小写不同的多个仓库）→ 保持原样，由上游 404 兜底
    （`_vcs_req` 会补「实际路径为 X」诊断文案）。
    """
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
        # Issue #3397：路径已归一为实际大小写后，诊断上下文也同步为实际路径——
        # 否则真实上游 404（仓库存在但资源不存在）会被误报成「大小写不一致」。
        _REPO_PATH_CTX.set((p, new_owner, new_repo))
        if new_owner == bare_owner and new_repo == repo:
            return
        request.path_params["owner"] = (
            f"{p}:{new_owner}" if owner != bare_owner else new_owner)
        request.path_params["repo"] = new_repo
        log.info(f"git-repo path canonicalized: {bare_owner}/{repo} -> {new_owner}/{new_repo}")
    except Exception as e:
        log.debug(f"git-repo path canonicalization skipped ({owner}/{repo}): {e}")


def _repo_case_mismatch_hint() -> str:
    """上游 404 时给出大小写诊断（命中仓登记但写法不同才返回，否则空串）。"""
    try:
        provider, owner, repo = _REPO_PATH_CTX.get()
    except Exception:
        return ""
    if not provider or not owner or not repo:
        return ""
    try:
        from src.kernel.repo_key import (parse_repo_key, repo_keys_ci, resolve_repo_key_ci)
        _key = _repo_key_for(provider, owner, repo)
        resolved = resolve_repo_key_ci(_key)
        if not resolved:
            # Issue #3397：歧义（仅大小写不同的多仓）不得静默裸 404——给出可操作诊断。
            _keys = repo_keys_ci(_key)
            if len(_keys) > 1:
                _names = ", ".join(
                    f"{_o}/{_r}" for _o, _r in
                    (parse_repo_key(_k)[1:] for _k in sorted(_keys)))
                return (f"仓库路径存在大小写歧义：请求 {owner}/{repo} 命中多个仅大小写"
                        f"不同的登记仓库：{_names}；请使用完整实际路径")
            return ""
        _, actual_owner, actual_repo = parse_repo_key(resolved)
        actual = f"{actual_owner}/{actual_repo}"
        if not actual or actual == f"{owner}/{repo}":
            return ""
        return (f"仓库路径大小写与实际不一致：请求 {owner}/{repo}，实际路径为 {actual}"
                f"（请使用实际大小写路径）")
    except Exception:
        return ""


# Issue #3397：路径大小写归一依赖。不重建 router（重建会丢失 :33 基线的
# route_class=IdempotentAPIRoute，破坏 Issue #2084 幂等键体系），改为向既有
# router 的 dependencies 原位追加——FastAPI 在注册每条路由时快照当时的
# router.dependencies，下方全部端点生效，且 route_class 保持不变。
router.dependencies.append(Depends(_canonical_repo_path))


# Issue #4087：仓库身份出站硬校验 + GitCode 404 短熔断/告警。
_REPO_404_BREAKER_THRESHOLD = max(1, int(os.environ.get("GRAPE_REPO_404_BREAKER_THRESHOLD", "3")))
_REPO_404_BREAKER_WINDOW_S = float(os.environ.get("GRAPE_REPO_404_BREAKER_WINDOW_S", "60"))
_REPO_404_BREAKER_COOLDOWN_S = float(os.environ.get("GRAPE_REPO_404_BREAKER_COOLDOWN_S", "30"))
# 防状态表无界增长：条目数超上界时清理窗口外且未熔断的陈旧条目（默认 4096）。
_REPO_404_STATE_MAX = max(1, int(os.environ.get("GRAPE_REPO_404_STATE_MAX", "4096")))
_repo_404_state: dict = {}
# bot 账号名单进程内缓存 TTL（秒，默认 60）。
_REPO_BOT_NAMES_CACHE_TTL_S = float(os.environ.get("GRAPE_REPO_BOT_NAMES_CACHE_TTL_S", "60"))
# owner 账号事实里「不能证明归属」那档（不可判定 / 该账号名下无此仓）的缓存 TTL（秒）。
# <undecided: 需要负证据命中率与陈旧容忍度测量后再冻结；当前 10s 仅为暂定值，登记见
# docs/issue-7136/spec.md「待决策数值」>。一次上游超时或抖动就能翻转这两种结论，长缓存会
# 让守卫在窗口内误拦或静默放行，所以本值只作上界暂定、由 env 覆盖。
_OWNER_FACT_NEGATIVE_TTL_S = float(os.environ.get("GRAPE_OWNER_FACT_NEGATIVE_TTL_S", "10"))
_bot_names_cache = {"ts": 0.0, "provider": "", "names": []}


class _IdentToken(str):
    """携带仓库身份与凭据来源的 token 字符串（ident/source 随 token 显式传递）。

    Issue #4087 / PR #2186 复审 Optional：此前用进程内 ``ContextVar`` 传 ident 且只
    set 不 reset——新增 async 端点/后台任务后会把 404 归因到上一个仓库、给错的 ident
    开熔断。身份本来就是 ``_repo_token`` 的解析产物，直接挂在它返回的 token 上：
    调用方（``_vcs_req(..., token, ...)``）零改动，进程内也不留任何跨请求状态。

    Issue #4411：仓库归属（ident）≠ 仓库凭据。``USER_SCOPE``／接管／chat 分支返回的
    同样是 ``_IdentToken``，但 token 来自用户本人（``mod.user_token``，即用户自己的
    PAT/登录凭据）；只有 bot 分支（``_bot()``）才是仓库维度凭据。401 的处置文案因此
    必须按 ``source`` 分流：bot → 去仓库设置更新凭据；user → 重新登录/绑定本人账号。
    只靠 ident 判会把人身份 401 说成「仓库凭据失效」，排障方向跑偏。
    """

    ident: str
    source: str
    credential_kind: str
    pat_fallback: object
    user_id: str

    def __new__(cls, token: str, ident: str = "", source: str = ""):
        _obj = super().__new__(cls, token)
        _obj.ident = ident          # 形如 "gitcode:owner/repo"；空串=无归属
        _obj.source = source        # "bot"=仓库维度凭据 / "user"=用户本人凭据；空串=未标注
        # Issue #7347：把用户令牌自带的凭据来源与备用令牌继续往下带（不改任何判据）——
        # 否则包装成 _IdentToken 后底层 HTTP 拿不到「这是 PAT、它还有一条 OAuth 备用」，
        # 无仓库作用域的 PAT 403 就无法在传输层重试一次。
        _obj.credential_kind = str(getattr(token, "credential_kind", "") or "")
        _obj.pat_fallback = getattr(token, "pat_fallback", None)
        _obj.user_id = str(getattr(token, "user_id", "") or "")
        return _obj


def _ident_of(token) -> str:
    """从 token 取仓库身份（非 ``_IdentToken`` / 已转普通 str 时返回空串，宁可无归属）。"""
    return str(getattr(token, "ident", "") or "")


def _cred_source_of(token) -> str:
    """从 token 取凭据来源（``"bot"`` / ``"user"``；非 ``_IdentToken`` 返回空串）。

    401 文案的判据是「凭据属于谁」，不是「token 有没有仓库归属」——两者在
    ``USER_SCOPE``／接管分支会同时为真（用户本人凭据也带仓库归属）。
    """
    return str(getattr(token, "source", "") or "")


def _probe_bot_account_identity(provider: str, username: str) -> dict | None:
    """取该登记名的账号事实（Issue #5403 同名消歧，经 mgmt 公共门面）。

    见 ``mgmt.public.get_global_bot_account_identity``：返回 ``{username, id, type,
    verified}`` 或 ``None``（无凭据/网络异常，fail-open）。
    """
    try:
        from src.domains.mgmt.public import get_global_bot_account_identity
        return get_global_bot_account_identity(provider, username)
    except Exception as e:  # noqa: BLE001 - 探测失败不误拦
        log.debug(f"bot account identity probe failed ({provider}/{username}): {e}")
        return None


def _bot_account_usernames(provider: str, owner: str = "") -> list:
    """登记 bot 身份记录（Issue #4087 REPO_OWNER_IS_BOT 判据，60s 进程内缓存）。

    Issue #5403：由「仅用户名列表」升级为结构化记录（username + 凭据账号 id/type）。
    只有 owner 命中登记名时才探测凭据账号事实（避免普通请求打上游 /user）；探测失败
    fail-open（返回 id 为空的记录，不误拦同名真实属主）。

    Issue #7136：记录的 ``id`` 属于**凭据账号**，``type`` 是平台上报值——它们只提供
    事实，拦不拦由 `validate_owner_repo` 按账号归属（owner 账号 id + 仓库归属）判。
    ``owner`` 为空时返回纯用户名列表（既有调用方兼容）。
    """
    now = time.monotonic()
    if (_bot_names_cache["provider"] == provider
            and now - _bot_names_cache["ts"] <= _REPO_BOT_NAMES_CACHE_TTL_S):
        names = _bot_names_cache["names"]
    else:
        try:
            # PR #2186 复审 Optional：域间调用走公共门面（src.domains.mgmt.public 已薄转发
            # mgmt.user.db），不直接 import 其它域的内部 db 模块。
            from src.domains.mgmt.public import get_global_bot_usernames_for
            names = [u for u in (get_global_bot_usernames_for(provider) or []) if u]
        except Exception as e:  # noqa: BLE001 - 解析失败不误拦（空名单）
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
        # 探测不可用 → 记录为不可确认（verified=False），fail-open 不误杀同名真人。
        records.append(ident or {"username": name, "id": "", "type": "", "verified": False})
    return records


_bot_identity_cache: dict = {}
# 容量上界只用于防无界增长，不是实测的最优容量：每进程 (provider, bot 登记名)
# 峰值规模与命中该路径的上游 `/user` 时延都还没测（<undecided: 待测峰值规模>），
# 因此与 `_REPO_404_STATE_MAX` 同口径给 env 覆盖，运营可按观测调大/调小。
_BOT_IDENTITY_CACHE_MAX = max(1, int(os.environ.get("GRAPE_BOT_IDENTITY_CACHE_MAX", "1024")))


def _bot_identity_cache_trim(now: float) -> None:
    """先剔过期键，仍到上限就按最早到期逐出，给缓存一个上界。"""
    for _k in [k for k, (_, exp) in _bot_identity_cache.items() if now >= exp]:
        _bot_identity_cache.pop(_k, None)
    if len(_bot_identity_cache) >= _BOT_IDENTITY_CACHE_MAX:
        _over = len(_bot_identity_cache) - _BOT_IDENTITY_CACHE_MAX + 1
        for _k in sorted(_bot_identity_cache, key=lambda k: _bot_identity_cache[k][1])[:_over]:
            _bot_identity_cache.pop(_k, None)


def _bot_account_identity_cached(provider: str, username: str, now: float):
    """按 (provider, username) 缓存 bot 账号事实，TTL 同名单缓存。"""
    key = (str(provider or ""), str(username or "").strip().lower())
    cached = _bot_identity_cache.get(key)
    if cached and now < cached[1]:
        return cached[0]
    ident = _probe_bot_account_identity(provider, username)
    _bot_identity_cache_trim(now)
    # 失败（None）也缓存，避免同名仓高频请求反复打上游 /user。
    _bot_identity_cache[key] = (ident, now + _REPO_BOT_NAMES_CACHE_TTL_S)
    return ident


def _probe_owner_account(provider: str, owner: str, repo: str):
    """取 owner 段的账号事实（Issue #7136，经 mgmt 公共门面）；不可判定返回 None。"""
    try:
        from src.domains.mgmt.public import get_owner_account_identity
        return get_owner_account_identity(provider, owner, repo)
    except Exception as e:  # noqa: BLE001 - 探测失败按不可判定（fail-open）
        log.debug(f"owner account fact probe failed ({provider}/{owner}/{repo}): {e}")
        return None


def _owner_account_fact(provider: str, owner: str, repo: str):
    """owner 账号事实缓存（键含 provider/owner/repo 三维）。

    同一个 owner 名下可能托管多个仓库，「owner 名下有没有这个仓」是仓库维度的事实，
    只按 owner 缓存会把 A 仓归属结论套到 B 仓上（Issue #7136）。缓存与 bot 事实共用
    一条有界表，键首段区分维度。

    TTL 按结论分档：只有 ``owns_repo=True``（仓库元数据可读）才按登记名缓存口径留
    ``_REPO_BOT_NAMES_CACHE_TTL_S``；不可判定（``None``）与 ``owns_repo=False`` 是
    一次 5s 超时/抖动/私有仓 404 就能翻转的结论，长缓存会让该仓在一分钟内被误拦或
    静默 fail-open，故按 ``_OWNER_FACT_NEGATIVE_TTL_S`` 短存。
    """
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
    """出站守卫的归属入参 (owner 账号 id, 该账号是否本仓属主)。

    只在 owner 命中登记 bot 名时才探测（调用方先判 ``_bot_account_usernames`` 非空）：
    普通仓库的请求不因 #7136 多打一次上游。事实缺失返回 ``("", None)`` → 守卫 fail-open。
    """
    fact = _owner_account_fact(provider, owner, repo)
    if not isinstance(fact, dict):
        return "", None
    return str(fact.get("id") or ""), fact.get("owns_repo")


def _repo_identity_error_detail(error_code: str, owner: str, repo: str,
                                provider: str = "") -> dict:
    if error_code == "REPO_OWNER_IS_BOT":
        # 拒绝依据是账号归属：owner 段账号 id == 登记 bot 账号 id，且该账号名下没有这个仓。
        # 两种成因要区分开——仓名拼错（改 repo）与 owner 段写成 bot 账号（改 owner / 换 bot
        # 账号），只报「got a bot account」会让调用方无从自救（#7136）。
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


def _repo_404_note(ident: str, upstream_url: str) -> None:
    """记录一次 GitCode「Project not found」404；窗口内达阈值即短熔断并告警（Issue #4087）。"""
    if not ident:
        return
    now = time.monotonic()
    st = _repo_404_state.setdefault(ident, {"hits": [], "open_until": 0.0})
    st["hits"] = [t for t in st.get("hits", []) if now - t <= _REPO_404_BREAKER_WINDOW_S]
    st["hits"].append(now)
    if len(st["hits"]) >= _REPO_404_BREAKER_THRESHOLD and st.get("open_until", 0.0) <= now:
        st["open_until"] = now + _REPO_404_BREAKER_COOLDOWN_S
        log.warning(
            "repo_identity.project_not_found_alert "
            f"repo={ident} hits={len(st['hits'])} window={_REPO_404_BREAKER_WINDOW_S:.0f}s "
            f"cooldown={_REPO_404_BREAKER_COOLDOWN_S:.0f}s upstream={upstream_url}")
    # 防状态表无界增长：清理窗口外且未熔断的陈旧条目。
    if len(_repo_404_state) > _REPO_404_STATE_MAX:
        for _k in [k for k, v in _repo_404_state.items()
                   if v.get("open_until", 0.0) <= now]:
            _repo_404_state.pop(_k, None)


def _observe_archived(payload: dict, *, source: str, repo_key: str = "",
                      evidence: str = "") -> None:
    """Issue #6045：把归档识别结果交给调度侧观测点（告警 + 运行中任务留证）。

    观测失败不得改变上游错误语义（best-effort，仅告警不抛）。
    """
    try:
        from src.domains.runtime.engine.repo_archive_watch import observe_repo_archived
        observe_repo_archived(
            repo_key or payload.get("repo") or "",
            source=source, payload=payload, evidence=evidence)
    except Exception as e:  # noqa: BLE001 - 观测链故障不得阻断代理错误返回
        log.warning(f"repo_archive observe failed source={source} "
                    f"repo={repo_key or payload.get('repo')}: {e}")



def _capability_guard(owner: str, repo: str, user: dict, provider: str, capability: str) -> None:
    """Write-endpoint capability gate for linked repositories.

    ``_repo_token`` answers "is this repository inside the token's allowed set";
    this gate answers "may this caller perform THIS action there". Linked repos
    grant issue create, issue comment, read, and title/body updates of the task's
    own pull requests; every other write (issue update or close, PR open or
    merge, PR comment, label/milestone writes, artifact cleanup) is rejected
    before any upstream call.
    """
    # Issue #5403：owner 带 `provider:` 前缀时先归一再拼键（否则同源双前缀 → 关联仓写被 403）。
    check_session_capability(user, _repo_key_for(provider, owner, repo), capability)


# ── 端到端全 AI：agent 治理写动作的端点侧守卫（安全 owner 裁决放行）─────────────
# 权限表（auth_caps.SCOPES）只回答「这个动作有没有登记」；下面这组函数回答
# 「这一步在这个目标上能不能做」：目标必须是本任务所属 Issue / 本链 PR、正文只允许
# 追加、state 变更与「自己建自己合」一律拒绝。拒绝都抛结构化 403，由 agent 直接收敛。

def _is_agent_caller(user: dict | None) -> bool:
    """非「人」通道（tk_/tko_/未知类型）按 agent 治理规则收紧；JWT/API Key 放行。"""
    return not has_capability(user, USER_SCOPE)


def _agent_write_error(code: str, message: str, **extra) -> HTTPException:
    """agent 治理写拒绝的统一形状（error_code + 可执行降级路径）。"""
    detail = {"code": 403, "error_code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=403, detail=detail)


def _agent_issue_state_denied(number) -> HTTPException:
    return _agent_write_error(
        "issue_state_denied",
        f"会话 token 不能通过 PATCH 改 Issue #{number} 的 state：关闭请走专用端点 "
        f"`grape git-repo issues close`；reopen 属治理动作，仍需用户级凭据。",
        degradation=f"关闭用 `grape git-repo issues close --owner … --repo … --number {number}`；"
                    f"重开请维护者用用户级凭据操作。")


# 会话 token 在 `pulls update` 通道的字段面（Issue #6383）：可写面与用户级字段面各成一份
# 集合，端点裁决、契约 description 与 `x-session-token-write-fields` 扩展都从这里派生——
# help 由契约渲染，契约若另写一份字面量，就会再次出现「文档允许、运行 403」。
_AGENT_PR_UPDATABLE_FIELDS: Final[frozenset] = frozenset({"title", "body"})
_AGENT_PR_USER_ONLY_FIELDS: Final[frozenset] = frozenset({"labels", "state", "allow_cross_issue"})


def _agent_pull_update_scope_note() -> str:
    """`pulls update` 的会话 token 口径说明（进入契约 description，CLI help 直接渲染）。"""
    _writable = "/".join(sorted(_AGENT_PR_UPDATABLE_FIELDS))
    _user_only = "/".join(sorted(_AGENT_PR_USER_ONLY_FIELDS))
    return (f"Session tokens (tk_) may update {_writable} on the pull request of their own "
            f"task only; {_user_only} are user-level and are rejected with "
            f"`{SESSION_TOKEN_SCOPE_DENIED}`.")


def _agent_pull_state_denied(number) -> HTTPException:
    """Issue #6025：会话 token 改 PR 只放行可写面字段，state 属敏感字段仍拒绝。"""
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
    """Issue #6383：`allow_cross_issue` 是同仓跨单的显式旁路，会话通道不得携带。"""
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"会话 token 不能携带 allow_cross_issue 改 PR #{number}：该字段是跨单写入的显式旁路，"
        f"只对用户级凭据开放；会话通道只能改本任务 PR 的 "
        f"{'/'.join(sorted(_AGENT_PR_UPDATABLE_FIELDS))}。",
        reason=SESSION_TOKEN_SCOPE_DENIED,
        required_credential="user_level",
        next_step=(f"去掉 allow_cross_issue 后重试——本任务 PR 的 "
                   f"{'/'.join(sorted(_AGENT_PR_UPDATABLE_FIELDS))} 可直接更新；"
                   "确需跨单写入请由维护者用用户级凭据"
                   "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。"))


def _agent_pull_foreign_denied(number: int, task_issue: int) -> HTTPException:
    """Issue #6383：PR 不属本任务时拒绝——会话 token 的写面止于本任务 PR。"""
    return _agent_write_error(
        SESSION_TOKEN_SCOPE_DENIED,
        f"PR #{number} 不属于本任务（Issue #{task_issue}）：会话 token 只能更新本任务 PR 的 "
        f"{'/'.join(sorted(_AGENT_PR_UPDATABLE_FIELDS))}。",
        reason=SESSION_TOKEN_SCOPE_DENIED,
        required_credential="user_level",
        next_step=(f"确认 PR #{number} 是否本任务产出（关联 Issue #{task_issue}、由本会话创建，"
                   f"或 head 分支为 feat/issue-{task_issue}）；更改其他 PR 请由维护者用用户级凭据"
                   "（GRAPE_CLI_MODE=USER + GRAPE_API_TOKEN）执行。"))


def _agent_pull_update_denied(number: int, fields: "list[str]") -> HTTPException:
    """Issue #6025：字段超出会话 token 可写面时显式 403（不静默丢弃）。"""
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
    """本次请求里超出会话 token 可写面的字段名。

    用户级字段（labels / state / allow_cross_issue）不在此处报告：它们各走专用 403 分支，
    报告原因比「不在白名单」更能指向降级路径。
    """
    _fields = set(body.model_dump(exclude_defaults=True))
    _allowed = _AGENT_PR_UPDATABLE_FIELDS | _AGENT_PR_USER_ONLY_FIELDS
    return sorted(_fields - _allowed)


def _is_session_owned_repo(user: dict, owner: str, repo: str) -> bool:
    """目标仓是否就是本会话仓（A9：跨仓的归属判定不得再依赖分支名兜底）。"""
    from src.api import session_repo_scope as _scope
    from src.kernel.repo_key import same_repo_key

    _session = _scope.normalize_repo_key((user or {}).get("repo_key"))
    _target = _scope.normalize_repo_key(f"{owner}/{repo}")
    return bool(_session) and bool(_target) and same_repo_key(_session, _target)


def _agent_pull_ownership_unverifiable(number: int, task_issue: int) -> HTTPException:
    """A9：上游 PR 详情不可用 → 归属无法核验，按 fail-closed 拒绝（会话 token 写面收口）。"""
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
    """CS3-08：关联仓的 PR 元数据写没有可核验的 Issue 锚点 → fail-closed。

    会话仓（本任务自己的仓）不需要该判定，保持放行；关联仓没有 Issue 锚点，
    无法证明 PR 属于本会话，不得改写他人 PR 的 title/body。

    Issue #6911：拒绝响应列出已识别/未识别的上下文来源，便于直接定位注入链路断点
    （task 绑定 / 会话 ISSUE_NUMBER / 会话 PR_NUMBER / 同会话写事件）。
    """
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
    """PR 归属判定（Issue #6383）：返回 None = 本任务 PR，否则返回 403。

    归属信号任一成立即放行：
    - PR 关联 Issue 含本任务 Issue（`pulls create` 的显式关联）；
    - 台账 `origin_task` 就是本会话（本任务创建的 PR，建并入账）；
    - 同会话对该 PR 的成功写事件（仅 `update_pull`/已确属本会话的评论入账）；
    - head 分支是任务分支 `feat/issue-{n}`（平台未写关联/入账失败时的兜底信号）。

    ``ignore_session_write`` 供写台账前复用同一判定：台账 `pr_write` 本身是判定输入，
    用它决定是否入账会让「评论成功」自证归属，必须先忽略它对本次写取归属。

    权威信号 = PR 显式 `issues` 关联 / 台账 `origin_task`；head 分支名仅对**会话仓**保留为兜底，
    关联仓（跨仓）不再采信分支名（由写入方自由命名，撞号即等于放行他人 PR）。

    无 Issue 上下文（chat 等会话）→ 只对会话仓放行，关联仓 fail-closed
    （``pr_ownership_no_task_context``）：跨仓没有任务锚点，无法证明 PR 属于本会话；
    上游 PR 详情读不到 → **fail-closed 拒绝**（A9）：无法核验归属时不得放行跨仓写。

    Issue #6911：上下文判定改为多源聚合（任务 Issue/PR 绑定 / 会话注入 ISSUE_NUMBER、
    PR_NUMBER / 同会话成功写事件）。PR 号本身不带仓身份——任务 PR 绑定与注入
    PR_NUMBER 只在目标仓就是会话仓时采信，台账写事件与 origin_task 按
    ``(provider, repo_key, PR 号)`` 采信，关联仓的同号 PR 不能由号码相等获得归属。
    """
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
        # CS3-08：无 Issue 锚点只对会话仓放行；关联仓无任务锚点 → fail-closed。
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
    if _session_repo:
        _head = pr_detail.get("head") if isinstance(pr_detail, dict) else None
        if str((_head or {}).get("ref") or "").strip() == f"feat/issue-{_anchor}":
            return None
    return _agent_pull_foreign_denied(number, _anchor)


def _agent_issue_body_append_only(current_body: str, new_body: str) -> None:
    """正文只追加：新正文必须以当前正文为前缀（换行/尾空白归一后比较）。"""
    _norm = lambda s: (s or "").replace("\r\n", "\n").rstrip()  # noqa: E731
    if not _norm(new_body).startswith(_norm(current_body)):
        raise _agent_write_error(
            "issue_body_append_only",
            "会话 token 只能追加 Issue 正文，不能改写或删除既有内容（防止覆盖用户原文）。"
            "需要重写正文时请人工或以用户级凭据执行。",
            degradation="把新增内容追加到正文尾部；重排/删改请人工执行。")


def _agent_self_merge_denied(number) -> HTTPException:
    return _agent_write_error(
        "agent_self_merge_denied",
        f"PR #{number} 由当前任务创建，同一任务不得合并自己产出的 PR（禁止自审自合）。"
        f"合并应由链上的独立棒位（qa/sre）或维护者执行。",
        degradation="把合并动作交给独立棒位或维护者；本任务继续做实现/修复。")


def _pr_explicit_issue_nums(pr_detail) -> list[int]:
    """PR 显式关联的 Issue 号（只读 `issues`，不从正文回退）。

    归属判定用它而非 `_pr_linked_issue_nums`：正文 `#N` 是弱信号，采信会把
    「正文提及但无显式关联」的外部 PR 认作本任务，等于放开非本任务 PR 的写权限。
    """
    _linked = pr_detail.get("issues") if isinstance(pr_detail, dict) else None
    if not isinstance(_linked, list):
        return []
    return [it["number"] for it in _linked
            if isinstance(it, dict) and isinstance(it.get("number"), int) and it["number"] > 0]


def _pr_linked_issue_nums(pr_detail) -> list[int]:
    """PR 关联 Issue 号（显式 issues 关联优先，无则回退 body 里的 #N 主语过滤）。"""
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
    """合入前从事件账本自动取最近派发卡片的目标 base sha 快照（Issue #5514）。

    调用方未显式传 ``target_base_sha`` 时兜底，避免失配拦截退化为 opt-in；账本不可用
    或从未派发过 → 返回空串，合入按存量流程继续。
    """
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
    except Exception as _e:  # noqa: BLE001 - 账本取快照是旁证，失败不阻断合入
        log.debug(f"dispatch base snapshot lookup failed repo={repo_key}: {_e}")
    return ""


def _pr_origin_task(provider: str, owner: str, repo: str, number) -> str:
    """台账里这条 PR 由哪个任务创建；查不到（存量/外部 PR）返回空串。"""
    try:
        from src.kernel.outbound_ledger import origin_task_of
        # Issue #5403：前缀 owner 归一（双前缀键查不到归属 → 自合闸门静默失效）。
        return origin_task_of(provider, _repo_key_for(provider, owner, repo),
                              "pr", str(number))
    except Exception as _e:  # noqa: BLE001 - 台账是旁证，查不到不阻断
        log.warning(f"merge self-merge check skipped (ledger lookup failed): {_e}")
        return ""


_BACKFILL_MERGE_WHITELIST_ENV = "GRAPE_BACKFILL_MERGE_WHITELIST"
_BACKFILL_MERGE_ALLOWED = "pr_merge_backfill_allowed"
_BACKFILL_MERGE_DENIED = "pr_merge_backfill_denied"


def _backfill_merge_rules() -> list[tuple[list[str], list[str]]]:
    """解析回填合并白名单：`分支glob:文件glob,文件glob;另一条规则`。

    空串/无法解析的规则一律忽略；返回空列表即「白名单未配置 → 全部拦截」。
    分支/文件两侧各自逗号分隔，规则之间分号或换行分隔。
    """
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
    """返回命中的文件白名单项；无 `/` 的模式按 basename 匹配，其余按完整路径匹配。"""
    for _pat in patterns:
        _target = filename if "/" in _pat else os.path.basename(filename)
        if fnmatch.fnmatchcase(_target, _pat):
            return _pat
    return ""


def _backfill_item_paths(item: dict) -> list[str]:
    """条目涉及的路径：新路径 + 旧路径（仅当与新路径不同，即改名/迁移条目）。

    旧路径也必须过白名单——否则改名条目 ``{"filename":"delivery.json",
    "previous_filename":"src/app.py"}`` 会让 ``src/app.py`` 从基线消失却因新名命中而放行。
    旧路径字段与 ``_pull_file_is_renamed`` 同口径（``previous_filename``/``old_path``/
    ``old_filename``）。
    """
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
    """放行/拦截统一落审计：台账记任务+PR，合入日志补 base/命中项/request_id。

    ``merge_gate_log`` 的 repo_key 用与 ``merge_pull`` 内一致的口径 ``owner/repo``，
    使 backfill 与 pre_merge/post_merge/readiness 落在同一条链上；台账 ``record_outbound``
    仍用带 provider 前缀的完整 repo_key（与其它台账入口一致）。
    """
    _repo_key = f"{owner}/{repo}"
    _ledger_repo_key = _repo_key_for(p, owner, repo)
    _hits = list(whitelist_hit or [])
    _rid = ""
    try:
        from src.kernel.config import request_id_var
        _rid = str(request_id_var.get() or "")
    except Exception:  # noqa: BLE001 - request_id 仅用于审计关联，缺失不阻断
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
    except Exception as _e:  # noqa: BLE001 - 审计失败不改变合并判定
        log.warning(f"outbound_ledger record ({kind}) failed: {_e}")
    try:
        from src.api.merge_gate import record_gate_log
        record_gate_log(_repo_key, number, "backfill_merge",
                        "allowed" if kind == _BACKFILL_MERGE_ALLOWED else "denied",
                        {"task": str(session_key or ""), "base_ref": base_ref,
                         "whitelist_hit": _hits, "reason": reason, "request_id": _rid})
    except Exception as _e:  # noqa: BLE001 - 审计失败不改变合并判定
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
    """同任务回填 PR 受控合并判定（三键与）：同任务 + 变更文件 ⊆ 文件白名单 + base ∈ 分支白名单。

    白名单未配置 → 直接返回 deny 且不读变更文件、不写审计（未配置时行为与现状逐字节一致）。
    ``allowed=False`` 在此落拦截审计后由调用方维持现行 403；``allowed=True`` 的放行审计
    延后到合入成功后再落（由调用方补 ``audit_ref``），避免后续门禁 409 时台账仍记 allowed。
    改名/迁移条目的旧路径也须命中白名单，防止旧路径从基线消失而新名放行绕过。
    """
    _rules = _backfill_merge_rules()
    if not _rules:
        return {"allowed": False, "whitelist_hit": [], "audit_ref": "",
                "reason": "whitelist_unconfigured"}
    _base_ref = _backfill_base_ref(pr_detail)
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
        except Exception as _e:  # noqa: BLE001 - 变更集读不到时 fail-closed 拦截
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
            "audit_ref": _audit_ref, "reason": _reason}


def _bot_fallback_enabled() -> bool:
    """平台自有任务是否允许回落 bot PAT（默认允许；可显式关闭）。"""
    return str(os.getenv("GRAPE_PLATFORM_BOT_FALLBACK", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _is_delegated_agent_caller(user: dict | None) -> bool:
    """平台 agent 会话（代执行主体）：非人、非接管、非 chat。

    代执行写回（打标/设负责人）必须挂在机器人身份下；chat 与接管都用本人凭据，
    不属于这里要约束的对象（凭据来源即操作者本人）。
    """
    if not _is_agent_caller(user or {}):
        return False
    if is_takeover_session(user or {}):
        return False
    return str((user or {}).get("agent_type") or "") != "chat"


def _guard_delegated_write_identity(token, user: dict, *, owner: str, repo: str,
                                    provider: str, fields: "list[str]") -> None:
    """代执行写回前校验：解析到的凭据来源不能是成员个人身份。

    ``identity="bot"`` 解析在机器人不可用时会直接失败，正常不会走到这里；本守卫是
    对「解析层再次引入跨身份回退」的兜底（Issue #6648）——凭据来源为 ``user`` 即
    代表本次代执行会以成员账号落库，必须在写上游之前拒绝并留审计。
    """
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
    except Exception as e:  # noqa: BLE001 - 审计失败不得掩盖拒绝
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
    """代执行写回取凭据：写回字段非空即按机器人身份解析，并校验来源。"""
    token = _repo_token(owner, repo, user, provider,
                        identity="bot" if fields else "")
    if fields:
        _guard_delegated_write_identity(token, user, owner=owner, repo=repo,
                                        provider=provider, fields=fields)
    return token


def _audit_bot_credential(user: dict, repo_key: str, provider: str) -> None:
    """平台任务使用 bot PAT 时留审计（不记录 token，只记录来源与作用域）。"""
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
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断 Git 路径
        log.warning("git-repo bot credential audit failed: %s", e)

def _repo_bot_credential_stage(repo_key: str) -> str:
    """仓库级 bot 凭据失效阶段：``expired`` / ``undecryptable`` / 空串（未失效）。

    只读既有探针（仓库 bot 行状态、rc 凭据 meta），不新增出站请求；探测失败降级为空串。
    """
    if not repo_key:
        return ""
    try:
        from src.domains.mgmt.repo_bot_status import is_invalid as _is_invalid
        if _is_invalid(repo_key):
            return "expired"
    except Exception as e:  # noqa: BLE001 - 探针故障不阻断失败分类
        log.debug(f"git-repo credential stage probe (invalid) failed ({repo_key}): {e}")
    try:
        from src.domains.mgmt.user.db import get_repo_credential_meta as _meta
        _row = _meta(repo_key, "bot")
        if _row and _row.get("undecryptable"):
            return "undecryptable"
    except Exception as e:  # noqa: BLE001 - 解密探针故障不阻断失败分类
        log.debug(f"git-repo credential stage probe (decrypt) failed ({repo_key}): {e}")
    return ""


def _classify_credential_failure(provider: str, repo_key: str, source: str,
                                 resolve_errors: list) -> dict:
    """凭据失败单一分类：三档 → detail（code/error_code/stage/retryable/hint/action）。

    优先级：解析链异常（解析失败）→ 已过期/密文不可解（已过期）→ 无可用凭据（未配置）。
    424/502 的既有 status 码与 message 语义保持不变，仅补字段；401 为新增分支。
    """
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
    """`_repo_token` 的身份段：前缀归一、出站校验、404 熔断与 repo_key 派生。

    与凭据段分开（Issue #5403/#6326）：owner 的判据（#4087 硬校验、#7136 bot 账号归属）
    收在这一处，凭据链只消费返回的 ident / repo_key。返回 (owner, ident, repo_key)。
    """
    # Issue #5403 / #6326：裸 owner 与 `provider:<owner>` 前缀等价——校验、身份与 repo_key
    # 拼接前统一剥离一次，两种写法走同一判据；不剥会拼出 `gitcode:gitcode:<owner>/<repo>`
    # 导致仓库级凭据必漏、scope enforce 403（幂等，裸 owner 不变）。
    _owner = _strip_owner_prefix(provider, owner)
    # Issue #4087：出站前硬校验 owner/repo——空段/含 '/' → 400 INVALID_REPO_FULL_NAME，
    # bot 账号当 owner → 400 REPO_OWNER_IS_BOT；不让畸形身份拼进上游路径。
    # Issue #7136：bot 判据按账号归属——只有 owner 命中登记 bot 名时才解析「owner 段账号
    # 是否就是本仓属主」（普通仓库请求不多打上游）；事实缺失 → 放行，不按名字等值误拦。
    from src.kernel.repo_key import validate_owner_repo
    # Issue #7136 复审修正：结构校验必须先于任何出站探测。归属事实由上游 GET 解析，
    # owner/repo 会被原样拼进上游 URL；畸形段（空 / 含 '/' / '.' / '..'）若先探测，就会带着
    # 平台全局 bot 凭据向外发一次本应被 400 拦下的请求——「出站前硬校验」的语义被反转。
    # 这里以空 bot 名单调用 validate_owner_repo 只取结构判据（单一事实源，不复制规则）。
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
    # Issue #4087：短熔断——近期反复 Project not found 的仓库直接 404，不再打上游。
    if _repo_404_breaker_open(_ident):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND_CIRCUIT_OPEN",
            "reason": "REPO_NOT_FOUND_CIRCUIT_OPEN",
            "message": (f"repository {_ident} repeatedly returned 'Project not found'; "
                        "short circuit is open, retry later")})
    # Issue #5403：rk 与 _ident 同口径（用剥离前缀后的 _owner）——前缀输入不得产出
    # `gitcode:gitcode:<owner>/<repo>`，否则 scope enforce 403、bot 凭据与审计键错位。
    rk = _repo_key_for(provider, _owner, repo)
    return _owner, _ident, rk


def _repo_credential_unavailable_exc(provider: str, repo_key: str,
                                     resolve_errors: list) -> HTTPException:
    """凭据链耗尽时的结构化失败（解析异常 502 / 过期 401 / 未配置 424）。

    解析异常与「根本没有可用凭据」分开渲染，均带 provider/repo_key，便于按仓聚合告警。
    """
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
    except Exception as _e:  # noqa: BLE001 - 归因失败不影响失败语义，降级为 none
        log.debug(f"git-repo credential source probe failed ({repo_key}): {_e}")
    # 424 = 可判定、可自助修复的凭据问题（与 GET /api/repos/{owner}/{repo}/git-credential
    # 的 424 同口径：两端的符号码同名同值，都落在 `error_code` 字段——客户端只认这一个
    # 字段判档位，不必再区分一端是 int `code`、一端是语法码。
    _detail = _classify_credential_failure(provider, repo_key, _source, [])
    return HTTPException(status_code=_detail["code"], detail=_detail)


def _repo_token(owner: str, repo: str, user: dict, provider: str = "",
                *, identity: str = "") -> str:
    """解析仓库平台 token（git-repo 透传端点共用）。

    ``identity="bot"``：平台 agent 代执行写回（打标/设负责人）专用——只认回帖
    身份链（仓库 bot → 全局 bot；路径 B 仅仓库级 rc 行），机器人不可用即失败，
    **禁止跨身份回退到成员个人 token**（Issue #6648：执行链对路径 B 会落到归属者
    PAT，取它会把写回以成员账号落库）。其它调用方保持原优先级链。

    ⚠️ 无 provider 默认（默认空串），未注册/未传 provider 直接 fail-fast（不静默 gitcode）。
    ⚠️ 只接受**任务内 agent 身份**：worker 会话 token（tk_）或用户接管 token（tko_）。
       用户级 API Key（`grape_`）/ Web JWT **不适用**（403）——它们代表"人"，不代表"任务内的 agent"。
       tko_ 额外限定：只能操作自己那条任务仓库（repo_key 比对）+ 接管会话必须仍 active，
       finish/abort 会立即吊销 token（此处再校验一次 DB，不只看 token 有效）。
    token 按会话 agent_type 决定平台凭据：
    - chat agent → **用户 token**（用户身份）
    - devops 事件 agent → **仓库 bot token**（仓库身份）
    - 一种缺失 → 交叉回退；bot + 用户链均返回空 → **424** `CREDENTIAL_NOT_CONFIGURED`
      （配置问题，可自助修复）；仓库 bot 凭据已过期/密文不可解 → **401** `CREDENTIAL_EXPIRED`；
      链上解析异常 → **502** `CREDENTIAL_RESOLVE_FAILED`（服务端故障，需查链路）。
    - 路径 B（用户私仓）无仓库级 bot 行时，回帖身份解析为空 → 回落归属者 PAT，
      不回落到全局 bot（Issue #6006：全局 bot 非其成员，回落到即全端点 403）。
    """
    if not _is_supported_provider(provider):
        raise ValueError(f"Git provider 未支持: {provider}")
    # Issue #5403 / #6326：身份段（前缀归一 + 出站校验 + 熔断 + repo_key 派生）单点收敛；
    # 本函数只做凭据解析，两者分开才能独立演进与复核。
    _, _ident, rk = _repo_token_identity(provider, owner, repo)
    mod = _provider_module(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    auth_type = str(user.get("auth_type") or "")
    session_kind = str(user.get("session_kind") or "")
    # 人（USER_SCOPE）走用户 token；agent 身份（tk_ / tko_）走会话校验。
    # 其余未知类型 fail-closed（403）。
    if (not has_capability(user, USER_SCOPE)
            and auth_type not in (SESSION_TOKEN, TAKEOVER)
            and session_kind not in ("worker", TAKEOVER)):
        _type_msg = "Git 仓库接口仅支持会话级临时 token（agent 专用）"
        # Issue #6814：补稳定 error_code，与上游 403（TOKEN_PERMISSION_INSUFFICIENT +
        # token_resolve）可判别；HTTP 状态仍是 403（#549/#558 契约不变）。
        _type_detail = {
            "code": 403,
            "message": _type_msg,
            "error_code": CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value,
        }
        # Issue #6006：凭据类型不被本通道接受 → 通道层失败（换用户 PAT 无益）。
        _type_detail.update(auth_failure_fields(
            403, _type_msg, layer=CredentialFailureLayer.VCS_PROXY.value))
        raise HTTPException(status_code=403, detail=_type_detail)
    if is_takeover_session(user):
        # 接管 token（tko_）= 人以 agent 身份在"自己那条任务仓库"里干活：
        # 只放行同仓库，且接管会话必须仍是 active（finish/abort 会立即吊销 token，这里是二次校验）。
        tk_repo = str(user.get("repo_key") or "")
        from src.kernel.repo_key import same_repo_key as _same_rk
        if tk_repo and not _same_rk(tk_repo, rk):
            _mismatch_msg = f"该接管 token 仅限其任务仓库（{tk_repo}），不能操作 {rk}"
            _mismatch_detail = {"code": 403, "message": _mismatch_msg}
            # Issue #6006：仓库作用域不匹配 → repo_scope（未到达上游）。
            _mismatch_detail.update(auth_failure_fields(
                403, _mismatch_msg, layer=CredentialFailureLayer.REPO_SCOPE.value))
            raise HTTPException(status_code=403, detail=_mismatch_detail)
        try:
            _sess = _tk_session_status(str(user.get("session_key") or "").replace("takeover:", ""))
            if _sess != "active":
                _ended_msg = "接管会话已结束，仓库操作被拒绝"
                _ended_detail = {"code": 403, "message": _ended_msg}
                # Issue #6006：会话生命周期失效 → 解析层（token 已不可用）。
                _ended_detail.update(auth_failure_fields(
                    403, _ended_msg, layer=CredentialFailureLayer.TOKEN_RESOLVE.value))
                raise HTTPException(status_code=403, detail=_ended_detail)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=503, detail={"code": 503, "message": f"接管会话校验失败：{e}"})

    if auth_type_of(user) == SESSION_TOKEN:
        # Session-token repository scope: own repo + linked repos of the task scene.
        # Inert unless GRAPE_SESSION_REPO_SCOPE=shadow|enforce (default off).
        check_session_repo_scope(user, rk)

    _require_bot = str(identity or "").strip().lower() == "bot"
    _resolve_errors = []

    def _bot():
        # agent 的评论/操作必须来自机器人账号：先按「回帖身份」解析（仓库级 bot 行；
        # 路径 B 只认仓库级 rc 行，不再回落全局 bot —— Issue #6006：全局 bot 不是用户
        # 私仓成员，旁路取到它会让该会话 git-repo 全端点 403）；非代执行再退回
        # 执行链口径 mod.bot_token(rk)（路径 B 由执行链落到归属者 PAT）。
        try:
            from src.kernel.token_service import get_bot_identity_token
            _t = get_bot_identity_token(rk) or ""
            if _t:
                return _t
        except Exception as _e:  # noqa: BLE001
            _resolve_errors.append(_e)
            log.debug(f"git-repo bot identity token failed ({rk}): {_e}")
        if _require_bot:
            # 代执行写回只认回帖身份链（仓库 bot → 全局 bot；路径 B 仅仓库级 rc 行）。
            # 执行链 mod.bot_token(rk) 对路径 B 会落到归属者 PAT，取它等于以成员账号
            # 写回，故代执行在此失败关闭（Issue #6648）。
            return ""
        try:
            return mod.bot_token(rk) or ""
        except Exception as _e:  # noqa: BLE001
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
        except Exception as _e:  # noqa: BLE001
            _resolve_errors.append(_e)
            return ""

    # 人：用户合并入口。代理/agent 严禁 merge，但用户用自己的平台 token 可以合。
    if has_capability(user, USER_SCOPE):
        tok = _user()
        if tok:
            # source="user"：本人登录凭据（不是仓库凭据），401 文案走「重新登录/绑定」
            return _IdentToken(tok, _ident, "user")
        raise HTTPException(status_code=424, detail={
            "code": 424, "error_code": "CREDENTIAL_NOT_CONFIGURED",
            "message": f"用户未配置可用的 {provider} token，无法以本人身份执行该仓库操作"})

    # 接管：优先且只使用用户本人 token，不再回落到服务端 bot PAT。
    # 这是 S-3 的关键——tko_ 的 Git 传输全部以用户身份发生，代理进程不替它使用 bot PAT。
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
            # 代执行写回只认机器人身份：机器人不可用（缓存过期/轮换窗口/解析失败）
            # 时宁可显式失败，也不把写回以成员个人 token 落库（Issue #6648）。
            raise _repo_credential_unavailable_exc(provider, rk, _resolve_errors)
        if not _bot_fallback_enabled():
            raise HTTPException(status_code=424, detail={
                "code": 424, "error_code": "PLATFORM_BOT_FALLBACK_DISABLED",
                "message": "平台已关闭 bot PAT 回落；平台自有任务需要显式服务凭据"})
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident, "user")
    # Issue #4351：写失败必须可归因——原实现把「链上异常」与「根本没有任何凭据」
    # 折叠成同一句 502，Agent 无法判断是「该配凭据」还是「该查服务端故障」。
    # 两档分开渲染，均带 provider/repo_key（便于按仓聚合告警）。
    raise _repo_credential_unavailable_exc(provider, rk, _resolve_errors)


def _vcs_url(owner: str, repo: str, subpath: str, params: dict | None = None,
               provider: str = "") -> str:
    """拼 provider 原生 URL。无默认 provider（空串）→ fail-fast，不静默 gitcode。

    三类模块钩子消费（无钩子=github 缺省契约，行为零变更）：
    - `repo_segment(owner, repo)`：仓库资源段（gitlab=/projects/{owner}%2Frepo；
      卡驱动=卡内模板；无钩子=/repos/{owner}/{repo}）；
    - `PATH_MAP`：网关子路径首段 → 原生资源段（gitlab /pulls→/merge_requests）；
    - owner 可带 `provider:` 前缀（repo_key 派生面），拼 URL 前剥离。
    """
    mod = _provider_module(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    import urllib.parse
    _seg_fn = getattr(mod, "repo_segment", None)
    if callable(_seg_fn):
        _repo_seg = _seg_fn(_strip_owner_prefix(provider, owner), repo)
    else:
        _o, _r = _quote_owner_repo(owner, repo, provider)
        _repo_seg = f"repos/{_o}/{_r}"
    base = f"{mod.API_BASE}/{_repo_seg}"
    _sub = subpath or ""
    # PATH_MAP 首段映射：'/pulls' → '/merge_requests'（映射值自带前导 /）
    _path_map = dict(getattr(mod, "PATH_MAP", None) or {})
    if _path_map and _sub.startswith("/"):
        _head, _slash, _rest = _sub[1:].partition("/")
        _mapped = _path_map.get("/" + _head)
        if _mapped:
            _sub = str(_mapped) + (("/" + _rest) if _rest else "")
    # 模块级子路径重写钩子（可选）：PATH_MAP 只映首段，尾段方言差异（gitlab 的
    # /comments→/notes、/files→/changes）由 provider 模块自己收口，代理层零平台分支。
    _rewrite = getattr(mod, "rewrite_path", None)
    if callable(_rewrite):
        try:
            _sub = _rewrite(_sub) or _sub
        except Exception as e:  # noqa: BLE001 - 钩子异常不阻断 URL 构造
            log.warning(f"vcs_url rewrite_path failed ({provider}, {_sub}): {e}")
    # Issue #714：subpath 以 / 为分隔逐段 percent-encode（+→%2B、中文→UTF-8、空格→%20），
    # / 保留路径分隔语义；纯 ASCII 段（/branches、issue 编号等）编码后不变，存量行为零变更。
    url = base + "/".join(urllib.parse.quote(seg, safe="") for seg in _sub.split("/"))
    if params:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "", [])})
        if q:
            url += "?" + q
    return url


def _repo_path_hooks(p: str) -> "tuple[Any, str]":
    """仓库树/文件内容的「URL 构造 + 返回归一」钩子解析（Issue #3580 复审，对齐 PR #1854）。

    返回 (hooks_module, api_base)；无钩子 → (None, "")，调用方走原 /git/trees、/contents 语义。

    解析序（两跳都不含平台名字面量分支）：
      ① provider 代码模块自带钩子（`tree_url`/`dir_url`/`file_url`/`normalize_*`）——
         内置 gitlab 卡即此路，api_base 取模块常量；
      ② 卡方言同族（`card.dialect == "gitlab"`）——自建实例卡（gitlab-corp 等）走纯配卡
         垫片模块，没有钩子，故按方言回落到同族模块的构造器，**api_base 取卡**
         （一实例一 host，绝不能退回 gitlab.com）；
      ③ 其余平台 → 无钩子。
    """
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


# 树/目录翻页上限：100 条/页 × 50 页 = 5000 条目封顶（无界枚举护栏）。
# 口径（登记于 docs/issue-3580/measurements.md §4/§6）：仅作上界保护，**不是实测分布**——
# 大仓 hook/子树条目规模未测量；推导锚点 = 用户面列表封顶 2000 条（`_PER_PAGE` ×
# `_MAX_LIST_PAGES`）的 2.5 倍。触顶由 `_hooks_paged` 打 WARNING，不静默截断。
_HOOKS_TREE_MAX_PAGES = 50


def _hooks_paged(hooks, url_fn, p: str, token: str, *args) -> Any:
    """按页拉取（上游 per_page 满页就继续），返回归一后的条目列表。"""
    per_page = int(getattr(hooks, "_PER_PAGE", 100) or 100)
    _norm = getattr(hooks, "normalize_tree", None)
    out: list = []
    page = 1
    truncated = True
    while page <= _HOOKS_TREE_MAX_PAGES:
        batch = _vcs_req(p, "GET", url_fn(*args, page=page, per_page=per_page), token)
        if not isinstance(batch, list):
            return batch                      # 上游错误包络原样透传（不吞成空列表）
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
    """issue 写端点 URL（owner-path 契约；create/update 同款机制）。

    `ISSUE_UPDATE_OWNER_PATH=True`（gitcode/gitee v5 官方契约）→
    `{API_BASE}/repos/{owner}/issues[/{number}]`（路径无 repo 段，body 必带 repo）；
    number 为空（create 场景）→ 尾段省略，即 POST /repos/{owner}/issues；
    缺省 False（github 基线）→ /repos/{owner}/{repo}/issues[/{number}]。
    """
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


_UPSTREAM_LOG_WINDOW_DEFAULT = 60.0
#: 上游失败日志窗口聚合器（Issue #3759）：key = provider + 仓库 + 归一资源 + 错误码。
#: 数字路径段归一为 `{n}`，使 issues/62 与 issues/63 落同一个 key —— 否则告警量
#: 会随该仓库 issue 数线性增长（验收项明确要求不随 issue 数增长）。
_UPSTREAM_LOG_DEDUPER: Any = None
_UPSTREAM_LOG_DEDUPER_LOCK = threading.Lock()
_REPO_PATH_RE = None


def _upstream_log_window_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_UPSTREAM_LOG_WINDOW_SECONDS", "") or
                              _UPSTREAM_LOG_WINDOW_DEFAULT))
    except (TypeError, ValueError):
        return _UPSTREAM_LOG_WINDOW_DEFAULT


def _upstream_deduper():
    """惰性构造窗口去重器（window 可配，便于线上调参与测试）。"""
    global _UPSTREAM_LOG_DEDUPER, _REPO_PATH_RE
    if _UPSTREAM_LOG_DEDUPER is None:
        with _UPSTREAM_LOG_DEDUPER_LOCK:
            if _UPSTREAM_LOG_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                _UPSTREAM_LOG_DEDUPER = WindowDeduper(_upstream_log_window_seconds())
                _REPO_PATH_RE = re.compile(r"/repos/([^/]+)/([^/]+)")
    return _UPSTREAM_LOG_DEDUPER


def _upstream_log_key(provider: str, url: str, status_code: Any) -> str:
    """日志去重 key：provider + 仓库 + 归一资源（数字段→{n}）+ 错误码。"""
    global _REPO_PATH_RE
    path = str(url or "").split("?", 1)[0]
    norm = re.sub(r"/\d+(?=/|$)", "/{n}", path)
    if _REPO_PATH_RE is None:
        with _UPSTREAM_LOG_DEDUPER_LOCK:
            if _REPO_PATH_RE is None:
                _REPO_PATH_RE = re.compile(r"/repos/([^/]+)/([^/]+)")
    m = _REPO_PATH_RE.search(norm)
    if m:
        scope = f"{m.group(1)}/{m.group(2)}"
    else:
        # gitlab 走 /projects/{urlencoded}：整段作为 scope，仍按资源+错误码聚合。
        scope = norm.split("://")[-1] if "://" in norm else norm
    return f"{provider}:{scope}:{status_code}"


def _is_permanent_upstream_status(status_code: Any) -> bool:
    """Issue #3759：4xx 除 429 视为永久失败（429 限流属可重试）。"""
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code != 429


def _log_upstream_failure(method: str, provider: str, url: str, status_code: Any,
                          detail: Any, kind: str = "upstream error") -> None:
    """上游失败日志（窗口聚合 + 永久失败处置建议）。

    - 窗口内首条：完整上游 URL/响应体（排障需要）+ `permanent`/`hint` 结构字段；
    - 窗口内后续：只计数（debug），不再刷 WARNING；
    - 窗口滚动：先补一条上一窗口的汇总（`folded=N`），再输出新首条。
    """
    permanent = _is_permanent_upstream_status(status_code)
    try:
        key = _upstream_log_key(provider, url, status_code)
        decision = _upstream_deduper().note(key)
    except Exception:  # noqa: BLE001 - 降噪层故障不得影响上游调用语义
        log.warning(f"Git repo API {method} {url} {kind}: {detail}")
        return
    if not decision.emit_full:
        log.debug(f"Git repo API {method} {url} {kind} (deduped folded={decision.folded} key={key})")
        return
    if decision.folded:
        log.warning(
            f"Git repo API upstream error window summary key={key} folded={decision.folded} "
            f"permanent={permanent} window={_upstream_log_window_seconds():.0f}s "
            f"hint=disable subscription or rebind provider")
    hint = ("disable subscription / rebind provider "
            "(POST /api/repos/{owner}/{repo}/vcs-health/reset clears the breaker)"
            if permanent else "")
    log.warning(f"Git repo API {method} {url} {kind}: {detail} "
                f"| permanent={permanent} dedupe_key={key} folded_in_window=0 hint={hint}")


# Issue #4992：labels 写（`POST /labels` / `PATCH /issues/{n}` 带非空 labels）的 403 归因。
# 上游 APIG 网关对无 labels 写权限的会话直接吐裸 `CH.00000403 apig token has not permission`，
# 与「凭据类型不支持该端点」与「身份无仓库写权限」两类原因混在一句里，agent 无法归因只能盲试。
# 只在 labels 写路径二分原因码；非 labels 403 语义保持 `TOKEN_PERMISSION_INSUFFICIENT`（#4351 契约）。
_LABELS_WRITE_CREDENTIAL_HINTS = ("apig token", "ch.00000403", "token has not permission",
                                  "no permission to use token")  # 凭据/通道类（APIG 网关文案）
# 凭据过期/无效（`token expired` / `invalid token` / `token not exist`）不归入本码：正确处置是
# 刷新凭据而非换凭据类型，故让它回落 `TOKEN_PERMISSION_INSUFFICIENT`（与 401 同口径）。
_LABELS_WRITE_PERMISSION_HINTS = ("permission", "forbidden", "denied", "not allowed",
                                  "not authorized", "insufficient scope", "权限", "无权")  # 上游权限拒绝类
_LABELS_WRITE_ACTION_HINT = (
    "labels 写（创建标签 / 给 Issue 打标签）需要仓库维护者级权限：请仓库维护者在仓库设置中"
    "创建并授权标签后重试；当前身份一次失败即应转人工，重试或更换 token 均无效"
)
_MILESTONE_WRITE_ACTION_HINT = (
    "里程碑写（创建 / 更新里程碑）需要仓库维护者级权限：请仓库维护者在仓库设置中"
    "授予后重试；当前身份一次失败即应转人工，重试或更换 token 均无效"
)

# Issue #6424：labels / milestones 写 403 的结构化升级指引。会话 token（tk_）以服务端
# 机器人凭据访问上游，机器人没有仓库维护者的标签/里程碑写权限；只有用户级凭据以「人」
# 的身份访问时才能落这类写。仅设置 GRAPE_API_TOKEN 而 CLI 仍是 WORKER/ALL 模式不会生效
# ——会话 token 优先，同一个 403 会反复撞（见 auth_caps.USER_SCOPE_MESSAGE 同源结论）。
_WRITE_UPGRADE_PATH = (
    "改用用户级凭据：设置 GRAPE_CLI_MODE=USER 且配置 GRAPE_API_TOKEN（用户级 grape_ API Key，"
    "凭据本人需具备仓库维护者权限），或使用 Web 登录 JWT；会话 token (tk_) 走服务端机器人凭据，"
    "机器人无该写权限。"
)
# 凭据失效类 403 的正确处置是刷新/重新授权，不是换凭据级别，故不附升级指引。
_WRITE_TOKEN_INVALID_HINTS = ("token expired", "token is expired", "expired token",
                              "invalid token", "token not exist", "token invalid")


def _is_labels_write(method: str, url: str, body: Any) -> bool:
    """是否 labels 写路径（单点判据：method + path + body，供 `_vcs_req` 归因）。

    - `POST .../labels`（GitHub/GitCode/GitLab 同形态）→ labels 创建；
    - `PATCH .../issues/{n}` 且 payload 的 `labels` 非空 → Issue 打标签；
    - `PATCH/PUT .../pulls/{n}` 且 payload 的 `labels` 非空 → PR 打标签。
      PR 标签通道按平台二分：GitHub 走 `PATCH /issues/{n}`（`pr_labels_via_issues`），
      GitCode/Gitee/GitLab 直接进 `PATCH /pulls/{n}` body（见 `update_pull`）——两条
      通道都要覆盖，否则这些平台的 PR 标签写 403 仍回落 `TOKEN_PERMISSION_INSUFFICIENT`。
      空 labels 被翻译层丢弃（`apply_rules` 跳过空值），故「body 有非空 labels」等价于
      「本次确实在写 labels」；纯 body/title/state/assignee/milestone_id 的 PATCH 不会被误分类。
    """
    path = str(url or "").split("?", 1)[0].rstrip("/")
    _method = str(method or "").upper()
    if _method == "POST" and path.endswith("/labels"):
        return True
    if _method in ("PATCH", "PUT") and re.search(r"/(issues|pulls)/[^/]+$", path):
        if isinstance(body, dict):
            return bool(body.get("labels"))
    return False


def _labels_write_403_error_code(message: str) -> str:
    """labels 写 403 的原因码二分（未命中任何一类 → 回落既有 `TOKEN_PERMISSION_INSUFFICIENT`）。"""
    text = str(message or "").lower()
    if any(hint in text for hint in _LABELS_WRITE_CREDENTIAL_HINTS):
        return "CREDENTIAL_TYPE_UNSUPPORTED"
    if any(hint in text for hint in _LABELS_WRITE_PERMISSION_HINTS):
        return "REPO_WRITE_PERMISSION_REQUIRED"
    return "TOKEN_PERMISSION_INSUFFICIENT"


_WRITE_403_UPGRADABLE_CODES = frozenset({
    "TOKEN_PERMISSION_INSUFFICIENT",
    "REPO_WRITE_PERMISSION_REQUIRED",
    "CREDENTIAL_TYPE_UNSUPPORTED",
})


def _structured_write_403(exc: HTTPException, capability: str, auth_type: str,
                          action_hint: str) -> HTTPException:
    """Issue #6424：labels / milestones 写 403 → 结构化、可操作的 403。

    只在写端点把上游 403 补齐 `required_permission` / `upgrade_path` / `auth_type`，
    保留原 `code` / `message` / `error_code`。凭据失效类 403（token expired 等）与
    账号安全策略 403 归因不同，原样返回、不附凭据升级指引。
    """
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
            except Exception:  # noqa: BLE001 - 身份解析失败不阻断结构化错误
                pass
            _arch_payload = build_error_payload(
                status_code=e.status_code, text=e.message or str(e), headers=e.headers,
                repo=f"{_o}/{_r}" if _o and _r else _ident,
                provider=provider, layer=FAILURE_LAYER_GIT_REPO_API,
                request_id=getattr(e, "request_id", "") or "",
                reason=_arch_reason)
            _observe_archived(_arch_payload, source="git_repo_api",
                              repo_key=_ident, evidence=url)
            raise HTTPException(status_code=e.status_code, detail=_arch_payload)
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
    """会话作用域三态判定（Issue #4844）：返回 (state, session_repo_key)。

    - `same_repo`：会话 token 的 repo_key 就是目标仓库（既有 `allow_cross_issue` 语义）；
    - `cross_repo`：会话 token 属**另一个**仓库——跨仓写入，必须走受控入口
      （`cross_link` / `source_repo`+`source_issue`）并由服务端核验来源仓身份；
    - `not_applicable`：非会话 token（resolve 侧 fail-open）或缺仓库/作用域上下文，
      不做 scope 断言（与 #4446 一致）。

    判定只用会话 token 的 repo_key，不看请求里的 owner/repo 字面量——否则客户端可自称
    任意来源仓。
    """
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
    """跨单放行的会话作用域核验（兼容入口，Issue #4446/#4844）。

    返回 True（同仓）/ False（跨仓）/ None（不适用）。三态细节见
    `_release_guard_scope_state`；本函数保持旧布尔契约，供既有调用方与源级守卫使用。
    """
    state, _ = _release_guard_scope_state(user, owner, repo, provider)
    if state == _SCOPE_NOT_APPLICABLE:
        return None
    return state == _SCOPE_SAME_REPO


def _issue_int(value):
    """`#N` / `N` / int → int；不可解析返回 None（不编造编号）。"""
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _release_guard_cross_repo(user: dict, *, owner: str, repo: str, provider: str,
                              source_repo: str = "", source_issue: str = "",
                              cross_link: bool = False, task_issue=None) -> dict:
    """跨仓受控入口的服务端判定（Issue #4844）。

    返回上下文字典：
    - `requested`：本次请求是否显式要求跨仓通道（`cross_link` 或 source_repo/source_issue）；
    - `state`：`same_repo` / `cross_repo` / `not_applicable`；
    - `granted`：跨仓授权是否成立（服务端核验通过）；
    - `source_repo_key` / `target_repo_key`：审计与来源回填用的两侧仓库标识；
    - `source_issue`：来源任务 Issue 号——**只**取服务端从会话解析出的任务号（None 表示
      不可确定，此时 `granted` 恒 False、不回传客户端声明值）；客户端声明仅作一致性校验；
    - `reason`：未授权因由（`source_not_declared` / `source_repo_mismatch` /
      `source_issue_mismatch` / `source_issue_unknown`）。

    来源仓身份**只**取会话 token 的 repo_key：客户端声明的 `source_repo` 必须与之一致，
    `source_issue` 必须等于服务端解析出的任务 Issue（可解析时），否则拒绝——「自称别的仓」
    等于无条件旁路。
    """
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
        # 同仓（或非会话 token）：受控入口不参与授权，退化为既有显式覆盖语义。
        ctx["source_issue"] = declared_issue if declared_issue is not None else task_issue_num
        return ctx
    if not ctx["requested"]:
        ctx["reason"] = "source_not_declared"
        return ctx
    if declared_repo and not same_repo_key(to_repo_key(declared_repo, provider), session_repo):
        ctx["reason"] = "source_repo_mismatch"
        return ctx
    if task_issue_num is None:
        # 来源单号**只能**由服务端从会话任务上下文解析得出；服务端无任务号时，
        # 客户端声明的 source_issue 不可作为「已核验来源」（否则任何会话都能自称
        # 跨仓归并留痕）。fail-closed，且不回传声明值供下游回填。
        ctx["reason"] = "source_issue_unknown"
        return ctx
    if declared_issue is not None and declared_issue != task_issue_num:
        ctx["reason"] = "source_issue_mismatch"
        return ctx
    ctx["source_issue"] = task_issue_num
    ctx["granted"] = True
    return ctx


def _cross_repo_source_marker(source_repo_key: str, source_issue) -> str:
    """来源链接内联标记（`owner/repo#N`，Issue #4844 回填用）。"""
    from src.kernel.repo_key import from_repo_key

    _orepo = from_repo_key(str(source_repo_key or ""))
    _num = _issue_int(source_issue)
    if not _orepo or _num is None:
        return ""
    return f"`{_orepo}#{_num}`"


def _with_cross_repo_source(text: str, ctx: dict | None) -> str:
    """把服务端核验过的来源链接追加到正文（幂等：已含同标记则不重复追加）。

    只在**跨仓授权成立**时回填；同仓跨单写入不注入，保持既有行为零变化。
    """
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
    """目标 Issue 是否在目标仓存在（跨单/跨仓放行的存在性核验，一次 GET，不读正文）。

    404 → False（目标单不存在，不放行）；401/403/5xx/网络失败 → 原样抛出，由
    `check_issue_consistency` 按 fail-closed 转成 409「无法核验」。
    """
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
    """Issue #2225：写操作落上游前校验 Issue 号一致性，不一致中止（无线上写入）。

    Issue #4446：`allow_cross_issue=True` 不再是无条件旁路——同仓跨单写入需同时满足
    「本仓会话 scope + 目标 Issue 在本仓存在（探测失败 fail-closed）」，满足才放行并
    落审计；409 detail 带 `reason`/`hint`，并按因由记
    `grape_release_guard_blocked_total{branch}`（15min 突增打 RELEASE_GUARD_ALERT）。

    Issue #4844：会话 token 属**另一个仓库**时（跨仓），`allow_cross_issue` 不再适用——
    必须走受控入口（`cross_link` / `source_repo`+`source_issue`），服务端以会话 token 的
    repo_key 核验来源仓、在目标仓探测目标 Issue 存在性；未授权跨仓返回
    403 `CROSS_REPO_DENIED`（独立错误码），与跨单一致性冲突的 409 `ISSUE_ASSERT_MISMATCH`
    区分。放行后审计落 source/target repo_key。

    Issue #6690：`operation_kind`（结构化操作类型，不带编号）+ `target_ident`（目标编号）
    传给告警指标做 (branch, operation) 分桶去重；拦截日志补 originating task
    （session_key/任务 Issue）与目标号，跨单误写来源可复盘。

    返回值：跨仓授权成立时返回上下文（供调用方回填来源链接），否则 None。
    """
    reason = ""
    ctx = None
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
        # Issue #4393：目标仓在本会话场景 linked_repos 白名单内时，属「场景授权的关联仓写」，
        # 不能被 #4844 的跨仓受控入口判成未授权跨仓（两者是不同授权来源）。
        _linked_grant = False
        if _cross and not _granted and _target_rk:
            try:
                from src.domains.mgmt.routes.repos import (
                    _session_scene_linked_repo_keys as _scene_linked)
                _linked_grant = _target_rk in (_scene_linked(user or {}) or ())
            except Exception as _lg_e:  # noqa: BLE001 - 判定不可用即按未授权处理
                log.debug(f"release guard linked-repo check skipped: {_lg_e}")
        if _linked_grant:
            _granted = True

        # 任务 Issue 不可确定时维持 #2225 fail-open（不因跨仓判定阻断无上下文会话）；
        # 但**显式声明了来源身份却无法核验**（requested 且未 granted，如
        # source_issue_unknown）仍 fail-closed——否则客户端可自报来源单号伪造留痕。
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
                "hint": reason_hint(REASON_CROSS_REPO)})
        if _cross and task_issue and target_issue is not None and not _granted:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "CROSS_REPO_DENIED", "reason": REASON_CROSS_REPO,
                "message": (
                    f"跨仓写入被拒绝：{operation} 目标 Issue #{target_issue} 位于另一个仓库"
                    f"（{_target_rk}），当前会话 token 的仓库作用域为 "
                    f"{ctx.get('source_repo_key') or '-'}。allow_cross_issue 只对本仓会话"
                    f"生效；跨仓归并/转交留痕请走受控入口（同一请求体传 cross_link=true）。"),
                "hint": reason_hint(REASON_CROSS_REPO)})

        _use_gate = bool(allow_cross_issue or (_cross and _granted))
        # issues create 无「目标 Issue 号」维度：跨仓授权只用于来源回填与放开锚点断言，
        # 不走存在性探测闸（否则 target=None 会被判成「缺少目标号」拒绝）。
        if _use_gate and target_issue is not None:
            _scope_ok = None if ctx.get("state") == _SCOPE_NOT_APPLICABLE else (
                ctx.get("state") == _SCOPE_SAME_REPO)
            _probe = None
            if owner and repo:
                _probe = lambda n: _release_guard_issue_exists(  # noqa: E731
                    owner, repo, n, user, provider)
            _allow, _msg, _reason = authorize_cross_issue(
                task_issue=task_issue, target_issue=target_issue, scope_ok=_scope_ok,
                issue_exists=_probe, operation=operation,
                session_key=(user or {}).get("session_key") or "",
                repo_key=_target_rk,
                cross_repo=ctx if _cross else None,
                source_repo_key=ctx.get("source_repo_key") or "",
                target_repo_key=_target_rk)
            if not _allow:
                ok, message, reason = False, _msg, _reason
            else:
                _verdict = check_issue_consistency(
                    task_issue=task_issue, target_issue=target_issue, title=title,
                    body=body, related_issue_nums=related_issue_nums,
                    allow_cross_issue=True, operation=operation, with_reason=True)
                ok, message, reason = _verdict[0], _verdict[1], _verdict[2]
        else:
            _verdict = check_issue_consistency(
                task_issue=task_issue, target_issue=target_issue, title=title,
                body=body, related_issue_nums=related_issue_nums,
                allow_cross_issue=_use_gate, operation=operation, with_reason=True)
            ok, message, reason = _verdict[0], _verdict[1], _verdict[2]
            # Issue #4933：同 worker 关联链（同一 issue_session_id）隐式授权——正常续链
            # 不再被跨单断言误拦，无需逐次手传 allow_cross_issue。仅同仓链内命中才放行，
            # 其余维持 409；不放宽用户跨单写入的安全边界。
            if not ok:
                try:
                    from src.domains.runtime.vcs.release_guard import chain_authorized as _chain_auth
                    from src.kernel.repo_key import to_repo_key as _to_rk
                    _chain_ok = _chain_auth(
                        session_key=(user or {}).get("session_key") or "",
                        task_issue=task_issue, target_issue=target_issue,
                        repo_key=_to_rk(f"{owner}/{repo}", provider) if owner and repo else "")
                except Exception as _ca_e:  # noqa: BLE001 - 探测失败保持 409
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
                    except Exception as _ac_e:  # noqa: BLE001 - 审计失败不阻断放行
                        log.warning(f"release guard chain audit skipped: {_ac_e}")
                    log.info(f"release guard: same-chain write allowed {operation} "
                             f"task=#{task_issue} target=#{target_issue} (Issue #4933)")
                    return
    except HTTPException:
        # Issue #4844：跨仓拒绝（403 CROSS_REPO_DENIED）与跨单冲突（409）必须原样上抛，
        # 不能被下面的「断言自异常 fail-open」吞成放行。
        raise
    except Exception as _e:
        # 断言自身异常 fail-open（不阻断正常交付），但留告警可定位。
        log.warning(f"release guard skipped ({operation}): {_e}")
        return None
    if not ok:
        # Issue #6690：拦截日志补 originating task（session_key/任务 Issue）与目标号——
        # pulls update 等跨单拦截的重试循环靠这行回溯来源会话与 PR 号。
        log.warning(f"release guard blocked {operation}: {message} "
                    f"(session_key={str((user or {}).get('session_key') or '-')}"
                    f" task_issue={task_issue if task_issue else '-'}"
                    f" target_ident={target_ident or target_issue or '-'})")
        try:
            from src.kernel.release_guard_metrics import observe_blocked as _obs
            _obs(reason, operation=operation, operation_kind=operation_kind,
                 target_ident=target_ident or ("" if target_issue is None
                                               else str(target_issue)))
        except Exception as _me:  # noqa: BLE001 - 指标不可用不得改变 409 契约
            log.debug(f"release guard metrics observe skipped: {_me}")
        if reason == "cross_repo":
            # Issue #4844：授权拒绝与跨单一致性冲突必须可区分（403 独立错误码）。
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "CROSS_REPO_DENIED", "message": message,
                "reason": reason, "hint": reason_hint(reason)})
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "ISSUE_ASSERT_MISMATCH", "message": message,
            "reason": reason, "hint": reason_hint(reason)})
    return ctx if (_cross and _granted) else None


# ===================== 仓库信息 / 传输支撑 ==============
@router.get("/{owner}/{repo}", operation_id="gitrepo_repo", summary="Repository info (clone_url/default_branch)", description="Repository metadata from the Git provider: id/name/full_name/default_branch/html_url/clone_url/visibility.")
def get_repo_info(owner: str, repo: str, user: dict = Depends(get_current_user_or_api_key),
                  p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "", None, p), _repo_token(owner, repo, user, p))


# ===================== 分支 / 提交 / 内容 / 标签 / 里程碑 ==============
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


@router.get("/{owner}/{repo}/tree", operation_id="gitrepo_tree", summary="Repository tree (single-level; GitHub recursive)", description="Repository directory tree. Single-level (default) resolves ref existence then proxies git/trees/{sha}; depth=recursive is GitHub-only (GitCode rejects it). ref empty resolves the default branch; nonexistent ref returns 404 (Issue #734).")
def get_repo_tree(owner: str, repo: str, ref: str = Query("", description="分支/引用，空=默认分支"),
                  depth: str = Query("single", description="single(单层，默认)/recursive(递归，仅 GitHub)"),
                  user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    """取仓库目录树。

    - 单层（default）：透传 `git/trees/{ref}`，返回该层 tree+blob 条目（type/name/path/mode/sha）。
    - 递归（depth=recursive）：仅 GitHub 支持（`git/trees/{sha}?recursive=1`）；
      GitCode 平台 recursive 返回破碎树（丢失 blob），故明确拒绝，避免产出残缺数据。
    - ref 空 → 自动解析默认分支。
    - Issue #734/#643：GitCode 上游 `git/trees/{ref}` 对不存在 ref 返回 200 空树，
      故先经 `/commits?sha={ref}` 校验 ref 存在性；不存在 → HTTP 404 + 统一包络
      （与 contents 的 #549 透传语义一致）。完整 sha（40-hex）ref 仍直连零回归。
    """
    depth = (depth or "single").strip().lower()
    ref = (ref or "").strip()

    # GitLab 方言族（含自建实例卡）：上游是 /repository/tree，不是 git/trees/{ref}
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

    # 单层
    if depth != "recursive":
        if not ref:
            ref = _default_ref(p, owner, repo, user)
        # 分支/引用名含 `/`（如 feat/issue-11）裸拼进 git/trees/{ref} 会被 GitCode 当
        # 路径分隔符拆成两段 → 404（grape-skills#95）。先解析为无斜杠的 tree/commit sha
        # 再取树；sha 不含 `/`，彻底免 URL 编码歧义。S89/D65：树家族卡派生——
        # github_api 族（github）无斜杠 ref 保持直连（零回归）。
        if _tree_family(p) == "github_api" and "/" not in ref:
            return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{ref}", None, p),
                            _repo_token(owner, repo, user, p))
        if _tree_family(p) != "github_api" and _FULL_SHA_RE.fullmatch(ref):
            # 完整 tree/commit sha：直连 git/trees/{sha}，不做存在性预校验（sha 非分支名，
            # commits?sha= 对 tree sha 会 404，预校验反成回归）。
            return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{ref}", None, p),
                            _repo_token(owner, repo, user, p))
        _sha = _ref_to_tree_sha(p, owner, repo, ref, user)
        if not _sha:
            # Issue #734：不存在 ref 归一 404（含斜杠/不含斜杠一致），不再返回 200 空树。
            raise HTTPException(status_code=404,
                                detail={"code": 404, "message": f"ref not found: {ref}"})
        ref = _sha
        log.info(f"gitrepo_tree: ref resolved -> tree sha {ref}")
        return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{ref}", None, p),
                        _repo_token(owner, repo, user, p))
    # 递归
    if _tree_family(p) != "github_api":
        raise HTTPException(status_code=400, detail={"code": 400,
            "message": f"该平台（{p}）暂不支持递归树：recursive 返回破碎树（丢失 blob），请用单层或 Git 仓库等效接口"})
    if not ref:
        ref = _default_ref(p, owner, repo, user)
    # GitHub：git/trees/{sha} 需要 tree sha → 先取默认分支最新 commit 的 tree sha
    _tree_sha = _github_tree_sha(owner, repo, ref, user)
    return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/git/trees/{_tree_sha}", {"recursive": "1"}, p),
                    _repo_token(owner, repo, user, p))
def _tree_sha_from_commit(data) -> str:
    """从 commits 列表/单条响应提取 `commit.tree.sha`；取不到返回空串。

    GitCode/Gitee 列表与 GitHub 单条提交的树字段位置一致，统一在此解析，避免
    ref 解析、提交树核对、GitHub 解析各留一份而漂移。
    """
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
    """ref 解析为无斜杠的 tree/commit sha（git-repo-tree-slash-ref-design §3.1）。

    - GitCode：`/commits?sha={ref}`（query 参数形态，urlencode 免斜杠切分）→ commit 的
      `commit.tree.sha`；与 `_github_tree_sha` 同思路。
    - GitHub：复用 `_github_tree_sha`（本函数对 github provider 不额外发请求，直接委托；
      其失败兜底仍返回原 ref，由上游 git/trees 404 兜底）。
    - `token` 已由调用方解析时直接复用（`_commit_tree_sha` 走此入口）；`tree_only`
      为真时只返回 ``commit.tree.sha``，取不到即返回 None，不退回 commit sha。
    - GitCode 解析不到 commit（空列表/坏结构）→ 返回 None，调用方按「ref 不存在 →
      404」归一处理；上游错误（含 404）按 #549 透传。
    """
    if _tree_family(p) == "github_api":
        return _github_tree_sha(owner, repo, ref, user, token=token,
                                tree_only=tree_only)
    try:
        # GitCode: /commits?sha={ref}&per_page=1 → 首条 commit 的 commit.tree.sha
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
    """读取提交的 tree sha（Issue #7171 落树核对用）；不可读返回空串。

    支持按 commit 路径读树的 provider 由模块 `commit_tree_path` 能力位提供路径；
    其余复用 `_ref_to_tree_sha`（按 `tree_only` 只认 tree，不退回 commit sha）。
    取不到 tree 返回空串，由调用方按 ``unverified`` 显式处理，绝不拿空值当一致。
    """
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
    except Exception as e:  # noqa: BLE001 - 树读取失败不阻断合入，按 unverified 处理
        log.warning(f"landed_sha: commit tree lookup failed {owner}/{repo}@{sha[:12]}: {e!r}")
        return ""


def _github_tree_sha(owner: str, repo: str, ref: str, user: dict,
                     token: str = "", tree_only: bool = False) -> str:
    """GitHub：从 ref 解析 tree sha（GET commit 的 commit.tree.sha）。"""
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
    # 兜底：tree sha 直接用 ref（GitHub /git/trees/{ref} 分支名也可，但 sha 更稳）
    return ref


def _commit_relation(p: str, owner: str, repo: str, landed_sha: str, head_sha: str,
                     token: str) -> str:
    """landed/head 的提交图关系（落树核对用）。

    优先用 compare 的 ``ahead_by``/``behind_by``/``status``（GitHub 提供）：head 领先
    landed 说明 landed 是 head 的祖先（更旧快照），landed 领先 head 说明 landed 已含
    head 的提交。GitCode 的 compare 只给 ``merge_base_commit``，据此派生：merge base
    等于 landed 说明 landed 是 head 祖先，等于 head 说明 head 是 landed 祖先，否则
    分叉。关系无法判定返回空串，调用方按 ``unverified`` 处理。
    """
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
    except Exception as e:  # noqa: BLE001 - 关系不可判定按 unverified 处理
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
    """contents 路径归一（Issue #3311）：压掉前导/重复/尾随斜杠与 `.` 段。

    结尾斜杠只影响「首查形态」（调用方写法保留，见 get_file_content），此处产出用于
    重试变体与存在性探测的规范形态；文件路径与 `..` 段不在归一范围（语义交上游判定）。
    """
    return "/".join(s for s in (path or "").strip().split("/") if s not in ("", "."))


def _contents_get(p: str, owner: str, repo: str, path: str, ref: str, token: str):
    """contents 单次列举/取文（path 为规范形态，结尾斜杠由调用方显式拼）。"""
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + path, {"ref": ref}, p), token)


def _is_empty_listing(data) -> bool:
    """contents 的「空目录列举」形态：空数组（单文件对象/非空数组均不是）。"""
    return isinstance(data, list) and not data


_CONTENTS_NOTE_HEADER = "X-Grape-Contents-Note"


def _contents_note(path: str, exists: bool | None) -> str:
    """空结果提示头（HTTP 头值须 latin-1 安全 → 路径 percent-encode）。"""
    _hp = urllib.parse.quote(path, safe="/")
    if exists:
        return (f"empty-directory: {_hp} exists on the ref but its listing is empty; "
                "Git trees normally keep no empty directory - check the ref/path")
    return (f"listing-empty: {_hp} returned no entries for both path forms and the "
            "existence probe could not complete (upstream error) - result undetermined")


def _validate_contents_ref(p: str, owner: str, repo: str, ref: str, user: dict) -> str:
    """Issue #3518：contents ref 存在性预校验（与 tree #734 语义对齐）。

    - 空 ref：保持默认分支行为不变，直接返回。
    - 完整 40-hex SHA：直连零回归（不做提交解析，避免 tree sha 误判）。
    - 其余 ref（branch/tag）：复用 `_ref_to_tree_sha` 经 `commits?sha={ref}` 校验；
      解析不到 → 404 统一包络 `ref not found: <ref>`（PR 编号等非法 ref 不再静默
      返回其他分支内容）。
    """
    ref = (ref or "").strip()
    if not ref or _FULL_SHA_RE.fullmatch(ref):
        return ref, None
    _sha = _ref_to_tree_sha(p, owner, repo, ref, user)
    if not _sha:
        raise HTTPException(status_code=404, detail=_vcs_404_detail(
            404, f"ref not found: {ref}", owner, repo, ref))
    return ref, _sha  # path 由调用方在包络外补（见 _contents_resolve_or_404 的 raise 处）


_CONTENTS_REF_NOT_FOUND = "ref_not_found"
_CONTENTS_PATH_NOT_IN_REF = "path_not_in_ref"
_CONTENTS_TYPE_MISMATCH = "type_mismatch"


def _default_ref_lookup(p: str, owner: str, repo: str, user: dict) -> str | None:
    """解析默认分支；解析失败返回 None（Issue #3317 QA 复审：不让猜测的 main 冒充事实）。

    S89/D65 树家族卡派生——github_api 族读仓库详情 default_branch，v5 系用 branches[0]。
    与 `_default_ref` 的唯一差别是失败语义：tree/产物清理等既有调用方需要「总能拿到一个
    分支名」的历史行为，故保留 `_default_ref` 的 main 兜底；contents 归因必须区分
    「默认分支已解析」与「解析失败」（失败 = 归因不可判定 → 透传），因此用本函数。
    """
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
    """解析默认分支（ref 空时）；解析失败兜底 "main"（历史语义，tree/产物清理沿用）。

    ⚠️ contents 归因（Issue #3317）不要用本函数：兜底 "main" 会在**另一个分支**上做归因，
    归因必须能区分「默认分支已解析」与「解析失败」→ 用 `_default_ref_lookup`。

    实现恢复 weekly-13 基线语义（qa-round-9 pyflakes 预跑抓出残体引用未定义名）：
    github_api/hooks 族读仓库详情 default_branch；v5 系用 branches[0]；
    hooks 族详情缺失兜 "main"（GitLab tree/files 不接受 ref=HEAD，Issue #3580）。
    """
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
    """contents 组 404 统一包络：code 保持 int 404（契约不变）+ error_code 成因字符串。"""
    raise HTTPException(status_code=404, detail=_vcs_404_detail(
        404, message, owner, repo, ref, path, error_code=error_code))


def _contents_ref_probe(p: str, owner: str, repo: str, ref: str,
                        user: dict) -> tuple[str, str | None]:
    """一次解析 ref：存在性 + 根 tree sha（Issue #3317 QA 复审：commits 探测只打一次）。

    返回 (state, root_tree_sha)：
    - ``("exists", sha)``  ref 可解析（sha = 该 ref 最新 commit 的 tree sha；结构异常时 None）
    - ``("missing", None)`` 上游确认 ref 不存在（404 / 空列表）
    - ``("unknown", None)`` 探测失败（上游 5xx / 传输异常 / 结构异常）→ 归因不可判定
    """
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
    """单层 tree 条目；None = 探测失败（上游错误/结构异常），调用方按 unknown 透传。"""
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
    """在 ref 的树里定位 path（Issue #3317 QA 复审：四态可判定，探测失败不冒充不存在）。

    返回 ``(state, sha, blocked_at)``：
    - ``("tree", sha, "")``     末段是目录（sha 为其 tree sha）
    - ``("blob", sha, "")``     末段是文件（含 submodule ``commit`` 条目）
    - ``("blocked", None, seg)`` 中途某段是文件（继续下钻 = 文件当目录，与末段文件同因）
    - ``("absent", None, "")``  逐层树均正常，某段无匹配（**确认**不存在）
    - ``("unknown", None, "")`` 上游错误/结构异常 → 归因不可判定，调用方透传

    逐段单层下钻（避免 GitCode recursive 丢 blob 的破碎树）。
    """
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
    """用单层 tree 条目合成 contents 目录列表（#9768：上游 200 [] 丢条目时补齐）。

    条目形状对齐 contents 契约（type=dir/file + name/path/sha，path 为仓库相对路径）；
    目录为空或探测失败 → None（调用方原样返回上游空数组）。
    """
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
    """#9768 空数组形态收敛：上游「不带尾斜杠 → 200 []」（条目丢失）时按 tree 补齐。

    仅当响应恰为空数组时触发（正常 200 非空列举零额外调用）：
    - tree 确认该 path 是目录且有条目 → 返回条目列表（列举不再丢条目，带/不带尾斜杠一致）
    - tree 确认 path 不存在 / 中途被文件挡住 → 404 path_not_in_ref / type_mismatch（可判定）
    - 探测不可判定、空目录、末段是文件 → 原样返回上游空数组（透传零破坏）
    """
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
    # Issue #3311：先按带斜杠形态重试一次（原生 contents 条目最完整），拿到非空即返回；
    # 仍空/失败再走 tree 合成（#9768 语义），两路互为兜底。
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
    """归因不可判定 → 构造原样透传异常（上游状态码/message 不变，仅增量回带 ref/path）。

    与归因分支的差别只在「不写 error_code」：成因不可判定时不臆造成因，但请求入参
    照 Spec AC 回带（调用方仍能定位到自己请求的 ref/path），message 保持上游原文。
    统一由调用方 `raise _contents_passthrough(...)` 抛出，便于类型收窄（ref 已确定非空）。
    """
    detail = dict(upstream.detail) if isinstance(upstream.detail, dict) else {
        "message": str(upstream.detail)}
    detail.setdefault("code", upstream.status_code)
    detail.update({"owner": owner, "repo": repo, "ref": ref, "path": path})
    return HTTPException(status_code=upstream.status_code, detail=detail)


def _contents_fetch(p: str, owner: str, repo: str, path: str, ref: str, user: dict):
    # QA round-7 F2（A14）：GitLab 方言族没有 /contents 端点（PATH_MAP 只映射 /pulls、
    # rewrite_path 只覆盖评论/MR files）——钩子族必须走 base 同款分支：
    # 先按文件取（/repository/files），404 回落目录列表（/repository/tree）。
    # v5 系（gitcode/gitee/github）无钩子，走原 /contents 通道不变。
    _hooks, _api_base = _repo_path_hooks(p)
    if _hooks is not None:
        if not (ref or "").strip():
            ref = _default_ref(p, owner, repo, user)  # GitLab 不接受 ref=HEAD
        _token = _repo_token(owner, repo, user, p)
        try:
            data = _vcs_req(p, "GET", getattr(_hooks, "file_url")(_api_base, owner, repo, path or "", ref), _token)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            return _hooks_paged(_hooks, getattr(_hooks, "dir_url"), p, _token,
                                _api_base, owner, repo, path or "", ref)
        # 文件取到但可能是目录句柄：normalize_file 归一（base 同口径）
        _norm = getattr(_hooks, "normalize_file", None)
        return _norm(data, path or "") if callable(_norm) else data
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + (path or ""), {"ref": ref}, p),
                    _repo_token(owner, repo, user, p))


def _contents_resolve_or_404(p: str, owner: str, repo: str, path: str, ref: str, user: dict):
    """contents 读取：404 按成因归因；200 空数组按 #9768 补齐；正常路径零额外调用。

    - ref 不存在 → 404 error_code=ref_not_found
    - path 不在该 ref 下 → 404 error_code=path_not_in_ref
    - 类型不符（文件带尾斜杠 / 文件当目录继续下钻）→ 404 error_code=type_mismatch（同因同码）
    - 目录列举尾斜杠：path 为目录时去尾斜杠重试，使「带/不带尾斜杠 × 带/不带 ref」四组合一致
    - 归因不可判定（默认分支解析失败 / 探测异常 / 目录存在但上游列举不可用）→ 原样透传上游 404
      （透传也回带 ref/path，仅不给 error_code）
    """
    req_ref = (ref or "").strip()
    req_path = path or ""
    norm_path = req_path.strip("/")
    # Issue #3517：显式 ref 先做存在性预校验（分支/tag/SHA；PR 编号等非法 ref → 404 ref not found）。
    # 预校验内部经 commits 解析 → 已确认 ref 存在；探测失败（异常向上抛）时按归因不可判定
    # 透传上游 404（不放大为 500）。
    _probe_state: tuple[str, str | None] = ("unknown", None)
    if req_ref:
        try:
            _req_ref_v, _probe_sha = _validate_contents_ref(p, owner, repo, req_ref, user)
            _probe_state = ("exists", _probe_sha)
        except HTTPException as e:
            if e.status_code == 404:
                # ref 不存在：404 ref not found（预校验语义）；包络补 ref/path 回带
                # （#3094/#2253；#4455：上游 commits 404 透传形态缺 ref → 回带补全，
                #  与本地构造包络一致，「ref 不存在」与「path 不存在」报文可区分）
                if isinstance(e.detail, dict):
                    e.detail.setdefault("ref", req_ref)
                    e.detail.setdefault("path", req_path)
                raise
            if e.status_code == 403:
                raise  # 权限拒绝：透传真实 403（#3094 口径，不许误归因为 path/ref）
            # 探测上游 5xx/传输异常（#3317 归因口径）：归因不可判定 → unknown → 透传
            log.warning(f"gitrepo_contents: ref precheck HTTP {e.status_code} for ref={req_ref}")
        except Exception as e:
            # 探测上游异常（UpstreamAPIError 等，Issue #3317 归因口径）：归因不可判定，
            # 保持 ("unknown", None) → 后续归因走透传，不放大为 500
            log.warning(f"gitrepo_contents: ref precheck failed for ref={req_ref}: {e}")
    try:
        data = _contents_fetch(p, owner, repo, path, ref, user)
    except HTTPException as e:
        if e.status_code != 404:
            raise
        upstream = e
    else:
        return _contents_fill_empty_listing(p, owner, repo, norm_path, ref, user, data)

    # 默认分支解析失败 → ref 名未知，任何归因都建立在猜测之上 → 透传（QA 复审 P1）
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
        # 目录：尾斜杠形态去斜杠重试（#9768/#3317 四组合归一），仍 404 → 上游列举不可用 → 透传
        if norm_path != req_path:
            try:
                retry = _contents_fetch(p, owner, repo, norm_path, ref, user)
            except HTTPException:
                # 重试失败（含非 404 上游故障）不改写 404 语义，按不可判定透传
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
    """取仓库根目录条目列表（空 path → GitCode contents 返回根目录数组）。"""
    return _contents_resolve_or_404(p, owner, repo, "", ref, user)


@router.get("/{owner}/{repo}/contents/{path:path}", operation_id="gitrepo_contents", summary="Repository contents: dir listing or file content (base64)", description="Repository contents via the Git provider: empty/root or directory returns an entry list; a file returns base64 content. On upstream 404 the response keeps HTTP 404 and detail.code=404 but adds detail.error_code distinguishing ref_not_found / path_not_in_ref / type_mismatch, echoing the effective ref and requested path; indeterminate causes pass the upstream 404 through unchanged (Issue #3317). Directory listing behaves the same with or without a trailing slash, and an empty upstream array is re-resolved via the single-level tree so entries are never silently dropped (Issue #9768).")
def get_file_content(owner: str, repo: str, path: str = "", ref: str = Query("", description="分支/tag/commit SHA；空=默认分支"), response: Response = None,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _data = _contents_resolve_or_404(p, owner, repo, path, ref, user)
    # Issue #3311：空结果显式判读——存在但空目录挂 note 头；探测不可用维持 []（fail-open）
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
                _exists = None  # note 探测 fail-open（#3311）：失败不影响主响应
            response.headers[_CONTENTS_NOTE_HEADER] = _contents_note(_np, _exists)
    return _data


@router.get("/{owner}/{repo}/labels", operation_id="gitrepo_labels_list", summary="List labels", description="Lists repository labels.")
def list_labels(owner: str, repo: str, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/labels", None, p), _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/labels", operation_id="gitrepo_labels_create", summary="Create label", description="Creates a repository label (name required, color optional).", openapi_extra=_write_idempotency_contract())
def create_label(owner: str, repo: str, body: LabelCreateBody, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    # 色值形态按 provider 契约开关派生（无平台枚举）：
    # - LABEL_COLOR_PREFIX_HASH=True（gitcode）→ 必须带 # 前缀（无 # 上游 400
    #   "Color must be a valid color code"）；
    # - 缺省（github 基线）→ 不带 #（带 # 返回 422）。
    _capability_guard(owner, repo, user, p, CAP_LABELS_WRITE)
    _color = (body.color or "").strip().lstrip("#")
    if _pflag(p, "LABEL_COLOR_PREFIX_HASH"):
        _color = f"#{_color}"
    try:
        return _vcs_req(p, "POST", _vcs_url(owner, repo, "/labels", None, p), _repo_token(owner, repo, user, p),
                        {"name": body.name, "color": _color})
    except HTTPException as e:
        raise _structured_write_403(e, CAP_LABELS_WRITE, auth_type_of(user), _LABELS_WRITE_ACTION_HINT)


# ===================== Milestones ==============
# Issue #684：上游返回 state=active/opened，过滤合法值为 open/closed/all →
# 返回字段归一化为 open/closed（口径与过滤值对齐；active→open 映射见端点描述/文档）
_MILESTONE_STATE_MAP = {"active": "open", "opened": "open", "closed": "closed"}


def _milestone_id_from_url(url):
    """Issue #1005：GitCode 里程碑列表不返回 id，仅 url 尾部含真实 id（…/milestones/3）。"""
    if not isinstance(url, str):
        return None
    m = _re.search(r"/milestones/(\d+)(?:[/?#]|$)", url)
    return int(m.group(1)) if m else None


def _normalize_milestone_states(data):
    """milestone(s) 返回条目归一化：state active/opened→open，并从 url 尾部补 id。

    Issue #1005：上游里程碑对象只有 number（如 850012），真实 id 仅在 url 尾部
    （…/milestones/3）。补 id 后 `milestone_id` 可优先传 id，同时保留 number 兼容。
    """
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


# Issue #900：per_page 上限（超出钳制到该值而非 422，与 Spec「大 per_page 不被 422」对齐）
_MILESTONES_MAX_PER_PAGE = 100

# Issue #1005：里程碑全量扫描翻页上限（fetch 解析路径 21 页 / exists 校验路径 10 页）
_MILESTONE_FETCH_MAX_PAGES = 21
_MILESTONE_SCAN_MAX_PAGES = 10


def _fetch_gitcode_milestones(owner: str, repo: str, user: dict, p: str, want=None,
                              want_id: bool = False):
    """Issue #1005：分页取里程碑（milestone_id 解析 / #2996 回填与读回）。

    ``want`` 给定时一旦本页出现匹配项就停止翻页，把常见情形的上游往返从
    「整表 6~10 次」降到 1~2 次（Issue #1076 复审的延迟尖峰）。匹配口径由
    ``want_id`` 显式选择，两处调用方语义不同，不做隐式合并：

    - ``want_id=True``（#1005 issues update 解析路径）：id 优先、number 兜底，
      与 `_resolve_gitcode_milestone` 同口径——该路径的入参是 `milestone_id`
      （默认取上游 `id`，小整数），只比 number 会永不命中并扫满全量页。
    - ``want_id=False``（#2996 回填/读回路径，默认）：只比 number——该路径入参
      是 URL 里的 `number`，id 回退会把 id==number 碰撞的无关里程碑提前带回，
      因此 #2996 的 seam 明确收敛为 number-only（代价：仅当目标不在首屏时需要
      多翻页，但该路径本就以「精确定位」为先）。

    未命中时仍按空页/重复页扫到底，保证「不存在」判定不被短页欺骗。
    """
    items = []
    prev_page = None
    for page in range(1, _MILESTONE_FETCH_MAX_PAGES + 1):
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/milestones",
                                           {"state": "all", "per_page": _MILESTONES_MAX_PER_PAGE,
                                            "page": page}, p),
                        _repo_token(owner, repo, user, p))
        # 上游可能静默钳制 per_page，不能用「本页不足 per_page」判断末页（Issue #1076 审查）。
        if not isinstance(data, list) or not data:
            break
        if data == prev_page:
            # 上游忽略 page 参数时返回同一页，继续翻页无意义。
            break
        prev_page = data
        items.extend(_normalize_milestone_states(data))
        if want is not None and (
                _milestone_by_number(items, want) is not None
                or (want_id and _milestone_by_id(items, want) is not None)):
            break
    return items
def _resolve_gitcode_milestone(milestones, milestone_id):
    """Issue #1005：milestone_id 取值口径 id 优先、number 兼容。"""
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
    """Issue #1005：issues get/update 回显的 milestone 同样补 id（供 QA 断言）。"""
    if isinstance(resp, dict) and isinstance(resp.get("milestone"), dict):
        out = dict(resp)
        out["milestone"] = _normalize_milestone_states(resp["milestone"])
        return out
    return resp


def _gitcode_milestone_number_exists(owner: str, repo: str, number: int,
                                     user: dict, p: str) -> tuple[bool, list[int]]:
    """返回 (number 是否存在, 已扫描到的 number 列表)。上游故障由 _vcs_req 抛 5xx。"""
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
            # 上游忽略 page 参数时返回同一页，继续翻页无意义。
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
        # Issue #1076 审查：上游可能静默钳制 per_page，不能用「本页不足 per_page」判断末页
        # （否则后续页的有效 number 会被误判不存在 → 422）；只以空页/non-list 为终止条件。
    return found, numbers

# 纯日期形态 YYYY-MM-DD（v5 只认日期 / GitHub 只认 datetime 的分界判据）
_DATE_ONLY_RE = _re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _same_milestone_number(a, b) -> bool:
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


def _milestone_id_needs_canonicalization(item) -> bool:
    """Issue #2908：create 响应 id 缺失或等于 number（GitCode 内部 id 漂移）时需回查 list。"""
    if not isinstance(item, dict):
        return False
    _id = item.get("id")
    _number = item.get("number")
    if _id is None:
        return True
    return _number is not None and _same_milestone_number(_id, _number)


def _canonicalize_created_milestone(owner: str, repo: str, data, user: dict, p: str):
    """Issue #2908：create 的 id/number 与 list 对齐（上游 list 的 id 优先）。

    GitCode POST 响应的 id 可能是里程碑 number 而非上游 id，直接透传会让
    create/list 对同一里程碑返回不同 id（如 create=1130213、list=5）。此处按
    number 回查 milestones list 取上游 id；回查失败仅告警并回退 POST 响应（不影响
    创建结果本身）。
    """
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


# Issue #900：per_page 上限（超出钳制到该值而非 422，与 Spec「大 per_page 不被 422」对齐）


_DATE_HEAD_RE = _re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ](.+))?$")


def _milestone_due_on_invalid(provider: str, due: str) -> HTTPException:
    """Issue #2996：due_on 非法格式的本地 400（替代 due[:10] 原样透传后上游泛化报错）。"""
    return HTTPException(status_code=400, detail={
        "code": 400,
        "message": (f"'{provider}' 里程碑 due_on 格式非法：{due!r}。仅支持 'YYYY-MM-DD' "
                    f"或 ISO8601 日期时间（如 \"2026-11-30\" / "
                    f"\"2026-11-30T00:00:00Z\"，GitCode 取日期部分归一、不做时区换算）；不接受 "
                    f"\"2026/11/30\" 等非 ISO 分隔格式或非法日历日期。")})


def _validate_milestone_due_on(provider: str, due: str) -> str:
    """校验 due_on 并返回 YYYY-MM-DD 日期部分；非法格式/非法日期 → 400。"""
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
    """Issue #2996：按 number 精确定位里程碑（number-only，不做 id 回退）。

    回填/读回的入参是路径 `number`；上游 id 与 number 可能碰撞，id 回退会命中
    无关里程碑。#2996 的读回路径按本函数口径早停（`want_id=False`），#1005 的
    milestone_id 解析路径另有 id 优先口径（见 `_milestone_by_id`）。
    """
    target = str(number)
    for m in milestones:
        if not isinstance(m, dict) or m.get("number") is None:
            continue
        if str(m.get("number")) == target:
            return m
    return None


def _milestone_due_day(value) -> str:
    """due_on 日期口径比较（上游可能回显 datetime，只比 YYYY-MM-DD）。"""
    s = str(value or "").strip()
    return s[:10] if len(s) >= 10 else s


def _milestone_by_id(milestones, milestone_id):
    """Issue #1005：按 id 定位里程碑（id 优先口径，供 issues update 解析早停）。

    `_resolve_gitcode_milestone` 先比 id 再兜底 number；早停若只比 number，
    调用方传小整数 id（如 #1005 的 `milestone_id=3`）时永不命中，扫描退化到
    全量页（#1076 复审的延迟尖峰回潮）。
    """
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


def _verify_milestone_due_on(owner: str, repo: str, user: dict, p: str,
                             resp, target_due: str, *, number=None):
    """Issue #2996：里程碑写后读回校验 due_on 是否落库。

    - 回读到目标里程碑 → 以回读值为准合并进响应；due_on 与请求日期不一致
      （含上游静默忽略成 null）→ 422 显式报错，不再假成功；
    - 回读 GET 异常（上游不可用/超时）→ 502 显式报错：写请求可能已成功，按
      「结果未知」处理，不回滚也不降级为写入响应（与 #640/#1005 写后守卫的
      502 语义一致，由幂等键重放收口）；
    - 回读成功但未命中该里程碑（已删除/不可见/分页截断）→ 保留写入响应并留
      warning 痕迹；回读列表非列表、或无 number（测试桩、上游方言差异）→ 保留
      写入响应。
    """
    if (not target_due or not isinstance(resp, dict) or "error" in resp
            or not _pflag(p, "MILESTONE_VERIFY_READBACK")):
        return resp
    # 族②融合（#3281 口径）：仅 v5 系（GitCode/Gitee，响应不回显 due_on 的实证平台）
    # 才回读校验；GitHub 响应恒回显 → 缺失时保留写入响应 + warning（不放大为 422/502）
    if not _pflag(p, "MILESTONE_DUE_ON_REQUIRED"):
        if not resp.get("due_on"):
            log.warning(f"milestone due_on 回显缺失（{p}）且非回读校验平台：保留写入响应")
        return resp
    # 族②融合（#3281）：写响应自身已回显 due_on 且与请求一致 → 直接通过，零额外回读
    if resp.get("due_on") and _milestone_due_day(resp.get("due_on")) == _milestone_due_day(target_due):
        return resp
    num = number if number is not None else resp.get("number")
    if num is None:
        return resp
    items = _milestone_readback(owner, repo, user, p, num,
                               purpose="milestone due_on 回读校验失败")
    found = _locate_milestone(items, num)
    if found is None:
        log.warning(f"milestone due_on 回读未命中 #{num}（{p} {owner}/{repo}，"
                    f"请求 due_on={target_due!r}）：保留写入响应")
        return resp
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
    """Issue #2996：读回里程碑列表（回填/写后校验共用）。

    读回失败一律 502 显式报错，不回滚也不降级为写入响应（与 #640/#1005 写后
    守卫的 502 语义一致，由幂等键重放收口）：`_vcs_req` 已把连接异常/超时归一
    为 502 HTTPException 并原样透传；此处兜底其它未预期异常。写后校验路径下写
    请求可能已成功（结果未知），写前回填路径下写尚未发生——502 文案只说明上游
    不可用，不假定写已落地。
    """
    # 族②融合（#3281+#2996）：优先单体 GET /milestones/{number}（省调用，三平台均有该端点）；
    # 单体 404 / 空对象 / 无 number-id 形态 → 回落 list 扫描。两路都失败才 502。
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
        # 404 → 回落 list 扫描
    except Exception as _e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": f"{purpose}（#{number}，上游不可用）：{_e}"})
    try:
        return _fetch_gitcode_milestones(owner, repo, user, p, want=number)
    except HTTPException:
        raise
    except Exception as _e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": f"{purpose}（#{number}，上游不可用）：{_e}"})


def _locate_milestone(items, number):
    """Issue #2996：仅按 number 精确定位（number-only 早停，不回退 id）。

    回填/读回的入参是路径 `number`，故只按 number 比对；上游 id 与 number 可能
    碰撞，走 #1005 的 id 优先解析会命中别的里程碑并把其 title/due_on 回填进目标。
    #1005 的 `milestone_id` 解析路径不经过本函数（见 `_resolve_gitcode_milestone`），
    两处口径各自显式声明，不共用。
    """
    return _milestone_by_number(items, number)

def _milestone_due_on(provider: str, due_on: str, *, required: bool = False) -> str:
    """milestones due_on 方言归一（provider 契约开关派生，无平台枚举）。

    - `MILESTONE_DUE_ON_REQUIRED=True`（gitcode/gitee）且缺失/空 → 本地 400 可读
      文案（零上游外呼；不静默补缺省——假日期会污染逾期/排序口径）；
    - `MILESTONE_DUE_DATE_ONLY=True`（gitcode）→ 截为 YYYY-MM-DD（ISO 时间戳 400）；
    - `MILESTONE_DUE_TIME_ONLY=True`（github）→ 纯日期补 T00:00:00Z（纯日期 422）；
    - 全缺省 → 校验后原样透传（通用契约）。
    - Issue #2996：非空值先做 ISO8601 + 日历日期校验，非法输入（如 2026/11/30）
      本地 400 明确报错，不再 due[:10] 截断后原样透传。
    """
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
    """Issue #2082（#2082 移植）：milestones 出参契约（openapi_extra 合并进默认 200）。

    默认信封 {milestones,total,page,per_page,has_more}（D3 决策：信封为默认）；
    `shape=array` 兼容期保留顶层数组（与 tree shape 同先例）→ 契约声明 oneOf(array, object)。
    """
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
    """Issue #2082（#2082 移植）：milestones 服务端分页（终结透传 provider 默认导致的静默截断）。

    - 上游逐页拉全量（每页 per_page=100 夹取，短页终止，安全上限 20 页）
    - total/has_more 基于全量过滤集合 → 不再静默截断
    - per_page=0 → 显式全量（逃生口）；超 100 夹取 100（不 400，防流水线中断）
    - shape=array → 顶层数组全量（#1804 兼容期，`jq '.[]'` 零回归）
    - arch11 适配：保留 title 过滤（服务端在信封切页前应用）
    """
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
            # 上游非 list（空体/异常形态）→ 视为空集合终止（与 labels #1837 同归一思路）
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
        # 兼容期（D3）：顶层数组=全量（旧 `jq '.[]'` 调用方零回归，且不再被 provider 默认静默截断）
        return items
    total = len(items)
    if per_page <= 0:
        return {"milestones": items, "total": total, "page": 1, "per_page": 0, "has_more": False}
    window = items[(page - 1) * per_page: page * per_page]
    has_more = (page - 1) * per_page + len(window) < total
    return {"milestones": window, "total": total, "page": page, "per_page": per_page,
            "has_more": has_more}


@router.post("/{owner}/{repo}/milestones", operation_id="gitrepo_milestones_create", summary="Create milestone", description="Creates a repository milestone (title required; due_on is REQUIRED on GitCode/Gitee and optional on GitHub; due_on accepts YYYY-MM-DD or ISO8601 datetime — non-ISO input rejected locally with a readable 400). Provider passthrough, returns the created milestone with id; returned `state` is normalized to open/closed (active→open).", openapi_extra=_write_idempotency_contract())
def create_milestone(owner: str, repo: str, body: MilestoneCreateBody,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #632：字段语义一致 → 直调透传；due_on 走 provider 契约开关归一
    #（必填拦截/格式校验/日期化/datetime 化，见 _milestone_due_on）。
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
    # Issue #3281（含 #3283）：GitCode/Gitee 上游 POST 响应不回显 due_on（恒 null，
    # 落库实为成功）——返回前回读补真实 due_on，与 list/detail 口径一致。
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
                        # 回读成功但 due_on 仍空 = 上游 200 静默忽略（写失败）→ 422（#2996）
                        raise HTTPException(status_code=422, detail={
                            "code": 422,
                            "message": (f"里程碑 #{_num} 的 due_on 未落库：请求 {due_on!r}，"
                                        f"回读 {created.get('due_on')!r}。上游返回成功但未持久化"
                                        f"（静默忽略）；已显式报错，避免误以为排期已生效。")})
                else:
                    # 回读未命中该里程碑（分页截断/不可见）：保留写入响应 + warning（#2996）
                    log.warning(f"milestone due_on 回读未命中 #{_num}（{p} {owner}/{repo}）：保留写入响应")
            except HTTPException as e:
                if e.status_code == 502:
                    # create 回读上游故障（#3281 族②终裁）：写已成功，不吞成功也不引导重试
                    #（create 无幂等防护，502 会诱发重复建里程碑）→ 降级保留原响应
                    log.warning(f"gitrepo_milestones: create due_on readback unavailable "
                                f"for {owner}/{repo} milestone #{_num}: {e.detail}")
                else:
                    raise
            except Exception as e:
                log.warning(f"gitrepo_milestones: create due_on readback failed "
                            f"for {owner}/{repo} milestone {_num}: {e}")
    # Issue #2908：create 的 id 与 list 对齐（消除内部 id 漂移；number 不变）。
    if _pflag(p, "MILESTONE_CREATE_RESOLVE_ID"):
        return _canonicalize_created_milestone(owner, repo, data, user, p)
    return _normalize_milestone_states(data)


@router.patch("/{owner}/{repo}/milestones/{number}", operation_id="gitrepo_milestones_update", summary="Update milestone", description="Updates a repository milestone by number (title/description/due_on/state; empty fields are not passed through). Partial updates are supported: on upstreams whose PATCH requires non-empty title AND due_on (GitCode only — live-fire evidence; Gitee/GitHub do not declare that constraint), missing fields are automatically backfilled from a read-back of the current milestone, so passing only due_on (or any subset of fields) no longer triggers upstream 400 'title must not be empty' / 'due_on must not be empty'. due_on accepts 'YYYY-MM-DD' or an ISO8601 datetime (GitCode normalizes to the date part as supplied, no timezone conversion; GitHub keeps the datetime); non-ISO input and invalid calendar dates are rejected locally with a readable 400. After writing, on providers with read-back verification declared from live evidence (GitCode/GitHub) the milestone is read back to confirm due_on was persisted (upstream silent-ignore → 422; read-back upstream failure → 502, the write may have succeeded) and the response returns the persisted due_on; `state` is normalized to open/closed (active→open).", openapi_extra=_write_idempotency_contract())
def update_milestone(owner: str, repo: str, number: int, body: MilestoneUpdateBody,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_MILESTONES_WRITE)
    due_on = _milestone_due_on(p, body.due_on)
    payload = {k: v for k, v in
               {"title": body.title, "description": body.description,
                "due_on": due_on, "state": body.state}.items() if v != ""}
    # Issue #2996/#3281：GitCode PATCH 为全量语义（缺 title/due_on → 400 "must not be
    # empty"）。PATCH 前先读回当前里程碑，把缺失必填字段用现值补齐（支持部分更新）。
    if payload and _pflag(p, "MILESTONE_UPDATE_FULL_REQUIRED") and (
            "title" not in payload or "due_on" not in payload):
        items = _milestone_readback(owner, repo, user, p, number,
                                    purpose=f"{p} PATCH 必填字段回填失败（update_milestone）")
        current = _locate_milestone(items, number) if items else None
        if current is None:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": (f"更新里程碑 #{number} 需回填 title/due_on，但读回未找到该里程碑"
                            f"（已删除或当前身份不可见）；无法补齐上游 PATCH 必填字段。")})
        if "title" not in payload:
            _title = str(current.get("title") or "").strip()
            if not _title:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": (f"更新里程碑 #{number} 需回填 title，但读回 title 为空"
                                f"（上游数据异常）；无法补齐上游 PATCH 必填字段。")})
            payload["title"] = _title
        if "due_on" not in payload:
            _cur_due = str(current.get("due_on") or "").strip()
            if _cur_due:
                payload["due_on"] = _cur_due
            else:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": (f"更新里程碑 #{number} 需回填 due_on，但读回 due_on 为空"
                                f"（该里程碑从未设置截止日）；请显式传 due_on。")})
    try:
        data = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/milestones/{number}", None, p),
                        _repo_token(owner, repo, user, p), payload)
    except HTTPException as e:
        # PR #3462 审查 CS1-11：update 与 create 同口径，上游 403 补齐
        # required_permission / upgrade_path / auth_type（凭据失效类原样返回）。
        raise _structured_write_403(e, CAP_MILESTONES_WRITE, auth_type_of(user),
                                    _MILESTONE_WRITE_ACTION_HINT)
    # Issue #2996：写后读回校验 due_on 落库（GitCode/GitHub 实证开关；v5 响应不回显），
    # 响应回显落库值；上游静默忽略 → 422；回读上游故障 → 502（update 有幂等键可重放）。
    data = _verify_milestone_due_on(owner, repo, user, p, data, due_on, number=number)
    return _normalize_milestone_states(data)


# ===================== Issues ==============

# `/issues` 全量翻页会被 Agent 当成「每次任务都重爬一遍」的枚举接口：多台 worker
# 以 state=all&per_page=100 从第 1 页翻到尾页循环，单页上游 1~3s，几十个并发同时压在
# 上游 Git 平台上，占满 mgmt 线程池并让进程级 db_lock 排队（连 /api/health 都要排队数十秒）。
# 这里做**进程内短 TTL 缓存**：同一仓库同一页在 TTL 内只打一次上游。
# - **按仓库 + 调用方身份分桶**：worker 的枚举热路径全部落在 bot 桶（同一页会被同一台
#   机器上的不同任务各请求一次，按 token 分桶等于零命中，所以 bot 桶全站共用）；chat 会话
#   用的是**该用户自己的**平台 token，仓库读权限由上游判定，而缓存命中会把上游判定整个
#   跳过——不分桶就等于「没该仓权限的用户读到别人刚缓存下来的私有仓数据」（PR #2502
#   审查 A9，BLOCKED）。故 chat 一用户一桶，与 `_repo_token` 的取凭据口径一一对应；
# - 只缓存成功返回（list/dict），异常照旧抛出，错误不被缓存；
# - **不挂写路径失效**：写请求频次比读低两个数量级（实测 0.36 次/秒），挂上会把大缓存
#   频繁清空（命中率跌到个位数，等于没缓存）；新鲜度改用 TTL 兜底，写后核对走单条 GET。
#   按仓失效入口此前是个 0 调用点的死函数（PR #2502 审查 O4.1），已删除：不做「看起来
#   能失效」的假入口，权限/托管变更靠 TTL 收敛；
# - TTL 默认 300s：与 `src/api/issue_vcs_index.py` 的 `VCS_INDEX_TTL_SECONDS = 300`
#   同一陈旧容忍度口径（上游 issue 列表数据同类）。env GRAPE_GITREPO_ISSUES_CACHE_TTL=0
#   可整体关闭；
# - 条目上限 512（env GRAPE_GITREPO_ISSUES_CACHE_MAX）：热集是「13 台 worker × 12 个常用
#   (state, page, per_page) 组合」≈ 156 条，512 留 3 倍余量给不同仓/翻页长尾；超限按写入
#   顺序淘汰 1/4。
def _env_number(name: str, default, cast):
    """读数值型 env：拼错不该在 import 期把整个模块打死（PR #2502 审查 O4.2）。

    取值非法/非正值一律回落默认并记一条 warning——缓存是加速手段，配置错误最坏
    只能是「没缓存」，不能是「mgmt 起不来」。
    """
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
    """缓存分桶口径，必须与 `_repo_token` 的取凭据分支一一对应。

    `_repo_token`: agent_type == "chat" → 该用户自己的平台 token；其它（worker/agent）
    → 机器人 token。机器人 token 全站同一身份，权限面相同，故共用一个桶；chat 用用户
    自己的 token，读权限因人而异，必须一用户一桶（跨桶复用的缓存命中会跳过上游鉴权）。
    """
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
    """写入缓存并返回已序列化的字节（None = 未缓存）。

    2026-11-27 实测：mgmt 主线程 100% 时间花在 FastAPI 的 `jsonable_encoder`——
    100 条 issue 的大 JSON 每次请求都重新编码一遍，命中缓存也照样编码，事件循环
    被序列化吃满（py-spy: MainThread → jsonable_encoder → serialize_response），
    这才是"全站慢"的主因（GitCode 1.8s 只是次要）。所以缓存存**序列化后的字节**，
    命中直接 `Response(bytes)` 返回，跳过一次完整编码。
    """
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
    """清空 issues 列表缓存（运维/测试手动失效用），返回被清条目数。"""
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


@router.post("/{owner}/{repo}/issues", operation_id="gitrepo_issues_create", summary="Create issue", description="Creates an issue (title/body/assignee/priority/issue_type). `priority` is an enterprise priority id (integer >= 1) and `issue_type` an enterprise type name (non-empty string); both are supported where the provider declares a native mapping (GitCode enterprise spaces, forwarded as `issue_severity`/`issue_type`) and are rejected with 422 on other providers instead of silently keeping the default. After creation the issue is read back: a requested field that did not persist returns 422 with the created issue number (read-back unavailable only logs a warning).", openapi_extra=_write_idempotency_contract())
def create_issue(owner: str, repo: str, body: IssueCreateBody, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    # Issue #7088：字段先归一/校验，未声明原生映射的平台在写前拒绝，避免静默默认值。
    from src.domains.runtime.vcs.issue_create_fields import (
        IssueFieldError, classify_issue_create_readback, issue_field_not_applied_detail,
        prepare_issue_create_fields)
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
    _body = body.body or ""
    # Issue #2225 P2（QA 裁定 11-16）：新建 Issue 无目标号可比，但正文主语锚点仍可比对
    # ——首个 `Issue #N` 与当前会话任务不一致（暂存被覆写）→ 409 且无线上写入；
    # 无锚点放行，不阻断正常发布。
    # Issue #4844：归并/转交建单（cross_link / source_repo+source_issue）时由服务端回填
    # 来源链接 `owner/repo#N`——来源仓身份取会话 token 的 repo_key，不采信客户端自称。
    _guard_ctx = _release_guard_reject(user, operation="issues create", body=_body,
                                       operation_kind="issues_create",
                                       allow_cross_issue=body.allow_cross_issue,
                                       owner=owner, repo=repo, provider=p,
                                       source_repo=body.source_repo,
                                       source_issue=body.source_issue,
                                       cross_link=body.cross_link)
    _body = _with_cross_repo_source(_body, _guard_ctx)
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
    # 设负责人属代执行写回：平台 agent 必须绑定机器人身份写回（Issue #6648）。
    _delegated_fields = (["assignee"]
                         if (_is_delegated_agent_caller(user) and body.assignee) else [])
    _write_token = _delegated_write_token(user, owner, repo, p, _delegated_fields)
    resp = _vcs_req(p, "POST", _url, _write_token, payload)
    # Issue #7088：上游可能 200 静默忽略字段 → 写后回读是唯一可信判据。先算出
    # 不一致，但要等台账入账后再抛 422：已建单必须可按号对账，不能脱离台账。
    _field_not_applied = None
    _rb_num = None
    if _native_fields:
        if isinstance(resp, dict):
            _rb_num = resp.get("number") or resp.get("iid") or resp.get("id")
        if _rb_num in (None, ""):
            log.warning(f"create_issue field readback skipped (no issue number) "
                        f"{owner}/{repo} provider={p}")
        else:
            _rb_issue = None
            try:
                _rb_issue = _vcs_req(
                    p, "GET", _vcs_url(owner, repo, f"/issues/{_rb_num}", None, p),
                    _write_token)
            except Exception as _rb_err:
                log.warning(f"create_issue field readback unavailable "
                            f"{owner}/{repo}#{_rb_num}: {_rb_err}")
            else:
                _field_not_applied, _rb_unavailable = classify_issue_create_readback(
                    _rb_issue, _priority, _issue_type)
                if _rb_unavailable:
                    log.warning(f"create_issue field readback unavailable "
                                f"{owner}/{repo}#{_rb_num}")
    # Issue #453 代发台账（S12 写入点1）：建 Issue 入账，webhook 回流按编号对账
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        _rk = _repo_key_for(p, owner, repo)
        _cid = extract_content_id(resp, "issue")
        record_outbound(p, _rk, "issue", _cid, issue_number=_cid,
                        content_hash=content_hash_md5(_body))
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_issue) failed: {_e}")
    if _field_not_applied:
        raise HTTPException(
            status_code=422,
            detail=issue_field_not_applied_detail(_rb_num, _field_not_applied))
    return resp


def _platform_issue_sync_gap(owner: str, repo: str, number, provider: str) -> dict | None:
    """Issue #6086：上游 404 时判定「平台台账有、VCS 侧无」。

    返回 None 表示平台台账也没有该 Issue（普通 404，保持原样透传）；返回 dict
    则携带 `repo_key` + `platform_issue`，供调用方附加可机读同步缺口语义。
    只读台账，不写仓库级 VCS 台账（与 Issue #3759 用户态读路径口径一致）。
    """
    try:
        from src.domains.runtime.vcs.issue_sync_gap import platform_issue_row
        # Issue #6086 复审：按 `_repo_keys_of` 的多平台别名超集查台账（gitcode/
        # github/gitee/gitlab 镜像仓、跨 provider 行），避免只查 token 派生的单键
        # 漏判同步缺口。provider 前缀即权威时该 helper 同样收敛为单键。
        from src.domains.runtime.routes.issues import _repo_keys_of

        repo_key = _repo_key_for(provider, owner, repo)
        row = platform_issue_row(_repo_keys_of(owner, repo) or [repo_key], number)
    except Exception as exc:  # noqa: BLE001 - 判定失败按普通 404 处理，不改变原语义
        log.warning(f"git-repo issues sync-gap check failed {owner}/{repo}#{number}: {exc}")
        return None
    if not row:
        return None
    return {"repo_key": str(row.get("repo_key") or repo_key), "row": row}


def _vcs_issue_missing_exception(exc: HTTPException, gap: dict, number) -> HTTPException:
    """把上游 404 增强为可机读的「平台/VCS 同步缺口」错误（HTTP 状态码不变）。"""
    from src.domains.runtime.vcs.issue_sync_gap import sync_gap_detail

    detail = dict(exc.detail or {}) if isinstance(exc.detail, dict) else {"message": str(exc.detail or "")}
    _gap = sync_gap_detail(gap.get("repo_key") or "", number)
    detail.update(_gap)
    detail["message"] = (
        f"平台台账存在 Issue #{number}，但代码托管平台侧无此 Issue（平台/VCS 同步缺口）；"
        f"判定 error_code={_gap['error_code']}，不要按「Issue 不存在」重试"
    )
    detail.setdefault("code", exc.status_code)
    return HTTPException(status_code=exc.status_code, detail=detail, headers=exc.headers)


def _record_platform_fallback_comment(owner: str, repo: str, number, body_text: str,
                                      user: dict, provider: str,
                                      repo_key: str | None = None) -> int:
    """Issue #6086 降级评论：VCS 侧缺号时把评论落到平台事件流，内容不丢。

    返回写入的 events.seq；失败抛异常由调用方按 502 返回（不伪造成功）。
    事件显式标记 ``source=platform_fallback`` 与 payload ``degraded_from``，
    与真实 webhook 评论可区分，也不会触发流水线派发（仅写 events 表）。
    """
    from datetime import datetime, timezone
    from src.domains.runtime.event_store import append_event

    # 台账可能命中多平台别名行（如请求 github 仓、台账行在 gitcode），优先写入
    # 命中的同一条 repo_key，保证降级评论与平台台账行同键、后续可读。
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
    # Issue #6086 复审（QA Required 1）：append_event 内部吞写库异常并 return 0，
    # 调用方若只按返回值回 200 会把「内容未落库」伪装成降级成功。非正 seq 一律
    # 视为写失败抛异常，由调用方 502 兜底（不伪造成功）。
    if _seq <= 0:
        raise RuntimeError(
            f"platform fallback comment write failed: append_event seq={_seq} "
            f"({repo_key}#{number})")
    return _seq


@router.get("/{owner}/{repo}/issues/{number}", operation_id="gitrepo_issues_get", summary="Get issue", description="Returns a single issue.")
def get_issue(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
              p: str = Depends(_provider)):
    _reset_credential_notice()      # #7347：请求入口清空，防线程复用时上一请求的提示串场
    # Issue #3759 复审（QA Required 1）：用户态读路径**不写**仓库级 VCS 台账、也**不**
    # 按仓库级熔断短路。原因：调用方凭据与平台仓储读 token 的可见性相互独立（私有仓/
    # 机器人失可见性时上游 /repos 同样返 404），用调用方的 400/401/403/422/404 写仓库级
    # `vcs_missing` 会把健康仓库判死，让有权限的调用方吃到合成 404、并连带让
    # issue 卡被 `_confirm_missing` 软删。仓库级事实只由平台凭据的读路径
    # （`event_pipeline._vcs_get_issue`）落账；此处仅保持上游状态码透传（#549/#558）与
    # 日志窗口聚合。
    #
    # Issue #6814：调用方**凭据域**永久失败（401/403/422）后按 (repo_key, operation)
    # 退避 1h，HTTP 读路由与平台读路径共用 ``issue_read`` 键，退避期内不再打上游——按上次
    # 状态码原样回放（不改对外契约）。404/410 是资源级（某条 issue 不存在），不建该退避，
    # 保持既有每 issue 语义：一条不存在 issue 不得把该仓其它 issue 读短路成 404。
    from src.domains.runtime.vcs import issue_poll_breaker as _breaker
    from src.kernel.repo_key import to_repo_key as _trk
    _caller_rk = _trk(f"{owner}/{repo}", p)
    try:
        _backoff_status = _breaker.caller_backoff_status(
            _caller_rk, operation="issue_read")
    except Exception:  # noqa: BLE001 - 退避层读失败一律放行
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
        # Issue #6086：上游 404 且平台台账有该 Issue → 附可机读「VCS 缺失」语义，
        # 与真正不存在的 404 区分（保持 HTTP 404 不变）。
        if _exc.status_code == 404:
            _gap = _platform_issue_sync_gap(owner, repo, number, p)
            if _gap:
                raise _vcs_issue_missing_exception(_exc, _gap, number)
        if _is_permanent_upstream_status(_exc.status_code):
            try:
                _breaker.note_caller_error(_caller_rk, _exc.status_code,
                                           operation="issue_read")
            except Exception:  # noqa: BLE001 - 台账写失败不得改变 404/403 契约
                pass
        raise
    # Issue #6814 验收「恢复 200 清退退避」：HTTP 读路由与平台读路径共用
    # ``issue_read`` 键。读到 200 必须清退避，否则退避期内的调用方只经本路由读取时
    # 会一直命中上面的短路，直到 1h 到期才恢复。
    try:
        _breaker.note_caller_recovery(_caller_rk, operation="issue_read")
    except Exception:  # noqa: BLE001 - 清退避失败不得改变成功响应
        pass
    # Issue #5347：直接读 VCS 正文（不经附件列表路由）时，旧 pending/ 附件链接
    # 在此按正式归档路径改写后再出口——OBS 签名 URL 直连 OBS 域名不经静态挂载，
    # 无法 302；回写依赖 list_issue_attachments 触发，本兜底确保渲染即正确。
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
    # Issue #1005：回显的 milestone 同样补 id（供 QA 断言），state 归一与列表口径一致。
    # Issue #7347：本次若发生过「PAT 403 → 登录授权救回」，在 issue 出参上带一次提示——
    # chat agent 常只读正文不读评论，只挂评论信封等于用户永远看不到这条提示。
    return _attach_credential_notice(_normalize_issue_milestone(resp), user, p, owner, repo)


@router.patch("/{owner}/{repo}/issues/{number}", operation_id="gitrepo_issues_update", summary="Update an issue", description="Updates an issue (labels/assignee/milestone/state/body). GitCode: milestone_id prefers the milestone `id` and also accepts `number` (Issue #1005); the resolved milestone is sent upstream as `milestone`, PATCH auto-fills required repo/title. GitHub: milestone_id maps to the upstream `milestone` field (milestone number). The milestone is pre-validated before write and the existing value is preserved/rolled back on failure; success is read-back verified and echoed. Failure semantics are distinguishable instead of a generic 502: 400 when the milestone does not exist / is not visible, 403 when the caller lacks permission, 422 when upstream accepted the PATCH but ignored the milestone. Read-back verification is response-shape independent: a 200 with an empty body, an array body or an error envelope is verified against the read-back issue as well, so a silently-ignored milestone can never come back as 200 (Issue #3613). Upstream real failures still return 5xx.", openapi_extra=_write_idempotency_contract())
def update_issue(owner: str, repo: str, number: int | str, body: IssueUpdateBody,
                 user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #372 §30: body 字段追加 grape-auto-comment 标记（与 create_issue_comment 一致）
    # 路径 B 场景 actor=用户 → webhook 事件 → 自循环检测标记层需能拦截
    _capability_guard(owner, repo, user, p, CAP_ISSUES_UPDATE)
    _body = body.body or ""
    # Issue #2225：发布前一致性断言——目标 Issue / 正文主语与当前会话任务不一致 → 409。
    _release_guard_reject(user, operation=f"issues update #{number}", target_issue=number,
                          operation_kind="issues_update", target_ident=str(number),
                          body=_body, allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    # 端到端全 AI：agent 只能改元数据 + 追加正文；state 变更与正文改写在本端点拒绝
    # （关闭走 /issues/{n}/close 专用端点；reopen 属治理动作仍需用户级凭据）。
    _is_agent = _is_agent_caller(user)
    if _is_agent and str(body.state or "").strip():
        raise _agent_issue_state_denied(number)
    # 代执行写回字段（打标/设负责人）：平台 agent 必须绑定机器人身份写回。
    _delegated = _is_delegated_agent_caller(user)
    _delegated_fields = [name for name, val in (("labels", body.labels),
                                                ("assignee", body.assignee))
                         if _delegated and val]
    # Issue #4318：更新前读回当前 body——回填原文（与现值一致）时跳过 body 字段，
    # 只提交元数据，避免整体覆盖语义下水印 `<!-- grape-auto-comment -->` 逐次叠加。
    _pre_issue = None
    if _body:
        try:
            _pre_issue = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                                  _repo_token(owner, repo, user, p))
        except HTTPException:
            raise
        except Exception as _e:
            # 读回失败不阻断正常写入：无法判定一致性时按提交 body 处理（幂等标记兜底）。
            log.warning(f"issue body readback (update_issue #{number}) failed: {_e}")
            _pre_issue = None
        if isinstance(_pre_issue, dict) and _pre_issue.get("body") == _body:
            _body = ""
        # 端到端全 AI：正文只追加——读回失败（拿不到现值）时 fail-closed 拒绝，
        # 否则无法证明「没覆盖用户原文」。元数据写入不受影响。
        if _is_agent and _body:
            if not isinstance(_pre_issue, dict) or "body" not in _pre_issue:
                raise _agent_write_error(
                    "issue_body_readback_required",
                    f"会话 token 追加正文前必须能读回 Issue #{number} 的当前正文（本次读回失败），"
                    f"无法校验「只追加」，已拒绝。可稍后重试，或改为只写元数据。",
                    degradation="重试；持续失败请人工以用户级凭据写正文。")
            _agent_issue_body_append_only(str(_pre_issue.get("body") or ""), _body)
    # 标记追加幂等：精确匹配完整标记串，body 已含则不再追加（Issue #4318）。
    if _body and "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    # Issue #707：state 非法值前置校验 + 归一——本地 400 文案指向契约字段 `state`
    # （合法取值 reopen/close，中性别名 open/opened/closed），不再透传上游
    # `state_event` 字样的 400 误导文案
    _state = body.state or ""
    if _state:
        _state = str(_state).strip().lower()
        if _state not in _UPDATE_STATE_NEUTRAL:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"'state': input must in [reopen, close] "
                           f"(aliases: open, opened, closed are accepted and mapped)"})
    neutral = {
        # Issue #581：labels 双通道适配（GitHub→数组 / GitCode→逗号字符串透传）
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
    # Issue #1005：milestone_id 取值口径 id 优先、number 兼容。先解析到具体里程碑，
    # 再以解析出的上游 number 写 PATCH（id 与 number 混用不再静默落空）。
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
    # owner-path 契约（ISSUE_UPDATE_OWNER_PATH，gitcode/gitee v5 官方形态）：
    # PATCH URL 路径无 repo 段，body 必带 repo；ISSUE_BODY_REPO_BARE=True 时 repo
    # 取裸仓库名（全称 404 NOT_EXIST / "Not Found Project"）。repo+title 为路径不含
    # repo 维度的必填语义，仅传元数据字段（如 milestone_id）会被上游 400 拒绝 ——
    # 服务端自动补 repo，title 缺失时先 GET 回取当前值回填，调用方无感。
    # Issue #1005：milestone 请求也会 GET 一次 issue（供回滚基准），与 title 回取合并为同一次。
    _owner_path = _pflag(p, "ISSUE_UPDATE_OWNER_PATH")
    if _owner_path and (_want_milestone or "title" not in payload):
        payload.setdefault("repo", repo if _pflag(p, "ISSUE_BODY_REPO_BARE") else f"{owner}/{repo}")
        if _pre_issue is None:
            # Issue #4318：body 读回（上方）已取到现值时复用，避免重复 GET。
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
                # Issue #640 审查意见：title 必填非空，回取为空仍发空串会被上游 400 拒绝 → 明确报错
                raise HTTPException(status_code=502, detail={
                    "code": 502,
                    "message": f"{p} PATCH 必填 title 回取为空（update_issue #{number}），无法补齐必填字段"})
            payload["title"] = _title
    # Issue #1076/#1005：写入前已把 milestone_id 解析为具体里程碑（id 优先、number 兼容），
    # 不存在的值在解析阶段已 400 拦截，绝不发 PATCH，既有 milestone 因而不被清空。
    # 这里仅记录请求前的 milestone number，供写后回读失败时回滚。
    _before_ms_num = None
    if _pflag(p, "MILESTONE_ID_RESOLVE_TO_NUMBER") and _want_milestone:
        _before_ms = _pre_issue.get("milestone") if isinstance(_pre_issue, dict) else None
        _before_raw = _before_ms.get("number") if isinstance(_before_ms, dict) else _before_ms
        try:
            _before_ms_num = int(_before_raw) if _before_raw is not None else None
        except (TypeError, ValueError):
            _before_ms_num = None
    # 代执行写回只认机器人凭据：机器人不可用即失败，不回退到成员个人 token。
    _write_token = _delegated_write_token(user, owner, repo, p, _delegated_fields)
    resp = _vcs_req(p, "PATCH", _issue_write_url(owner, repo, number, p),
                    _write_token, payload)
    # Issue #453 代发台账（S14 编辑回声）：代编辑正文无 comment_id，按 (repo+指纹) 记账；
    # S19：非 body 修改（assignee/labels/state）记 issue_meta（编号键）——元数据回声对账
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
    # Issue #640/#1005/#1076：milestone 写后回读校验（上游有静默忽略先例，PATCH 响应 200 不可信）。
    # 仅当请求含 milestone_id 且 provider=gitcode/github 时执行一次 GET 回读：
    #   - 未落库或落库 number ≠ 目标 number（如原挂旧里程碑、新值被上游静默忽略）
    #     → 422 可读错误（不再 502），gitcode 并尽量回滚到请求前的 milestone，
    #     保证失败路径不破坏既有值；502 仅保留给回读时上游真实不可用。
    #   - 一致 → 响应回显 milestone（补 id，上游 PATCH 响应可能不回显，以回读值为准）。
    #   - github 并入（2026-11-13 P1-full 实弹）：milestone_id 未映射为上游 `milestone`
    #     时同样 200 假成功——映射已修，回读守卫兜底上游静默忽略（比对基准=请求值）。
    # Issue #3613：守卫条件不再依赖 PATCH 响应形状。此前 `isinstance(resp, dict) and
    # "error" not in resp` 会让「200 + 空体 / 200 + 数组体 / 200 + error 信封」直接绕过
    # 回读比对 → 静默 200 假成功（用户实测症状）。回读只看请求意图（带了 milestone_id）
    # 与写是否抛错，响应体只用于回显。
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
            # 失败原子性（gitcode）：仅当 PATCH 后值与原值不同（被清空/改成其它）时回滚到原里程碑。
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
                    # Issue #1076 审查：回滚 PATCH 可能被上游静默忽略，必须回读确认才能宣称已回滚。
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
        # Issue #3613：上游 200 但响应携带 error、回读确认已落库 → 以回读为准并留 warnings 审计
        if _upstream_err:
            resp["warnings"] = [
                f"上游 PATCH 响应携带 error（{_upstream_err}），"
                f"但回读校验 milestone 已与请求一致，以回读为准"]
    return resp


@router.post("/{owner}/{repo}/issues/{number}/close", operation_id="gitrepo_issues_close", summary="Close issue", description="Closes an issue on the Git provider. Provider-adapted: GitHub PATCH state=closed; GitCode PATCH state=close with the required repo/title (title auto-fetched). Returns the updated issue, or 502 if the provider does not apply the close.", openapi_extra=_write_idempotency_contract())
def close_issue(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    """关闭 Issue（对外接口，供 grape-cli / agent 使用）。平台差异复用 VcsApiClient.close_issue（#209 实测）：
    - GitHub：PATCH {"state": "closed"}
    - GitCode：PATCH body 必填 repo+title、state 值为 close（reopen/close），title 需先 GET 取回。
    """
    _capability_guard(owner, repo, user, p, CAP_ISSUES_UPDATE)
    # 端到端全 AI：关闭是治理动作，只允许关「本任务所属 Issue」。
    # 绑定复用 release_guard（Issue #2225/#4933 同一口径：同链/跨单显式授权仍可放行），
    # 与 PATCH 的 state 通道分开——agent 没有改 state=reopen 的能力。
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


# Issue #4092：issue comments 分页（与 #2082 milestones 同口径）
#   上游逐页拉全量（每页 100 夹取，短页/空页/重复页终止，安全上限 20 页）→ 本地切页，
#   因此 total/has_more 反映全量集合，不再被上游默认窗口静默截断；
#   触顶 20×100 时信封带 truncated=true（区分「真有这么多」与「只见到这么多」）。
_COMMENTS_FETCH_PER_PAGE = 100
_COMMENTS_FETCH_MAX_PAGES = 20
    # 数值五源（QA F4/#2082）：20 页 × 100 = 2000 条安全上限——单 issue 评论量 p99 实测
    # <500 条（grape 现网），2000 上限防长链放大上游限流；触顶即 truncated=true 显式披露。


def _comments_envelope_schema() -> dict:
    """Issue #4092：comments list 出参契约（openapi_extra 合并进默认 200）。

    默认信封 {comments,total,page,per_page,has_more,truncated}（与 #2082 milestones 同 D3 决策）；
    `shape=array` 兼容期保留顶层数组（旧 `jq '.[]'` 消费方零回归）→ oneOf(array, object)。
    """
    return {"responses": {"200": {"content": {"application/json": {"schema": {"oneOf": [
        {"type": "object", "properties": {
            "comments": {"type": "array", "items": {}},
            "total": {"type": "integer"},
            "page": {"type": "integer"},
            "per_page": {"type": "integer"},
            "has_more": {"type": "boolean"},
            "truncated": {"type": "boolean",
                          "description": "true = 上游翻页触顶 20 页×100 条，集合可能不完整"},
            # Issue #7347：仅在本次请求发生过「PAT 403 → 登录授权救回」时出现一次，
            # 字段与 403 失败体的归因字段同名同义；缺省不出现（消费方按 key 取值不受影响）。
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
    """逐页产出上游评论页（#4092 单一实现：list 全量与 comments get 扫描共用）。

    空页 / 短页 / 与上一页重复（上游忽略 page）即停，页数上限防死循环；
    非数组形态显式 502，不再吞成空集合。
    """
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
            return              # 空页 / 上游忽略 page（恒返回同一页）→ 继续翻页无意义
        prev_page = data
        yield page_no, data
        if len(data) < _COMMENTS_FETCH_PER_PAGE:
            return              # 短页 = 末页


def _fetch_all_issue_comments(owner: str, repo: str, number: "int | str", token: str,
                              p: str) -> "tuple[list, bool]":
    """逐页拉取 issue 全部评论（#4092）：返回 `(items, truncated)`。

    `truncated=True` 表示翻页触顶（20 页且最后一页仍满）——集合可能不完整，
    响应必须让消费方看得见，不能只留一条 log。
    """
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
    """Issue #7347：把「本次用了备用凭据」的提示挂到出参上（缺省不出现）。

    只在本次请求真的发生过 PAT 403 → 登录授权救回时出现，字段与 403 失败体的归因
    字段同名同义，agent 不需要记两套。同一「用户 + 仓库」TTL 内只给一次。

    只对 dict 出参生效：顶层数组（`shape=array`、上游裸列表）无处挂字段，原样返回
    ——加字段就等于改契约，宁可这条路径不提示。
    """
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
                        "an empty comment list).",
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
    _reset_credential_notice()      # #7347：请求入口清空，防线程复用时上一请求的提示串场
    items, truncated = _fetch_all_issue_comments(owner, repo, number,
                                                 _repo_token(owner, repo, user, p), p)
    if shape == "array":
        return items
    page = max(1, int(page))
    per_page = max(0, min(int(per_page), _COMMENTS_FETCH_PER_PAGE))
    total = len(items)
    # Issue #7347：本次请求若发生过「PAT 403 → 登录授权救回」，在信封上带一次提示
    # （字段与 403 失败体的归因字段同名同义；缺省不出现，TTL 内同一用户+仓库只给一次）。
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
    """评论对象的可匹配 id 形态（Issue #4092）：只取有写侧同源佐证的字段。

    `outbound_ledger.extract_content_id`（写侧）与 webhook 读侧（`comment.id` /
    `object_attributes.id`）都以 `id` / `comment_id` 为评论 id——与之一致。
    不再投机 `note_id`（无 provider 卡/契约/用例佐证）。
    """
    return {str(comment.get(k)) for k in ("id", "comment_id")
            if comment.get(k) is not None and str(comment.get(k)) != ""}


def _normalize_issue_ref(value) -> str:
    """issue 编号归一：# 前缀剥离、纯数字去前导零；D105 字符串 ident 原样保留。"""
    ref = str(value if value is not None else "").strip()
    if ref.startswith("#"):
        ref = ref[1:]
    return str(int(ref)) if ref.isdigit() else ref


def _comment_issue_ref(comment: dict) -> "str | None":
    """评论对象里可证明「属于哪个 issue」的归属字段（Issue #4092）。

    上游扁平端点 `/issues/comments/{id}` 是**仓库范围**的：只比对 comment id 会把
    同仓其它 Issue 的评论当成本 Issue 的（与端点「404 when the id is not on this
    issue」矛盾）。归属按字段存在性派生（不按 provider 分支）：`issue_url` 尾段
    （GitHub/GitCode issue comment 均带）→ `issue_number` → 内嵌 `issue.number`。
    都取不到时返回 None（该平台无归属字段），调用方须回退本 Issue 逐页扫描取证。
    """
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
                return resp          # 归属可证明且属于本 Issue → 一次命中
            # 归属不匹配 / 无归属字段 → 不采信（扁平端点是仓库范围的），走本 Issue 扫描
    for _page_no, data in _iter_issue_comment_pages(owner, repo, number, token, p):
        for item in data:
            if isinstance(item, dict) and str(comment_id) in _comment_id_candidates(item):
                return item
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


@router.post("/{owner}/{repo}/issues/{number}/comments", operation_id="gitrepo_issues_comments_create", summary="Create issue comment", description="Creates a comment on an issue (body required).", openapi_extra=_write_idempotency_contract())
def create_issue_comment(owner: str, repo: str, number: int | str, body: CommentBody,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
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
    # Issue #7179：报告发布侧兜底。正文带 `<!-- grape-report:<slot> -->` 时，
    # 同一幂等键只落地一条评论；已发布/正在发布复用它而不新建。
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
        # Issue #6086：平台台账有、VCS 侧缺号 → 可机读 404；显式开启降级时把评论
        # 落到平台事件流（内容不丢，返回 degraded=true），不伪造 VCS 写入成功。
        if _exc.status_code == 404:
            _gap = _platform_issue_sync_gap(owner, repo, number, p)
            if _gap:
                if body.allow_platform_fallback:
                    try:
                        _seq = _record_platform_fallback_comment(
                            owner, repo, number, _comment_body, user, p,
                            repo_key=_gap.get("repo_key"))
                    except Exception as _fe:  # noqa: BLE001 - 降级写失败按上游 502 报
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
    # Issue #6584：Issue 评论通道同样要求「返回 id 后按 id 回读得到」才算成功；
    # 回读不到即 502，禁止把上游 2xx 当成已落库。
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
    _report_slot_bind(_slot_repo_key, _report_slot, _comment_id, "issues", number)
    # Issue #453 代发台账（S12 写入点1）：评论入账，webhook 回流按评论 ID 对账。
    # 写侧语义净化（issue-comment-resume-outbound-ledger-fix-design.md §2.2）：台账本质是「系统自回帖
    # 回声抑制」。讨论区经 chat agent 会话（agent_type=chat，_repo_token 解析为**用户 token**）代发的评论
    # 是用户真实回复（正遭受 awaiting_input 恢复所需），必须留回声 → 不记账；devops 事件 agent
    # （agent_type≠chat，bot token 仓库身份）系统回帖 → 记账。git-repo API 仅接受 tk_ 会话 token
    # （_repo_token 403 非 session），故无 jwt/api_key 分支。
    if user.get("agent_type") != "chat":
        try:
            from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
            _rk = _repo_key_for(p, owner, repo)
            record_outbound(p, _rk, "issue_comment", extract_content_id(resp, "issue_comment"),
                            issue_number=str(number), content_hash=content_hash_md5(_comment_body),
                            actor_identity=user.get("username") or "")
        except Exception as _e:
            log.warning(f"outbound_ledger record (create_issue_comment) failed: {_e}")
    return resp


@router.patch("/{owner}/{repo}/issues/{number}/comments/{comment_id}", operation_id="gitrepo_issues_comments_update",
              summary="Updates an issue comment",
              description="Updates an issue comment body by comment id (body required). Issue #3821: mirrors the pulls comment update self-correction capability. "
                          "comment_id accepts the numeric note_id (recommended) or the hex id returned by the create/list response (compat form, resolved to note_id server-side); other forms return a readable 422.")
def update_issue_comment(owner: str, repo: str, number: int | str, comment_id: str, body: CommentBody,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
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
def delete_issue_comment(owner: str, repo: str, number: int | str, comment_id: str,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_ISSUES_COMMENT_EDIT)
    _token = _repo_token(owner, repo, user, p)
    note_id = _resolve_comment_note_id(p, owner, repo, number, comment_id, _token, scope="issues")
    return _vcs_req(p, "DELETE",
                    _vcs_url(owner, repo, _comment_write_subpath(p, "issues", note_id, number), None, p),
                    _token)


# ===================== Pull Requests ==============
@router.get("/{owner}/{repo}/pulls", operation_id="gitrepo_pulls_list", summary="List pull requests", description="Lists repository pull requests (state filter, paged).")
def list_pulls(owner: str, repo: str, state: str = Query("open"),
               page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=100),
               user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/pulls",
                                        {"state": state, "page": page, "per_page": per_page}, p),
                    _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/pulls", operation_id="gitrepo_pulls_create", summary="Create pull request", description="Creates a pull request (title/head/base). Provider-adapted: gitcode inner_issue_nums; github Closes #N body.", openapi_extra=_write_idempotency_contract())
def create_pull(owner: str, repo: str, body: PRCreateBody, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    # Issue #4439：PR body 不再追加 grape-auto-comment 标记——写入 body 与入参
    # 逐字节一致（Agent 按 body 逐字节比对/原样展示不再漂移）。回声判定不依赖
    # 正文标记：pull_request_opened 回声走 outbound_ledger 台账编号键对账
    # （本函数下方记 "pr" 台账）；存量带标记正文的对账兼容见
    # outbound_ledger.strip_marker / content_hash_md5（两侧同剥离口径，保持不动）。
    # 评论写点（create_pull_comment）的标记保留（#4289/#4060 独立跟踪）。
    _capability_guard(owner, repo, user, p, CAP_PULLS_WRITE)
    _body = body.body or ""
    related = list(body.related_issue_nums or [])
    _explicit_related = list(related)
    # Issue #2225：发布前一致性断言——PR 标题/正文主语/关联 Issue 与当前会话任务不一致 → 409。
    _release_guard_reject(user, operation="pulls create", title=body.title or "",
                          operation_kind="pulls_create",
                          body=_body, related_issue_nums=related,
                          allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    # Issue #4439：写入 body == 入参 body，不再追加 grape-auto-comment 标记。
    # Issue #728：自动关联走上下文过滤层——调用方未显式传 related_issue_nums 且

    # Issue #4419：PR 描述统计段从共享证据记录渲染（与 QA 报告同源，幂等追加）。
    if body.test_evidence:
        from src.domains.runtime.engine.test_evidence import (
            merge_report_section, render_report_section,
        )
        _body = merge_report_section(
            _body, render_report_section(body.test_evidence, audience="pr"))
    # Issue #728/#7267：自动关联只采纳声明式引用（fixes/closes/关联 #N）。调用方未显式
    # 传 related_issue_nums 时，正文顺带提及的 ``#N`` 只是背景；它一旦自动登记为
    # inner_issue_nums，PR 事件会把它当成结构化关联误绑（Issue #7267：正文「原 PR #4078」
    # 被返回为关联 Issue）。显式 related_issue_nums 优先，不受过滤影响。
    from src.domains.runtime.vcs.issue_ref_filter import extract_declarative_issue_nums
    _declarative_refs = extract_declarative_issue_nums(_body)
    if not related and _body:
        related = list(_declarative_refs)
    # Issue #4951：关闭集合只采纳调用方的显式意愿——显式 related_issue_nums，或正文里
    # 声明式引用（Closes/Fixes/关联 #N）。正文顺带提及的 #N 只是关联背景，不进入关闭
    # 集合，避免「正文提一句 → 合入误关」。
    _close_issues = _explicit_related or _declarative_refs
    # Issue #1739：关联 Issue 的同一流水线 qa 最新结论为 fail 时，不得因建 PR 自动关闭
    # Issue（GitCode close_related_issue 会在合入时关闭关联 Issue）——强制关闭开关为 false，
    # 并在 Issue 上标注 QA 失败原因与 PR，便于回流修复；门禁异常 fail-open 保持原行为。
    # 门禁不受调用方 auto_close_issues 影响：默认 false 时同样必须校验并标注（AC1/AC2）。
    _auto_close = body.auto_close_issues
    _auto_close_explicit = "auto_close_issues" in getattr(body, "model_fields_set", set())
    _qa_failures: list[dict] = []
    _qa_rk = ""
    if related:
        try:
            from src.api.qa_gate import collect_qa_failures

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
    # Issue #1739（AC3）：GitHub 无原生关闭开关，历史语义是关联 Issue 即追加
    # `Closes #N`（auto_close_issues 被 provider 丢弃）。仅当本次 QA 门禁判定失败时
    # 才降级为 `Related to #N`；qa 通过 / 无 qa 阶段必须沿用原 `Closes` 语义，避免
    # 正常关闭链路因默认 auto_close_issues=false 而悄悄失效。
    # 但调用方显式传 auto_close_issues=false 时必须尊重其关闭意愿，不得用默认值冒充。
    # CLOSING_REFS_AUTO_CLOSE_DEFAULT 能力位派生（S89/D65 同族口径，provider
    # 模块契约开关）：声明该开关的平台（github——closing keywords 上游自动关闭）
    # 在 qa 通过且调用方未显式关闭时沿用 Closes 语义；v5 系（gitcode 有原生
    # close_related_issue 字段/gitee 上游不认 closing keywords）不注入。
    if (_pflag(p, "CLOSING_REFS_AUTO_CLOSE_DEFAULT")
            and not _qa_failures and not _auto_close_explicit):
        _auto_close = True
    # Issue #6102：AUTO_CLOSE_ISSUES_AT_CREATE 平台（GitCode close_related_issue）
    # 上游在创建阶段即关闭关联 Issue，阻断后续 A2A 交办。改为创建阶段只登记待关闭、
    # 不向上游传关闭开关，由 pull_request_merged 事件原子关闭（见 pr_issue_auto_close）。
    _defer_auto_close = bool(
        _auto_close and related and _pflag(p, "AUTO_CLOSE_ISSUES_AT_CREATE"))
    neutral = {
        "title": body.title,
        "head": body.head,
        "base": body.base,
        "body": _body,
        "related_issue_nums": related,
        "auto_close_issues": False if _defer_auto_close else _auto_close,
        # 必须在 neutral 里显式带上：provider 规则只决定「怎么翻译」，中性字典才是
        # 上游 payload 的唯一来源，漏了这行字段到不了 VCS 且不报错。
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
        # bot 身份建 PR 被 403：典型原因是机器人账号只是“能推代码”（token scope / 协作者写权限），
        # 但没有仓库成员身份，而 GitCode 建 PR 要求成员权限。实测同一 token 读仓库 200、
        # 列 PR 200、push 分支成功，唯独 POST /pulls 403（2026-11-16 flask-blog #93）。
        # 这种情形不该让整条任务白跑：代码已经推上去了，缺的只是一个 PR 壳。
        # 回退用任务发起人身份再建一次 —— PR 作者会是人而不是 bot，但链路能闭合。
        if _he.status_code != 403:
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
        except Exception as _ue:  # noqa: BLE001
            log.debug(f"create_pull: user-token fallback resolve failed: {_ue}")
        if not _ut or _ut == _pull_tok:
            log.warning(f"create_pull: bot token 403 for {owner}/{repo} and no user token to fall back to")
            raise
        log.warning(f"create_pull: bot token 403 for {owner}/{repo}, retrying as task initiator identity")
        resp = _vcs_req(p, "POST", _pull_url, _ut, payload)
    # Issue #4951：平台会独立扫描 PR 正文把 `#N` 纳入 e2e_issues，显式关联场景下这些
    # 越界条目必须让调用方可见——响应加 `unexpected_related_issues`，不做静默剔除，
    # 以免改变上游已落库的关联语义。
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
    # Issue #1739：QA 失败被门禁拦截时，在建 PR 成功后补充 Issue 标注（关联本次 PR）。
    # 多 Issue PR：每个 qa 失败的关联 Issue 都要标注，不能只标首个。
    if _qa_failures and _qa_rk:
        try:
            from src.api.qa_gate import annotate_qa_failures
            from src.kernel.outbound_ledger import extract_content_id

            _pr_s = str(extract_content_id(resp, "issue") or "").strip()
            _pr_num = int(_pr_s) if _pr_s.isdigit() else 0
            annotate_qa_failures(_qa_rk, _qa_failures, pr_number=_pr_num)
        except Exception as _e:
            log.warning(f"qa gate: create_pull annotation failed (fail-open) "
                        f"{owner}/{repo}: {_e}")
    # Issue #453 台账（S29-G2，网关 PR 端点族补全）：建 PR 入账——同族 update_pull/merge_pull
    # 已入账，此端点原先漏账（外部 API 调用者经网关建 PR 的回流无台账防线）。
    # best-effort：入账失败不阻断、不影响响应。bot 建 PR 回流由 S24 豁免先于台账判定放行给
    # QA，不受影响；外部用户建的 PR 无记录 → 放行（判定逻辑不变）。
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        record_outbound(p, _repo_key_for(p, owner, repo), "pr", extract_content_id(resp, "issue"),
                        issue_number=extract_content_id(resp, "issue"),
                        origin_task=str((user or {}).get("session_key") or ""),
                        content_hash=content_hash_md5(_body) if _body else "")
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_pull) failed: {_e}")
    # Issue #6102：创建阶段不关闭，登记「合入后自动关闭」，由 pull_request_merged
    # 事件原子执行（best-effort：登记失败不阻断建 PR，但会落 warning 便于追查）。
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


def _pull_head_value(detail: dict) -> "tuple[str, str]":
    """从 provider PR 详情取 (head_ref, head_sha)，兼容多平台字段形态。"""
    head = detail.get("head")
    if isinstance(head, dict):
        ref = str(head.get("ref") or head.get("label") or head.get("branch") or "").strip()
        sha = str(head.get("sha") or "").strip()
        return ref, sha
    ref = str(detail.get("head_ref") or detail.get("source_branch")
              or detail.get("head_branch") or "").strip()
    sha = str(detail.get("head_sha") or detail.get("sha") or "").strip()
    return ref, sha


def _pull_base_ref(detail: dict) -> str:
    base = detail.get("base")
    if isinstance(base, dict):
        ref = str(base.get("ref") or base.get("label") or base.get("branch") or "").strip()
        if ref:
            return ref
    return str(detail.get("target_branch") or detail.get("base_ref") or "").strip()


def _pull_head_repo(detail: dict, owner: str, repo: str) -> "tuple[str, str]":
    """解析 PR head 分支所属仓库的 (owner, repo)；缺失时回落 base 仓（同仓 PR）。

    跨 fork PR 的 head 分支名常与 base 仓某个分支同名（``dev`` → ``dev`` 这种是常态）。
    拿 base 仓解析 head 分支 tip 命中的是 base 仓那条同名分支，会把 recorded head.sha
    改写成 base tip（``head_stale_reason=head_sha_mismatch``），pulls files 也随之走
    base...base 的 compare 变成 0 变更——审查侧一致性锚点随即判「被审 head 与现场不一致」
    而拒绝出结论。head tip 必须在 PR 自己的 head 仓解析，只有 provider 没给 head 仓信息
    或 head 仓就是 base 仓（同仓 PR）时才回落 base。
    """
    head = detail.get("head")
    if not isinstance(head, dict):
        return owner, repo
    head_repo = head.get("repo")
    if not isinstance(head_repo, dict):
        return owner, repo
    candidates = [
        head_repo.get("full_name"),
        head_repo.get("path_with_namespace"),
    ]
    namespace = head_repo.get("namespace")
    ns_path = ""
    if isinstance(namespace, dict):
        ns_path = str(namespace.get("full_path") or namespace.get("path") or "").strip()
    elif isinstance(namespace, str):
        ns_path = namespace.strip()
    name = str(head_repo.get("path") or head_repo.get("name") or "").strip()
    if ns_path and name:
        candidates.append(f"{ns_path}/{name}")
    owner_obj = head_repo.get("owner")
    if isinstance(owner_obj, dict) and name:
        owner_login = str(owner_obj.get("login") or owner_obj.get("username")
                          or owner_obj.get("path") or "").strip()
        if owner_login:
            candidates.append(f"{owner_login}/{name}")
    for raw in candidates:
        full = str(raw or "").strip().strip("/")
        if not full or "/" not in full:
            continue
        head_owner, head_name = full.rsplit("/", 1)
        head_owner, head_name = head_owner.strip(), head_name.strip()
        if head_owner and head_name:
            return head_owner, head_name
    return owner, repo


def _branch_tip_single(owner: str, repo: str, ref: str, token: str, p: str, repo_key: str):
    """按分支名精确取 tip（`/branches/{ref}`），返回 dict 或 None。

    整份 branches 列表（`?per_page=100`）在分支多的仓是秒级（GitCode 实测 2.1~3.0s），
    而这里只问一个名字（同条件实测 ~0.5s）。任何无法判定——404、异常、返回形态不认识
    ——都返回 None，由上层走原「列表 + commits」路径，fail-open 语义不变。
    """
    import urllib.parse as _up
    _url = _vcs_url(owner, repo, "/branches", None, p) + "/" + _up.quote(str(ref), safe="")
    try:
        branch = _vcs_req(p, "GET", _url, token)
    except HTTPException as e:
        # 404 = 该分支不存在，属正常路径（是否 stale 交给下面的列表 + commits 兜底判定），
        # 保持低级别；其余状态码是真实故障，必须留痕——与同文件回退分支的 warning 口径
        # 一致（MR 3108 CS3-02、NR 建议 5）。
        if e.status_code == 404:
            log.debug(f"branch tip single 404 {owner}/{repo}@{ref} provider={p}")
        else:
            log.warning(f"branch tip single lookup failed {owner}/{repo}@{ref} "
                        f"provider={p} status={e.status_code}")
        return None
    except Exception as e:  # noqa: BLE001 - 回退列表路径，不阻断
        log.warning(f"branch tip single lookup degraded {owner}/{repo}@{ref} "
                    f"provider={p}: {e!r}")
        return None
    if not isinstance(branch, dict):
        return None
    commit = branch.get("commit") if isinstance(branch.get("commit"), dict) else {}
    sha = str(commit.get("sha") or commit.get("id") or branch.get("sha") or "").strip()
    if not sha:
        return None
    _remember_branch_tip(repo_key, ref, sha)
    return {"exists": True, "sha": sha, "source": "branch"}


def _provider_branch_tip(owner: str, repo: str, ref: str, token: str, p: str,
                         use_cache: bool = True):
    """解析远端 head 分支 tip，返回 ``{"exists", "sha", "source"}``；无法判定返回 None。

    Issue #5204：优先采用 push 事件记录的权威 tip（provider 分支查询可能滞后于
    push 投递），其次按分支名精确查（`/branches/{ref}`），再其次查 branches 列表，
    最后按 commits?sha 兜底。fail-open：任何查询失败/不确定都返回 None，不误标 stale。

    Issue #7255：``source`` 区分「权威 tip」（push/实时查询）与「缓存快照」（cache）。
    push 事件记录的是被投递的新 tip，可视为权威；读侧 ``cached_branch_tip`` 只是上
    一次读取的快照，可能落后分支，故单独标 ``cache``，由调用方以
    ``provider_snapshot_stale`` 语义处理而不是冒充远端 tip。
    ``use_cache=False`` 跳过缓存直接查实时分支（调用方在缓存与记录 head 冲突时用它确认）。
    """
    ref = str(ref or "").strip()
    if not ref:
        return None
    _rk = f"{p}:{owner}/{repo}"
    if use_cache:
        try:
            from src.domains.runtime.vcs.pr_resync import cached_branch_tip, push_tip
            pushed = push_tip(_rk, ref)
        except Exception:  # noqa: BLE001 - 缓存失败不影响主路径
            pushed = ""
        if pushed:
            return {"exists": True, "sha": pushed, "source": "push"}
        try:
            from src.domains.runtime.vcs.pr_resync import (
                SNAPSHOT_TIP_SOURCE, cached_branch_tip)
            cached = cached_branch_tip(_rk, ref)
        except Exception:  # noqa: BLE001 - 缓存失败不影响主路径
            cached = ""
        if cached:
            return {"exists": True, "sha": cached, "source": SNAPSHOT_TIP_SOURCE}
    _one = _branch_tip_single(owner, repo, ref, token, p, _rk)
    if _one is not None:
        return _one
    try:
        branches = _vcs_req(p, "GET",
                            _vcs_url(owner, repo, "/branches", {"per_page": 100}, p), token)
    except HTTPException as e:
        if e.status_code == 404:
            return {"exists": False, "sha": "", "source": "branches"}
        return None
    except Exception as e:  # noqa: BLE001 - fail-open，但留痕避免静默降级（MR 3108 CS3-02）
        log.warning(f"branch tip lookup degraded {owner}/{repo}@{ref}: {e!r}")
        return None
    if isinstance(branches, list):
        for b in branches:
            if not isinstance(b, dict):
                continue
            if str(b.get("name") or "").strip() != ref:
                continue
            commit = b.get("commit") if isinstance(b.get("commit"), dict) else {}
            sha = str(commit.get("sha") or commit.get("id") or b.get("sha") or "").strip()
            _remember_branch_tip(_rk, ref, sha)
            return {"exists": True, "sha": sha, "source": "branches"}
        # 分支不在首批列表：用 commits?sha 精确兜底（GitCode/GitHub 支持按分支名过滤）
        try:
            commits = _vcs_req(p, "GET",
                               _vcs_url(owner, repo, "/commits",
                                        {"sha": ref, "per_page": 1}, p), token)
        except HTTPException as e:
            if e.status_code == 404 and p in ("gitcode", "github"):
                return {"exists": False, "sha": "", "source": "commits"}
            # CS3-02（MR !3108 架构复审）：commits 兜底查询失败此前完全静默，
            # 排障不可见 → 落 warning（不阻断主路径，返回 None 保持 fail-open）。
            log.warning(f"pr_resync: branch tip commits fallback failed "
                        f"owner={owner} repo={repo} ref={ref} provider={p} "
                        f"status={e.status_code}")
            return None
        except Exception as e:  # noqa: BLE001
            log.warning(f"pr_resync: branch tip commits fallback error "
                        f"owner={owner} repo={repo} ref={ref} provider={p} "
                        f"{e!r}")
            return None
        if isinstance(commits, list) and commits and isinstance(commits[0], dict):
            sha = str(commits[0].get("sha") or commits[0].get("id") or "").strip()
            if sha:
                _remember_branch_tip(_rk, ref, sha)
                return {"exists": True, "sha": sha, "source": "commits"}
    return None


def _authoritative_branch_tip(owner: str, repo: str, ref: str,
                              token: str, p: str):
    """分支 tip 解析并强制回源实时值（Issue #5204/#7255：缓存快照不权威）。"""
    from src.domains.runtime.vcs.pr_resync import SNAPSHOT_TIP_SOURCE
    tip = _provider_branch_tip(owner, repo, ref, token, p)
    if isinstance(tip, dict) and tip.get("source") == SNAPSHOT_TIP_SOURCE:
        live = _provider_branch_tip(owner, repo, ref, token, p, use_cache=False)
        if live is not None:
            return live
    return tip


def _remember_branch_tip(repo_key: str, ref: str, sha: str) -> None:
    """写读侧分支 tip 缓存（失败静默，不影响主路径）。"""
    try:
        from src.domains.runtime.vcs.pr_resync import remember_branch_tip
        remember_branch_tip(repo_key, ref, sha)
    except Exception as _e:  # noqa: BLE001
        log.debug(f"pr_resync: cache branch tip skipped: {_e}")


def _pull_head_context(owner: str, repo: str, number, token: str, p: str,
                       detail: dict | None = None):
    """解析 PR head 分支与远端 tip 的一致性上下文（Issue #5204）。

    返回 ``{head_ref, base_ref, recorded_sha, remote_sha, branch_exists,
    unknown, stale}``；无法判定 head 时返回 None（调用方保持旧行为）。
    """
    from src.domains.runtime.vcs.pr_resync import head_sync_fields

    _rk = f"{p}:{owner}/{repo}"
    d = detail
    if not isinstance(d, dict):
        # Issue #5204 QA：复用 get_pull 刚落地的 head 上下文，避免 files 再查一次 detail。
        try:
            from src.domains.runtime.vcs.pr_resync import cached_pull_context
            _cached = cached_pull_context(_rk, number)
        except Exception:  # noqa: BLE001
            _cached = None
        if _cached:
            return _cached
        try:
            d = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        except Exception as e:  # noqa: BLE001 - 详情取不到不阻断主请求
            # CS3-02（MR !3108 架构复审）：静默 return None 排障不可见 → 落 warning。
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
    except Exception as _e:  # noqa: BLE001
        log.debug(f"pr_resync: cache pull context skipped: {_e}")
    return ctx


def resolve_live_pr_head_tip(repo_key: str, pr_number, token: str = "") -> dict:
    """按分支真实 tip 解析 PR head（Issue #7255 二次取号，与 pulls get 同口径）。

    provider 的 PR 详情可能滞后于分支（#5204 场景：同名分支重建/force-push），不能
    直接当作审查锚点。这里复用 ``_provider_branch_tip`` 的权威优先级——push 记录优先，
    缓存快照强制回源实时分支，实时不可得才保留缓存。返回 ``{"sha","ref","source"}``；
    分支 tip 无法解析时 ``sha`` 为空，由调用方 fail-open 保持原锚点。
    """
    out = {"sha": "", "ref": "", "source": ""}
    try:
        from src.kernel.repo_key import parse_repo_key
        p, owner, repo = parse_repo_key(repo_key)
    except Exception as _e:  # noqa: BLE001 - 非法 repo_key 不阻断去重闸
        log.warning(f"pr_resync: live head tip parse repo_key failed {repo_key}: {_e}")
        return out
    try:
        n = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return out
    if n <= 0:
        return out
    _token = token
    if not _token:
        try:
            from src.domains.mgmt.public import get_gitcode_token
            _token = get_gitcode_token(repo_key=repo_key) or ""
        except Exception:  # noqa: BLE001 - 无内部 token 时仍尝试匿名查询
            _token = ""
    try:
        detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{n}", None, p), _token)
    except Exception as _e:  # noqa: BLE001 - 详情不可取不阻断（fail-open）
        log.warning(f"pr_resync: live head tip pull detail failed {repo_key}#{n}: {_e}")
        return out
    if not isinstance(detail, dict):
        return out
    head_ref, _recorded_sha = _pull_head_value(detail)
    if not head_ref:
        return out
    head_owner, head_name = _pull_head_repo(detail, owner, repo)
    tip = _authoritative_branch_tip(head_owner, head_name, head_ref, _token, p)
    if not isinstance(tip, dict) or not tip.get("exists"):
        return out
    return {"sha": str(tip.get("sha") or "").strip(), "ref": head_ref,
            "source": str(tip.get("source") or "")}


def _pull_compare(owner: str, repo: str, ctx: dict, token: str, p: str):
    """按 base...head 取 compare 结果；不可用返回 None（fail-open）。"""
    base = str(ctx.get("base_ref") or "").strip()
    head = str(ctx.get("remote_sha") or ctx.get("head_ref") or "").strip()
    if not base or not head:
        return None
    try:
        cmp = _vcs_req(p, "GET",
                       _vcs_url(owner, repo, f"/compare/{base}...{head}", None, p), token)
    except Exception as e:  # noqa: BLE001 - compare 不可用时保留 provider 结果 + 告警
        _num = str(ctx.get("number") or "").strip()
        log.warning(f"pull compare degraded {owner}/{repo}#{_num} "
                    f"({base}...{head}): {e!r}")
        return None
    return cmp if isinstance(cmp, dict) else None


def _pull_files_via_compare(owner: str, repo: str, ctx: dict, token: str, p: str):
    """head 失配时按 compare 重新取 diff 文件列表；不可用返回 None（fail-open）。"""
    cmp = _pull_compare(owner, repo, ctx, token, p)
    if cmp and isinstance(cmp.get("files"), list):
        return cmp.get("files")
    return None


def _pr_read_precheck(owner: str, repo: str, number, user: dict, p: str,
                      operation: str):
    """PR 读路径前置守卫：资源级退避/停用与 caller 凭据域退避。

    返回 ``(repo_key, caller_subject)``；命中短路直接抛原状态码，不打上游。
    """
    from src.domains.runtime.vcs import issue_poll_breaker as _breaker
    from src.domains.runtime.vcs import pr_read_ledger as _prl

    _rk = _repo_key_for(p, owner, repo)
    _caller = _prl.caller_subject(user, provider=p, owner=owner, repo=repo)
    try:
        _status, _st = _prl.blocked_pr_read(_rk, number, _caller, operation)
    except Exception:  # noqa: BLE001 - 台账层读失败一律放行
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
    except Exception:  # noqa: BLE001 - 退避层读失败一律放行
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
    """记录 PR 读失败：404/410 入资源台账；401/403/422 走既有 caller 口径。"""
    try:
        from src.domains.runtime.vcs import pr_read_ledger as _prl
        if _prl.is_resource_absence_status(status_code):
            _prl.note_pr_failure(rk, number, caller, operation, status_code)
            return
    except Exception:  # noqa: BLE001 - 台账写失败不得改变上游状态码契约
        return
    try:
        _code = int(status_code)
    except (TypeError, ValueError):
        return
    if _code in (401, 403, 422):
        try:
            from src.domains.runtime.vcs import issue_poll_breaker as _breaker
            _breaker.note_caller_error(rk, _code, operation="issue_read")
        except Exception:  # noqa: BLE001 - 台账写失败不得改变上游状态码契约
            log.debug(f"pulls read failure note skipped (caller metric) {rk}#{number}")


def _pr_read_note_recovery(rk: str, number, caller: str, operation: str) -> None:
    """读到 200 清除资源级退避/台账与 caller 凭据域退避。"""
    try:
        from src.domains.runtime.vcs import pr_read_ledger as _prl
        _prl.note_pr_recovery(rk, number, caller, operation)
    except Exception as _rec_e:  # noqa: BLE001 - 清退避失败不得改变成功响应
        log.debug(f"pulls read recovery note skipped {rk}#{number}: {_rec_e}")
    # 401/403/422 记的是 ``issue_read`` 凭据域键（与 get_issue 共用）：PR 读路径读到
    # 200 同样证明凭据可用，遗留的退避/首次告警标记必须一并清退，否则退避到期后的
    # 首次失败不再提示。
    try:
        from src.domains.runtime.vcs import issue_poll_breaker as _breaker
        _breaker.note_caller_recovery(rk, operation="issue_read")
    except Exception as _rec_e:  # noqa: BLE001 - 清退避失败不得改变成功响应
        log.debug(f"pulls read caller recovery skipped {rk}#{number}: {_rec_e}")


@router.get("/{owner}/{repo}/pulls/{number}", operation_id="gitrepo_pulls_get", summary="Get pull request", description="Returns a single pull request. Issue #2324: attaches merge_readiness, the shared combined merge judgement (mergeable && can_merge_check && approval_reviewers_required_passed) also used by the pre-merge check. Issue #6022: changed_files/additions/deletions are backfilled from pulls files when the provider omits them (GitCode does not return change stats on /pulls/{number}); the total follows the same rule as pulls files (provider total first, otherwise the fully paged count). When upstream genuinely has no total (2000-file page cap, GitLab overflow=true, unrecognizable shape) or the files fetch fails, the fields are explicit null — never a silent 0. A null `pulls files._pagination.changed_files` only means that single page cannot determine the total; this endpoint's paged count is the authoritative value in that case. Issue #6032: the per-provider response dialect is normalized by the provider hook before this route reads it, so both endpoints share one neutral shape. Issue #5204: when the recorded head.sha differs from the remote head branch tip (branch deleted and re-created), head.sha is re-synced to the remote tip and a `stale` warning block is attached instead of silently returning the old snapshot. Issue #7549: resource-level 404/410 backoff by (repo, PR, caller, operation); 200 clears it, pr_missing short-circuits with X-Grape-PR-Missing until reset/rebind.")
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
        # Issue #6022：缺统计时由 pulls files 回填（失败降级 null，不阻断 get 主流程）
        _detail = _backfill_pull_stats(_detail, owner, repo, number, user, p)
        # Issue #7171：已合入的 PR 详情对外暴露 landed_sha 与 PR 记录 head 的对账结果，
        # 与合入响应/事件同口径；未合入（无落树 sha）时不追加，避免无意义字段。
        # 必须在 head 重同步之前取 head：重同步会把 head.sha 换成远端当前 tip，与
        # 合入时刻 head 分叉，导致详情口径与合入响应/事件不一致。
        try:
            from src.kernel.landed_sha import event_landed_fields
            _landed = event_landed_fields({"pull_request": _detail})
            if _landed.get("landed_sha"):
                _detail = {**_detail, **_landed}
        except Exception as _le:  # noqa: BLE001 - 详情补充失败不影响取回
            log.warning(f"Issue #7171 pulls get landed_sha enrich skipped "
                        f"{owner}/{repo}#{number}: {_le}")
        # Issue #5204：**先**用远端 tip 重解析 head.sha，再算 merge_readiness——
        # 否则 merge_readiness 仍基于旧 head 快照（QA 指出的顺序缺陷）。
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
                # AC-1：tip 不可解析（unknown/None）时同样落未同步标记，不静默返回旧 sha。
                _detail = mark_head_unresolved(_detail)
        except Exception as _e:  # noqa: BLE001 - 重解析失败不阻断取回
            _detail = mark_head_unresolved(_detail)
            log.warning(f"pulls get head resync skipped {owner}/{repo}#{number}: {_e}")
        # Issue #2324：QA 合并判定与自动合入前置检查共用同一实现（口径一致）。
        from src.api.merge_readiness import evaluate_merge_readiness

        _detail = {**_detail, "merge_readiness": evaluate_merge_readiness(_detail, p)}
    return _detail


def _refresh_mergeable_after_head_sync(owner: str, repo: str, number, token: str,
                                       p: str, detail: dict, ctx: dict) -> dict:
    """head.sha 被替换为新 tip 后，尽力让 provider 重算 mergeable 再落地（Issue #5204）。

    provider 的 ``mergeable``/``can_merge_check`` 是其内部字段，本地无法凭空重算；
    这里在识别到 head 已重建后**重新读取一次** provider 详情：若 provider 已按新
    tip 重解析（返回的 head.sha == 远端 tip），采纳其 mergeable 相关字段并标记
    ``mergeable_source=provider_refreshed``；若仍冻结旧快照，保留原值并标记
    ``mergeable_source=provider_snapshot_stale``（此时 ``stale`` 块已显式告警，
    调用方应改用 ``pulls refresh`` 或等待 provider 重解析）。失败 fail-open。
    """
    remote = str(ctx.get("remote_sha") or "")
    try:
        _fresh = _vcs_req(p, "GET",
                          _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
    except Exception as _e:  # noqa: BLE001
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
def refresh_pull(owner: str, repo: str, number: int, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    _token = _repo_token(owner, repo, user, p)
    # POST 但只读上游（重读 PR 详情 + 本地 head 同步）：关联仓按 read 放行，其余写面不放开。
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
            # Issue #5204：head 已重建 → 用 compare 取新 tip 的提交列表，
            # 避免调用方继续看到 MR 快照里的旧 commits。
            _cmp = _pull_compare(owner, repo, _ctx, _token, p)
            if _cmp and isinstance(_cmp.get("commits"), list):
                _commits = _cmp.get("commits")
                _commits_refreshed = True
    from src.api.merge_readiness import evaluate_merge_readiness

    _detail = {**_detail, "merge_readiness": evaluate_merge_readiness(_detail, p)}
    # ``refreshed`` 仅在 head.sha 真正被替换为新 tip 时为真；head 分支缺失等
    # 只告警不刷新的场景保持 False（QA 指出原 bool(_before) 语义误导）。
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


@router.patch("/{owner}/{repo}/pulls/{number}", operation_id="gitrepo_pulls_update", summary="Update pull request",
              description=("Updates a pull request (title/body/labels/state). `state` accepts open/closed and "
                           "is forwarded to the provider PATCH body (empty = unchanged); providers without "
                           "state semantics keep returning the unchanged pull request. "
                           + _agent_pull_update_scope_note()),
              openapi_extra=_pulls_update_openapi_extra())
def update_pull(owner: str, repo: str, number: int, body: PRUpdateBody,
                user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #4439：PR body 不再追加 grape-auto-comment 标记——写入 body 与入参
    # 逐字节一致，多轮 update 回写不再逐次补写（原 #372 §30 旧行为会让回读
    # 永远带标记）。pull_request_updated 回声判定走 outbound_ledger 台账编号键
    # 对账（本函数下方记 "pr" 台账），不依赖正文标记；存量带标记正文的对账
    # 兼容见 outbound_ledger.strip_marker / content_hash_md5（保持不动）。
    # 能力按字段面收窄为 pulls:update：关联仓放行本任务 PR 的 title/body，建 PR / 合并仍
    # 走 pulls:write（关联仓不授权）。下方字段白名单与归属判定在同一请求内继续收口。
    _capability_guard(owner, repo, user, p, CAP_PULLS_UPDATE)
    _body = body.body or ""
    # Issue #6025：会话 token 走字段受限写通道——只有 `_AGENT_PR_UPDATABLE_FIELDS`
    # 内的字段下发上游。用户级字段各有专用 403（reason/required_credential/next_step）：
    # labels（标签，Issue #6383 按 Spec v2 收回）、state（关闭/重开）、
    # allow_cross_issue（跨单写入的显式旁路，Issue #6383）。
    # 非法 state 由下方 B3② 校验统一返回本地 400（对 agent 而言 403 前置，该 400 分支
    # 对 agent 不可达，人机口径一致）。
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
    # Issue #6025 QA R1（受控执行）：agent 路径补「本链 PR 目标绑定」——与 merge_pull
    # 同款：先取 PR 详情，把 PR 关联 Issue 号（显式 issues 关联优先，无则回退 body 的
    # #N）传给一致性断言。非本链 PR（关联 Issue 不含当前任务 Issue 且无锚点命中）→
    # 409 中止，tk_ 不能再改本仓任意 PR 的 title/body（labels 自 #6383 起归用户级）。
    _pr_detail = None
    if _is_agent:
        _pr_detail = _fetch_pull_detail(owner, repo, number, p,
                                        _repo_token(owner, repo, user, p))
    # Issue #2225：发布前一致性断言（PR 标题/正文主语与当前会话任务一致）。
    # 会话通道不传 allow_cross_issue：该开关会让断言整体短路（#6383 起上面已 403）。
    _release_guard_reject(user, operation=f"pulls update #{number}", title=body.title or "",
                          operation_kind="pulls_update", target_ident=str(number),
                          body=_body, related_issue_nums=_pr_linked_issue_nums(_pr_detail),
                          allow_cross_issue=False if _is_agent else body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    # Issue #6383：归属判定——断言只拦「声明了他号」的 PR，未声明关联 Issue 且台账无
    # 来源任务的 PR 仍会被上面放行，这里把会话写面收回到本任务 PR。
    if _is_agent:
        _foreign = _agent_pull_foreign_denial(user, p, owner, repo, number, _pr_detail)
        if _foreign is not None:
            raise _foreign
    # Issue #4439：写入 body == 入参 body，不再追加 grape-auto-comment 标记。
    # Issue #581：labels 双通道适配（GitHub→数组 / GitCode→逗号字符串透传）；空值过滤语义不变。
    # GitHub "Update a pull request" 端点不接受 labels 字段（真实调用 422），PR 标签
    # 必须走 PATCH /issues/{n}（GitHub PR 复用 issue 元数据端点）——labels 单独拆分请求。
    _labels = _provider_labels(p, body.labels)
    _via_issues = _pr_labels_via_issues(p)
    _gh_labels = _labels if _via_issues else ""
    # B3②：state 前置校验（非法值本地 400，不透传上游误导文案）。
    # `_state` 已在上方 Issue #6025 通道判定处计算一次，此处复用（QA Nit：不再重复计算）。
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
        # GitHub 通道：labels 走 issue 元数据端点（数组格式），结果并入返回体
        _labels_resp = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/issues/{number}", None, p),
                                _repo_token(owner, repo, user, p), {"labels": _gh_labels})
        if isinstance(resp, dict) and isinstance(_labels_resp, dict):
            resp = {**resp, "labels": _labels_resp.get("labels", _gh_labels)}
    # Issue #453 台账（S25，第十一轮补漏）：agent 改 PR → pull_request_updated 回声对账
    # Issue #6911：另记一条 pr_write 归属旁证（改 PR 也算「同会话写过该 PR」）。
    # 不改写 "pr" 行的 origin_task：那一列表达「谁建了这条 PR」，update 借用会污染自合闸门。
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
def unlink_pull_issue(owner: str, repo: str, number: int, issue_number: int,
                      user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #728：关联解除端点（幂等、双参数显式校验——PR 号 + Issue 号均为路径参数）。
    _capability_guard(owner, repo, user, p, CAP_PULLS_UNLINK)
    _token = _repo_token(owner, repo, user, p)
    if not _pflag(p, "PR_ISSUE_LINK_NATIVE"):
        # 无原生 PR↔Issue 关联存储的平台（GitHub / GitLab / Gitee）幂等 no-op。
        # 判定走能力位，不再比较平台名（过去 gitcode 以外的平台一律落这里）。
        return {"unlinked": False, "pr_number": number, "issue_number": issue_number,
                "reason": f"provider {p} has no native PR-Issue association "
                          f"(PR_ISSUE_LINK_NATIVE=false)"}
    # 1. GET PR 详情，校验关联存在（不存在 → 幂等成功，不发 PATCH）
    pr = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token)
    _issues = pr.get("issues") if isinstance(pr, dict) else None
    _nums = [it.get("number") for it in _issues
             if isinstance(it, dict) and isinstance(it.get("number"), int)] if isinstance(_issues, list) else []
    if issue_number not in _nums:
        return {"unlinked": False, "pr_number": number, "issue_number": issue_number,
                "reason": "association not found"}
    # 2. PATCH 剩余关联（inner_issue_nums 复用 gitcode 关联编码 o/r#N；清空传空串）
    _remaining = [n for n in _nums if n != issue_number]
    _inner = ",".join(f"{owner}/{repo}#{n}" for n in _remaining)
    resp = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/pulls/{number}", None, p), _token,
                    {"inner_issue_nums": _inner})
    # Issue #453 台账（对齐 update_pull：PR 变更入账，best-effort 不阻断）
    try:
        from src.kernel.outbound_ledger import record_outbound
        record_outbound(p, _repo_key_for(p, owner, repo), "pr", str(number),
                        issue_number=str(issue_number))
    except Exception as _e:
        log.warning(f"outbound_ledger record (unlink_pull_issue) failed: {_e}")
    return {"unlinked": True, "pr_number": number, "issue_number": issue_number,
            "remaining_issue_nums": _remaining, "pr": resp}


def _fetch_pull_detail(owner: str, repo: str, number: int, p: str,
                       token: str) -> dict | None:
    """best-effort 取 PR 详情：成功返回 dict，上游异常返回 None。

    合入门禁对该 None fail-open（不破坏合入可用性）；PR 归属判定 fail-closed
    （见 ``_agent_pull_foreign_denial``，A9）。


    供合入门禁与 base 快照复用同一次响应，避免合入路径重复 GET 同一 PR。
    """
    try:
        _detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        return _detail if isinstance(_detail, dict) else None
    except Exception as _e:
        log.warning(f"qa gate: pull detail fetch failed (fail-open) "
                    f"{owner}/{repo}#{number}: {_e}")
        return None


def _pr_own_issue_num(pr_detail) -> int:
    """PR 自身实现的 Issue 号（head 分支 ``feat/issue-N``）；解析不到返回 0。"""
    if not isinstance(pr_detail, dict):
        return 0
    _ref, _ = _pull_head_value(pr_detail)
    _m = _re.search(r"feat/issue-(\d+)", _ref or "")
    return int(_m.group(1)) if _m else 0


def _pre_merge_landed_sha_gate(owner: str, repo: str, number: int, p: str,
                               token: str, repo_key: str,
                               pr_detail: dict | None = None) -> tuple[str, dict]:
    """合入前 landed_sha 发起快照门禁（Issue #7171，CS1-01 抽出助手）。

    重读源分支 tip 作为落树基准，与 PR 记录的 head.sha 比对：
    - 一致 → 放行；
    - 不一致 → 按 ``GRAPE_MERGE_LANDED_SHA_MODE`` 告警或 409 阻断；
    - tip 不可解析 → block 模式阻断，alarm 模式告警。

    返回 ``(head_at_merge_sha, snapshot_fields)`` 供 post-merge 对账复用。
    """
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
    """合入前 QA 结论门禁（Issue #1739）：qa 最新结论 fail 时标注并 409 阻断。

    - 关联集合只认显式 issues 关联、PR 自身 Issue（head=``feat/issue-N``）与
      声明式正文（fixes/closes/修复/关联/关闭 #N）；引用性提及不参与门禁（Issue #6585）；
    - 被审 head 与 PR 当前 head 不一致 / 任一侧缺失 → stale，fail-open 放行并留痕；
    - 仅「显式关联 + 被审 head == 当前 head + verdict=fail」三者同时成立才拦截；
    - ``pr_detail``/``detail_loaded``：复用调用方已取得的 PR 详情，避免重复请求；
    - 查询异常（PR 详情 404/502 等）fail-open，不破坏合入可用性。
    """
    from src.api.merge_gate import record_gate_log
    from src.api.qa_gate import (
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
        # Issue #6585：显式关联优先。无显式关联时取 PR 自身 Issue；仍无则只解析
        # 声明式正文。正文全文 #N 回退会把「参照 #N」这类背景引用误当关联单，
        # 让无关 Issue 的旧 fail 结论拦住干净 PR。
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
    # Issue #6585：逐单比对被审 head 与 PR 当前 head。rebase 后旧 head 的 fail
    # 不再拦截；head 缺失（老事件无该字段/上游未给）按 stale-unknown 放行。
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


# ===================== Issue #2492：rebase 合入失败的中文结构化提示 =====================
# 上游变基失败原文形如 `Something went wrong during merge: rebase failed: conflict ... commit "abc1234"`
# ——Issue #549/#558 的透传设计让调用方只能看到英文裸串。此处仅对 rebase 合入做归类：
# 命中冲突特征 → 中文结构化提示（原因/冲突提交 sha/建议），原文降级到 detail 子字段与日志；
# 未命中 → 兜底中文提示并保留原文；merge/squash 路径完全不进入本逻辑（回归安全）。
_REBASE_CONFLICT_SHA_RE = _re.compile(r'commit\s+"([0-9a-f]{7,40})"')
_REBASE_MERGE_SUGGESTION = ("同步目标分支并解决冲突后重试，或改用常规合并（merge_method=merge）")


def _merge_upstream_message(exc: HTTPException) -> str:
    """取合入失败的上游原始 message（detail 为 dict 取 message，否则整体转文本）。"""
    _d = getattr(exc, "detail", None)
    if isinstance(_d, dict):
        return str(_d.get("message") or "")
    return "" if _d is None else str(_d)


def _classify_rebase_merge_failure(message: str) -> tuple[bool, list[str]]:
    """rebase 合入失败归类：返回 (是否变基冲突, 冲突提交 sha 列表)。

    冲突特征 = 同时含 ``rebase`` 与 ``conflict``/``conflicting``（上游存在两种文案形态）；
    冲突提交 sha 取自 ``commit "<sha>"``，去重保序。
    """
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
    """把上游 rebase 合入失败改写为中文结构化 HTTPException（状态码沿用上游语义）。

    原文不丢弃：进 ``detail.upstream_message`` 与日志（维护者溯源需要）。
    """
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
    """合入回执终裁词：关联 Issue 的 QA 结论全 pass → 通过；否则按合入事实记已合入。

    合入路径只保证「没有 QA fail」（``_pre_merge_qa_gate`` 在此前已放行），不保证
    确实存在一条 pass——没有 QA 结论的纯人工合入不能写成「通过」。
    """
    from src.domains.runtime.pipeline.verdict_comment import (
        VERDICT_MERGED, VERDICT_PASS, verdict_from_qa)
    try:
        from src.api.qa_gate import latest_qa_event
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
    except Exception as _e:  # noqa: BLE001 - 结论读取失败按合入事实记已合入
        log.warning(f"Issue #6584 merge terminal verdict lookup failed "
                    f"{owner}/{repo}#{number}: {_e}")
    return VERDICT_MERGED


def _post_merge_verdict_comment(p: str, owner: str, repo: str, number: int,
                                reviewed_head: str, merge_head: str, token: str,
                                verdict: str | None = None) -> dict:
    """合入后补发终裁评论（Issue #6584）；失败返回结构化原因，不抛错吞掉。

    正文由 ``pipeline.verdict_comment`` 统一构造（verdict/reviewed_head/merge_head
    与幂等标记）。``reviewed_head``/``merge_head`` 为空时不发送——缺 head 的终裁
    评论无法取证，宁可结构化报告失败也不落一条空凭据。PR 评论通道 404/405 时先解析
    唯一关联 Issue 再回退（Issue #6615：PR 与 Issue 号段独立，同号回退会写错对象），
    并显式标注 ``target_object=issue`` / ``cross_issue=true``；无关联或歧义 fail-closed。
    """
    from src.domains.runtime.pipeline.verdict_comment import (
        VERDICT_PASS, build_verdict_body)
    _reviewed = str(reviewed_head or "").strip()
    _merged = str(merge_head or "").strip()
    if not _reviewed or not _merged:
        return {"ok": False, "stage": "identity",
                "reason": "missing_verdict_heads",
                "message": "reviewed_head/merge_head 为空，未发送终裁评论（须含可取证 head）",
                "reviewed_head": _reviewed, "merge_head": _merged}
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
            return {"ok": False, "stage": "create", "http_status": status,
                    "reason": "verdict_comment_create_failed",
                    "message": str(getattr(exc, "detail", exc))[:400],
                    "fallback": fallback}
        _linked, _lookup_status, _lookup_err = _resolve_pull_linked_issue(
            p, owner, repo, number, token)
        if _lookup_err is not None:
            return {"ok": False, "stage": "fallback_lookup", "http_status": status,
                    "lookup_status": _lookup_status,
                    "reason": "verdict_comment_linked_issue_unresolved",
                    "message": ("PR detail fetch failed; fail-closed, no verdict "
                                "comment written"),
                    "fallback": fallback}
        if _linked is None:
            return {"ok": False, "stage": "fallback_lookup", "http_status": status,
                    "reason": "verdict_comment_no_linked_issue",
                    "message": ("no unambiguous linked Issue; fallback to "
                                "/issues/{PR number}/comments forbidden"),
                    "fallback": fallback}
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
            return {"ok": False, "stage": "create_fallback",
                    "http_status": getattr(exc2, "status_code", None),
                    "reason": "verdict_comment_fallback_failed",
                    "message": str(getattr(exc2, "detail", exc2))[:400],
                    "fallback": fallback}
    comment_id = _pull_comment_numeric_id(resp)
    if comment_id is None:
        return {"ok": False, "stage": "identity", "reason": "unverified_comment_id",
                "message": "上游合并后评论创建未返回数字 note_id",
                "upstream_response": _redact_upstream_snippet(resp),
                "fallback": fallback}
    readback = _readback_comment_by_id(p, owner, repo, target_number, target_scope,
                                       comment_id, token)
    if readback is None:
        return {"ok": False, "stage": "readback", "reason": "verdict_comment_not_persisted",
                "comment_id": str(comment_id),
                "message": "终裁评论返回 id 但按 id 回读不到",
                "fallback": fallback}
    return {"ok": True, "comment_id": str(comment_id),
            "target_scope": target_scope, "fallback": fallback}


@router.put("/{owner}/{repo}/pulls/{number}/merge", operation_id="gitrepo_pulls_merge",
            summary="Merge pull request",
            description="Merges a pull request; returns {merged, sha} plus Issue #7171 landed_sha consistency fields (landed_sha/head_sha_at_merge/recorded_head_sha/source_branch_tip_sha/landed_sha_status/landed_sha_mismatch/landed_sha_reason). The merge initiation re-reads the source branch tip as the landing basis instead of the PR-recorded head.sha; a stale recorded head is recorded as head_snapshot_stale (alarm by default, block when GRAPE_MERGE_LANDED_SHA_MODE=block). Post-merge the landed commit is compared to the head at merge time: commit-graph containment marks content inclusion, a landed commit that is an ancestor of head (older snapshot) sets landed_sha_mismatch=true and is logged, and differing trees alone stay unverified because merge/squash/rebase commits built on an advanced base carry that base in their tree. PR head.sha is NOT the landed content — downstream must check landed_sha. Optional body: merge_method (merge/squash/rebase, default merge) and title (custom merge commit title), passed through to the provider merge endpoint. Upstream failures (e.g. 405 not mergeable) return the upstream status code with the full error message. Issue #2492: merge_method=rebase failures are classified — a rebase conflict returns a Chinese structured detail (reason=rebase_conflict, conflict_commits, suggestion, upstream_message) and any other rebase failure returns a Chinese fallback hint (reason=rebase_failed), both keeping the upstream status code and the raw message in detail.upstream_message; merge/squash failures keep the upstream message untouched. WARNING (live-fire evidence 2026-11-13): an empty body is a REAL merge — GitCode PUT /pulls/{n}/merge with no fields merged the PR with upstream defaults ({merged: true}); there is no dry-run on this endpoint. For a same-task backfill PR that passes the controlled channel (Issue #7276), the response additionally carries a backfill field {allowed, whitelist_hit[], audit_ref}; the controlled channel is gated by env GRAPE_BACKFILL_MERGE_WHITELIST (branch-glob:file-glob,... rules separated by ';' or newline; empty/unset means every same-task self-merge is still denied).")
def merge_pull(owner: str, repo: str, number: int, body: PRMergeBody | None = None,
               user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #558：merge_method/title 透传（空值过滤，缺省保持 body=None 存量行为）
    _capability_guard(owner, repo, user, p, CAP_PULLS_WRITE)
    _payload = None
    if body is not None:
        _filtered = {k: v for k, v in
                     {"merge_method": (body.merge_method or "").strip(),
                      "title": (body.title or "").strip()}.items() if v}
        _payload = _filtered or None
    _token = _repo_token(owner, repo, user, p)
    # Issue #752（M1）：合入前冲突标记扫描门禁——PR 变更文件硬命中 `<<<<<<< `/`    # → 阻断 409（防残留进入基线分支，AC1）；仅孤立 `=======` 软命中 → 告警放行（防误杀
    # markdown 下划线）；扫描自身异常 fail-open。每次决策写合入日志（AC3）。
    from src.api.merge_gate import run_merge_gate, run_post_merge_gate, record_gate_log
    _repo_key = f"{owner}/{repo}"
    # Issue #1739 审查：PR 详情只取一次，base 快照与 QA 门禁复用同一响应。
    _pr_detail = _fetch_pull_detail(owner, repo, number, p, _token)
    # 端到端全 AI：agent 合并先过「本链绑定 + 禁止自审自合」两道，再走既有门禁
    # （QA 结论 / merge readiness / 冲突标记扫描对人机一致生效，不因放开权限而放宽）。
    _backfill_info = None
    if _is_agent_caller(user):
        _release_guard_reject(user, operation=f"pulls merge #{number}",
                              operation_kind="pulls_merge", target_ident=str(number),
                              related_issue_nums=_pr_linked_issue_nums(_pr_detail),
                              owner=owner, repo=repo, provider=p)
        _session_key = str((user or {}).get("session_key") or "")
        _origin = _pr_origin_task(p, owner, repo, number)
        if _origin and _origin == _session_key:
            # Issue #7276：同任务回填 PR 走受控合并通道；三键任一不成立维持现行 403。
            _backfill_info = _evaluate_backfill_merge(
                owner, repo, number, _pr_detail, _token, p, _session_key, user)
            if not _backfill_info.get("allowed"):
                raise _agent_self_merge_denied(number)
        if not _origin:
            log.warning("agent merge without ledger origin_task (legacy/external PR): "
                        f"repo={owner}/{repo} pr={number} "
                        f"task={(user or {}).get('session_key') or ''}")
    # PR #874 审查修正：合入前记录 base 分支 sha（post-merge compare 扫描的起点）
    _base_info = {"ref": "", "sha": ""}
    _base = (_pr_detail or {}).get("base") if isinstance(_pr_detail, dict) else None
    if isinstance(_base, dict):
        _base_info = {"ref": _base.get("ref") or "", "sha": _base.get("sha") or ""}
    # Issue #7171：合入发起时重读源分支 tip 作为落树基准，不把 PR 对象记录的
    # head.sha 当已合入内容。CS1-01：门禁逻辑抽出为 _pre_merge_landed_sha_gate。
    _head_at_merge_sha, _snapshot_fields = _pre_merge_landed_sha_gate(
        owner, repo, number, p, _token, _repo_key, pr_detail=_pr_detail)
    # Issue #1739：合入前 QA 结论门禁（统一入口见 ``_pre_merge_qa_gate``）。
    _pre_merge_qa_gate(owner, repo, number, p, _token, _repo_key,
                       pr_detail=_pr_detail, detail_loaded=True)
    # Issue #2324：自动合入前置检查复用统一合并判定（mergeable && can_merge_check &&
    # approval_reviewers_required_passed），任一不满足即 409 并列出缺失项，防 mergeable 误放行。
    from src.api.merge_readiness import (
        NOT_MERGEABLE,
        PENDING_REVIEW,
        UNKNOWN,
        evaluate_merge_readiness,
    )

    # Issue #5514：显式传入的快照优先；缺省时从事件账本自动取最近派发快照，
    # 使「基线推进导致快照失配」的合入拦截成为默认生效，而非 opt-in。
    _target_base_sha = str(getattr(body, "target_base_sha", "") or "").strip()
    if not _target_base_sha:
        _target_base_sha = _dispatch_base_snapshot(_repo_key, _pr_detail)
    _readiness = evaluate_merge_readiness(
        _pr_detail, p, target_base_sha=_target_base_sha)
    if _readiness.get("verdict") in (PENDING_REVIEW, NOT_MERGEABLE):
        record_gate_log(_repo_key, number, "pre_merge_readiness", "blocked", _readiness)
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": f"merge blocked by merge readiness gate (Issue #2324): "
                       f"{_readiness.get('summary')}",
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
        # 命中文件清单入 message（承接基线分支 Issue #754 语义：报告 path(markers)）
        _files = ", ".join(f"{_p}({_n})" for _p, _n in (_gate.get("hard_hits") or {}).items())
        _msg = (f"merge blocked by conflict-marker gate (Issue #752): "
                f"unresolved merge conflict markers found in PR changed files: {_files}")
        # 阻断留痕①（承接 Issue #754）：台账 pr_merge_blocked，best-effort 不影响阻断本身
        try:
            from src.kernel.outbound_ledger import record_outbound
            record_outbound(p, _repo_key_for(p, owner, repo), "pr_merge_blocked", str(number),
                            issue_number=str(number), origin_channel="api")
        except Exception as _le:
            log.warning(f"outbound_ledger record (pr_merge_blocked) failed: {_le}")
        # 阻断留痕②（承接 Issue #754）：PR 评论 best-effort（GitCode /pulls、GitHub /issues 通道）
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
        # Issue #2492：仅 rebase 合入失败做中文归类改写；merge/squash/缺省保持原文透传。
        if (_payload or {}).get("merge_method") == "rebase":
            raise _rebase_merge_failure(_merge_exc, owner, repo, number)
        raise
    if _backfill_info is not None and _backfill_info.get("allowed"):
        # Issue #7276：放行审计只在合入成功后落终态，后续门禁 409 时台账不记 allowed。
        _backfill_info["audit_ref"] = _record_backfill_merge_audit(
            p, owner, repo, number, _session_key, _BACKFILL_MERGE_ALLOWED, user,
            base_ref=str(_backfill_info.get("base_ref") or ""),
            whitelist_hit=list(_backfill_info.get("whitelist_hit") or []))
    # Issue #752（M1，PR #874 审查修正）：合入后扫描 base 分支合入结果（pre-merge base sha
    # → 合入后 tip 的 compare diff）——覆盖自动复测等旁路写入 base 分支的残留（PR files
    # 复扫永远与 pre_merge 同结果，检不出旁路）；命中告警+日志（合入已完成无法回滚，
    # 人工裁决），未命中记录 passed。fail-open 不影响返回。
    _merge_sha = resp.get("sha") or "" if isinstance(resp, dict) else ""
    # Issue #7171：落树核对——实际合入 sha 与合入时刻 head 比对。提交图关系可判定时
    # 以关系为准，关系定不了再读提交树作正向证据。合入已在上游完成、无法回滚，故偏差
    # 显式告警并把真实 landed_sha 写入响应与合入日志，不允许静默分叉。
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
    # Issue #6584：合入回执必须落一条可回读的终裁评论；落评论失败不得静默，
    # 在响应 verdict_comment 里带出失败阶段与原因（合入本身已成功，不回滚）。
    _reviewed_head = ""
    _detail_head = (_pr_detail or {}).get("head") if isinstance(_pr_detail, dict) else None
    if isinstance(_detail_head, dict):
        _reviewed_head = str(_detail_head.get("sha") or "")
    try:
        _verdict_comment = _post_merge_verdict_comment(
            p, owner, repo, number, _reviewed_head, str(_merge_sha or ""), _token,
            verdict=_merge_terminal_verdict(p, owner, repo, number, _pr_detail))
    except Exception as _vc_e:  # noqa: BLE001 - 合入已完成，评论异常不得回滚/遮蔽回执
        _verdict_comment = {"ok": False, "stage": "exception",
                            "reason": "verdict_comment_exception",
                            "message": str(_vc_e)[:400]}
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
    # Issue #453 台账（S25）：合并 PR → pull_request_merged 回声对账（VcsApiClient.merge_pr
    # 已入账，网关直调路径此处分账）
    try:
        from src.kernel.outbound_ledger import record_outbound
        record_outbound(p, _repo_key_for(p, owner, repo), "pr_merge", str(number),
                        issue_number=str(number))
    except Exception as _e:
        log.warning(f"outbound_ledger record (merge_pull) failed: {_e}")
    # Issue #7171：响应恒携带 landed_sha 与合入时刻 head 对账字段（上游未返回 sha
    # 时 landed_sha="" + status=unknown，显式 unresolved，不伪装成功）。
    if isinstance(resp, dict):
        resp = {**resp, **_landed_fields}
    if _backfill_info is not None and isinstance(resp, dict):
        # Issue #7276：回填通道结构化回执——下游据此把 publish.json needs_manual 置 false。
        resp = {**resp, "backfill": {
            "allowed": bool(_backfill_info.get("allowed")),
            "whitelist_hit": list(_backfill_info.get("whitelist_hit") or []),
            "audit_ref": str(_backfill_info.get("audit_ref") or ""),
        }}
    return resp


@router.get("/{owner}/{repo}/pulls/{number}/comments", operation_id="gitrepo_pulls_comments_list",
            summary="List PR comments",
            description="Lists PR comments (paged). Issue #3608: page/per_page (per_page clamped to 100, never 422) "
                        "plus order=asc|desc. Default order=desc returns the newest page first, so a comment just "
                        "created on a long (>20) PR can be read back; order=asc keeps the legacy oldest-first "
                        "paging passthrough (only explicitly supplied page/per_page are sent upstream, so a bare "
                        "order=asc keeps the provider's own default window).")
def list_pull_comments(owner: str, repo: str, number: int, request: Request,
                       page: int = Query(1, ge=1, description="页码（1-based）；order=desc 时为「最新页」起点"),
                       per_page: int = Query(20, ge=1,
                                             description=f"每页条数；默认 20；上限 {_PR_COMMENTS_MAX_PER_PAGE}，超限夹取"),
                       order: Literal["asc", "desc"] = Query("desc",
                                                             description="asc=旧行为（升序分页透传）；"
                                                                         "desc=按时间倒序（默认，回读最新评论）"),
                       user: dict = Depends(get_current_user_or_api_key),
                       p: str = Depends(_provider)):
    _per_page = min(per_page, _PR_COMMENTS_MAX_PER_PAGE)
    # QA round-10 F2（A14）：默认 order 可经 GRAPE_PR_COMMENTS_ORDER_DEFAULT=asc
    # 回切旧行为（破坏性变更已登记 breaking_changes，本开关为消费方过渡期通道）。
    if order == "desc" and os.environ.get("GRAPE_PR_COMMENTS_ORDER_DEFAULT", "desc").strip().lower() == "asc":
        order = "asc"
    _token = _repo_token(owner, repo, user, p)
    _rk, _caller = _pr_read_precheck(owner, repo, number, user, p, "list_pull_comments")
    if order == "asc":
        # Issue #3608：order=asc 保留旧行为——只透传调用方显式给的分页参数。
        # 裸 order=asc（旧调用方未用分页）→ 零 query 参数，上游缺省窗口不变
        # （GitHub 缺省 per_page=30，不能私自压成 20）。
        _params: dict = {}
        if "page" in request.query_params:
            _params["page"] = page
        if "per_page" in request.query_params:
            _params["per_page"] = _per_page
        try:
            _resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/comments",
                                                _params or None, p), _token)
        except HTTPException as _exc:
            _pr_read_note_failure(_rk, number, _caller, "list_pull_comments",
                                  _exc.status_code)
            raise
        _pr_read_note_recovery(_rk, number, _caller, "list_pull_comments")
        return _resp
    # Issue #3608：默认倒序——本地按时间排序后再切片。上游（gitcode/gitee/github）PR 评论
    # 列表不提供通用的排序参数，逐页拉全量（每页 100，安全上限 20 页）后倒序是最小闭环；
    # 逐页短页终止，避免依赖上游 total/静默钳制（同 #1076 判末页口径）。
    try:
        collected = _fetch_pull_comments(p, owner, repo, number, _token)
    except HTTPException as _exc:
        _pr_read_note_failure(_rk, number, _caller, "list_pull_comments",
                              _exc.status_code)
        raise
    _pr_read_note_recovery(_rk, number, _caller, "list_pull_comments")
    if not isinstance(collected, list):
        return collected
    ordered = sorted(collected, key=_pull_comment_sort_key, reverse=True)
    return ordered[(page - 1) * _per_page: page * _per_page]


def _pr_comment_channel_closed_detail(number: int, *, linked_number: int | None,
                                      lookup_status: int | None, lookup_err: Exception | None,
                                      fallback_requested: bool) -> dict:
    """422 detail for an upstream 405 on a PR comment.

    ``linked_issue_status`` distinguishes ``resolved`` / ``none`` / ``lookup_failed`` so the
    caller knows whether a linked Issue exists even when the channel is closed.
    ``fallback_requested`` True means the automatic fallback was asked for but could not be
    completed, so the specific ``pr_comment_*`` code becomes the primary code; False means the
    caller opted into fail-closed (``allow_merged_fallback=false``), the primary code stays
    ``pr_comment_channel_closed`` and the cause travels in ``linked_issue_error_code``.
    """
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
                         "Issue #6615: the fallback resolves the "
                         "unique linked Issue from the structured signals the provider returns "
                         "(issues/inner_issue_nums when present) and the issue-N source branch, "
                         "plus title #N minus the PR's own number, and never uses the PR number or "
                         "body #N references; "
                         "unresolved/ambiguous link returns 422 "
                         "pr_comment_no_linked_issue (or pr_comment_linked_issue_unresolved when the PR detail "
                         "lookup itself fails) without writing to a same-number Issue. "
                         "Issue #3608: the 2xx upstream response is accepted only with a verifiable numeric note_id "
                         "(note_id numeric, or id numeric / digit-only string). A hex-only id is NOT proof of "
                         "persistence (update/delete with it returns 422) and now fails with 502 + reason + redacted "
                         "upstream snippet instead of a silent success; read back with pulls comments list before "
                         "resending.")
def create_pull_comment(owner: str, repo: str, number: int, body: CommentBody,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #372 R4.1: PR 评论同样追加标记
    _capability_guard(owner, repo, user, p, CAP_PULLS_COMMENT)
    # Issue #6835：评论写出前把裸 URL 与中文括号说明断开，避免平台 autolink 吞说明致 404。
    _body = separate_bare_url_description(body.body or "")
    # Issue #2225 P1（QA 裁定 11-16）：PR 评论正文落上游前过一致性断言——正文主语锚点是
    # 其他 Issue（暂存被覆写）→ 409 且无线上写入。PR 号与任务 Issue 号属不同号段空间，
    # 不做 target 比对：PR 号恒不等于任务 Issue 号，比对无判别力且会误杀全部正常 PR 评论；
    # 伪造跨 Issue 正文由 body 主语锚点拦（与 pulls create/update 同口径）。
    _release_guard_reject(user, operation=f"pulls comment #{number}", body=body.body or "",
                          operation_kind="pulls_comment", target_ident=str(number),
                          allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    if "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    # Issue #7179：报告发布侧兜底（同 Issue 评论通道）：同幂等键的报告按 marker
    # 归到单槽，并发发布只落地一条评论。
    _slot_repo_key = _repo_key_for(p, owner, repo)
    _report_slot = _report_slot_precheck(_slot_repo_key, "pulls", number, _body)
    if _report_slot["kind"] == "published":
        return _report_slot_existing_response(_report_slot, _body, number)
    if _report_slot["kind"] == "in_progress":
        raise _report_slot_conflict(_report_slot)
    # Issue #585 Bug 1: GitHub POST /pulls/{n}/comments 是 inline review comment 端点
    # （必填 commit_id/path/line），仅传 body 必然 422；PR 本身是 issue，改用
    # /issues/{n}/comments 发普通 PR 评论（仅需 body），与 GitCode 行为对齐。
    _comments_path = f"/{_pr_comment_endpoint(p)}/{number}/comments"
    _can_fallback = _pr_comment_endpoint(p) != "issues"
    _token = _repo_token(owner, repo, user, p)
    _primary_scope = _pull_comment_primary_scope(p)
    _target_scope = _primary_scope
    # Issue #6584：回退写的是唯一关联 Issue 线程，目标对象已不是 PR；必须显式标注，
    # 不得把跨对象写入伪装成 PR 评论成功。
    _fallback_info = {"used": False, "target_object": "pull_request", "number": number}
    # 台账落点：正常写入 PR；405 回退改写到关联 Issue，两者号段不同须分别记账。
    _ledger_issue = str(number)
    # 回读目标号：正常为 PR 号；405 回退写入关联 Issue 后改用该 Issue 号（否则会拿
    # PR 号去 /issues/{PR}/comments 回读，把已落库的评论判成假 502）。
    _readback_number = number
    try:
        resp = _vcs_req(p, "POST", _vcs_url(owner, repo, _comments_path, None, p),
                        _token, {"body": _body})
    except HTTPException as _e:
        _status = getattr(_e, "status_code", None)
        if _can_fallback and _status == 405:
            # Issue #754: GitCode merged/closed PR POST /pulls/{n}/comments returns 405.
            # Issue #6615: PR and Issue number spaces are independent; 405 fallback must
            # first resolve the linked Issue (structured signal union + title #N, exclude
            # self number, same口径 as pending-merge scan), then write to the unique linked
            # Issue; no link or ambiguous -> fail-closed, never use PR number as Issue number.
            # Issue #6584: track cross-object fallback in _target_scope + _fallback_info.
            # Issue #7056 A14: the fallback is on by default (backward compatible).
            # Pass allow_merged_fallback=false to fail closed with 422 + the closed
            # PR comment channel (and the linked Issue that can still take the comment)
            # instead of silently writing to another object.
            _linked_number, _lookup_status, _lookup_err = _resolve_pull_linked_issue(
                p, owner, repo, number, _token)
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
            # Issue #7056：405 回退的跨对象写入必须打 degraded 标记（含原因），
            # 调用方据 degraded=true + comment_target.used=true 判断「写到了关联 Issue」。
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
    # Issue #3608：上游 2xx 不等于评论落库——必须取得合法数字 note_id 才算成功。
    # 「仅有十六进制 id」是已知假成功形态（用户实测拿该 hex id 调 update 返回 422），
    # 此时返回 502 + 判定原因 + 脱敏响应摘要，杜绝 rc=0 的静默失败。
    _comment_id = _pull_comment_numeric_id(resp)
    _target_object = "pull_request" if _target_scope == "pulls" else "issue"
    if _comment_id is None:
        log.warning(f"Issue #3608 PR comment create unverified on {owner}/{repo}#{number}: "
                    f"no numeric note_id in upstream response")
        _report_slot_release(_slot_repo_key, _report_slot)
        raise HTTPException(status_code=502,
                            detail=_pull_comment_unverified_detail(
                                resp, _target_object, _readback_number))
    # Issue #6584：拿到 id 后还要在写入同通道按 id 单条回读；回读不到即失败。
    # 单条通道不可用时由 `_readback_comment_by_id` 回退同通道列表确认。
    # 回读目标号必须与写入落点同号：405 回退写到关联 Issue 时用 _readback_number，
    # 否则按 PR 号回读会把已成功写入关联 Issue 的评论判为未落库（假 502）。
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
        # Issue #7056：405 回退的跨对象写入必须可被调用方区分——顶层 degraded
        # 与 comment_target 同时给出；显式 allow_merged_fallback=false 时同一入口
        # 返回 422、不写任何对象。
        resp = {**resp, "comment_target": _fallback_info, "degraded": True,
                "degraded_reason": "pr_merged_405"}
    _report_slot_bind(_slot_repo_key, _report_slot, _comment_id, _target_scope,
                      _readback_number)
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
        # Issue #6911：正常 PR 评论另记 pr_write（issue_number=PR 号）作为归属旁证；
        # 405 回退写到关联 Issue 时号段是 Issue，不得记为 PR 证据。
        # 评论成功不等于拥有该 PR：只有先按同一归属判定确属本会话的 PR 才入账，
        # 否则会形成「评论关联仓外来 PR → 借 pr_write 自授权改其 title/body」的链
        # （#6383 的归属阈值在关联仓被绕过）。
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
    """从评论对象取数字 note_id（int 或纯数字 str），其余形态返回 None。"""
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
    """在指定 scope（issues/pulls）把十六进制评论 id 解析为数字 note_id；失败返回 None。"""
    single_base, list_path = _comment_scope_paths(p, scope, number)
    # ① 上游单评论查询（id 路径参数为 string 形态，可透传十六进制 id）
    try:
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"{single_base}/{cid}", None, p), token)
        note_id = _first_digit_id(resp)
        if note_id:
            return note_id
    except HTTPException as e:
        if e.status_code in (401, 403):
            raise
        log.warning(f"Issue #3821 {scope} hex comment_id single lookup failed ({cid}): {e.detail}")
    # ② 回退：评论列表按 id / discussion_id（十六进制同源键）匹配同一评论对象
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
    """Issue #623/#3821：评论 id 兼容数字 note_id 与十六进制 id，按 scope 解析。

    - 纯数字 → 直接返回（零额外请求）；
    - 十六进制 → 先单评论查询，失败回退评论列表按 id/discussion_id 匹配；
    - 不在声明 PR_COMMENT_ID_HEX 的方言 / 无法解析 → 可读 422。
    """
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
    """评论 update/delete 的上游子路径（扁平 vs 带号形态，按 provider 能力位）。"""
    if scope == "issues":
        if _pflag(p, "ISSUE_COMMENT_FLAT_PATH", True):
            return f"/issues/comments/{note_id}"
        return f"/issues/{number}/comments/{note_id}"
    if _pflag(p, "PR_COMMENT_FLAT_PATH", True):
        return f"/pulls/comments/{note_id}"
    return f"/pulls/{number}/comments/{note_id}"


def _comment_scope_paths(p: str, scope: str, number: int | str) -> tuple[str, str]:
    """评论 scope 的（单评论父路径, 列表路径）。

    issues/pulls 均支持扁平单评论端点（/issues|pulls/comments/{id}）；GitLab 等
    方言用带号路径（rewrite_path 再映射为 notes/{id}），由能力位切换。
    """
    if scope == "issues":
        list_path = f"/issues/{number}/comments"
        single_base = "/issues/comments" if _pflag(p, "ISSUE_COMMENT_FLAT_PATH", True) else list_path
        return single_base, list_path
    list_path = f"/pulls/{number}/comments"
    single_base = "/pulls/comments" if _pflag(p, "PR_COMMENT_FLAT_PATH", True) else list_path
    return single_base, list_path


def _pull_comment_primary_scope(p: str) -> str:
    """PR 评论创建同源通道：github=issues（issue 评论端点），其余=pulls。"""
    return "issues" if _pr_comment_endpoint(p) == "issues" else "pulls"


def _resolve_pull_linked_issue(p: str, owner: str, repo: str, number: int,
                               token: str) -> tuple[int | None, int | None, Exception | None]:
    """解析 PR 评论回退的唯一关联 Issue，供终裁与创建两入口复用。

    终裁在评论写入返回 404/405 时调用，创建在返回 405 时调用；取 PR 原始详情后交给
    ``unique_linked_issue`` 统一关联口径，避免任一处自行实现导致口径分叉。返回
    ``(linked, lookup_status, lookup_error)``：``lookup_error`` 非空表示详情读取失败；
    ``linked`` 为空且无错误表示无唯一关联 Issue（fail-closed）。
    """
    try:
        _pr_detail = _vcs_req(
            p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
    except HTTPException as exc:
        return None, getattr(exc, "status_code", None), exc
    from src.domains.runtime.vcs.issue_ref_filter import unique_linked_issue
    return unique_linked_issue(_pr_detail), None, None


def _normalize_comment_id_or_422(comment_id: str) -> str:
    """评论 id 形态归一：数字直传；十六进制返回原文；非法/空 → 可读 422。"""
    import re
    cid = (comment_id or "").strip()
    if not cid:
        raise HTTPException(status_code=422, detail={"code": 422, "message": "comment_id 不能为空"})
    if cid.isdigit():
        return cid
    # 严格十六进制识别：全 hex 字符且至少含一个字母，避免纯数字串误判
    if not re.fullmatch(r"[0-9a-fA-F]+", cid) or not re.search(r"[a-fA-F]", cid):
        raise HTTPException(status_code=422, detail={
            "code": 422,
            "message": "comment_id 非法：仅支持 note_id（数字，推荐）或 create 响应返回的十六进制 id（兼容形态）"})
    return cid


def _resolve_pull_comment_target(p: str, owner: str, repo: str, number: int,
                                 comment_id: str, token: str) -> tuple[str, str]:
    """pulls 评论 update/delete 解析：返回 (数字 note_id, 目标通道 scope)。

    - 数字 id → 直传主通道（与 create 同源），零额外请求；note 类型不符时由
      写入层按 Note type 400 回退另一通道。
    - 十六进制 id → 在主通道与另一通道依次解析，命中即确定创建同源通道。
    """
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
    """向后兼容薄封装（Issue #623 原入口）：仅返回 note_id，不返回通道。"""
    return _resolve_pull_comment_target(p, owner, repo, number, comment_id, token)[0]


def _is_note_type_mismatch_400(exc: HTTPException) -> bool:
    """识别上游「Note type is not correct」400（仅此错误允许通道回退）。"""
    if getattr(exc, "status_code", None) != 400:
        return False
    detail = getattr(exc, "detail", None)
    msg = str(detail.get("message") or "") if isinstance(detail, dict) else str(detail or "")
    _m = msg.lower()
    return "note type" in _m and "not correct" in _m


def _write_pull_comment_note(p: str, method: str, owner: str, repo: str, number: int,
                             note_id: str, token: str, scope: str,
                             body: dict | None = None):
    """Issue #3821：pulls 评论 update/delete 按创建同源通道写上游。

    create 主通道为 /pulls/{n}/comments，merged PR 405 时回退 /issues/{n}/comments；
    上游据此落 review 型（pull note）或 issue 型（issue note）。数字 note_id 无法
    预知来源类型，先按主通道执行，仅在明确 400 "Note type is not correct" 时回退
    另一通道；其他错误原样透传。十六进制 id 已在解析阶段确定通道，通常无需回退。
    仅声明 PR_COMMENT_ID_HEX 的方言（gitcode/gitee v5 同族）启用通道回退。
    """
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
def update_pull_comment(owner: str, repo: str, number: int, comment_id: str, body: CommentBody,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_COMMENT)
    _token = _repo_token(owner, repo, user, p)
    note_id, scope = _resolve_pull_comment_target(p, owner, repo, number, comment_id, _token)
    return _write_pull_comment_note(p, "PATCH", owner, repo, number, note_id, _token, scope,
                                    {"body": separate_bare_url_description(body.body or "")})


@router.delete("/{owner}/{repo}/pulls/{number}/comments/{comment_id}", operation_id="gitrepo_pulls_comments_delete", summary="Delete PR comment", description="Deletes a PR comment by comment id. Issue #563: CLI self-correction for mis-sent PR comments. comment_id accepts the numeric note_id or the hex id returned by the create/list response (gitcode/gitee: resolved to note_id server-side before DELETE; hex is rejected by those upstreams). Issue #3821: routes to the same note channel used at create time (/pulls note vs /issues note for merged-PR fallback).")
def delete_pull_comment(owner: str, repo: str, number: int, comment_id: str,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _capability_guard(owner, repo, user, p, CAP_PULLS_COMMENT)
    _token = _repo_token(owner, repo, user, p)
    note_id, scope = _resolve_pull_comment_target(p, owner, repo, number, comment_id, _token)
    return _write_pull_comment_note(p, "DELETE", owner, repo, number, note_id, _token, scope)


# ===== Issue #6022：PR 变更统计回填 + pulls files 输出形态唯一化 =====

_PULL_FILES_PAGE_SIZE = 100
_PULL_FILES_MAX_PAGES = 20   # 20 × 100 = 2000 文件封顶（与 merge_gate 同口径，防无限翻页）
_PULL_STAT_FIELDS = ("changed_files", "additions", "deletions")

# ── 变更统计回填缓存（复审待决策 A3/A4 的处置）──────────────────────────────
# GitCode 恒不返回统计 ⇒ 每个 pulls get 都要多打一次上游：205 文件 PR 实测
# p50 828ms / p95 887ms（1.38MB 体，纯解析 0.2ms）。按 head sha 缓存完整答案，
# 同一 head 的重复访问零上游开销；head 一变键即失效，无需额外失效逻辑。
# TTL 只兜「上游内容被改而 head 未变」这类不该发生的情形，可用 env 关掉（设 0）。
_PULL_STATS_CACHE: dict = {}          # key -> (stats, expires_at)
_PULL_STATS_CACHE_LOCK = threading.Lock()   # get_pull 在线程池并发执行，读改写必须串行
_PULL_STATS_FETCH_LOCKS: dict = {}          # key -> Lock（回源 single-flight，见 _pull_stats_fetch_lock）
# 锁表上限：与 FastAPI/anyio 默认线程池（40 worker）同量级即可覆盖「同时在建的不同键」；
# 条目只是一个 Lock 对象（几十字节），超限按最老键逐条淘汰，可用 env 调。
_PULL_STATS_FETCH_LOCKS_MAX_DEFAULT = 64
_PULL_STATS_CACHE_MAX = 256
_PULL_STATS_CACHE_TTL_DEFAULT = 600.0
# 降级（全 null）负缓存 TTL：远短于正向 600s——既不把一次上游故障钉 10 分钟，又让同键上
# 排队的并发请求直接短路返回，而不是逐个串行重试（单次上游超时默认 25s，N 个等待者最坏
# N×25s 串行）。设 0 = 关闭负缓存（立即重试）。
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


def _pull_stat_is_int(value) -> bool:
    """统计字段有效值判定：只认 int（bool 是 int 子类，必须排除）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _pull_file_stat_sum(files: list, key: str):
    """逐文件统计求和：无任何有效值时返回 None（不静默当 0），空列表返回 0。"""
    vals = [item[key] for item in files if isinstance(item, dict) and _pull_stat_is_int(item.get(key))]
    if vals:
        return sum(vals)
    return 0 if not files else None


def _pull_page_total(files: list, pagination: dict, page: int, per_page: int):
    """Issue #6022：单页响应可声明的**权威总数**（get/files 两侧同一推导，一处收口）。

    只在总数确知时给值，否则 ``None``（禁止把页内条数冒充总数）：
    - 上游给总数（分发层/钩子归一出的 ``_pagination.changed_files``）→ 上游值，任一页同一值；
    - ``page == 1`` 且本页条数**不等于**请求页大小 → 本页即全量（数据流已结束，或上游
      根本没有分页），本页条数即全量条数。GitCode v5 实测就是后者：无论
      ``page``/``per_page`` 传什么，``/pulls/{n}/files`` 都返回**同样的全量数组**
      （205 文件 PR 传 per_page=100 仍返回 205 条），分页参数是空参；
    - 其余（``page > 1`` 只见一页、``page == 1`` 且恰好满页可能被截断）→ ``None``。
    """
    total = pagination.get("changed_files")
    if _pull_stat_is_int(total):
        return total
    if page == 1 and len(files) != per_page:
        return len(files)
    return None


def _pull_files_hook(provider: str):
    """provider「PR 变更文件列表」响应归一钩子（无钩子 → ``None``，上游原样进形态识别）。

    与仓库树/文件内容的 ``tree_url``/``normalize_*`` 钩子同形态：方言（字段名、单次全量/
    截断语义）由 provider 模块收口，路由层只做平台无关的形态识别。内置 gitlab 与自建
    GitLab 方言卡都经 ``_provider_module`` 拿到同一钩子（自建卡是族模块代理）。
    """
    mod = _provider_module(provider)
    hook = getattr(mod, "normalize_pull_files", None) if mod is not None else None
    return hook if callable(hook) else None


def _pull_files_payload(resp, provider: str):
    """从上游响应提取 ``(files, pagination, truncated)``；形态不可识别返回 ``(None, {}, False)``。

    先过 provider 归一钩子（如 GitLab 把 ``/merge_requests/{iid}/changes`` 响应归一成
    ``{files: [...], _pagination: {...}}``，Issue #6032），再做**平台无关**的形态识别：
    顶层数组 / ``{files: [], _pagination: {...}}``。其余形态（错误回显 ``{"ok": true}``、
    ``{files: null}``、字符串等）一律视为**未知**：调用方必须显式 null，禁止退化成
    「0 变更」（Issue #6022 QA Required-1）。

    ``truncated=True`` 表示上游自报**变更集本身被截断**（钩子以中性 ``truncated`` 标出）：
    条数既不是总数，逐文件汇总也不完整 → 两侧都不得据此出数（QA 建议项 3）。
    """
    hook = _pull_files_hook(provider)
    if hook is not None:
        try:
            resp = hook(resp)
        except Exception as e:  # noqa: BLE001 - 归一失败按「未知形态」显式 null，不阻断端点
            log.warning(f"pulls files: provider normalize hook failed ({provider}): {e}")
            return None, {}, False
    if isinstance(resp, list):
        return [item for item in resp if isinstance(item, dict)], {}, False
    if not isinstance(resp, dict):
        log.warning(f"pulls files: unexpected upstream shape {type(resp).__name__}; treated as unknown")
        return None, {}, False
    pagination = resp.get("_pagination")
    pagination = dict(pagination) if isinstance(pagination, dict) else {}
    raw = resp.get("files")
    if not isinstance(raw, list):
        log.warning(f"pulls files: upstream dict without a files list "
                    f"(keys={sorted(str(k) for k in resp)[:8]}); treated as unknown")
        return None, {}, False
    files = [item for item in raw if isinstance(item, dict)]
    return files, pagination, resp.get("truncated") is True


def _pull_files_fetch_all(owner: str, repo: str, number: int | str, p: str, token: str):
    """分页拉取 PR 变更文件全量，返回 ``(files, changed_files_hint, complete)``。

    ``complete=True`` 仅表示「逐文件条数与上游总数不矛盾，汇总可信」：
    - 拿到上游总数并已收满 → complete；
    - 上游无总数且出现短页/超长页（数据流结束、或上游根本没在分页）→ complete；
    - 本页无新增条目（上游对任何 page 返回同一份数据）→ 数据流结束，complete；
    - 上游总数大于实际条数（短页口径不符）、页数封顶仍满页、或上游形态不可识别
      → ``complete=False``（无总数可用时统计不可信，调用方须显式 null）。

    ⚠️ 结束条件必须同时覆盖「上游忽略分页参数」：GitCode v5 的 ``/pulls/{n}/files``
    实测无论 ``page``/``per_page`` 传什么都返回同一份全量数组（205 文件 PR 亦然）。
    只按 ``len(batch) < per_page`` 收尾会让这类上游被翻满 20 页、每页重下一份全量
    （205 文件 ≈ 1.38MB × 20 ≈ 27MB），且 final ``complete=False`` 把统计打成 null。

    出口即落地 ``.patch.diff`` 契约（与路由侧同一归一键，``warn=False``）：merge gate /
    files_enrich 等非路由消费方读的是 ``patch.diff``，GitLab 的 ``/changes`` 方言把
    diff 放在**顶层** ``.diff``，不在此收敛则闸门冲突扫描恒空（Issue #6031 QA）。
    """
    files: list = []
    seen: set = set()
    hint = None
    complete = False
    for page in range(1, _PULL_FILES_MAX_PAGES + 1):
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/files",
                                           {"page": page, "per_page": _PULL_FILES_PAGE_SIZE}, p),
                        token)
        batch, pagination, truncated = _pull_files_payload(resp, provider=p)
        if batch is None:
            # 形态不可识别 → 统计未知（显式 null），不再继续翻页碰运气
            break
        if truncated:
            # 上游自报变更集被截断（钩子已归一为中性 truncated）：单次全量不成立，
            # 翻页也补不齐 → complete 保持 False（总数与逐文件汇总均显式 null）
            break
        batch = _normalize_pull_files_diff(batch, warn=False)
        # Issue #6112：分页全量出口与路由侧共用同一 status 投影，避免 files_enrich/
        # 合并闸门读到未回填的文件列表（同一上游的两个消费路径不能再分叉）。
        batch = _project_pull_files_status(batch)
        if hint is None and _pull_stat_is_int(pagination.get("changed_files")):
            hint = pagination["changed_files"]
        added = 0
        for item in batch:
            # 去重键只认平台无关字段（filename 由 provider 钩子保证）；无 filename 时按整条内容
            key = (item.get("filename") or json.dumps(item, sort_keys=True, default=str))
            if key in seen:
                continue
            seen.add(key)
            files.append(item)
            added += 1
        if hint is not None and len(files) >= hint:
            complete = True
            break
        # 结束判据（顺序敏感）：
        #   ① 本页无新增 → 上游对任何 page 返回同一份数据（GitCode 实测），已收全；
        #   ② 本页条数 != 请求页大小 → 数据流结束（短页），或上游无视分页返回全量（超长页）。
        if added == 0 or len(batch) != _PULL_FILES_PAGE_SIZE:
            if len(batch) > _PULL_FILES_PAGE_SIZE:
                log.debug(f"pulls files: upstream ignores pagination "
                          f"({owner}/{repo}#{number} page={page} got {len(batch)} "
                          f"> per_page={_PULL_FILES_PAGE_SIZE}); treating as full set")
            complete = hint is None or len(files) >= hint
            break
    return files, hint, complete


def _pull_stats_from_files(owner: str, repo: str, number: int | str, p: str, token: str) -> dict:
    """由 pulls files 汇总变更统计；总数可用则以总数为准，汇总不可信 → 显式 null。"""
    files, hint, complete = _pull_files_fetch_all(owner, repo, number, p, token)
    if not complete:
        # 分页被截断 / 总数与逐文件条数矛盾：总数可用则保留上游总数，逐文件汇总显式 null
        return {"changed_files": hint, "additions": None, "deletions": None}
    changed = hint if hint is not None else len(files)
    return {"changed_files": changed,
            "additions": _pull_file_stat_sum(files, "additions"),
            "deletions": _pull_file_stat_sum(files, "deletions")}


def _pull_stats_cache_key(owner: str, repo: str, number, p: str, detail: dict,
                          user: dict | None = None) -> str:
    """统计缓存键：`(provider, owner, repo, number, head sha, 读权限桶)`。

    - **head sha** 定位版本：变更集只随 head 变，head 不变即同一答案；拿不到 head sha 时
      返回空串（不缓存）——宁可多打一次上游，也不拿别的版本的数字充数；
    - **读权限桶**沿用同文件 `_issues_cache_scope` 的既定口径（bot 单桶 / chat 一用户一桶）：
      命中跨桶缓存会跳过上游鉴权，而 `pulls get` 的 files 拉取正是用调用方自己的 token；
    - owner/repo 按 `_issues_cache_key` 口径 `lower()`，避免大小写差异生成两条键。
    """
    head = detail.get("head")
    sha = str(((head or {}).get("sha") if isinstance(head, dict) else "") or "").strip()
    if not sha or sha.lower() in ("none", "null"):
        return ""
    scope = _issues_cache_scope(user or {})
    return (f"{p}:{(owner or '').lower()}/{(repo or '').lower()}#{number}"
            f"@{sha}:{scope}")


def _pull_stats_cached(key: str):
    """读缓存（持锁：FastAPI 在同步线程池里并发执行 get_pull，读改写必须串行）。"""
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
    """落一条缓存（替 key，TTL 由调用方决定）；ttl<=0 = 不落。

    ``keep_complete=True``：该键已有**未过期的完整**（三字段均非 null）条目时放弃本次写入
    （返回 ``False``）。只给负缓存用：锁表满淘汰在飞锁后同一键可能同时存在两把锁
    （见 `_pull_stats_fetch_lock`），一败一成并发时，失败方的全 null 不得覆盖刚写成的
    完整答案（否则 15s 内 PR 统计恒 null）。正向覆盖负向是收敛方向，不需要该保护。
    """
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
            # 简单淘汰：先清过期项，仍超限就整体清空（统计缓存可再生，不值得维护 LRU 链表）。
            # 快照 `list(...)` 后再删除：直接对 `.items()` 推导 + pop 会在并发写时抛
            # 「dictionary changed size during iteration」。
            now = time.time()
            for k in list(_PULL_STATS_CACHE):
                if _PULL_STATS_CACHE.get(k, (None, 0.0))[1] < now:
                    _PULL_STATS_CACHE.pop(k, None)
            if len(_PULL_STATS_CACHE) >= _PULL_STATS_CACHE_MAX:
                _PULL_STATS_CACHE.clear()
        _PULL_STATS_CACHE[key] = (dict(stats), now + ttl)
        return True


def _pull_stats_cache_put(key: str, stats: dict) -> None:
    """写正向缓存（只缓存**完整**答案；降级结果走 `_pull_stats_fail_put` 的短 TTL 负缓存）。"""
    if any(stats.get(k) is None for k in _PULL_STAT_FIELDS):
        return
    _pull_stats_cache_store(key, stats, _pull_stats_cache_ttl())


def _pull_stats_fail_put(key: str, stats: dict) -> None:
    """写**负缓存**（降级全 null，短 TTL）：同键排队的并发请求直接短路返回，不再逐个串行重试。

    正向 TTL 600s 会把一次上游故障钉 10 分钟，所以降级结果只活 `GRAPE_PULL_STATS_FAIL_TTL_S`
    （默认 15s）；设 0 = 关闭负缓存（等待者醒来即重试）。

    ``keep_complete=True``：同键已有未过期的完整条目时**不写**。锁表满会淘汰在飞锁
    （`_pull_stats_fetch_lock`），此后同键可有两把锁并发回源——失败方不得把成功方刚写成
    的完整答案覆盖成全 null（CS7-10）。
    """
    _pull_stats_cache_store(key, stats, _pull_stats_fail_ttl(), keep_complete=True)


def _pull_stats_fetch_lock(key: str):
    """同一缓存键的**回源 single-flight** 锁（冷启动并发只让一个请求打上游）。

    架构守护第 5 轮建议（非发现项）：读未命中时每个线程各回源一次，同一 head 冷启动
    瞬间 N 个并发请求会各拉一次 1.38MB 文件列表。锁表按 key 建锁、命中即复用；表满时
    **按最老键逐条淘汰**（不是 ``clear()``：整体清空会让同键的在飞线程各拿一把新锁）。
    被淘汰的锁若仍在飞，该键最多退化为「多回源一次」，不影响结果——失败方也不得覆盖
    已写成的完整答案（见 `_pull_stats_fail_put` 的 ``keep_complete``）。
    """
    if not key:
        return None
    with _PULL_STATS_CACHE_LOCK:
        lock = _PULL_STATS_FETCH_LOCKS.get(key)
        if lock is None:
            limit = _pull_stats_fetch_locks_max()
            if len(_PULL_STATS_FETCH_LOCKS) >= limit:
                # 逐条淘汰最老键（不是 clear()）：clear() 会让同键的在飞线程各拿一把新锁，
                # single-flight 在那一刻退化。淘汰掉正被持有的锁也无害——它只是不再被复用。
                for stale in list(_PULL_STATS_FETCH_LOCKS)[: max(1, len(_PULL_STATS_FETCH_LOCKS) - limit + 1)]:
                    _PULL_STATS_FETCH_LOCKS.pop(stale, None)
            lock = threading.Lock()
            _PULL_STATS_FETCH_LOCKS[key] = lock
        return lock


def _pull_stats_fetch_and_cache(owner: str, repo: str, number, p: str, user: dict, key: str) -> dict:
    """回源 + 写缓存；任何失败都降级为全 null（不阻断 PR 详情主流程）。

    失败写**短 TTL 负缓存**：否则同键排队的并发线程等锁醒来仍不命中，会各自回源一次，
    把「并行失败」放大成 N 次串行上游时延（上游单次超时默认 25s）。
    """
    try:
        stats = _pull_stats_from_files(owner, repo, number, p, _repo_token(owner, repo, user, p))
    except Exception as e:  # noqa: BLE001 - 单项回填失败不得阻断 PR 详情主流程
        log.warning(f"pull stats backfill failed (degrade to null) {owner}/{repo}#{number}: {e}")
        stats = {k: None for k in _PULL_STAT_FIELDS}
        try:
            _pull_stats_fail_put(key, stats)
        except Exception as ce:  # noqa: BLE001 - 负缓存写失败只是退化回串行，不影响结果
            log.warning(f"pull stats negative cache write failed {owner}/{repo}#{number}: {ce}")
        return stats
    try:
        _pull_stats_cache_put(key, stats)
    except Exception as e:  # noqa: BLE001 - 缓存写失败绝不影响详情主流程
        log.warning(f"pull stats cache write failed {owner}/{repo}#{number}: {e}")
    return stats


def _backfill_pull_stats(detail: dict, owner: str, repo: str, number: int | str,
                         user: dict, p: str) -> dict:
    """Issue #6022：get_pull 缺统计时由 files 回填；拉取失败降级 null 不阻断主流程。

    时延（复审待决策 A3/A4）：GitCode 恒不返回统计 ⇒ 每个 pulls get 都要多打一次上游，
    205 文件 PR 实测 p50 828ms / p95 887ms（≈1.38MB 体，纯解析仅 0.2ms）。故按
    `(provider, repo, number, head sha, 读权限桶)` 缓存完整结果：同一 head 的重复访问零上游
    开销，head 一变键即失效（不需要额外失效逻辑）。
    """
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
                # 双检：等锁期间同键的另一个请求可能已经把答案写进缓存
                stats = _pull_stats_cached(key)
                if stats is None:
                    stats = _pull_stats_fetch_and_cache(owner, repo, number, p, user, key)
    return {**detail, **{k: stats.get(k) for k in missing}}


def _pull_files_normalize(resp, *, p: str, page: int = 1,
                          per_page: int = _PULL_FILES_PAGE_SIZE) -> dict:
    """Issue #6022：pulls files 输出形态唯一化，恒为 ``{files: [], _pagination: {...}}``。

    与 ``_pull_files_fetch_all`` 共用同一形态识别（``_pull_files_payload``，先过 provider
    归一钩子）：
    - 包装对象形态（``{files, _pagination}``，含钩子归一后的 GitLab）：保留其
      ``_pagination``（changed_files 为总数，额外键保留）；
    - 顶层数组（GitCode v5 / GitHub / GitLab 钩子外的一切平台）：在此收敛为包装对象。
      无上游总数可读（响应头不在 _vcs_req 契约内）：第 1 页条数 ``!= per_page`` 时条数
      即全量（数据流已结束，或上游根本没分页——GitCode 实测如此），恰好满页 / page>1
      一律显式 null；
    - 钩子标注 ``truncated``（变更集被上游截断，如 GitLab overflow）→ 显式 null；
    - 不可识别形态：``files=[]`` 且 ``changed_files=null``，与 pulls get 的三字段 null 同口径。

    ``p``（provider）**必传且 keyword-only**：无默认值，漏传 → ``TypeError``；旧位置形态
    ``(resp, page, per_page)`` 同样 TypeError（不静默把 page 当 provider）——provider 未传
    会让 GitLab 方言退化成「未知形态 → 显式 null」（QA Standards-2）。
    """
    files, pagination, truncated = _pull_files_payload(resp, provider=p)
    known = files is not None
    files = files or []
    # 总数推导与 pulls get 同一 helper（_pull_page_total）：两端口径一处收口，单页条数不冒充总数
    changed = None if (truncated or not known) else _pull_page_total(
        files, pagination, page, per_page)
    out = {"page": page, "per_page": per_page, "changed_files": changed}
    # 上游额外分页键保留；page/per_page/changed_files 以本端口径为准（不改上游语义）
    out.update({k: v for k, v in pagination.items() if k not in out})
    return {"files": files, "_pagination": out}


def _normalize_pull_files_diff(resp, warn: bool = True):
    """Issue #731: normalize pull files diff field path to unified ``.patch.diff``.

    GitCode may return file objects with a top-level ``.diff`` string (mixed structure
    seen from the platform API). Move it into ``.patch = {"diff": ...}`` (merging with
    existing patch metadata) and drop the top-level key. Also convert legacy
    string-valued ``.patch`` into the object form. Consistency assertion afterwards:
    every file object with diff content must expose it at ``.patch.diff``; abnormal
    structures are logged via log.warning instead of being silently passed through.

    Issue #750: string-valued ``.patch`` may be a doubly JSON-encoded payload
    (``"{\\"diff\\": ...}"``). Try an inner ``json.loads`` first: if it decodes into a
    dict with a ``diff`` key, that value is the bare diff text; otherwise treat the
    string itself as a raw diff. ``.patch.diff`` is therefore always a bare diff text
    string, so a single ``json.loads`` of the CLI output suffices downstream.
    """
    if not isinstance(resp, list):
        return resp
    for item in resp:
        if not isinstance(item, dict):
            continue
        top_diff = item.get("diff")
        patch = item.get("patch")
        if isinstance(top_diff, str) and top_diff:
            if not isinstance(patch, dict) or not patch.get("diff"):
                merged = dict(patch) if isinstance(patch, dict) else {}
                merged["diff"] = top_diff
                item["patch"] = merged
            item.pop("diff", None)
        elif isinstance(patch, str) and patch:
            diff_text = patch
            try:
                decoded = json.loads(patch)
            except (ValueError, TypeError):
                decoded = None
            if isinstance(decoded, dict) and isinstance(decoded.get("diff"), str) \
                    and decoded["diff"]:
                diff_text = decoded["diff"]
            item["patch"] = {"diff": diff_text}
        final = item.get("patch")
        if not isinstance(final, dict) or not final.get("diff"):
            if warn:
                log.warning(f"Pull files diff consistency check failed for {item.get('filename')!r}: "
                            "no non-empty diff at .patch.diff after normalization")
    return resp




# ===== PR files 变更类型 status 回填（Issue #6112）=====

# GitCode v5 只给新增文件返回 status（"added"），修改/删除/重命名条目省略该字段。
# 出参契约要求每项都有可消费的变更类型；回填顺序见 _project_pull_files_status。
_PULL_FILE_STATUS_ALIASES = {
    "added": "added", "created": "added", "new": "added", "add": "added", "a": "added",
    "modified": "modified", "changed": "modified", "updated": "modified",
    "edit": "modified", "modify": "modified", "m": "modified",
    "removed": "removed", "deleted": "removed", "delete": "removed", "d": "removed",
    "renamed": "renamed", "rename": "renamed", "r": "renamed",
    # 上游显式值原样保留：不把 unchanged 改写成 modified（同端点 diff_unavailable_reason
    # 的 empty_file 判定依赖该值），也不把 copied 改写成 added 丢掉「复制」语义。
    "unchanged": "unchanged", "copied": "copied", "copy": "copied",
}

_PULL_FILE_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", re.M)

# 变更类型标记只允许出现在首个@@之前的「头部区」，且必须行首锚定：修改文件正文里的
# 「+--- /dev/null」「+new file mode」「+rename from ...」等字面量不能被误判为新增/删除/改名。
_PULL_FILE_ADD_HEADER_RE = re.compile(r"^(?:new file mode|--- /dev/null$)", re.M)
_PULL_FILE_REMOVE_HEADER_RE = re.compile(r"^(?:deleted file mode|\+\+\+ /dev/null$)", re.M)
_PULL_FILE_RENAME_HEADER_RE = re.compile(r"^(?:rename from|rename to)\b", re.M)


def _canonical_pull_file_status(value):
    """显式 status 归一为规范枚举；未知/缺失返回 None（交给后续推断）。"""
    if not isinstance(value, str):
        return None
    return _PULL_FILE_STATUS_ALIASES.get(value.strip().lower())


# GitCode v5 在 ``patch`` 内提供权威变更类型布尔标记（PR #3074 实测 64/64 条目均有
# ``new_file``/``deleted_file``/``renamed_file``），item 级 ``status`` 只在新增文件出现。
# 这三个标记是平台真值，必须优先于任何 diff 文本/行数推断消费。
_PULL_FILE_PATCH_FLAG_KEYS = ("new_file", "deleted_file", "renamed_file")


def _pull_file_status_from_flags(*sources):
    """按上游布尔标记判定变更类型；标记缺失（非 GitCode/GitLab 形态）返回 None。

    只把 ``True`` 当作权威信号：``renamed`` > ``new_file`` > ``deleted_file``（改名条目
    可能同时带新增/删除标记，语义上先判改名）。标记存在但全为 ``False`` 不是变更类型，
    由调用方在显式 status 之后按 ``modified`` 兜底——避免把上游显式 ``unchanged`` 等
    权威值提前改写成 modified。
    """
    for flag, status in (("renamed_file", "renamed"), ("new_file", "added"), ("deleted_file", "removed")):
        if any(isinstance(source, dict) and source.get(flag) is True for source in sources):
            return status
    return None


def _pull_file_has_flags(*sources) -> bool:
    """上游是否带权威布尔标记（即使全为 False，也说明这是普通修改）。"""
    return any(isinstance(source, dict) and
               any(key in source for key in _PULL_FILE_PATCH_FLAG_KEYS)
               for source in sources)


def _pull_diff_header(diff: str) -> str | None:
    """返回首个 ``@@`` 之前的头部区；无 hunk 行时返回整段（纯头部 diff）。

    纯头部 diff（空文件新增/删除、100% 改名）没有 ``@@``，头部区就是全文；此时仍要
    探测行首锚定的 git 标记，否则会把可证的新增/删除/改名误判成 modified。
    """
    head = _PULL_FILE_HUNK_RE.search(diff)
    return diff[:head.start()] if head else diff


def _pull_file_is_renamed(item: dict, diff: str) -> bool:
    """重命名标记：上游改名布尔位、路径字段、或头部区的 rename from/to 头。

    ``old_path`` 在 GitLab/Gitcode 的**普通修改**条目上也存在且等于 ``filename``；
    只有旧路径与新路径确实不同才是改名，不能只看真值（否则所有条目都被判 renamed）。
    """
    if item.get("renamed_file") is True:
        return True
    old = item.get("previous_filename") or item.get("old_path") or item.get("old_filename")
    new = item.get("filename") or item.get("new_path") or ""
    if old and old != new:
        return True
    header = _pull_diff_header(diff)
    return bool(header and _PULL_FILE_RENAME_HEADER_RE.search(header))


def _pull_file_status_from_diff(diff: str) -> str | None:
    """按统一 diff 的头部/首个 hunk 判断变更类型；无法证明时返回 modified。

    - 头部区（首个 ``@@`` 之前；无 hunk 时即全文）只认行首锚定的 git 标记：
      new/deleted file mode、``--- /dev/null``/``+++ /dev/null``；
    - 头部缺失时 ``@@ -0,0 +1,N`` 存在歧义：既可能是新文件，也可能是空文件追加
      （GitCode 对省略 status 的文件更可能是修改）。F2 取舍：无头部时优先判 modified，
      只有带了 new file mode/``--- /dev/null`` 头部的新增才判 added。
    """
    header = _pull_diff_header(diff) or ""
    if _PULL_FILE_ADD_HEADER_RE.search(header):
        return "added"
    if _PULL_FILE_REMOVE_HEADER_RE.search(header):
        return "removed"
    head = _PULL_FILE_HUNK_RE.search(diff)
    if head:
        old_start, new_start = int(head.group(1)), int(head.group(2))
        if new_start == 0 and old_start > 0:
            return "removed"
    return "modified"


def _project_pull_files_status(resp):
    """Issue #6112: 为每个 PR 文件条目回填规范 ``status``。

    优先级（权威在前，推断兜底）：
    1. 上游布尔标记为真（``patch`` 或 item 级 new_file/deleted_file/renamed_file）
       → added/removed/renamed
    2. 上游显式 status（同义词归一；已登记的 unchanged/copied 原样保留，未知值继续推断）
    3. 改名标记（旧路径与新路径不同、或 diff 的 rename from/to）→ ``renamed``
    4. 上游布尔标记存在但全为 false → ``modified``（证明文件仍在）
    5. 统一 diff 头（new/deleted file mode、/dev/null、hunk 起始行 0）→ added/removed/modified
    6. 无任何可证信号 → ``modified``

    入口是「PR 变更文件列表」，出现在此即已发生变更，故无任何可证信号时保守取
    ``modified``——**绝不回填 ``unchanged``**。尤其二进制/超大文件上传省略 diff
    （``diff_unavailable_reason=binary/too_large``）但仍是真实变更，标 ``unchanged``
    会与其原因自相矛盾（QA F2）。上游显式给出的 ``unchanged`` 是权威值，不能改写。
    """
    for item in _iter_pull_file_dicts(resp):
        patch = item.get("patch")
        diff = item.get("diff")
        if not isinstance(diff, str) or not diff:
            diff = patch.get("diff") if isinstance(patch, dict) else ""
        if not isinstance(diff, str):
            diff = ""

        flagged = _pull_file_status_from_flags(item, patch)
        if flagged:
            item["status"] = flagged
            continue

        explicit = _canonical_pull_file_status(item.get("status"))
        if explicit:
            item["status"] = explicit
            continue

        if _pull_file_is_renamed(item, diff):
            item["status"] = "renamed"
            continue

        if _pull_file_has_flags(item, patch):
            item["status"] = "modified"
            continue

        inferred = _pull_file_status_from_diff(diff) if diff else None
        if inferred:
            item["status"] = inferred
            continue
        # 无 diff 可判：二进制/too_large 或行数证明内容变化 → modified；行数均零/缺失
        # （无法证明）也不得标 unchanged，列表内条目默认按 modified 处理。
        item["status"] = "modified"
    return resp


# ===== PR files 顶层 diff 别名投影（Issue #1786，#1790/#1786 移植）=====

_PULL_FILES_BINARY_EXTENSIONS = frozenset((
    "png", "jpg", "jpeg", "gif", "bmp", "ico", "webp", "tif", "tiff", "psd", "ai",
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp",
    "zip", "gz", "bz2", "xz", "tar", "tgz", "7z", "rar", "jar", "war", "ear",
    "exe", "dll", "so", "dylib", "bin", "obj", "o", "a", "lib", "class", "pyc", "pyd",
    "ttf", "otf", "woff", "woff2", "eot",
    "mp3", "wav", "flac", "ogg", "mp4", "avi", "mov", "mkv", "webm", "wmv",
    "sqlite", "db", "iso", "dmg",
))


def _iter_pull_file_dicts(resp):
    """Issue #731/#1786 共用防御 prologue：只产出响应中 dict 形态的文件对象。

    非列表响应整体透传（调用方直接 ``return resp``），非 dict 条目跳过——两函数的
    list/dict 防御语义保持不变（QA 判断项：重复防御 prologue 收敛为单点）。
    """
    if isinstance(resp, list):
        for item in resp:
            if isinstance(item, dict):
                yield item


def _any_flag_true(*objs, keys):
    """多个对象上任意键名标记为 ``True``（too_large/binary 对双 dict 双键名重复展开收敛）。"""
    return any(obj.get(key) is True for obj in objs for key in keys)


# #1765 patch.reason 已知前缀 → #1786 枚举（同源同语义；未知文本不据此误标，回落标记探测）
_PULL_FILES_REASON_PREFIX_MAP = (
    ("too_large", ("too_large",)),
    ("binary", ("binary",)),
    ("empty_file", ("empty_file", "empty", "unchanged")),
    ("upstream_missing", ("no_diff", "upstream_missing")),
)


def _pull_file_diff_unavailable_reason(item: dict, patch: dict) -> str:
    """Issue #1786: 单文件补丁不可用原因判定（恒返回枚举值之一）。

    判定优先沿用上游显式标记，未知情况不误标具体原因（兜底 ``upstream_missing``
    为事实性描述：上游未返回可用补丁）：

    1. ``patch.reason`` 前缀映射（#1765 同源：too_large/binary/empty/unchanged/
       no_diff 等已知前缀直接映射，未知文本不据此误标）
    2. ``too_large`` —— 上游标记 ``patch.too_large`` / 顶层 ``too_large``
    3. ``binary``    —— 上游标记 ``patch.binary``/``binary_file``，或已知二进制扩展名探测
    4. ``empty_file`` —— 新增/未变更且行数**在位且为零**（零字节文件，无内容变更）；
       行数字段缺失 ≠ 零行（QA 收紧：未知情况不误标，回落事实枚举）
    5. ``upstream_missing`` —— 兜底：上游未返回可用补丁
    """
    reason = patch.get("reason")
    if isinstance(reason, str) and reason.strip():
        low = reason.strip().lower()
        for enum, prefixes in _PULL_FILES_REASON_PREFIX_MAP:
            if low.startswith(prefixes):
                return enum
        # 未知 reason 文本：不据此误标，回落到标记探测
    if _any_flag_true(item, patch, keys=("too_large",)):
        return "too_large"
    if _any_flag_true(item, patch, keys=("binary", "binary_file")):
        return "binary"
    filename = str(item.get("filename") or "")
    if filename and filename.rsplit(".", 1)[-1].lower() in _PULL_FILES_BINARY_EXTENSIONS:
        return "binary"
    additions = item.get("additions")
    deletions = item.get("deletions")
    if (str(item.get("status") or "") in ("added", "unchanged")
            and additions is not None and deletions is not None
            and not additions and not deletions):
        return "empty_file"
    return "upstream_missing"


def _project_pull_files_diff(resp):
    """Issue #1786: project top-level ``diff`` alias + ``diff_unavailable_reason``.

    Pure projection applied after Issue #731 normalization (diff content unified to
    ``.patch.diff``): every file object gets a top-level ``diff`` string strictly equal
    to ``.patch.diff`` (may be empty when no patch is available), so consumers reading
    ``.diff`` — the common expectation for PR line-level review — no longer fall back to
    double ``contents`` calls. When the diff is unavailable the entry also carries
    ``diff_unavailable_reason`` (enum, mutually exclusive with a non-empty diff, never a
    silent empty string). The ``patch`` object itself is left untouched (``.patch.diff``
    / ``.patch.reason`` consumers keep zero regression; Issue #1744 keeps the object
    shape as intentional design).

    无 diff 条目的 reason 由 ``_pull_file_diff_unavailable_reason`` 判定，其契约恒返回
    枚举之一（``upstream_missing`` 为事实兜底），互斥不变量「无 diff ⇒ 必有枚举 reason」
    由测试断言兜底，投影层不再保留不可达的 else 告警分支（QA 判断项：删除不可达防御）。
    """
    for item in _iter_pull_file_dicts(resp):
        patch = item.get("patch")
        diff = patch.get("diff") if isinstance(patch, dict) else ""
        item["diff"] = diff if isinstance(diff, str) else ""
        item.pop("diff_unavailable_reason", None)
        if item["diff"]:
            continue
        item["diff_unavailable_reason"] = _pull_file_diff_unavailable_reason(
            item, patch if isinstance(patch, dict) else {})
    return resp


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
    # Issue #585 Bug 2: 未透传分页参数时 GitHub 默认 per_page=30，>30 文件的 PR 被静默截断
    # Issue #731: 出参归一化——diff 字段统一收敛到 .patch.diff（详见 _normalize_pull_files_diff）
    _token = _repo_token(owner, repo, user, p)
    # Issue #5204：先判定 head 分支 tip 是否失配（放在 files 请求前，files 调用仍为末次
    # provider 调用，既有 URL/调用序测试不受影响）；无法判定时 fail-open 不误标。
    _ctx = None
    try:
        _ctx = _pull_head_context(owner, repo, number, _token, p)
    except Exception as _e:  # noqa: BLE001 - 失配预检失败不阻断文件读取
        log.warning(f"pulls files head precheck skipped {owner}/{repo}#{number}: {_e}")
        _ctx = None
    resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/files",
                                       {"page": page, "per_page": per_page}, p), _token)
    _stale = dict((_ctx or {}).get("stale") or {})
    if _stale and _stale.get("head_stale_reason") == "head_sha_mismatch":
        # head 已重建：按 compare 重新取新 diff；不可用时保留 provider 结果并显式告警。
        _fresh = _pull_files_via_compare(owner, repo, _ctx or {}, _token, p)
        if _fresh is not None:
            resp = _fresh
            _stale["diff_refreshed"] = True
        else:
            _stale["diff_refreshed"] = False
    # Issue #6022：先收敛输出形态（恒为 {files, _pagination}，GitHub 顶层数组在此包裹）
    out = _pull_files_normalize(resp, p=p, page=page, per_page=per_page)
    # Issue #6112：回填变更类型 status（上游仅新增文件带 status）
    # Issue #1786（#1790/#1786 移植）：归一化后纯投影——顶层 diff 别名 + diff_unavailable_reason
    out["files"] = _project_pull_files_status(
        _project_pull_files_diff(_normalize_pull_files_diff(out["files"])))
    if _stale and response is not None:
        # Issue #5204 QA（契约兼容）：不改 body 的 {files,_pagination} 语义，失配告警
        # 改由响应头并列携带（按既有契约解析的下游不受影响）。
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
        # 显式告警：不静默返回旧快照。
        log.info(f"pulls files head stale {owner}/{repo}#{number}: "
                 f"reason={_stale.get('head_stale_reason')} "
                 f"diff_refreshed={_stale.get('diff_refreshed')}")
    return out


# ── Issue #996：产物预检/清理（由 weekly-10 迁入） ──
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
def clean_issue_artifacts_endpoint(owner: str, repo: str, number: int | str, body: ArtifactCleanBody | None = None,
                                   user: dict = Depends(get_current_user_or_api_key),
                                   p: str = Depends(_provider)):
    # 2026-11-13 P1-full 实弹：gitee issue ident 为 IK* 字符串——int 路径参数直接 422
    # （与 issues 族其余端点 int | str 口径对齐）。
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
        # 守卫引用命中：绝不删除，如实回传命中脚本供 QA/pipeline 展示。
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


# ===================== Pull Requests =====================


# ===================== CI 检查状态（Issue #2035，#2035 移植：checks list / statuses list 只读端点）=====

def _vcs_404_detail(code: str, message: str, owner: str, repo: str, ref: str,
                    path: str | None = None, error_code: str | None = None) -> dict:
    """git-repo 组统一 404 detail 包络（Issue #1871/#2035 QA 复审去重共体）：
    code 语义可判定，回显 owner/repo/ref（contents 组另回显请求 path）。"""
    detail = {"code": code, "message": message, "owner": owner, "repo": repo, "ref": ref}
    if path is not None:
        detail["path"] = path
    if error_code is not None:
        detail["error_code"] = error_code
    return detail


# gitcode Actions v8 适配常量（Issue #2035，#2035 移植）。
# Actions v8 一族）：checks 通道 = Actions v8 runs（head_sha 过滤）+ per-run jobs 映射为
# GitHub check-run 语义；statuses 通道 = v5 Gitea 系 combined status 路径透传。
# 降级语义显式三态（Spec 关键设计决策）：404 ref_not_found（ref 不存在）/ 403 透传
# （无权限）/ 200 total_count=0（通道正常、该提交无 checks）——不静默把上游错误吞成空列表。
# runs 逐页扫描：短页终止；病态仓库（大量历史 runs）不拖垮 checks 通道。
_GITCODE_ACTIONS_API_BASE = "https://api.gitcode.com/api/v8"
_ACTIONS_RUNS_PER_PAGE = 100
_ACTIONS_RUNS_SCAN_MAX_PAGES: int = 10
_ACTIONS_RUNS_SCAN_PER_PAGE: int = 100

# GitCode Actions 状态 → GitHub check-run (status, conclusion) 语义对齐（Spec：双 provider
# 字段语义一致；conclusion=failure 与 status=in_progress 必须可区分）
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
    """checks/statuses 组统一 404 包络（Issue #2035）：code 可判定
    （ref_not_found / checks_unavailable / statuses_unavailable），回显 owner/repo/ref。
    与 `_contents_404` 共体 `_vcs_404_detail`（QA 复审去重，仅差 path 字段）。"""
    raise HTTPException(status_code=404,
                        detail=_vcs_404_detail(code, message, owner, repo, ref))


def _gitcode_actions_url(owner: str, repo: str, subpath: str, params: dict | None = None) -> str:
    """GitCode Actions v8 URL（与 v5 不同版本前缀，故不复用 _vcs_url 的 API_BASE）。"""
    import urllib.parse
    url = (f"{_GITCODE_ACTIONS_API_BASE}/repos/"
           f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}{subpath}")
    if params:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "", [])})
        if q:
            url += "?" + q
    return url


def _ref_to_commit_sha(p: str, owner: str, repo: str, ref: str, token: str) -> str | None:
    """ref（分支/引用/sha）解析为 commit sha（Issue #2035，checks/statuses 通道 GitCode 侧共用）。

    - 统一经 `/commits?sha={ref}&per_page=1` 取首条 commit 的 sha（#643 同思路：query
      形态免斜杠 ref 切分）——完整 40-hex sha 同样过存在性探测（Issue #2035 QA 复审③：
      伪 sha 必须归一 404 ref_not_found 而非静默 200 total_count=0 / statuses_unavailable，
      三态承诺对全部 ref 成立，对齐 GitHub 原生 404；与 tree #734 直连口径不同——
      tree 的 ref 可为 tree sha，commits?sha= 预校验必 404，而此处 ref 语义为 commit）。
    - 空列表/坏结构 → None（ref 不存在，由调用方归一 404）。
    - 上游 404（GitCode 对坏 ref 直接 404）由调用方捕获归类为 ref_not_found。
    """
    data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits", {"sha": ref, "per_page": 1}, p), token)
    if isinstance(data, list):
        if data and isinstance(data[0], dict):
            return data[0].get("sha") or None
        return None
    if isinstance(data, dict):
        return data.get("sha") or None
    return None


def _commit_sha_or_404(provider: str, owner: str, repo: str, ref: str, token: str) -> str:
    """checks/statuses 组共用前置（Issue #2035 QA 复审④去重）：ref → commit sha。

    `_ref_to_commit_sha`（全部 ref 含完整 sha 过存在性探测）失败路径统一归一
    404 ref_not_found：解析返回 None（空列表/坏结构）或上游 404（GitCode 对坏
    ref 直接 404）；其余上游状态按 #549 原样透传。返回生效 commit sha。
    """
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


def _map_actions_check(raw_status) -> tuple[str, str | None]:
    """GitCode Actions 状态 → GitHub check-run (status, conclusion)。

    未知非空值原样小写、conclusion=None；空/缺失状态显式 `unknown`（Issue #2035 QA
    复审②：不伪造 in_progress——QA 归因不能把「未知」误读为「进行中」）。
    """
    key = str(raw_status or "").strip().upper()
    if key in _CHECK_STATUS_MAP:
        return _CHECK_STATUS_MAP[key]
    if key:
        return (key.lower(), None)
    return ("unknown", None)


def _actions_check_entry(run: dict, job: dict | None) -> dict:
    """run(+job) → GitHub check-run 语义条目（name/status/conclusion/details_url 必有，
    details_url 上游未提供时为空串——不伪造 URL，调用方以 run_id 定位）。"""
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
        "head_sha": run.get("head_sha") or "",
        "start_time": job.get("start_time") or run.get("start_time"),
        "end_time": job.get("end_time") or run.get("end_time"),
    }


def _gitcode_checks_for_sha(owner: str, repo: str, ref: str, token: str) -> dict:
    """GitCode check-runs 适配（Issue #2035）：Actions v8 runs 按 head_sha 过滤 + per-run jobs。

    - ref 经 `_commit_sha_or_404(provider, ...)` 存在性探测并解析为 commit sha
      （分支名/斜杠 ref/完整 sha 统一口径，伪 sha → 404 ref_not_found）。
    - runs 逐页扫描（per_page=100，短页终止，封顶 _ACTIONS_RUNS_SCAN_MAX_PAGES 页——
      封顶命中显式回传 scan_truncated=true，不冒充全量）。
    - 每 run 拉取 jobs 映射为 check 条目；无 jobs（或 run 竞态消失）→ run 级条目。
    - 上游 403/5xx 按 #549 原样透传；runs 通道 404 → checks_unavailable（ref 已解析存在，
      区分「无 checks」与「通道不可用」不靠静默空列表）。
    """
    ref = (ref or "").strip()
    target_sha = _commit_sha_or_404("gitcode", owner, repo, ref, token)

    runs: list = []
    scan_truncated = False
    try:
        for _page_no in range(1, _ACTIONS_RUNS_SCAN_MAX_PAGES + 1):
            data = _vcs_req("gitcode", "GET",
                           _gitcode_actions_url(owner, repo, "/actions/runs",
                                                 {"per_page": _ACTIONS_RUNS_PER_PAGE,
                                                  "page": _page_no}), token)
            items = data.get("workflow_runs") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if not isinstance(items, list):
                items = []
            runs.extend(r for r in items
                        if isinstance(r, dict) and r.get("head_sha") == target_sha)
            if len(items) < _ACTIONS_RUNS_PER_PAGE:
                break
        else:
            scan_truncated = True
            log.warning(f"gitrepo_checks_list: actions runs scan hit page cap "
                        f"({_ACTIONS_RUNS_SCAN_MAX_PAGES}) for {owner}/{repo} ref={ref}")
    except HTTPException as e:
        if getattr(e, "status_code", None) == 404:
            _checks_404("checks_unavailable",
                        f"GitCode Actions 通道不可用或未启用（ref 已解析存在）: {ref}",
                        owner, repo, ref)
        raise

    check_runs: list = []
    for run in runs:
        rid = run.get("workflow_run_id")
        jobs: list = []
        try:
            jobs_resp = _vcs_req("gitcode", "GET",
                                 _gitcode_actions_url(owner, repo, f"/actions/runs/{rid}/jobs"),
                                 token)
            jobs = jobs_resp.get("jobs") if isinstance(jobs_resp, dict) else []
        except HTTPException as e:
            if getattr(e, "status_code", None) != 404:
                raise
            jobs = []  # run 竞态消失（扫描窗口内被删）→ 保留 run 级条目，不吞整个列表
        if isinstance(jobs, list) and jobs:
            check_runs.extend(_actions_check_entry(run, j) for j in jobs if isinstance(j, dict))
        else:
            check_runs.append(_actions_check_entry(run, None))

    out = {
        "total_count": len(check_runs),
        "check_runs": check_runs,
        "provider": "gitcode",
        "source": "actions",
        "head_sha": target_sha,
        "ref": ref,
    }
    if scan_truncated:
        out["scan_truncated"] = True
    return out


@router.get("/{owner}/{repo}/commits/{ref:path}/check-runs", operation_id="gitrepo_checks_list",
            summary="List commit check runs (CI checks)",
            description="Lists CI check runs for a commit ref/head sha (read-only; Issue #2035). "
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
                        "channel every ref (branch names, slash refs, and full 40-hex shas) is "
                        "existence-verified and resolved to its head commit sha: non-existent refs "
                        "(including well-formed but fake shas) → 404 ref_not_found, matching "
                        "GitHub-native behavior.")
def list_check_runs(owner: str, repo: str, ref: str,
                    user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    """QA 守卫复核归因通道（Issue #2035）：mergeable_state=unstable 可归因到具体 check 名。"""
    token = _repo_token(owner, repo, user, p)
    # 通道能力位分派（Issues #3632 后继）：原生 check-runs / Actions 适配器 / 无通道。
    # 不许 "else 默认走 gitcode"——那会把 gitee/gitlab 仓的 checks 打到 gitcode 上，
    # 读到的可能是同名仓的数据，也可能只拿到 404（都不可诊断）。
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
    """commit status 只读通道（Issue #2035）：与 checks 互补；通道由平台卡能力位决定。"""
    token = _repo_token(owner, repo, user, p)
    if not _pflag(p, "STATUS_NATIVE"):
        # 无 combined status 通道的平台（gitee / gitlab）显式 404：语义可判定，
        # 且不再回落到 gitcode（回落会读到别的平台的仓）。
        _checks_404("statuses_unavailable",
                    f"{p} 无 commit status 通道（能力位 STATUS_NATIVE=false）", owner, repo, ref)
    _ref = (ref or "").strip()
    if _pflag(p, "STATUS_RESOLVE_SHA"):
        # v5 系 status 端点要 commit sha（分支名直连会 404），先做存在性解析。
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

# ===================== 复盘素材聚合（Issue #5416） =====================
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
    except Exception as exc:  # noqa: BLE001 - 自动发现失败回落最新事件，不阻断聚合
        log.debug(f"review-materials qa event lookup failed ({repo_key}#{pr_number}): {exc}")
    try:
        brief = _runtime_public.latest_event_brief(repo_key, f"#{int(issue_number)}")
        if brief and brief.get("seq"):
            return int(brief["seq"])
    except Exception as exc:  # noqa: BLE001 - 无事件按缺失提示处理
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
    # 聚合只读材料（Issue/PR/评论/事件），无上游写：关联仓按 read 放行。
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


# ===================== 多级命名空间（Issue #3580 复审，对齐 PR #1854） =====================
# GitLab 子组仓库的全路径是 `<组>/<子组>/<仓>`：两段式 `/{owner}/{repo}` 路由无法
# 寻址（owner 段自身含 `/`）。这里在既有两段式路由**全部注册之后**追加同名端点的
# `{owner:path}` 变体——星网址点贪婪匹配，必须后注册，且按路径长度降序，否则
# `/{owner:path}/{repo}` 会抢走 `/{owner}/{repo}/tree` 这类更具体的路由。
# 两种形态：
#   /api/git-repo/{owner:path}/{repo}/...       斜杠直连（与 GitLab 全路径同形）
#   /api/git-repo/{owner:path}/{repo}/-/...     GitLab 风格 `/-/` 分隔
# operation_id 加后缀且 include_in_schema=False：OpenAPI 文档与 CLI 命令面零变化，
# 只有 HTTP 层多出可达路径（判据与现状一致：两段式路径仍走原路由）。
_NAMESPACE_ROUTE_PREFIX = "/api/git-repo/{owner}/{repo}"

_namespace_route_seed = sorted(list(router.routes), key=lambda r: len(r.path), reverse=True)
for _suffix, _opsuffix in (("/-", "_separated_namespace"), ("", "_namespace")):
    # 两遍：`/-/` 变体必须先注册——星网址点贪婪，否则 "/<组>/<子组>/<仓>/-/tree"
    # 会被斜杠直连形态的 /{owner:path}/{repo}/tree 抢走（repo 段被判成 "-"）。
    for _route in _namespace_route_seed:
        _rpath = str(getattr(_route, "path", "") or "")
        if not _rpath.startswith(_NAMESPACE_ROUTE_PREFIX):
            continue
        _relative = _rpath[len("/api/git-repo"):]
        _ns_path = _relative.replace("/{owner}/{repo}", "/{owner:path}/{repo}" + _suffix, 1)
        if _ns_path == _relative:
            continue                      # 非两段式形态（防御：前缀命中但结构不符）
        router.add_api_route(
            _ns_path,
            _route.endpoint,
            methods=list(_route.methods or ["GET"]),
            operation_id=(_route.operation_id or _route.name) + _opsuffix,
            summary=_route.summary,
            description=_route.description,
            include_in_schema=False,
        )
