"""Git 仓库统一接口（Issue-45 M3）：`/api/git-repo/{owner}/{repo}/...` 白名单资源端点。

- 认证：`get_current_user_or_api_key`（对外安全路由，进 OpenAPI 契约）。
- provider：**由认证 token 的 repo_key 前缀派生**（gitcode:/github:），不接受调用方参数，
  `git_repo_provider_from_token` 设计（单一信息源，消除错配）；github/gitlab 预留（403）。
- 白名单：只暴露 Issue/PR/评论/内容/分支/提交/标签/里程碑等资源端点，**无限制透传被拒**。
- gitcode 后端：复用 `repo_manager._req` 调 `api.gitcode.com/api/v5`，token 取仓库 bot token。
- git-credential / workspace 归 `/api/repos` 平台接口（本命名空间只做纯透传，见 2bac1c60）。

出参结构 = gitcode 平台实际结构（与技能 `gitcode-api-reference.md` 一致，见 docs/openapi/10-git-repos.md）。
"""
import os
import re
import threading
import time

from src.kernel.user_ids import has_user_id
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Any

from src.api.deps import get_current_user_or_api_key
from src.kernel.config import log
from src.domains.mgmt.user.repo_manager import UpstreamAPIError, UpstreamTimeoutError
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

router = APIRouter(prefix="/api/git-repo", tags=["git-repo"], route_class=IdempotentAPIRoute)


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
    except Exception:
        pass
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
    """
    merge_method: str = ""
    title: str = ""


class IssueCreateBody(BaseModel):
    title: str
    body: str = ""
    assignee: str = ""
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

    labels: str | list[str] = Field(
        "",
        title="Issue labels",
        description="Comma-separated label string or label array. "
                    "GitHub channel forwards an array; GitCode channel forwards a comma-separated string.",
        examples=["bug,P1", ["bug", "P1"]],
    )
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
        from src.kernel.repo_key import (parse_repo_key, repo_keys_ci,
                                         resolve_repo_key_ci, to_repo_key)
        _key = to_repo_key(f"{owner}/{repo}", provider)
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
_bot_names_cache = {"ts": 0.0, "provider": "", "names": []}


class _IdentToken(str):
    """携带仓库身份的 token 字符串（ident 随 token 显式传递）。

    Issue #4087 / PR #2186 复审 Optional：此前用进程内 ``ContextVar`` 传 ident 且只
    set 不 reset——新增 async 端点/后台任务后会把 404 归因到上一个仓库、给错的 ident
    开熔断。身份本来就是 ``_repo_token`` 的解析产物，直接挂在它返回的 token 上：
    调用方（``_vcs_req(..., token, ...)``）零改动，进程内也不留任何跨请求状态。
    """

    def __new__(cls, token: str, ident: str = ""):
        _obj = super().__new__(cls, token)
        _obj.ident = ident          # 形如 "gitcode:owner/repo"；空串=无归属
        return _obj


def _ident_of(token) -> str:
    """从 token 取仓库身份（非 ``_IdentToken`` / 已转普通 str 时返回空串，宁可无归属）。"""
    return str(getattr(token, "ident", "") or "")


def _bot_account_usernames(provider: str) -> list:
    """bot 账号名单（Issue #4087 REPO_OWNER_IS_BOT 判据，60s 进程内缓存）。"""
    now = time.monotonic()
    if (_bot_names_cache["provider"] == provider
            and now - _bot_names_cache["ts"] <= _REPO_BOT_NAMES_CACHE_TTL_S):
        return _bot_names_cache["names"]
    try:
        # PR #2186 复审 Optional：域间调用走公共门面（src.domains.mgmt.public 已薄转发
        # mgmt.user.db），不直接 import 其它域的内部 db 模块。
        from src.domains.mgmt.public import get_global_bot_usernames_for
        names = [u for u in (get_global_bot_usernames_for(provider) or []) if u]
    except Exception as e:  # noqa: BLE001 - 解析失败不误拦（空名单）
        log.debug(f"bot account names resolve failed ({provider}): {e}")
        names = []
    _bot_names_cache.update({"ts": now, "provider": provider, "names": names})
    return names


def _repo_identity_error_detail(error_code: str, owner: str, repo: str) -> dict:
    if error_code == "REPO_OWNER_IS_BOT":
        return {"code": 400, "error_code": error_code, "reason": error_code,
                "message": ("REPO_OWNER must be the repository owner, got a bot account "
                            f"({owner!r}); derive owner/repo from repo_key/repository, "
                            "never from a bot/login account")}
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


