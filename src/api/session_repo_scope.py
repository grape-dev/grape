"""会话 token（tk_）的仓库作用域：会话仓 + 当前任务场景的关联仓。

本模块只服务 git-repo 透传层（`src/api/git_repo_api.py::_repo_token` 及其写端点），
解决两件事：

1. **补授权**：任务所属场景配置了关联仓库（`devops_pipeline_scene.linked_repos` /
   `advanced_options.linked_repos`）时，该任务的会话 token 自动获得在这些关联仓
   「建单 / 评论 / 读」以及「更新本任务 PR 的 title/body」的权限，agent 直接
   `grape git-repo issues create` / `pulls update` 即可，不需要另外发放用户级 API Key。
2. **收口**：会话 token 对**非**会话仓、**非**关联仓的 git-repo 调用一律拒绝。
   改造前 `_repo_token` 对 worker 会话 token 完全没有仓库比对（只派生 provider），
   任何一张 tk_ 都能打任意托管仓。

分层说明（check-arch R1/R2）：判定必须读 mgmt 域的场景配置与 runtime 域的任务归属，
因此不能放 `src/kernel/`（kernel 禁止 import `src.domains.*` / `src.api.*`）。本模块放在
`src/api/`，与唯一夹点同层，域间读取全部走 owner 域 public 原语。

模式（进程级 env，改后需重启对应进程）：

```
GRAPE_SESSION_REPO_SCOPE=off|shadow|enforce   # 默认 off
GRAPE_SESSION_REPO_SCOPE_CACHE_S=30           # 判定结果进程内缓存秒数
```

- off：完全现状（不判定）。
- shadow：只判定、只记 `would_deny` 日志，不改行为——用于上线前估算误杀面。
- enforce：命中拒绝条件时 403 `REPO_OUT_OF_SESSION_SCOPE`。
"""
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

# 数值取值依据（B2 五源闸门）——**两个默认值目前均为 provisional，登记为待决策**：
#
#   GRAPE_SESSION_REPO_SCOPE_CACHE_S   = <undecided: 需场景 linked_repos 变更传播延迟测量>
#   GRAPE_SESSION_REPO_SCOPE_CACHE_MAX = <undecided: 需单进程活跃会话 token 峰值测量>
#
# 为什么先给 30 s / 4096 而不是留空：这两个值只在 shadow/enforce 档生效，默认 off 不参与任何
# 判定；留空会让开关一打开就退化成「每次请求 3 次查询」或「缓存无上限」，比 dev 默认更糟。
# 已知但未成形的依据（不作为五源记录使用）：
#   - 传播窗口：配置无广播通道，只在读时解析，所以「变更生效延迟 <= TTL」是机制属性而非测量值；
#     30 s 是机制的默认窗口，不是从现场延迟分布里取出的分位数。
#   - 条目上限：单条目 = session_key + 会话仓 + 若干关联仓键，量级百字节；4096 条约 1 MB 是
#     估算上界，不是按现场峰值取的容量规划值。
# 闭环要求：切 shadow / enforce 之前必须用现场测量替换上述 <undecided>（或在评审中登记业务
# 要求），否则保持 off。两个值都可用 env 覆盖，改后重启对应进程生效。
DEFAULT_CACHE_TTL_S = 30.0
DEFAULT_CACHE_MAX = 4096
# 缓存条目数的硬钳位（env 误配保护），同属缓存限额族，同样是待决策值：
#   MIN_CACHE_MAX = <undecided: 需缓存条目下界测量或明确业务约束>
#   MAX_CACHE_MAX = <undecided: 需缓存条目上界测量或明确业务约束>
# 为什么现在给数：下界存在是因为 1~2 条的缓存等于没有缓存、还会放大判定链查询；上界存在
# 是因为 env 误配（如 1e9）会把进程内存压垮。两者都是保护性边界，不是容量规划值——
# 切的档位越高，这两条越需要现场数据替换。
MIN_CACHE_MAX = 16
MAX_CACHE_MAX = 65536

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"

