"""Issue #4422（A 档止血）：runtime worker 端点按 task_id 取数的对象级归属校验。

背景：`GET /api/runtime/tasks/{task_id}/env` 等端点此前只校验「是合法 rta_ 凭据」
（_require_credential），未比对凭据与任务/引擎/owner 的任何归属关系，任意注册账号的
凭据可枚举读取他人任务的凭据包（云 AK/SK + 会话令牌 + LLM 凭据，IDOR）。

本模块提供共享校验 `ensure_task_access(task_id, credential_id)`，供 env 及同口径
（按 task_id 取数的 worker）端点复用，判定顺序（fail-closed，见 Issue #4422 Spec）：

1) 任务不存在 → 404（与任务不存在同形，不泄露存在性）；
2) agent_runtimes.credential_id == 调用凭据 id → 放行（runtime 锚）；
3) 凭据 scope=user 且任务 owner 与凭据 owner 同账号 → 放行（同账号多设备）；
4) agent_runtimes.credential_id 为空（历史数据：本机直连引擎 credential_id=0
   或历史空值行）→ owner 退化校验（不限 scope）：同账号放行并计 legacy_runtime
   （供回填清点），否则拒绝；[PR #2326 审查修复 · Spec-3] 规则 4 不按 scope 收窄，
   legacy 行唯一剩余归属锚是 owner；register upsert 键为 (credential_id, name)，
   legacy 行不会回填自愈，收窄即对其任务全线 404；
5) 其余 → 404，reason=cross_account|cross_runtime。

拒绝响应固定 404 {"detail":"not found"}，不含 env/owner/credential 任何键；
拒绝时 warning 日志（task_id/credential_id/reason，不打印凭据值）+
grape_runtime_task_access_denied_total{reason} 计数。

[PR #2326 审查修复 · S1] 指标名补 `grape_` 前缀（全仓 Counter 命名规范：
insight/observability 的 grape_*_total），旧裸名仅在未发布分支上存在过、
无线上消费方，直接更名无迁移负担。
"""
from __future__ import annotations

import threading
from typing import NoReturn

from fastapi import HTTPException

from src.kernel.config import log

# 拒绝 reason 枚举（控制标签基数）
DENY_REASONS = ("cross_account", "cross_runtime", "task_not_found", "credential_not_found")

DENIED_METRIC = "grape_runtime_task_access_denied_total"
LEGACY_METRIC = "grape_runtime_task_access_legacy_runtime_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def _install(registry) -> bool:
    """把两个收集器注册进 prometheus registry（按 registry 幂等，失败降级 no-op）。"""
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "denied": Counter(
                    DENIED_METRIC,
                    "Runtime worker task-scoped requests denied by task access check, by enum reason.",
                    ["reason"],
                    registry=registry,
                ),
                "legacy": Counter(
                    LEGACY_METRIC,
                    "Task accesses allowed via owner fallback on legacy runtime rows "
                    "(agent_runtimes row exists with credential_id empty/0), drives credential backfill audit. "
                    "Tasks with no runtime row at all (unclaimed pool tasks, stale reclaims, dangling refs) are NOT counted.",
                    registry=registry,
                ),
            }
        except Exception:
            return False
        _INSTALLS.append(_inst)
        return True


def _ensure_install() -> None:
    """惰性安装：首次调用时注册进 insight 域 registry（prometheus 缺席时为 no-op）。

    [PR #2326 审查修复 · S6] 不再返回安装列表（全仓无消费方），调用方只关心
    “已安装”这一副作用。
    """
    if not _INSTALLS:
        try:
            from src.domains.insight.observability import registry as _obs_registry
            _install(_obs_registry)
        except Exception:
            pass


def _inc_denied(reason: str) -> None:
    # [PR #2326 审查修复 · S5] 未知 reason 不静默改记 cross_runtime（fail-loud）：
    # reason 只由本模块内部产生，出现枚举外值即为代码缺陷，让它在测试期暴露。
    if reason not in DENY_REASONS:
        raise ValueError(f"unknown task access deny reason: {reason!r}")
    with _LOCK:
        for inst in _INSTALLS:
            inst["denied"].labels(reason=reason).inc()


def _inc_legacy() -> None:
    with _LOCK:
        for inst in _INSTALLS:
            inst["legacy"].inc()