def _repo_token(owner: str, repo: str, user: dict, provider: str = "") -> str:
    """解析仓库平台 token（git-repo 透传端点共用）。

    ⚠️ 无 provider 默认（默认空串），未注册/未传 provider 直接 fail-fast（不静默 gitcode）。
    ⚠️ 只接受**任务内 agent 身份**：worker 会话 token（tk_）或用户接管 token（tko_）。
       用户级 API Key（`grape_`）/ Web JWT **不适用**（403）——它们代表"人"，不代表"任务内的 agent"。
       tko_ 额外限定：只能操作自己那条任务仓库（repo_key 比对）+ 接管会话必须仍 active，
       finish/abort 会立即吊销 token（此处再校验一次 DB，不只看 token 有效）。
    token 按会话 agent_type 决定平台凭据：
    - chat agent → **用户 token**（用户身份）
    - devops 事件 agent → **仓库 bot token**（仓库身份）
    - 一种缺失 → 交叉回退；bot + 用户链均返回空 → **424** `CREDENTIAL_NOT_CONFIGURED`
      （配置问题，可自助修复）；链上解析异常 → **502** `CREDENTIAL_RESOLVE_FAILED`
      （服务端故障，需查链路）。
    """
    if not _is_supported_provider(provider):
        raise ValueError(f"Git provider 未支持: {provider}")
    # Issue #4087：出站前硬校验 owner/repo——空段/含 '/' → 400 INVALID_REPO_FULL_NAME，
    # bot 账号当 owner → 400 REPO_OWNER_IS_BOT；不让畸形身份拼进上游路径。
    from src.kernel.repo_key import validate_owner_repo
    _ident_err = validate_owner_repo(owner, repo, _bot_account_usernames(provider),
                                     provider=provider)
    if _ident_err:
        log.warning(f"repo_identity.reject_outbound {_ident_err} provider={provider} "
                    f"owner={owner!r} repo={repo!r}")
        raise HTTPException(status_code=400,
                            detail=_repo_identity_error_detail(_ident_err, owner, repo))
    _ident = f"{provider}:{owner}/{repo}"
    # Issue #4087：短熔断——近期反复 Project not found 的仓库直接 404，不再打上游。
    if _repo_404_breaker_open(_ident):
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "REPO_NOT_FOUND_CIRCUIT_OPEN",
            "reason": "REPO_NOT_FOUND_CIRCUIT_OPEN",
            "message": (f"repository {_ident} repeatedly returned 'Project not found'; "
                        "short circuit is open, retry later")})
    from src.kernel.repo_key import to_repo_key
    mod = _provider_module(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    rk = to_repo_key(f"{provider}:{owner}/{repo}")
    auth_type = str(user.get("auth_type") or "")
    # 只接受「任务内 agent 身份」：worker 会话 token（tk_）或接管 token（tko_）。
    # 用户级 API Key / Web JWT 代表"人"，不代表任务内 agent，一律 403。
    if auth_type not in ("session_token", "takeover"):
        raise HTTPException(status_code=403, detail={
            "code": 403, "message": "Git 仓库接口仅支持会话级临时 token（agent 专用）"})
    if auth_type == "takeover":
        # 接管 token（tko_）= 人以 agent 身份在"自己那条任务仓库"里干活：
        # 只放行同仓库，且接管会话必须仍是 active（finish/abort 会立即吊销 token，这里是二次校验）。
        tk_repo = str(user.get("repo_key") or "")
        from src.kernel.repo_key import same_repo_key as _same_rk
        if tk_repo and not _same_rk(tk_repo, rk):
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": f"该接管 token 仅限其任务仓库（{tk_repo}），不能操作 {rk}"})
        try:
            _sess = _tk_session_status(str(user.get("session_key") or "").replace("takeover:", ""))
            if _sess != "active":
                raise HTTPException(status_code=403, detail={
                    "code": 403, "message": "接管会话已结束，仓库操作被拒绝"})
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=503, detail={"code": 503, "message": f"接管会话校验失败：{e}"})

    _resolve_errors = []

    def _bot():
        # agent 的评论/操作必须来自机器人账号：先按「回帖身份」解析（仓库 bot → 全局 bot，
        # 路径 B 仓库也不跳过），再退回执行链口径 mod.bot_token(rk)。
        try:
            from src.kernel.token_service import get_bot_identity_token
            _t = get_bot_identity_token(rk) or ""
            if _t:
                return _t
        except Exception as _e:  # noqa: BLE001
            _resolve_errors.append(_e)
            log.debug(f"git-repo bot identity token failed ({rk}): {_e}")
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

    if user.get("agent_type") == "chat":
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident)
        tok = _bot()
        if tok:
            return _IdentToken(tok, _ident)
    else:
        tok = _bot()
        if tok:
            return _IdentToken(tok, _ident)
        tok = _user()
        if tok:
            return _IdentToken(tok, _ident)
    # Issue #4351：写失败必须可归因——原实现把「链上异常」与「根本没有任何凭据」
    # 折叠成同一句 502，Agent 无法判断是「该配凭据」还是「该查服务端故障」。
    # 两档分开渲染，均带 provider/repo_key（便于按仓聚合告警）。
    if _resolve_errors:
        _err = _resolve_errors[0]
        log.warning(f"git-repo token resolve failed ({rk}, provider={provider}): "
                    f"{type(_err).__name__}: {_err}")
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "error_code": "CREDENTIAL_RESOLVE_FAILED",
            "provider": provider,
            "repo_key": rk,
            "message": f"{provider} 仓库 token 解析失败（{type(_err).__name__}）",
        })
    _source = "none"
    try:
        from src.domains.mgmt.public import global_bot_token_source as _gb_source
        _source = _gb_source(provider) or "none"
    except Exception as _e:  # noqa: BLE001 - 归因失败不影响失败语义，降级为 none
        log.debug(f"git-repo credential source probe failed ({rk}): {_e}")
    # 424 = 可判定、可自助修复的凭据问题（与 GET /api/repos/{owner}/{repo}/git-credential
    # 的 424 同口径：两端的符号码同名同值，都落在 `error_code` 字段——客户端只认这一个
    # 字段判档位，不必再区分一端是 int `code`、一端是语法码。
    raise HTTPException(status_code=424, detail={
        "code": 424,
        "error_code": "CREDENTIAL_NOT_CONFIGURED",
        "provider": provider,
        "repo_key": rk,
        "credential_source": _source,
        "message": (f"{provider} 该仓库无可用凭据（无仓库 bot；路径 A 全局 bot 来源链"
                    f"「平台行 → meta → 种子文件」结论={_source}）；"
                    f"请在管理面配置 PUT /api/admin/repo-platforms/{provider}/bot "
                    f"或写 meta global_bot_{provider}_token"),
    })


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
        msg = e.message or f"{provider} API 上游错误 ({e.status_code})"
        # Issue #3397：仓库级 404 且仓登记显示写法不同 → 返回可诊断文案而非裸 404。
        if e.status_code == 404:
            _hint = _repo_case_mismatch_hint()
            if _hint:
                msg = f"{msg}；{_hint}"
        _detail = {"code": e.status_code, "message": msg}
        if e.status_code in (401, 403):
            # Issue #4351：写失败必须可归因——401/403 是「凭据在但无权限/已过期」，
            # 与 424 CREDENTIAL_NOT_CONFIGURED（根本没有凭据）区分开。
            # 纯增量字段：上游状态码与 message 语义零变更（#549/#558 契约保持）。
            _detail["error_code"] = "TOKEN_PERMISSION_INSUFFICIENT"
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
    from src.kernel.repo_key import same_repo_key, to_repo_key

    if same_repo_key(scope, to_repo_key(f"{owner}/{repo}", provider)):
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
    target_key = to_repo_key(f"{owner}/{repo}", provider) if owner and repo else ""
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
                          cross_link: bool = False):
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

    返回值：跨仓授权成立时返回上下文（供调用方回填来源链接），否则 None。
    """
    reason = ""
    ctx = None
    try:
        from src.domains.runtime.vcs.release_guard import (
            REASON_CROSS_REPO, authorize_cross_issue, check_issue_consistency, reason_hint,
            resolve_session_task_issue)

        task_issue = resolve_session_task_issue(user)
        from src.kernel.repo_key import to_repo_key
        _target_rk = to_repo_key(f"{owner}/{repo}", provider) if owner and repo else ""
        ctx = _release_guard_cross_repo(
            user or {}, owner=owner, repo=repo, provider=provider,
            source_repo=source_repo, source_issue=source_issue, cross_link=cross_link,
            task_issue=task_issue)
        _cross = ctx.get("state") == _SCOPE_CROSS_REPO
        _granted = bool(ctx.get("granted"))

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
    except HTTPException:
        raise
    except Exception as _e:
        # 断言自身异常 fail-open（不阻断正常交付），但留告警可定位。
        log.warning(f"release guard skipped ({operation}): {_e}")
        return None
    if not ok:
        log.warning(f"release guard blocked {operation}: {message}")
        try:
            from src.kernel.release_guard_metrics import observe_blocked as _obs
            _obs(reason, operation=operation)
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


def _default_ref(p: str, owner: str, repo: str, user: dict) -> str:
    """解析默认分支（ref 空时）：S89/D65 树家族卡派生——github_api 族读仓库详情
    default_branch，v5 系用 branches[0]。无平台枚举。"""
    try:
        # Issue #3580 实测：GitLab 方言族的 tree/files 接口**不接受 ref=HEAD**
        # （上游 404 Tree/Commit Not Found）→ 必须先取项目 default_branch。
        # hooks 族（dialect=gitlab 有 tree_url）优先读项目详情；github_api 族同款；
        # v5 系（gitcode/gitee）沿用 branches[0]。
        _hooks_mod, _ = _repo_path_hooks(p)
        if _tree_family(p) == "github_api" or _hooks_mod is not None:
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, "", None, p), _repo_token(owner, repo, user, p))
            if isinstance(data, dict) and data.get("default_branch"):
                return data["default_branch"]
        if _hooks_mod is not None:
            return "main"
        else:
            data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/branches", {"per_page": 1}, p),
                            _repo_token(owner, repo, user, p))
            if isinstance(data, list) and data and data[0].get("name"):
                return data[0]["name"]
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve default ref failed: {e}")
    return "main"


def _ref_to_tree_sha(p: str, owner: str, repo: str, ref: str, user: dict) -> str | None:
    """ref 解析为无斜杠的 tree/commit sha（git-repo-tree-slash-ref-design §3.1）。

    - GitCode：`/commits?sha={ref}`（query 参数形态，urlencode 免斜杠切分）→ commit 的
      `commit.tree.sha`；与 `_github_tree_sha` 同思路。
    - GitHub：复用 `_github_tree_sha`（本函数对 github provider 不额外发请求，直接委托；
      其失败兜底仍返回原 ref，由上游 git/trees 404 兜底）。
    - Issue #734：GitCode 解析不到 commit（空列表/坏结构）→ 返回 None，调用方按
      「ref 不存在 → 404」归一处理（不再保序降级返回原 ref）；上游错误（含 404）
      按 #549 透传。
    """
    if _tree_family(p) == "github_api":
        return _github_tree_sha(owner, repo, ref, user)
    try:
        # GitCode: /commits?sha={ref}&per_page=1 → 首条 commit 的 commit.tree.sha
        data = _vcs_req(p, "GET", _vcs_url(owner, repo, "/commits", {"sha": ref, "per_page": 1}, p),
                        _repo_token(owner, repo, user, p))
        _c = None
        if isinstance(data, list):
            _c = data[0] if data else None
        elif isinstance(data, dict):
            _c = data
        if _c is not None:
            _tree = (_c.get("commit") or {}).get("tree") or {}
            if isinstance(_tree, dict) and _tree.get("sha"):
                return _tree["sha"]
            if _c.get("sha"):
                return _c["sha"]
        log.info(f"gitrepo_tree: ref not found via commits lookup: {ref}")
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve tree sha failed for ref={ref}: {e}")
    return None


def _github_tree_sha(owner: str, repo: str, ref: str, user: dict) -> str:
    """GitHub：从 ref 解析 tree sha（GET commit 的 commit.tree.sha）。"""
    try:
        data = _vcs_req("github", "GET", _vcs_url(owner, repo, f"/commits/{ref}", {"per_page": 1}, "github"),
                        _repo_token(owner, repo, user, "github"))
        if isinstance(data, list) and data:
            _c = data[0]
        elif isinstance(data, dict):
            _c = data
        else:
            raise ValueError("unexpected commits response")
        # commit.tree.sha 或携带为 dict
        _tree = _c.get("commit", {}).get("tree", {}) or _c.get("tree", {})
        if isinstance(_tree, dict) and _tree.get("sha"):
            return _tree["sha"]
    except Exception as e:
        log.warning(f"gitrepo_tree: resolve github tree sha failed: {e}")
    # 兜底：tree sha 直接用 ref（GitHub /git/trees/{ref} 分支名也可，但 sha 更稳）
    return ref


@router.get("/{owner}/{repo}/contents", operation_id="gitrepo_contents_root", summary="Repository contents: root directory listing", description="Repository root directory listing (empty path returns the GitCode root array).")
def list_root_contents(owner: str, repo: str, ref: str = Query("", description="分支/引用"),
                       user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    """取仓库根目录条目列表（空 path → GitCode contents 返回根目录数组）。"""
    _hooks, _api_base = _repo_path_hooks(p)
    if _hooks is not None and not (ref or "").strip():
        ref = _default_ref(p, owner, repo, user)      # GitLab 不接受 ref=HEAD
    if _hooks is not None:
        return _hooks_paged(_hooks, getattr(_hooks, "dir_url"), p, _repo_token(owner, repo, user, p),
                            _api_base, owner, repo, "", ref)
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/", {"ref": ref}, p),
                    _repo_token(owner, repo, user, p))


@router.get("/{owner}/{repo}/contents/{path:path}", operation_id="gitrepo_contents", summary="Repository contents: dir listing or file content (base64)", description="Repository contents via the Git provider: empty/root or directory returns an entry list; a file returns base64 content.")
def get_file_content(owner: str, repo: str, path: str = "", ref: str = Query("", description="分支/引用"),
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # GitLab 方言族：/contents/{path} 无对应端点。先按**文件**取（/repository/files/{path}），
    # 上游 404 说明是目录 → 回落目录列表（/repository/tree?path=），与网关「文件/目录同端点」
    # 语义对齐（PR #1854 的 contents 404 回退同口径）。
    _hooks, _api_base = _repo_path_hooks(p)
    if _hooks is not None:
        if not (ref or "").strip():
            ref = _default_ref(p, owner, repo, user)  # GitLab 不接受 ref=HEAD
        _token = _repo_token(owner, repo, user, p)
        try:
            data = _vcs_req(p, "GET", getattr(_hooks, "file_url")(_api_base, owner, repo, path, ref), _token)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            return _hooks_paged(_hooks, getattr(_hooks, "dir_url"), p, _token,
                                _api_base, owner, repo, path, ref)
        _norm = getattr(_hooks, "normalize_file", None)
        return _norm(data, path) if callable(_norm) else data
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/contents/" + path, {"ref": ref}, p),
                    _repo_token(owner, repo, user, p))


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
    _color = (body.color or "").strip().lstrip("#")
    if _pflag(p, "LABEL_COLOR_PREFIX_HASH"):
        _color = f"#{_color}"
    return _vcs_req(p, "POST", _vcs_url(owner, repo, "/labels", None, p), _repo_token(owner, repo, user, p),
                    {"name": body.name, "color": _color})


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


def _fetch_gitcode_milestones(owner: str, repo: str, user: dict, p: str, want=None):
    """Issue #1005：分页取全量里程碑（用于 milestone_id 的 id/number 解析）。

    ``want`` 给定时（issues update 的解析路径）：一旦本页出现匹配的 id/number 就停止翻页，
    把常见情形的上游往返从「整表 6~10 次」降到 1~2 次（Issue #1076 复审的延迟尖峰）。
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
        if want is not None and _resolve_gitcode_milestone(items, want) is not None:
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