# capability 名（写端点显式声明，读类统一 "read"）
CAP_READ = "read"
CAP_ISSUES_CREATE = "issues:create"
CAP_ISSUES_UPDATE = "issues:update"
CAP_ISSUES_COMMENT = "issues:comment"
CAP_ISSUES_COMMENT_EDIT = "issues:comment:edit"
CAP_LABELS_WRITE = "labels:write"
CAP_MILESTONES_WRITE = "milestones:write"
CAP_PULLS_WRITE = "pulls:write"
# PR 元数据受限更新（仅 title/body，且端点再校验是本任务 PR）。与整体放行 pulls:write
# （建 PR / 合并等）分开登记，放权面按字段级收敛而不是按通道放开。
CAP_PULLS_UPDATE = "pulls:update"
CAP_PULLS_COMMENT = "pulls:comment"
CAP_PULLS_UNLINK = "pulls:unlink"
CAP_ARTIFACTS_CLEAN = "artifacts:clean"
# git 传输层（git_proxy 的 receive-pack）也是写通道：关联仓必须同样拒绝。
# 只做 deny 用，不属于 LINKED_ALLOWED_CAPABILITIES。
CAP_REPO_PUSH = "git:push"

# 关联仓的放行面：建单、评论、读，以及更新本任务 PR 的 title/body。
# 其余能力（改单、开/合 PR、label/milestone 写、clean artifacts）在关联仓一律 403。
LINKED_ALLOWED_CAPABILITIES = frozenset({
    CAP_READ, CAP_ISSUES_CREATE, CAP_ISSUES_COMMENT, CAP_PULLS_UPDATE})

# 放行面在 403 文案里的说法。文案从 _LINKED_ALLOWED_LABELS 派生，避免放行面与报错
# 各写一份而漂移。
_LINKED_ALLOWED_LABELS: tuple[tuple[str, str], ...] = (
    (CAP_READ, "读取"),
    (CAP_ISSUES_CREATE, "建单"),
    (CAP_ISSUES_COMMENT, "评论"),
    (CAP_PULLS_UPDATE, "更新本任务 PR 的 title/body"),
)


def _linked_allowed_summary() -> str:
    """403 文案里「关联仓允许什么」的一句话，与 LINKED_ALLOWED_CAPABILITIES 同源。"""
    return "、".join(label for cap, label in _LINKED_ALLOWED_LABELS
                     if cap in LINKED_ALLOWED_CAPABILITIES)

ERROR_CODE = "REPO_OUT_OF_SESSION_SCOPE"
REASON_REPO_OUT_OF_SCOPE = "repo_not_in_session_scope"
REASON_CAPABILITY_NOT_ALLOWED = "capability_not_allowed_for_linked_repo"

# key=(session_key, session_repo) → (expire_ts, linked_tuple, scene_id, issue_id)
_cache: dict[tuple[str, str], tuple[float, tuple[str, ...], str, str]] = {}


# ────────────────────────── 基础工具 ──────────────────────────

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
    # 下界保护：太小会让缓存形同虚设并放大判定链查询；上界只防误配。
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
    """清空判定缓存（测试用；生产靠 TTL 过期）。"""
    _cache.clear()


def _applicable(user: dict) -> bool:
    """只处理 git-repo 上的 worker 会话 token。

    - 非会话 token（JWT / API Key / 接管 tko_）→ 不归本模块管（tko_ 另有同仓校验）；
    - chat 会话 token 代表「人」在用用户身份查询仓库 → 保持现状，另案收紧；
    - 没有 repo_key 绑定的 token（历史形态）→ 无法判定，保持现状并留 debug 日志。
    """
    # auth_caps 是 token 类型的唯一事实源（ADR-2）：这里只认 worker 会话 token，
    # 接管 tko_ / 用户 key / JWT 一律不归本机制管（tko_ 另有同仓校验）。
    if auth_type_of(user) != SESSION_TOKEN:
        return False
    if str((user or {}).get("agent_type") or "") == "chat":
        return False
    return bool(str((user or {}).get("repo_key") or "").strip())


def bypass_reason(user: dict) -> str:
    """会话 token 落到本机制之外的原因（空串 = 不在扇区）。

    两类通道刻意保留现状：chat 会话 token 代表「人」用其本人 token 查仓（另案收紧）；
    没有 repo_key 的历史 tk_ 无法判定归属。两者在 shadow/enforce 下都会计入
    ``grape_session_scope_bypass_total{reason}``，切 enforce 前先看量级再定方案。
    """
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


# ────────────────────────── 判定链（全部只读） ──────────────────────────