def _deny(task_id: str, credential_id: int, reason: str) -> NoReturn:
    _ensure_install()
    _inc_denied(reason)
    log.warning(f"runtime task access denied: task={task_id} "
                f"credential_id={credential_id} reason={reason}")
    # 与「任务不存在」同形：不泄露任务存在性，且响应体不含 env/owner/credential 任何键
    raise HTTPException(status_code=404, detail="not found")


def _owner_matches(task_user_id: str, task_account: str,
                   cred_owner_id: str, cred_owner_name: str) -> bool:
    """user scope 同账号判定：数值 id 对齐（user_accounts.id 口径）或用户名对齐。"""
    tu = str(task_user_id or "").strip()
    co = str(cred_owner_id or "").strip()
    if tu and co:
        if tu == co:
            return True
        if tu.isdigit() and co.isdigit() and int(tu) == int(co):
            return True
    ta = str(task_account or "").strip()
    cn = str(cred_owner_name or "").strip()
    if ta and cn and ta == cn:
        return True
    return False


def _load_task_owner_row(task_id: str):
    """读取任务归属锚（user_id/account/repo_key），锁外只读连接。"""
    from src.kernel import db_registry as _dbreg
    if _dbreg.db_lock_held():
        _ctx = _dbreg.cursor_for("runtime")
    else:
        _ctx = _dbreg.read_cursor_for("runtime")
    with _ctx as c:
        c.execute(
            "SELECT user_id, account, repo_key FROM agent_tasks WHERE id=?",
            (task_id,),
        )
        return c.fetchone()


def _is_platform_admin(user: dict) -> bool:
    """平台管理员身份判定（管理台 JWT 或显式标记）。"""
    return (str(user.get("token_type") or "") == "admin"
            or bool(user.get("is_platform_admin")))


def _is_repo_member(user_id: str, repo_key: str) -> bool:
    """调用者是否为任务仓库成员（托管者或已加入）。

    与 `check_repo_access` 同源（managed_repos JOIN user_repos），但失败一律
    返回 False 而不是 403——本端点拒绝统一由调用方收敛为与「任务不存在」同形 404。
    """
    if not user_id or not repo_key:
        return False
    try:
        from src.domains.mgmt import public as _mgmt_pub
        from src.kernel.repo_key import (
            to_repo_key, repo_key_candidates, repo_key_casefold,
        )
        _rk = to_repo_key(repo_key)
        _candidates = {repo_key_casefold(c) for c in repo_key_candidates(_rk)}
        repos = _mgmt_pub.get_managed_repos(user_id) or []
        return any(repo_key_casefold(r.get("repo_key") or "") in _candidates
                   for r in repos)
    except Exception:
        return False


def _deny_user_access(task_id: str, reason: str) -> NoReturn:
    """越权拒绝：与「任务不存在」同形 404，不泄露任务存在性。"""
    log.warning(f"runtime task user access denied: task={task_id} reason={reason}")
    raise HTTPException(status_code=404, detail="not found")


def ensure_task_user_access(task_id: str, user: dict) -> None:
    """用户级端点（/tasks/{id}/detail）归属校验：任务所属用户 / 仓库成员 / 平台管理员可读。

    与 `ensure_task_access` 的区别：后者锚定 rta_ worker 凭据；本函数锚定用户级
    身份（JWT / 用户级 API Key / 管理台 JWT）。不匹配一律 404（与任务不存在同形，
    不泄露存在性），供 /detail 这类既有用户面读取端点复用。
    """
    row = _load_task_owner_row(task_id)
    if not row:
        _deny_user_access(task_id, "task_not_found")
    task_user_id, task_account, task_repo_key = row[0] or "", row[1] or "", row[2] or ""
    user = user or {}
    if _is_platform_admin(user):
        return
    if _owner_matches(task_user_id, task_account,
                      user.get("id") or "", user.get("username") or ""):
        return
    if _is_repo_member(str(user.get("id") or ""), task_repo_key):
        return
    _deny_user_access(task_id, "cross_account")