def _milestone_due_on(provider: str, due_on: str, *, required: bool = False) -> str:
    """milestones due_on 方言归一（provider 契约开关派生，无平台枚举）。

    - `MILESTONE_DUE_ON_REQUIRED=True`（gitcode/gitee）且缺失/空 → 本地 400 可读
      文案（零上游外呼；不静默补缺省——假日期会污染逾期/排序口径）；
    - `MILESTONE_DUE_DATE_ONLY=True`（gitcode）→ 截为 YYYY-MM-DD（ISO 时间戳 400）；
    - `MILESTONE_DUE_TIME_ONLY=True`（github）→ 纯日期补 T00:00:00Z（纯日期 422）；
    - 全缺省 → 原样透传（通用契约）。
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
    if _pflag(provider, "MILESTONE_DUE_DATE_ONLY"):
        if not _DATE_ONLY_RE.match(due):
            due = due[:10]
    elif _pflag(provider, "MILESTONE_DUE_TIME_ONLY"):
        if _DATE_ONLY_RE.match(due):
            due = f"{due}T00:00:00Z"
    return due


# Issue #2082（#2082 移植）：milestones 服务端分页——上游翻页拉全量的每页条数（provider
# 上限 100 夹取）与安全页数上限（100 × 20 = 2000 条，超出仅告警返回已拉部分，与 branches q 扫描同模式）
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


@router.post("/{owner}/{repo}/milestones", operation_id="gitrepo_milestones_create", summary="Create milestone", description="Creates a repository milestone (title required; due_on is REQUIRED on GitCode/Gitee — those upstreams reject an empty due_on with 400, intercepted locally with a readable 400 — and optional on GitHub, ISO datetime). Provider passthrough, returns the created milestone with id; returned `state` is normalized to open/closed (active→open).", openapi_extra=_write_idempotency_contract())
def create_milestone(owner: str, repo: str, body: MilestoneCreateBody,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #632（对齐 #577）：字段语义一致 → 直调透传（同 labels 模式）；due_on 走
    # provider 契约开关归一（必填拦截 / 日期化 / datetime 化，见 _milestone_due_on）。
    payload = {k: v for k, v in
               {"title": body.title, "description": body.description,
                "due_on": _milestone_due_on(p, body.due_on, required=True)}.items() if v != ""}
    data = _vcs_req(p, "POST", _vcs_url(owner, repo, "/milestones", None, p),
                    _repo_token(owner, repo, user, p), payload)
    return _normalize_milestone_states(data)


@router.patch("/{owner}/{repo}/milestones/{number}", operation_id="gitrepo_milestones_update", summary="Update milestone", description="Updates a repository milestone by number (title/description/due_on/state; empty fields are not passed through). Provider passthrough; returned `state` is normalized to open/closed (active→open). GitCode caveat (live-fire evidence): its PATCH requires non-empty title AND due_on on every update (partial updates get upstream 400 'title must not be empty' / 'due_on must not be empty') — pass the full field set when updating GitCode milestones.", openapi_extra=_write_idempotency_contract())
def update_milestone(owner: str, repo: str, number: int, body: MilestoneUpdateBody,
                     user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    payload = {k: v for k, v in
               {"title": body.title, "description": body.description,
                "due_on": _milestone_due_on(p, body.due_on), "state": body.state}.items() if v != ""}
    data = _vcs_req(p, "PATCH", _vcs_url(owner, repo, f"/milestones/{number}", None, p),
                    _repo_token(owner, repo, user, p), payload)
    return _normalize_milestone_states(data)


# ===================== Issues ==============
@router.get("/{owner}/{repo}/issues", operation_id="gitrepo_issues_list", summary="List issues", description="Lists repository issues (state open/closed/all filter, paged).")
def list_issues(owner: str, repo: str, state: str = Query("open"),
                page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=100),
                user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    state = translate_query_state(p, state)
    return _vcs_req(p, "GET", _vcs_url(owner, repo, "/issues",
                                        {"state": state, "page": page, "per_page": per_page}, p),
                    _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/issues", operation_id="gitrepo_issues_create", summary="Create issue", description="Creates an issue (title/body/assignee).", openapi_extra=_write_idempotency_contract())
def create_issue(owner: str, repo: str, body: IssueCreateBody, user: dict = Depends(get_current_user_or_api_key),
                 p: str = Depends(_provider)):
    # Issue #372 §30: issue body 追加 grape-auto-comment 标记
    _body = body.body or ""
    # Issue #2225 P2（QA 裁定 11-16）：新建 Issue 无目标号可比，但正文主语锚点仍可比对
    # ——首个 `Issue #N` 与当前会话任务不一致（暂存被覆写）→ 409 且无线上写入；
    # 无锚点放行，不阻断正常发布。
    # Issue #4844：归并/转交建单（cross_link / source_repo+source_issue）时由服务端回填
    # 来源链接 `owner/repo#N`——来源仓身份取会话 token 的 repo_key，不采信客户端自称。
    _guard_ctx = _release_guard_reject(user, operation="issues create", body=_body,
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
    resp = _vcs_req(p, "POST", _url, _repo_token(owner, repo, user, p), payload)
    # Issue #453 代发台账（S12 写入点1）：建 Issue 入账，webhook 回流按编号对账
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        from src.kernel.repo_key import to_repo_key
        _rk = to_repo_key(f"{owner}/{repo}", p)
        _cid = extract_content_id(resp, "issue")
        record_outbound(p, _rk, "issue", _cid, issue_number=_cid,
                        content_hash=content_hash_md5(_body))
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_issue) failed: {_e}")
    return resp


@router.get("/{owner}/{repo}/issues/{number}", operation_id="gitrepo_issues_get", summary="Get issue", description="Returns a single issue.")
def get_issue(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
              p: str = Depends(_provider)):
    # Issue #3759 复审（QA Required 1）：用户态读路径**不写**仓库级 VCS 台账、也**不**
    # 按仓库级熔断短路。原因：调用方凭据与平台仓储读 token 的可见性相互独立（私有仓/
    # 机器人失可见性时上游 /repos 同样返 404），用调用方的 400/401/403/422/404 写仓库级
    # `vcs_missing` 会把健康仓库判死，让有权限的调用方吃到合成 404、并连带让
    # issue 卡被 `_confirm_missing` 软删。仓库级事实只由平台凭据的读路径
    # （`event_pipeline._vcs_get_issue`）落账；此处仅保持上游状态码透传（#549/#558）与
    # 日志窗口聚合。
    try:
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}", None, p), _repo_token(owner, repo, user, p))
    except HTTPException as _exc:
        if _is_permanent_upstream_status(_exc.status_code):
            try:
                from src.domains.runtime.vcs import issue_poll_breaker as _breaker
                from src.kernel.repo_key import to_repo_key as _trk
                _breaker.note_caller_error(_trk(f"{owner}/{repo}", p), _exc.status_code,
                                           operation=f"issues/{number}")
            except Exception:  # noqa: BLE001 - 台账写失败不得改变 404/403 契约
                pass
        raise
    # Issue #1005：回显的 milestone 同样补 id（供 QA 断言），state 归一与列表口径一致。
    return _normalize_issue_milestone(resp)


@router.patch("/{owner}/{repo}/issues/{number}", operation_id="gitrepo_issues_update", summary="Update an issue", description="Updates an issue (labels/assignee/milestone/state/body). GitCode: milestone_id prefers the milestone `id` and also accepts `number` (Issue #1005); the resolved milestone is sent upstream as `milestone`, PATCH auto-fills required repo/title. GitHub: milestone_id maps to the upstream `milestone` field (milestone number). The milestone is pre-validated before write and the existing value is preserved/rolled back on failure; success is read-back verified and echoed. Failure semantics are distinguishable instead of a generic 502: 400 when the milestone does not exist / is not visible, 403 when the caller lacks permission, 422 when upstream accepted the PATCH but ignored the milestone. Upstream real failures still return 5xx.", openapi_extra=_write_idempotency_contract())
def update_issue(owner: str, repo: str, number: int | str, body: IssueUpdateBody,
                 user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #372 §30: body 字段追加 grape-auto-comment 标记（与 create_issue_comment 一致）
    # 路径 B 场景 actor=用户 → webhook 事件 → 自循环检测标记层需能拦截
    _body = body.body or ""
    # Issue #2225：发布前一致性断言——目标 Issue / 正文主语与当前会话任务不一致 → 409。
    _release_guard_reject(user, operation=f"issues update #{number}", target_issue=number,
                          body=_body, allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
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
        _milestones = _fetch_gitcode_milestones(owner, repo, user, p, want=body.milestone_id)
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
    _pre_issue = None
    if _owner_path and (_want_milestone or "title" not in payload):
        payload.setdefault("repo", repo if _pflag(p, "ISSUE_BODY_REPO_BARE") else f"{owner}/{repo}")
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
    resp = _vcs_req(p, "PATCH", _issue_write_url(owner, repo, number, p),
                    _repo_token(owner, repo, user, p), payload)
    # Issue #453 代发台账（S14 编辑回声）：代编辑正文无 comment_id，按 (repo+指纹) 记账；
    # S19：非 body 修改（assignee/labels/state）记 issue_meta（编号键）——元数据回声对账
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        from src.kernel.repo_key import to_repo_key
        _rk = to_repo_key(f"{owner}/{repo}", p)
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
    if _want_milestone and isinstance(resp, dict) and "error" not in resp and _pflag(p, "MILESTONE_VERIFY_READBACK"):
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
                           f"{_rollback_note}"})
        resp = dict(resp)
        resp["milestone"] = _normalize_milestone_states(_ms)
    return resp


@router.post("/{owner}/{repo}/issues/{number}/close", operation_id="gitrepo_issues_close", summary="Close issue", description="Closes an issue on the Git provider. Provider-adapted: GitHub PATCH state=closed; GitCode PATCH state=close with the required repo/title (title auto-fetched). Returns the updated issue, or 502 if the provider does not apply the close.", openapi_extra=_write_idempotency_contract())
def close_issue(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
                p: str = Depends(_provider)):
    """关闭 Issue（对外接口，供 grape-cli / agent 使用）。平台差异复用 VcsApiClient.close_issue（#209 实测）：
    - GitHub：PATCH {"state": "closed"}
    - GitCode：PATCH body 必填 repo+title、state 值为 close（reopen/close），title 需先 GET 取回。
    """
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient(p, _repo_token(owner, repo, user, p), owner, repo)
    resp = client.close_issue(number)
    if isinstance(resp, dict) and resp.get("error"):
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"关闭 Issue 失败: {resp.get('error')}"})
    return resp


@router.get("/{owner}/{repo}/issues/{number}/comments", operation_id="gitrepo_issues_comments_list", summary="List issue comments", description="Lists comments on an issue.")
def list_issue_comments(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
                        p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/issues/{number}/comments", None, p),
                    _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/issues/{number}/comments", operation_id="gitrepo_issues_comments_create", summary="Create issue comment", description="Creates a comment on an issue (body required).", openapi_extra=_write_idempotency_contract())
def create_issue_comment(owner: str, repo: str, number: int | str, body: CommentBody,
                         user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #2225 P1（QA 裁定 11-16）：评论正文落上游前过一致性断言——目标 Issue 或正文
    # 主语锚点与当前会话任务不一致（暂存被覆写）→ 409 且无线上写入。讨论区 chat 会话
    # 代发的用户真实回复不经断言（resolve 对 chat fail-open）。
    _guard_ctx = _release_guard_reject(user, operation=f"issues comment #{number}",
                                       target_issue=number,
                                       body=body.body or "",
                                       allow_cross_issue=body.allow_cross_issue,
                                       owner=owner, repo=repo, provider=p,
                                       source_repo=body.source_repo,
                                       source_issue=body.source_issue,
                                       cross_link=body.cross_link)
    _comment_body = _with_cross_repo_source(body.body or "", _guard_ctx)
    resp = _vcs_req(p, "POST", _vcs_url(owner, repo, f"/issues/{number}/comments", None, p),
                    _repo_token(owner, repo, user, p), {"body": _comment_body})
    # Issue #453 代发台账（S12 写入点1）：评论入账，webhook 回流按评论 ID 对账。
    # 写侧语义净化（issue-comment-resume-outbound-ledger-fix-design.md §2.2）：台账本质是「系统自回帖
    # 回声抑制」。讨论区经 chat agent 会话（agent_type=chat，_repo_token 解析为**用户 token**）代发的评论
    # 是用户真实回复（正遭受 awaiting_input 恢复所需），必须留回声 → 不记账；devops 事件 agent
    # （agent_type≠chat，bot token 仓库身份）系统回帖 → 记账。git-repo API 仅接受 tk_ 会话 token
    # （_repo_token 403 非 session），故无 jwt/api_key 分支。
    if user.get("agent_type") != "chat":
        try:
            from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
            from src.kernel.repo_key import to_repo_key
            _rk = to_repo_key(f"{owner}/{repo}", p)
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
    _guard_ctx = _release_guard_reject(user, operation=f"issues comment #{number}",
                                       target_issue=number,
                                       body=body.body or "",
                                       allow_cross_issue=body.allow_cross_issue,
                                       owner=owner, repo=repo, provider=p,
                                       source_repo=body.source_repo,
                                       source_issue=body.source_issue,
                                       cross_link=body.cross_link)
    _comment_body = _with_cross_repo_source(body.body or "", _guard_ctx)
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
    # Issue #372 §30: PR body 追加 grape-auto-comment 标记（与 create_issue_comment 一致）
    _body = body.body or ""
    related = list(body.related_issue_nums or [])
    # Issue #2225：发布前一致性断言——PR 标题/正文主语/关联 Issue 与当前会话任务不一致 → 409。
    _release_guard_reject(user, operation="pulls create", title=body.title or "",
                          body=_body, related_issue_nums=related,
                          allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    if _body and "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    # Issue #728：自动关联走上下文过滤层——调用方未显式传 related_issue_nums 且
    # body 非空时，剥离代码块/行内反引号/引用块后提取 Issue 号（非语义语境的 #N
    # 不再被自动关联捕获；显式 related_issue_nums 优先，不受过滤影响）。
    if not related and _body:
        from src.domains.runtime.vcs.issue_ref_filter import extract_related_issue_nums
        related = extract_related_issue_nums(_body)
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
            from src.kernel.repo_key import to_repo_key

            _qa_rk = to_repo_key(f"{owner}/{repo}", p)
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
    neutral = {
        "title": body.title,
        "head": body.head,
        "base": body.base,
        "body": _body,
        "related_issue_nums": related,
        "auto_close_issues": _auto_close,
        # 必须在 neutral 里显式带上：provider 规则只决定「怎么翻译」，中性字典才是
        # 上游 payload 的唯一来源，漏了这行字段到不了 VCS 且不报错。
        "prune_source_branch": body.prune_source_branch,
    }
    payload = translate_inbound(p, "pulls", "create", neutral, {"owner_repo": f"{owner}/{repo}"})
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
        from src.kernel.repo_key import to_repo_key
        record_outbound(p, to_repo_key(f"{owner}/{repo}", p), "pr", extract_content_id(resp, "issue"),
                        issue_number=extract_content_id(resp, "issue"),
                        content_hash=content_hash_md5(_body) if _body else "")
    except Exception as _e:
        log.warning(f"outbound_ledger record (create_pull) failed: {_e}")
    return resp


@router.get("/{owner}/{repo}/pulls/{number}", operation_id="gitrepo_pulls_get", summary="Get pull request", description="Returns a single pull request. Issue #2324: attaches merge_readiness, the shared combined merge judgement (mergeable && can_merge_check && approval_reviewers_required_passed) also used by the pre-merge check.")
def get_pull(owner: str, repo: str, number: int | str, user: dict = Depends(get_current_user_or_api_key),
             p: str = Depends(_provider)):
    _detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p),
                       _repo_token(owner, repo, user, p))
    # Issue #2324：QA 合并判定与自动合入前置检查共用同一实现（口径一致）。
    if isinstance(_detail, dict):
        from src.api.merge_readiness import evaluate_merge_readiness

        _detail = {**_detail, "merge_readiness": evaluate_merge_readiness(_detail, p)}
    return _detail


@router.patch("/{owner}/{repo}/pulls/{number}", operation_id="gitrepo_pulls_update", summary="Update pull request", description="Updates a pull request (title/body/labels/state). `state` accepts open/closed and is forwarded to the provider PATCH body (empty = unchanged); providers without state semantics keep returning the unchanged pull request.", openapi_extra=_write_idempotency_contract())
def update_pull(owner: str, repo: str, number: int, body: PRUpdateBody,
                user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #372 §30: PR body 追加 grape-auto-comment 标记
    _body = body.body or ""
    # Issue #2225：发布前一致性断言（PR 标题/正文主语与当前会话任务一致）。
    _release_guard_reject(user, operation=f"pulls update #{number}", title=body.title or "",
                          body=_body, allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    if _body and "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    # Issue #581：labels 双通道适配（GitHub→数组 / GitCode→逗号字符串透传）；空值过滤语义不变。
    # GitHub "Update a pull request" 端点不接受 labels 字段（真实调用 422），PR 标签
    # 必须走 PATCH /issues/{n}（GitHub PR 复用 issue 元数据端点）——labels 单独拆分请求。
    _labels = _provider_labels(p, body.labels)
    _via_issues = _pr_labels_via_issues(p)
    _gh_labels = _labels if _via_issues else ""
    # B3②：state 前置校验（非法值本地 400，不透传上游误导文案）
    _state = (body.state or "").strip().lower()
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
    try:
        from src.kernel.outbound_ledger import record_outbound, content_hash_md5
        from src.kernel.repo_key import to_repo_key
        record_outbound(p, to_repo_key(f"{owner}/{repo}", p), "pr", str(number),
                        issue_number=str(number),
                        content_hash=content_hash_md5(_body) if _body else "")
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
        from src.kernel.repo_key import to_repo_key
        record_outbound(p, to_repo_key(f"{owner}/{repo}", p), "pr", str(number),
                        issue_number=str(issue_number))
    except Exception as _e:
        log.warning(f"outbound_ledger record (unlink_pull_issue) failed: {_e}")
    return {"unlinked": True, "pr_number": number, "issue_number": issue_number,
            "remaining_issue_nums": _remaining, "pr": resp}


def _fetch_pull_detail(owner: str, repo: str, number: int, p: str,
                       token: str) -> dict | None:
    """best-effort 取 PR 详情：成功返回 dict，上游异常返回 None（fail-open 放行）。

    供合入门禁与 base 快照复用同一次响应，避免合入路径重复 GET 同一 PR。
    """
    try:
        _detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}", None, p), token)
        return _detail if isinstance(_detail, dict) else None
    except Exception as _e:
        log.warning(f"qa gate: pull detail fetch failed (fail-open) "
                    f"{owner}/{repo}#{number}: {_e}")
        return None


def _pre_merge_qa_gate(owner: str, repo: str, number: int, p: str, token: str,
                       repo_key: str, pr_detail: dict | None = None,
                       detail_loaded: bool = False) -> None:
    """合入前 QA 结论门禁（Issue #1739）：qa 最新结论 fail 时标注并 409 阻断。

    - 关联来源 = PR body 的 #N 引用 + PR 详情 ``issues`` 关联（``inner_issue_nums``
      显式关联的 PR body 可能不含 #N，只读 body 会被绕过）；
    - 多 Issue PR 逐一校验并标注全部失败 Issue；
    - ``pr_detail``/``detail_loaded``：复用调用方已取得的 PR 详情，避免重复请求；
    - 仅本门禁自身的 409 才阻断合入；查询异常（PR 详情 404/502 等）fail-open，
      不破坏合入可用性。
    """
    from src.api.merge_gate import record_gate_log
    from src.api.qa_gate import annotate_qa_failures, collect_qa_failures
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.vcs.issue_ref_filter import extract_related_issue_nums

    _failures: list[dict] = []
    try:
        _pr = pr_detail if detail_loaded else _fetch_pull_detail(
            owner, repo, number, p, token)
        _pr_body = ""
        _rel_nums = []
        if isinstance(_pr, dict):
            _pr_body = str(_pr.get("body") or _pr.get("description") or "")
            _linked = _pr.get("issues")
            if isinstance(_linked, list):
                for _it in _linked:
                    _n = _it.get("number") if isinstance(_it, dict) else None
                    if isinstance(_n, int) and _n > 0:
                        _rel_nums.append(_n)
        # Issue #2429：显式 issues 关联是本 PR 的权威 Issue 链；此时不再叠加 body
        # 里的自然语言 #N，避免“同 Issue #214 / 参考 #178”这类交叉引用把其他
        # Issue 的历史归档结论带入当前 PR 的合入门禁。无显式关联时才回退 body。
        if _pr_body and not _rel_nums:
            _rel_nums.extend(extract_related_issue_nums(_pr_body))
        _rel_nums = list(dict.fromkeys(_rel_nums))  # 去重且保序
        if _rel_nums:
            _failures = collect_qa_failures(to_repo_key(f"{owner}/{repo}", p), _rel_nums)
    except Exception as _e:
        log.warning(f"qa gate: merge pre-check failed (fail-open) {owner}/{repo}#{number}: {_e}")
        return
    if not _failures:
        return
    _qa_rk = to_repo_key(f"{owner}/{repo}", p)
    annotate_qa_failures(_qa_rk, _failures, pr_number=number)
    _first = _failures[0]
    record_gate_log(repo_key, number, "pre_merge_qa", "blocked",
                    {"qa_failed": {"issue": _first["issue"],
                                   "event_seq": _first["info"].get("event_seq"),
                                   "status": _first["info"].get("status")},
                     "qa_failed_issues": [f["issue"] for f in _failures]})
    _all_ids = ", ".join(f"#{f['issue']}" for f in _failures)
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "message": (f"merge blocked by QA gate (Issue #1739): latest qa conclusion "
                    f"is fail for issue(s) {_all_ids} "
                    f"(seq={_first['info'].get('event_seq')}); "
                    f"fix and re-run qa before merge. reason: "
                    f"{(_first['info'].get('reason') or '')[:200]}"),
        "gate": {"phase": "pre_merge_qa", "issue": _first["issue"],
                 "issues": [f["issue"] for f in _failures],
                 "event_seq": _first["info"].get("event_seq"),
                 "status": _first["info"].get("status")}})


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


@router.put("/{owner}/{repo}/pulls/{number}/merge", operation_id="gitrepo_pulls_merge",
            summary="Merge pull request",
            description="Merges a pull request; returns {merged, sha}. Optional body: merge_method (merge/squash/rebase, default merge) and title (custom merge commit title), passed through to the provider merge endpoint. Upstream failures (e.g. 405 not mergeable) return the upstream status code with the full error message. Issue #2492: merge_method=rebase failures are classified — a rebase conflict returns a Chinese structured detail (reason=rebase_conflict, conflict_commits, suggestion, upstream_message) and any other rebase failure returns a Chinese fallback hint (reason=rebase_failed), both keeping the upstream status code and the raw message in detail.upstream_message; merge/squash failures keep the upstream message untouched. WARNING (live-fire evidence 2026-11-13): an empty body is a REAL merge — GitCode PUT /pulls/{n}/merge with no fields merged the PR with upstream defaults ({merged: true}); there is no dry-run on this endpoint.")
def merge_pull(owner: str, repo: str, number: int, body: PRMergeBody | None = None,
               user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #558：merge_method/title 透传（空值过滤，缺省保持 body=None 存量行为）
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
    # PR #874 审查修正：合入前记录 base 分支 sha（post-merge compare 扫描的起点）
    _base_info = {"ref": "", "sha": ""}
    _base = (_pr_detail or {}).get("base") if isinstance(_pr_detail, dict) else None
    if isinstance(_base, dict):
        _base_info = {"ref": _base.get("ref") or "", "sha": _base.get("sha") or ""}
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

    _readiness = evaluate_merge_readiness(_pr_detail, p)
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
            from src.kernel.repo_key import to_repo_key
            record_outbound(p, to_repo_key(f"{owner}/{repo}", p), "pr_merge_blocked", str(number),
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
    # Issue #752（M1，PR #874 审查修正）：合入后扫描 base 分支合入结果（pre-merge base sha
    # → 合入后 tip 的 compare diff）——覆盖自动复测等旁路写入 base 分支的残留（PR files
    # 复扫永远与 pre_merge 同结果，检不出旁路）；命中告警+日志（合入已完成无法回滚，
    # 人工裁决），未命中记录 passed。fail-open 不影响返回。
    _merge_sha = resp.get("sha") or "" if isinstance(resp, dict) else ""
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
        from src.kernel.repo_key import to_repo_key
        record_outbound(p, to_repo_key(f"{owner}/{repo}", p), "pr_merge", str(number),
                        issue_number=str(number))
    except Exception as _e:
        log.warning(f"outbound_ledger record (merge_pull) failed: {_e}")
    return resp


@router.get("/{owner}/{repo}/pulls/{number}/comments", operation_id="gitrepo_pulls_comments_list", summary="List PR comments", description="Lists PR inline comments.")
def list_pull_comments(owner: str, repo: str, number: int, user: dict = Depends(get_current_user_or_api_key),
                       p: str = Depends(_provider)):
    return _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/comments", None, p),
                    _repo_token(owner, repo, user, p))


@router.post("/{owner}/{repo}/pulls/{number}/comments", operation_id="gitrepo_pulls_comments_create", summary="Create PR comment",
             description="Creates a PR comment (body required). Issue #585: the GitHub provider routes this through "
                         "POST /issues/{number}/comments (a PR is an issue; that endpoint only needs body), because "
                         "GitHub's /pulls/{n}/comments is the inline review comment endpoint which requires "
                         "commit_id/path/line and returns 422 for body-only payloads. GitCode keeps /pulls/{n}/comments. "
                         "Issue #754: GitCode 405 (PR already merged, not reviewable) automatically falls back to "
                         "POST /issues/{number}/comments (equivalent trace channel, PR-is-issue semantics).")
def create_pull_comment(owner: str, repo: str, number: int, body: CommentBody,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #372 R4.1: PR 评论同样追加标记
    _body = body.body or ""
    # Issue #2225 P1（QA 裁定 11-16）：PR 评论正文落上游前过一致性断言——正文主语锚点是
    # 其他 Issue（暂存被覆写）→ 409 且无线上写入。PR 号与任务 Issue 号属不同号段空间，
    # 不做 target 比对：PR 号恒不等于任务 Issue 号，比对无判别力且会误杀全部正常 PR 评论；
    # 伪造跨 Issue 正文由 body 主语锚点拦（与 pulls create/update 同口径）。
    _release_guard_reject(user, operation=f"pulls comment #{number}", body=body.body or "",
                          allow_cross_issue=body.allow_cross_issue,
                          owner=owner, repo=repo, provider=p)
    if "<!-- grape-auto-comment -->" not in _body:
        _body = _body + "\n<!-- grape-auto-comment -->"
    # Issue #585 Bug 1: GitHub POST /pulls/{n}/comments 是 inline review comment 端点
    # （必填 commit_id/path/line），仅传 body 必然 422；PR 本身是 issue，改用
    # /issues/{n}/comments 发普通 PR 评论（仅需 body），与 GitCode 行为对齐。
    _comments_path = f"/{_pr_comment_endpoint(p)}/{number}/comments"
    # Issue #754：GitCode 已 merged PR 上 POST /pulls/{n}/comments 返回 405
    # （not allowed to be reviewed after being merged）→ 等价留痕通道回写兜底：
    # PR=issue 语义（同 #585 方案），改走 /issues/{n}/comments，闭环说明不再散落 Issue。
    _fallback_path = None if _pr_comment_endpoint(p) == "issues" else f"/issues/{number}/comments"
    _token = _repo_token(owner, repo, user, p)
    try:
        resp = _vcs_req(p, "POST", _vcs_url(owner, repo, _comments_path, None, p),
                        _token, {"body": _body})
    except HTTPException as _e:
        if _fallback_path and getattr(_e, "status_code", None) == 405:
            log.warning(f"Issue #754 PR comment 405 on {_comments_path} (merged PR?) "
                        f"→ fallback to {_fallback_path}")
            resp = _vcs_req(p, "POST", _vcs_url(owner, repo, _fallback_path, None, p),
                            _token, {"body": _body})
        else:
            raise
    # Issue #453 台账（S29-G1，网关 PR 端点族补全）：PR 评论入账——系统内部发 PR 评论
    # 走 event_pipeline 裸 urllib 路径（已入账），此网关端点原先漏账，仅剩外部 API 调用者
    # 的理论路径无台账防线。回流按 note_hook_pr 评论 ID 对账；系统内部 QA 回帖 PR 的
    # note_hook_pr 回声即命中。best-effort 不阻断。
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        from src.kernel.repo_key import to_repo_key
        record_outbound(p, to_repo_key(f"{owner}/{repo}", p), "issue_comment",
                        extract_content_id(resp, "issue_comment"),
                        issue_number=str(number), content_hash=content_hash_md5(_body))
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


def _comment_write_subpath(p: str, scope: str, note_id: str, number: int | str) -> str:
    """评论 update/delete 的上游子路径（扁平 vs 带号形态，按 provider 能力位）。"""
    if scope == "issues":
        if _pflag(p, "ISSUE_COMMENT_FLAT_PATH", True):
            return f"/issues/comments/{note_id}"
        return f"/issues/{number}/comments/{note_id}"
    if _pflag(p, "PR_COMMENT_FLAT_PATH", True):
        return f"/pulls/comments/{note_id}"
    return f"/pulls/{number}/comments/{note_id}"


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


def _pull_comment_primary_scope(p: str) -> str:
    """PR 评论创建同源通道：github=issues（issue 评论端点），其余=pulls。"""
    return "issues" if _pr_comment_endpoint(p) == "issues" else "pulls"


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
    _token = _repo_token(owner, repo, user, p)
    note_id, scope = _resolve_pull_comment_target(p, owner, repo, number, comment_id, _token)
    return _write_pull_comment_note(p, "PATCH", owner, repo, number, note_id, _token, scope,
                                    {"body": body.body})


@router.delete("/{owner}/{repo}/pulls/{number}/comments/{comment_id}", operation_id="gitrepo_pulls_comments_delete", summary="Delete PR comment", description="Deletes a PR comment by comment id. Issue #563: CLI self-correction for mis-sent PR comments. comment_id accepts the numeric note_id or the hex id returned by the create/list response (gitcode/gitee: resolved to note_id server-side before DELETE; hex is rejected by those upstreams). Issue #3821: routes to the same note channel used at create time (/pulls note vs /issues note for merged-PR fallback).")
def delete_pull_comment(owner: str, repo: str, number: int, comment_id: str,
                        user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    _token = _repo_token(owner, repo, user, p)
    note_id, scope = _resolve_pull_comment_target(p, owner, repo, number, comment_id, _token)
    return _write_pull_comment_note(p, "DELETE", owner, repo, number, note_id, _token, scope)


def _normalize_pull_files_diff(resp):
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
            log.warning(f"Pull files diff consistency check failed for {item.get('filename')!r}: "
                        "no non-empty diff at .patch.diff after normalization")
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
                        "is always a bare diff text string (single json.loads downstream).")
def list_pull_files(owner: str, repo: str, number: int, page: int = Query(1, ge=1),
                    per_page: int = Query(100, ge=1, le=100),
                    user: dict = Depends(get_current_user_or_api_key), p: str = Depends(_provider)):
    # Issue #585 Bug 2: 未透传分页参数时 GitHub 默认 per_page=30，>30 文件的 PR 被静默截断
    # Issue #731: 出参归一化——diff 字段统一收敛到 .patch.diff（详见 _normalize_pull_files_diff）
    resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/files",
                                       {"page": page, "per_page": per_page}, p),
                    _repo_token(owner, repo, user, p))
    # Issue #1786（#1790/#1786 移植）：归一化后纯投影——顶层 diff 别名 + diff_unavailable_reason
    return _project_pull_files_diff(_normalize_pull_files_diff(resp))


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
    body = body or ArtifactCleanBody(dry_run=True, ref='', message='')
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.engine.cleanup import ArtifactScope, precheck_issue_artifacts
    from src.domains.runtime.vcs.guard_impact import delete_issue_artifacts

    token = _repo_token(owner, repo, user, p)
    ref = (body.ref or "").strip() or _default_ref(p, owner, repo, user)
    scope = ArtifactScope(repo_key=to_repo_key(f"{owner}/{repo}", p), ref=ref,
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
                    path: str | None = None) -> dict:
    """git-repo 组统一 404 detail 包络（Issue #1871/#2035 QA 复审去重共体）：
    code 语义可判定，回显 owner/repo/ref（contents 组另回显请求 path）。"""
    detail = {"code": code, "message": message, "owner": owner, "repo": repo, "ref": ref}
    if path is not None:
        detail["path"] = path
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