def _issue_id_for_session(session_key: str) -> str:
    """session_key(=agent_tasks.id) → 任务所属 Issue（"#123"）；无/PR 订阅伪单返回空串。"""
    from src.domains.runtime.public import task_attribution_row_any  # 跨域只读口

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
    # agent_tasks.issue_id 还承载非 Issue 标识（autopilot-v 等）——只认纯数字号，
    # 其余按「无归属」处理（fail-closed 收敛为只剩会话仓）。
    digits = value.lstrip("#")
    if not digits.isdigit():
        return ""
    return f"#{digits}"


def _scene_id_for(repo_key: str, issue_id: str) -> str:
    """Issue 当前绑定场景（与会话 env 的 GRAPE_SCENE_ID 同源解析口径）。"""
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
    """场景关联仓库列表（独立列优先，空则 advanced_options.linked_repos）。"""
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
    """(cache 内) 解析会话允许的关联仓集合。失败一律收敛成「只有会话仓」。"""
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
    except Exception as exc:  # noqa: BLE001 - 解析失败一律按「未知」处理，见下
        resolved = False
        record_resolve_failed("resolve_error")
        log.warning(f"session_repo_scope: resolve failed session={session_key} "
                    f"repo={session_repo}: {exc}")
        issue_id, scene_id, linked = "", "", []

    # 失败不写缓存：否则一次场景库抖动会把「只剩会话仓」钉住 TTL 秒，撤权/授权都看不到；
    # 不缓存让下一个请求立刻重算（会话仓本身仍由 token 行逐请求校验，见 check_session_repo_scope）。
    if resolved and ttl > 0:
        if len(_cache) >= _cache_max():
            _cache.clear()
        _cache[(session_key, session_repo)] = (now + ttl, tuple(linked), scene_id, issue_id)
    return {"session_repo": session_repo, "linked": linked,
            "scene_id": scene_id, "issue_id": issue_id}


# ────────────────────────── 对外判定 ──────────────────────────

def _in_linked(scope: dict, target: str) -> bool:
    return any(same_repo_key(k, target) for k in scope.get("linked") or [])


def allowed_repo_keys(user: dict) -> list:
    """当前会话 token 的完整允许集（会话仓 + 任务场景关联仓），供**读**端点复用。

    只在 enforce 档返回非空：off/shadow 一律返回 []，调用方据此保持既有行为
    （shadow 只记录「本可放宽」，不改变任何结果）。chat / 接管 token / API Key
    同样返回 []。
    """
    mode = _mode()
    # off = 完全现状：不解析、不计数、不打日志（读侧入口必须先于判定链早退，
    # 否则默认关档也会平白多出 3 次查询并污染 shadow 口径）。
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
        # shadow 口径 = 「切 enforce 后会被放宽的读」的估算，只在这里计数。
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
    # Issue #6006：作用域拒绝属「仓库作用域层」，显式声明失败层（未到达上游）。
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
    """粗判：目标仓是否在「会话仓 ∪ 场景关联仓」内。不在 → 403（shadow 只记日志）。

    供 `_repo_token` 在每次 git-repo 调用时执行（覆盖全部读写端点）。
    """
    if _mode() == MODE_OFF:
        return
    if not _applicable(user):
        _note_bypass(user)
        return
    target = normalize_repo_key(target_repo_key)
    if not target:
        return
    # 会话仓直接放行是有前提的：`user.repo_key` 每个请求都从 session_api_tokens 行现取
    # （inspect_session_token 按 sha256 查表 + 过期判断），撤销即 401，重绑即按新仓判定，
    # 本判定链里没有可校验的会话仓快照。集成用例 test_session_token_rebind_and_revoke 钉住。
    session_repo = normalize_repo_key((user or {}).get("repo_key"))
    if session_repo and same_repo_key(session_repo, target):
        return
    scope = _resolve_scope(user)
    if _in_linked(scope, target):
        return
    _deny(user, target, CAP_READ, scope, REASON_REPO_OUT_OF_SCOPE)


def check_session_capability(user: dict, target_repo_key: str, capability: str) -> None:
    """细判：关联仓上只放行 LINKED_ALLOWED_CAPABILITIES（建单/评论/读、本任务 PR 的 title/body）。

    供写端点显式调用；会话仓不受影响（保持既有全能力）。
    """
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