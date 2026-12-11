from __future__ import annotations

import threading
from typing import NoReturn

from fastapi import HTTPException

from src.kernel.config import log

DENY_REASONS = ("cross_account", "cross_runtime", "task_not_found", "credential_not_found")

DENIED_METRIC = "grape_runtime_task_access_denied_total"
LEGACY_METRIC = "grape_runtime_task_access_legacy_runtime_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def _install(registry) -> bool:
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
    if not _INSTALLS:
        try:
            from src.domains.insight.observability import registry as _obs_registry
            _install(_obs_registry)
        except Exception:
            pass


def _inc_denied(reason: str) -> None:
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
    raise HTTPException(status_code=404, detail="not found")


def _owner_matches(task_user_id: str, task_account: str,
                   cred_owner_id: str, cred_owner_name: str) -> bool:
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
    return (str(user.get("token_type") or "") == "admin"
            or bool(user.get("is_platform_admin")))


def _is_repo_member(user_id: str, repo_key: str) -> bool:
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
    log.warning(f"runtime task user access denied: task={task_id} reason={reason}")
    raise HTTPException(status_code=404, detail="not found")


def ensure_task_user_access(task_id: str, user: dict) -> None:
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