def ensure_task_access(task_id: str, credential_id: int) -> None:
    """校验调用凭据与目标任务的归属关系；不匹配即 404（fail-closed）。

    锁内 2 条点查取 agent_tasks join agent_runtimes（+ 凭据行），在调用方组装任何
    响应数据（尤其 env 密钥）之前完成判定。通过即返回，拒绝抛 HTTPException。

    [架构守护 3.0 · A3 整改] 本校验挂在每次 worker 上报的必经读路径上，不得占用
    进程级 db_lock（与 #2472 把 get_task/凭据鉴权移出全局锁同口径）：锁外走
    ``read_cursor_for("runtime")``（线程本地 autocommit 只读连接）；调用方本就
    持锁时（需看到同线程未提交写）回退 ``cursor_for`` 原路径。
    """
    from src.kernel import db_registry as _dbreg
    if _dbreg.db_lock_held():
        _ctx = _dbreg.cursor_for("runtime")
    else:
        _ctx = _dbreg.read_cursor_for("runtime")
    with _ctx as c:
        c.execute(
            "SELECT t.user_id, t.account, t.runtime_id, r.credential_id, r.id IS NULL "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            "WHERE t.id=?",
            (task_id,),
        )
        trow = c.fetchone()
        # [架构守护 3.0 · M6 整改] trow[4]（r.id IS NULL）区分「任务无 runtime 绑定」
        # （无主池任务 runtime_id=0 / stale 回收 / runtime 行被删的悬空引用）与「真
        # legacy 行（runtime 行在但 credential_id 空/0）」。owner 退化放行两态同口径
        # （同账号均放行，跨账号均拒绝），但 legacy 指标只对后者计数——前者是状态
        # 变迁噪声（任务多半是 queued 待领，正常上报不会走到这），计入会污染
        # 「credential_id 空行回填清点」信号。
        _no_runtime_row = bool(trow[4]) if trow else False
        crow = None
        if trow:
            c.execute("SELECT scope, owner_name, owner_id FROM runtime_credentials WHERE id=?",
                      (credential_id,))
            crow = c.fetchone()
    if not trow:
        _deny(task_id, credential_id, "task_not_found")
    if crow is None:
        # _require_credential 已保证 active 凭据；此分支为竞态/异常兜底，fail-closed
        _deny(task_id, credential_id, "credential_not_found")
    scope = (crow[0] or "").strip().lower() or "global"
    # owner 对齐判定（与 scope 解耦计算，两条规则按需取用）：
    # - 规则 4（legacy runtime owner 退化）：所有 scope 都可作归属锚；
    # - 规则 3（同账号多设备）：Spec 明确仅 scope=user 才走 owner 锚。
    # [PR #2326 审查修复 · Spec-3] 此前 same_owner 被收窄为 scope==user 才计算，
    # 导致 global/repo scope 的 legacy 行无法走 owner 退化（按 cross_runtime 整体拒绝，
    # 且 register upsert 键为 (credential_id,name)、legacy 行不会回填自愈）。
    # 凭据 owner_name 由服务端派生自创建者登录名（create 不可选），不可伪造。
    owner_match = _owner_matches(trow[0] or "", trow[1] or "", crow[2] or "", crow[1] or "")
    same_owner = (scope == "user" and owner_match)
    runtime_cred_id = 0
    if trow[3] is not None:
        try:
            runtime_cred_id = int(trow[3])
        except (ValueError, TypeError):
            runtime_cred_id = 0
    # 2) runtime 锚：任务引擎绑定凭据 == 调用凭据
    if runtime_cred_id and runtime_cred_id == int(credential_id):
        return
    # 4) 历史 runtime 无 credential_id（本机直连引擎 credential_id=0 / 历史空值行）
    #    → owner 退化（同账号放行并计数，供回填；跨账号拒绝）。Spec 规则 4 不限定 scope。
    if not runtime_cred_id:
        if owner_match:
            _ensure_install()
            # M6：真 legacy 行（credential_id 空且 runtime 行存在）才计数；
            # 无 runtime 绑定行（r.id IS NULL）不计——那是状态变迁噪声不是回填信号。
            if not _no_runtime_row:
                _inc_legacy()
            return
        _deny(task_id, credential_id, "cross_account")
    # 3) 同账号多设备（scope=user）：本账号任一凭据可读本账号任务
    if same_owner:
        return
    # 5) 其余拒绝：user scope 跨账号 / 非 user scope 跨 runtime
    _deny(task_id, credential_id, "cross_account" if scope == "user" else "cross_runtime")
