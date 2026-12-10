from __future__ import annotations

import contextvars
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import contextlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

class _LazyLog:

    def __getattr__(self, name):
        from src.kernel.config import log as _log
        return getattr(_log, name)


log = _LazyLog()

_guard_issue_sink: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_issue_sink", default=None)
_hook_refs_ctx: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_hook_refs", default=None)


def _safe_debug(message: str) -> None:
    try:
        log.debug(message)
    except Exception:
        return


def _guard_stage_failed(stage: str, message: str) -> None:
    _safe_debug(message)
    sink = _guard_issue_sink.get()
    if sink is not None:
        sink.append({"stage": stage})
        return
    try:
        log.warning(message)
    except Exception:
        return


LEASE_PREFIX = "branch_guard:"
DEFAULT_TTL = 1800
HOOK_MARKER = "# grape-branch-guard (Issue #993)"

LEASE_LOCK_MODULE = "src.kernel.lock"
HOOK_TEMPLATE_VERSION = "2028-11"
HOOK_VERSION_LINE = f"# hook-template-version: {HOOK_TEMPLATE_VERSION}"

HOOK_MODULE_REL_PATH = "src/domains/runtime/engine/branch_guard.py"
_ISSUE_WORKTREE_PATH_RE = re.compile(r"(?:^|/)issues/\d+/[^/]+$")
HOOK_DEP_MODULES = ("src.kernel.lock", "src.kernel.session_manager")
ERR_CODE_DEPENDENCY_NOT_ASSEMBLED = "dependency-not-assembled"
ERR_CODE_VERIFICATION_FAILED = "verification-failed"
ERR_CODE_BASELINE_PUSH_FAILED = "baseline-push-failed"

WORKER_INSTALL_SCRIPT_SOURCE_REL = "scripts/install-worker.sh"
WORKER_REINSTALL_HINT = (
    "重新执行一键安装升级 worker（curl -fsSL <主控地址>/api/runtime/install | "
    "bash -s -- --token <rta_凭据>），或运行 worker 安装根目录下的 "
    "install-worker.sh（如 /opt/grape/install-worker.sh，注意它不在 scripts/ 子目录）")

HOOK_REPAIR_HINT = ("请重装/升级 worker 发行包补齐 src/kernel/lock.py 等关键模块后重试："
                    + WORKER_REINSTALL_HINT + "；仅在确认钩子守卫故障时"
                    "临时用 grape git push --no-verify 推送（分支租约/漂移校验会失效），"
                    "不可日常化使用，推送后必须尽快重装/升级 worker 包。")

UNVERIFIED_ALLOW_ENV = "BRANCH_GUARD_ALLOW_UNVERIFIED"
REASON_BRANCH_LEASE_REJECTED = "branch_lease_rejected"
UNVERIFIED_REPAIR_HINT = ("请重装/升级 worker 发行包补齐 src/api/contracts_wiring.py "
                          "与 kernel port 依赖后重试：" + WORKER_REINSTALL_HINT + "；确认允许"
                          f"本次未校验推送可设置 {UNVERIFIED_ALLOW_ENV}=1（分支租约/漂移校验"
                          "会失效，仅限故障期临时使用并尽快恢复）。")

REASON_CODE_INFRA_PORT_UNBOUND = "guard_port_unbound"
REASON_CODE_INFRA_DEPENDENCY = "guard_dependency_unavailable"
REASON_CODE_LEASE_REJECTED = "guard_lease_rejected"
REASON_CODE_DEGRADED_ALLOWED = "guard_degraded_allowed"
REASON_CODE_PR_MERGED = "guard_pr_merged"
REASON_CODE_PR_CLOSED = "guard_pr_closed"
REASON_CODE_REMOTE_DRIFT = "guard_remote_drift"
FAULT_CLASS_INFRA = "infra_dependency"
FAULT_CLASS_VALIDATION = "validation_failure"
BRANCH_GUARD_DEGRADED_AUDIT_EVENT = "branch_guard_degraded_push"


def _dependency_reason_code(port_name: str) -> str:
    return REASON_CODE_INFRA_PORT_UNBOUND if port_name else REASON_CODE_INFRA_DEPENDENCY


def _degraded_allow_safety(repo_key: str, head_branch: str) -> tuple[bool, str, dict]:
    if not repo_key or not head_branch:
        return False, "missing_target", {}
    state = load_lease_state(repo_key, head_branch)
    if not state:
        return False, "anchor_missing", {}
    anchor_sha = str(state.get("expected_remote_sha")
                     or state.get("pending_expected_sha") or "")
    if not anchor_sha:
        return False, "anchor_sha_missing", state
    return True, "anchor_match", state


def _degraded_allow_decision(repo_key: str, head_branch: str, port_name: str,
                             *, stage: str = "acquire") -> dict:
    reason_code = _dependency_reason_code(port_name)
    message = _unverified_message(port_name)
    if not _allow_unverified_push():
        return {"allowed": False, "safety_reason": "allow_env_unset",
                "message": message, "state": {}, "reason_code": reason_code}
    if not head_branch:
        return {"allowed": False, "safety_reason": "branch_unknown",
                "message": message, "state": {}, "reason_code": reason_code}
    safe, safety_reason, state = _degraded_allow_safety(repo_key, head_branch)
    if not safe:
        message += (f"（已设置 {UNVERIFIED_ALLOW_ENV}=1，但安全前提未满足："
                    f"{safety_reason}；该分支无守卫锚点或 anchor sha 为空，继续阻断）")
        return {"allowed": False, "safety_reason": safety_reason,
                "message": message, "state": state, "reason_code": reason_code}
    _audit_degraded_allow(repo_key, head_branch, port_name, reason_code, stage=stage)
    allowed_msg = (f"[{REASON_CODE_DEGRADED_ALLOWED}] 分支守卫无法完成校验"
                   f"（kernel port {port_name or '?'} 未绑定），已按 "
                   f"{UNVERIFIED_ALLOW_ENV}=1 且安全前提（{safety_reason}）"
                   f"显式放行（受控降级）；分支互斥/漂移校验失效，"
                   f"放行已写审计（stage={stage}）。{UNVERIFIED_REPAIR_HINT}")
    return {"allowed": True, "safety_reason": safety_reason,
            "message": allowed_msg, "state": state, "reason_code": reason_code}


def _audit_degraded_allow(repo_key: str, head_branch: str, port_name: str,
                          reason_code: str, *, stage: str = "acquire") -> None:
    detail = {
        "source": "pre_push_branch_guard",
        "repo_key": repo_key,
        "head_branch": head_branch,
        "port": port_name or "",
        "reason_code": reason_code,
        "fault_class": FAULT_CLASS_INFRA,
        "safety_precondition": "anchor_match",
        "stage": stage,
        "allow_env": UNVERIFIED_ALLOW_ENV,
    }
    try:
        from src.domains.mgmt import public as mgmt_public
        mgmt_public.log_audit(
            BRANCH_GUARD_DEGRADED_AUDIT_EVENT,
            user_id="0", operator_id="0", detail=detail)
    except Exception as e:
        with contextlib.suppress(Exception):
            log.warning(f"branch guard degraded push audit write failed "
                        f"{repo_key}:{head_branch}: {e.__class__.__name__}: {e}")
    try:
        log.warning(f"branch guard degraded push allowed (audit) "
                    f"{json.dumps(detail, ensure_ascii=False, sort_keys=True)}")
    except Exception:
        _safe_debug("branch guard degraded audit log write failed")


def lease_key(repo_key: str, head_branch: str) -> str:
    raw = f"{LEASE_PREFIX}{repo_key}:{head_branch or 'default'}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return f"{LEASE_PREFIX}sha1:{digest}"




def _warn_lease_fallback(exc: Exception) -> None:
    reason = f"branch lease lock module unavailable: {LEASE_LOCK_MODULE} " \
             f"({exc.__class__.__name__}: {exc})"
    sys.stderr.write(f"\n[branch-guard] WARNING {reason}；本次按无租约放行（fail-open）\n")
    sys.stderr.write(f"[branch-guard] WARNING 修复指引: {HOOK_REPAIR_HINT}\n")
    try:
        log.warning(f"branch guard lease fallback (fail-open): {reason}；"
                    f"修复指引: {HOOK_REPAIR_HINT}")
    except Exception as e:
        sys.stderr.write(f"[branch-guard] WARNING lease fallback log write failed: {e}\n")


def _lock_module(quiet: bool = False):
    try:
        return importlib.import_module(LEASE_LOCK_MODULE)
    except Exception as e:
        if not quiet:
            _warn_lease_fallback(e)
        return None


def _unverified_port_name(exc: Exception) -> str:
    try:
        from src.kernel.ports._base import PortNotBound
    except Exception:
        PortNotBound = None  # type: ignore[assignment]
    if PortNotBound is not None and isinstance(exc, PortNotBound):
        return str(getattr(exc, "name", "") or "")
    m = re.search(r"kernel port ['\"]([^'\"]+)['\"] is not bound", str(exc or ""))
    return m.group(1) if m else ""


def _allow_unverified_push() -> bool:
    raw = (os.environ.get(UNVERIFIED_ALLOW_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _ensure_guard_ports_bound() -> bool:
    try:
        from src.api import contracts_wiring
    except Exception as e:
        _safe_debug(f"branch guard port wiring module unavailable: "
                    f"{e.__class__.__name__}: {e}")
        return False
    try:
        contracts_wiring.ensure_bound()
        return True
    except Exception as e:
        _safe_debug(f"branch guard port binding failed: {e.__class__.__name__}: {e}")
        return False


WORKSPACE_LEASE_FILE = ".grape-workspace-lease.json"


def _workspace_lease_valid(repo_dir: str) -> bool:
    if not repo_dir:
        return False
    path = os.path.join(repo_dir, WORKSPACE_LEASE_FILE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            lease = json.load(f)
        expires = float(lease.get("expires_at") or 0)
        return expires > datetime.now(timezone.utc).timestamp()
    except Exception as e:
        _safe_debug(f"branch guard workspace lease read failed {path}: "
                    f"{e.__class__.__name__}: {e}")
        return False


def _degraded_verify_ref(repo_dir: str, local_sha: str, remote_sha: str) -> bool:
    if not local_sha:
        return False
    if not remote_sha:
        return True
    return _ancestor_relation(remote_sha, local_sha, repo_dir) is True


def _degraded_verify_allowed(repo_dir: str, refs: list) -> tuple:
    if not refs:
        return False, "no_refs"
    if not _workspace_lease_valid(repo_dir):
        return False, "workspace_lease_invalid"
    for _pushed, local_sha, remote_sha in refs:
        if not _degraded_verify_ref(repo_dir, local_sha, remote_sha):
            return False, "not_fast_forward"
    return True, ""


def _degraded_allowed_message(port_name: str) -> str:
    return (f"[{ERR_CODE_DEPENDENCY_NOT_ASSEMBLED}] 分支守卫依赖未装配"
            f"（kernel port {port_name or '?'} 未绑定），已按只读降级校验放行"
            f"（任务租约有效 + 本地 tip 为远端 tip 快进后代）；"
            f"分支互斥校验失效，{UNVERIFIED_REPAIR_HINT}")


def _unverified_selfcheck(port_name: str, degraded_reason: str = "") -> str:
    head = ""
    if degraded_reason:
        head = f"只读降级校验未通过（{degraded_reason}）。\n"
    return head + "会话内自检清单：\n" + "\n".join([
        "1. 确认工作树在目标分支且改动已提交：grape git status",
        "2. 确认本地 tip 是远端 tip 的快进后代：git fetch origin <branch> && "
        "git merge-base --is-ancestor origin/<branch> HEAD（退出码 0 为快进）",
        f"3. 确认任务租约有效：{WORKSPACE_LEASE_FILE} 的 expires_at 未过期",
        f"4. 确认 kernel port 装配：重装/升级 worker（{WORKER_INSTALL_SCRIPT_SOURCE_REL} "
        "由 /api/runtime/install 下发，部署在 worker 安装根目录）",
        f"5. 仅在故障期显式放行：{UNVERIFIED_ALLOW_ENV}=1",
    ])


def _unverified_message(port_name: str, degraded_reason: str = "") -> str:
    port_txt = (f"kernel port {port_name!r} 未绑定" if port_name
                else "守卫依赖的 kernel port 不可用（未获知具体 port 名）")
    reason_code = _dependency_reason_code(port_name)
    return (f"[{ERR_CODE_DEPENDENCY_NOT_ASSEMBLED}][{reason_code}] 分支守卫无法完成校验"
            f"（{port_txt}，守卫自身依赖不可用，fault_class={FAULT_CLASS_INFRA}）；"
            f"为避免在无法校验时放过不该推送的分支，本次推送默认阻断（fail-closed）。"
            f"恢复指引：{UNVERIFIED_REPAIR_HINT}"
            f"仅在安全前提（被推分支名与分支守卫锚点一致，即 branch_guard_state 中同名"
            f"分支存在非空 anchor sha）下，设置 {UNVERIFIED_ALLOW_ENV}=1 才会受控降级放行；"
            f"否则即使设置也会继续阻断并记录原因，放行事实会写入审计日志。\n"
            + _unverified_selfcheck(port_name, degraded_reason))


def _unverified_lease(repo_key: str, head_branch: str, key: str,
                      port_name: str) -> dict:
    reason_code = _dependency_reason_code(port_name)
    decision = _degraded_allow_decision(repo_key, head_branch, port_name,
                                        stage="acquire")
    if decision["allowed"]:
        safety_reason = decision["safety_reason"]
        allowed_msg = decision["message"]
        sys.stderr.write(f"\n[branch-guard] WARNING {allowed_msg}\n")
        try:
            log.warning(f"branch guard unverified push allowed by "
                        f"{UNVERIFIED_ALLOW_ENV}: port={port_name or '-'} "
                        f"safety={safety_reason} {repo_key}:{head_branch}")
        except Exception:
            _safe_debug("branch guard unverified allow log write failed")
        state = decision["state"]
        return {"ok": True, "degraded": True,
                "reason": "guard_unverified_allowed",
                "code": ERR_CODE_DEPENDENCY_NOT_ASSEMBLED,
                "reason_code": REASON_CODE_DEGRADED_ALLOWED,
                "fault_class": FAULT_CLASS_INFRA,
                "safety_precondition": safety_reason,
                "lock_key": key, "holder": None, "port": port_name,
                "message": allowed_msg,
                "expected_remote_sha": state.get("expected_remote_sha", "")}
    return {"ok": False, "reason": "guard_unverified",
            "code": ERR_CODE_DEPENDENCY_NOT_ASSEMBLED,
            "reason_code": reason_code, "fault_class": FAULT_CLASS_INFRA,
            "lock_key": key, "holder": None, "port": port_name,
            "message": decision["message"]}


def load_lease_state(repo_key: str, head_branch: str) -> dict:
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT expected_remote_sha, pr_number, base_branch, updated_at, "
                "pending_expected_sha, pending_prev_sha "
                "FROM branch_guard_state WHERE repo_key=? AND head_branch=?",
                (repo_key, head_branch)).fetchone()
        if not row:
            return {}
        return {
            "repo_key": repo_key,
            "head_branch": head_branch,
            "expected_remote_sha": str(row[0] or ""),
            "pr_number": int(row[1] or 0),
            "base_branch": str(row[2] or ""),
            "updated_at": str(row[3] or ""),
            "pending_expected_sha": str(row[4] or ""),
            "pending_prev_sha": str(row[5] or ""),
        }
    except Exception as e:
        _guard_stage_failed(
            "state_read", f"branch guard state read failed {repo_key}:{head_branch}: {e}")
        return {}


def save_lease_state(repo_key: str, head_branch: str, **fields) -> dict:
    state = load_lease_state(repo_key, head_branch)
    state.update({k: v for k, v in fields.items() if v is not None})
    state["repo_key"] = repo_key
    state["head_branch"] = head_branch
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            exists = db.cursor().execute(
                "SELECT 1 FROM branch_guard_state WHERE repo_key=? AND head_branch=?",
                (repo_key, head_branch)).fetchone()
            vals = (str(state.get("expected_remote_sha") or ""),
                    int(state.get("pr_number") or 0),
                    str(state.get("base_branch") or ""),
                    state["updated_at"],
                    str(state.get("pending_expected_sha") or ""),
                    str(state.get("pending_prev_sha") or ""))
            if exists:
                db.execute(
                    "UPDATE branch_guard_state SET expected_remote_sha=?, pr_number=?, "
                    "base_branch=?, updated_at=?, pending_expected_sha=?, pending_prev_sha=? "
                    "WHERE repo_key=? AND head_branch=?",
                    (*vals, repo_key, head_branch))
            else:
                db.execute(
                    "INSERT INTO branch_guard_state "
                    "(repo_key, head_branch, expected_remote_sha, pr_number, base_branch, "
                    "updated_at, pending_expected_sha, pending_prev_sha) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (repo_key, head_branch, *vals))
            db.commit()
    except Exception as e:
        _guard_stage_failed(
            "state_write", f"branch guard state write failed {repo_key}:{head_branch}: {e}")
    return state


def prune_guard_state(older_than_days: int = 90) -> int:
    if older_than_days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM branch_guard_state WHERE updated_at != '' AND updated_at < ? "
                "AND COALESCE(pending_expected_sha, '') = ''",
                (cutoff,))
            n = c.rowcount if isinstance(c.rowcount, int) and c.rowcount > 0 else 0
            db.commit()
        if n:
            log.info(f"branch guard state pruned: {n} row(s) older than {older_than_days}d")
        return n
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"branch guard state prune skipped (no local table): {e}")
        else:
            log.warning(f"branch guard state prune failed: {e}")
        return 0


def record_remote_sha(repo_key: str, head_branch: str, remote_sha: str) -> dict:
    return save_lease_state(repo_key, head_branch, expected_remote_sha=remote_sha or "",
                            pending_expected_sha="", pending_prev_sha="")


def record_pending_push(repo_key: str, head_branch: str, local_sha: str,
                        prev_remote_sha: str = "") -> dict:
    return save_lease_state(repo_key, head_branch,
                            pending_expected_sha=local_sha or "",
                            pending_prev_sha=prev_remote_sha or "")


def reconcile_pending(repo_key: str, head_branch: str, remote_sha: str,
                      repo_dir: str = "") -> str:
    state = load_lease_state(repo_key, head_branch)
    expected = state.get("expected_remote_sha", "")
    pending = state.get("pending_expected_sha", "")
    prev = state.get("pending_prev_sha", "")
    if not pending:
        if expected and remote_sha and expected != remote_sha \
                and _ancestor_relation(expected, remote_sha, repo_dir) is True:
            save_lease_state(repo_key, head_branch, expected_remote_sha=remote_sha,
                             pending_expected_sha="", pending_prev_sha="")
            return remote_sha
        return expected
    if remote_sha and remote_sha == pending:
        save_lease_state(repo_key, head_branch, expected_remote_sha=pending,
                         pending_expected_sha="", pending_prev_sha="")
        return pending
    if not remote_sha:
        return pending
    if remote_sha == prev:
        save_lease_state(repo_key, head_branch, pending_expected_sha="", pending_prev_sha="")
        return expected
    return pending


def _peek_holder(lock_key: str) -> tuple[str, int]:
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
                (lock_key,)).fetchone()
        if row:
            return str(row[0] or ""), int(row[1] or 0)
    except Exception as e:
        log.warning(f"branch guard peek lock failed {lock_key}: {e}")
    return "", 0


def _lease_holder(task_id: str) -> str | None:
    if not task_id:
        return None
    _lock = _lock_module(quiet=True)
    if _lock is None:
        return None
    return f"{task_id}:{_lock._holder}"


def acquire_branch_lease(repo_key: str, head_branch: str,
                         expected_remote_sha: str | None = None,
                         ttl: int = DEFAULT_TTL, task_id: str = "") -> dict:
    if not repo_key or not head_branch:
        return {"ok": False, "reason": "invalid_target",
                "message": "分支租约参数缺失（repo_key/head_branch）"}
    _lock = _lock_module()
    key = lease_key(repo_key, head_branch)
    if _lock is None:
        state = load_lease_state(repo_key, head_branch)
        if expected_remote_sha is not None:
            state = record_remote_sha(repo_key, head_branch, expected_remote_sha)
        return {"ok": True, "degraded": True, "lock_key": key, "holder": None,
                "reason": "guard_lock_unavailable",
                "message": ("分支租约模块不可用，已按无租约放行（fail-open）；"
                            "分支互斥/漂移校验降级失效，请尽快重装/升级 worker 包"),
                "expected_remote_sha": state.get("expected_remote_sha", "")}
    holder = _lease_holder(task_id)
    try:
        acquired = (_lock.acquire_lock(key, ttl=ttl, holder=holder)
                    or _lock.renew_lock(key, ttl=ttl, holder=holder))
    except Exception as e:
        port_name = _unverified_port_name(e)
        if not port_name:
            raise
        _safe_debug(f"branch guard cannot verify (port unbound) {key}: "
                    f"port={port_name} {e.__class__.__name__}: {e}")
        if not _ensure_guard_ports_bound():
            return _unverified_lease(repo_key, head_branch, key, port_name)
        try:
            holder = _lease_holder(task_id)
            acquired = (_lock.acquire_lock(key, ttl=ttl, holder=holder)
                        or _lock.renew_lock(key, ttl=ttl, holder=holder))
        except Exception as e2:
            retry_port = _unverified_port_name(e2)
            if not retry_port:
                raise
            port_name = retry_port
            _safe_debug(f"branch guard cannot verify after port bind {key}: "
                        f"port={port_name} {e2.__class__.__name__}: {e2}")
            return _unverified_lease(repo_key, head_branch, key, port_name)
    if not acquired:
        current, _expires = _peek_holder(key)
        return {
            "ok": False,
            "code": ERR_CODE_VERIFICATION_FAILED,
            "lock_key": key,
            "holder": current,
            "reason": "branch_locked",
            "reason_code": REASON_CODE_LEASE_REJECTED,
            "fault_class": FAULT_CLASS_VALIDATION,
            "message": (f"[{REASON_CODE_LEASE_REJECTED}] 分支 {head_branch} 正被任务 "
                        f"{current or 'unknown'} 占用，请等待其完成后再推送"
                        f"（禁止并发重建同分支）"),
        }
    state = load_lease_state(repo_key, head_branch)
    if expected_remote_sha is not None:
        state = record_remote_sha(repo_key, head_branch, expected_remote_sha)
    return {"ok": True, "lock_key": key, "holder": holder or _lock._holder,
            "expected_remote_sha": state.get("expected_remote_sha", "")}


def release_branch_lease(repo_key: str, head_branch: str, task_id: str = "") -> None:
    _lock = _lock_module()
    if _lock is None:
        return
    try:
        _lock.release_lock(lease_key(repo_key, head_branch), holder=_lease_holder(task_id))
    except Exception as e:
        if _unverified_port_name(e):
            _safe_debug(f"branch guard release skipped (port unbound) {repo_key}:{head_branch}: "
                        f"{e.__class__.__name__}: {e}")
            return
        raise


@contextmanager
def branch_lease(repo_key: str, head_branch: str, expected_remote_sha: str | None = None,
                 ttl: int = DEFAULT_TTL, task_id: str = ""):
    lease = acquire_branch_lease(repo_key, head_branch,
                                 expected_remote_sha=expected_remote_sha,
                                 ttl=ttl, task_id=task_id)
    try:
        yield lease
    finally:
        if lease.get("ok"):
            release_branch_lease(repo_key, head_branch, task_id=task_id)



def _ancestor_relation(ancestor: str, descendant: str, repo_dir: str = "") -> bool | None:
    if not ancestor or not descendant or not repo_dir:
        return None
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", repo_dir, "merge-base", "--is-ancestor",
                      str(ancestor), str(descendant)], timeout=15)
    except Exception as e:
        log.warning(f"branch guard merge-base failed "
                    f"{str(ancestor)[:12]}..{str(descendant)[:12]}: {e}")
        return None
    if r is None:
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    log.warning(f"branch guard merge-base undetermined (rc={r.returncode}) "
                f"{str(ancestor)[:12]}..{str(descendant)[:12]}: {(r.stderr or '')[:200]}")
    return None


def _resolve_local_head(repo_dir: str, token: str = "") -> str:
    if not repo_dir:
        return ""
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", repo_dir, "rev-parse", "HEAD"], token=token, timeout=15)
    except Exception as e:
        log.warning(f"branch guard rev-parse HEAD failed {repo_dir}: {e}")
        return ""
    if r is None or r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def _hook_repo_dir() -> str:
    try:
        return os.getcwd()
    except Exception:
        return ""


def _drift_log_fields(verdict: dict) -> str:
    def _short(v) -> str:
        return str(v or "")[:12] or "-"

    return (f"expected_updated_at={verdict.get('expected_updated_at') or '-'} "
            f"pending_expected_sha={_short(verdict.get('pending_expected_sha'))} "
            f"pending_prev_sha={_short(verdict.get('pending_prev_sha'))}")


def check_push_allowed(repo_key: str, head_branch: str, *, remote_sha: str = "",
                       expected_remote_sha: str | None = None, pr_state: str = "",
                       pr_number: int = 0, base_branch: str = "",
                       local_sha: str = "", repo_dir: str = "") -> dict:
    state = pr_state or ""
    if state == "merged":
        msg = (f"PR #{pr_number or '?'} 已合并，继续向 {head_branch} push 的修复不会进入基线；"
               f"请从 {base_branch or '目标基线'} 新建分支并开新 PR")
        return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
                "reason": "pr_merged", "message": msg,
                "reason_code": REASON_CODE_PR_MERGED,
                "fault_class": FAULT_CLASS_VALIDATION,
                "pr_number": pr_number, "base_branch": base_branch}
    if state == "closed":
        msg = (f"PR #{pr_number or '?'} 已关闭，继续向 {head_branch} push 不会进入基线；"
               f"请从 {base_branch or '目标基线'} 新建分支并开新 PR")
        return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
                "reason": "pr_closed", "message": msg,
                "reason_code": REASON_CODE_PR_CLOSED,
                "fault_class": FAULT_CLASS_VALIDATION,
                "pr_number": pr_number, "base_branch": base_branch}
    state_row = {}
    expected = expected_remote_sha
    if expected is None:
        state_row = load_lease_state(repo_key, head_branch)
        expected = state_row.get("expected_remote_sha", "")
    if not expected or not remote_sha or expected == remote_sha:
        return {"allowed": True, "reason": "ok", "message": ""}

    if local_sha:
        forward = _ancestor_relation(remote_sha, local_sha, repo_dir)
        basis = "remote_is_ancestor_of_local"
    else:
        forward = _ancestor_relation(expected, remote_sha, repo_dir)
        basis = "expected_is_ancestor_of_remote"
    if forward is True:
        msg = (f"远端 {head_branch} 仅在合法 fast-forward 上前进：租约期望 "
               f"{str(expected)[:12]} → 当前 {str(remote_sha)[:12]}，"
               f"按 fast-forward 放行并前移租约期望")
        return {"allowed": True, "reason": "fast_forward", "message": msg,
                "expected_remote_sha": expected, "remote_sha": remote_sha,
                "refresh_expected": remote_sha, "ancestor_basis": basis}

    if not state_row:
        state_row = load_lease_state(repo_key, head_branch)
    relation = "unrelated" if forward is False else "undetermined"
    msg = (f"远端 {head_branch} 已漂移：租约期望 {str(expected)[:12]}，"
           f"当前 {str(remote_sha)[:12]}；请先 fetch/rebase 重新解冲突，"
           f"禁止基于旧基线盲目二次解冲突")
    if relation == "undetermined":
        msg += "（无法确认 fast-forward：本地缺少远端对象或 git 查询失败，按漂移阻断）"
    return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
            "reason": "remote_drift", "message": msg,
            "reason_code": REASON_CODE_REMOTE_DRIFT,
            "fault_class": FAULT_CLASS_VALIDATION,
            "expected_remote_sha": expected, "remote_sha": remote_sha,
            "ancestor_basis": basis, "drift_relation": relation,
            "expected_updated_at": state_row.get("updated_at", ""),
            "pending_expected_sha": state_row.get("pending_expected_sha", ""),
            "pending_prev_sha": state_row.get("pending_prev_sha", "")}



WORKFLOW_PREFIX = ".github/workflows/"


def _env_seconds(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0.05, float(raw))
    except ValueError as e:
        with contextlib.suppress(Exception):
            log.debug(f"invalid {name} {raw!r}, fallback to {default}: {e}")
        return default


_WORKFLOW_GIT_TIMEOUT = _env_seconds("GRAPE_WORKFLOW_GIT_TIMEOUT", 15)
_WORKFLOW_GIT_LONG_TIMEOUT = _env_seconds("GRAPE_WORKFLOW_GIT_LONG_TIMEOUT", 30)
_LEASE_FETCH_TIMEOUT = _env_seconds("GRAPE_LEASE_FETCH_TIMEOUT", 60)


def decide_workflow_scope_push(provider: str, workflow_files: list,
                               capability, scopes) -> dict:
    files = [
        str(f).replace("\\", "/")
        for f in (workflow_files or [])
        if str(f).replace("\\", "/").startswith(WORKFLOW_PREFIX)
    ]
    if provider != "github" or not files:
        return {"allowed": True, "reason": "ok", "message": ""}
    if capability is True:
        return {"allowed": True, "reason": "ok", "message": ""}
    if capability is False:
        return {
            "allowed": False,
            "reason": "workflow_scope_missing",
            "message": (
                f"本次改动包含 {len(files)} 个 .github/workflows 文件，但当前 GitHub "
                "凭据被标记为缺少 workflow 权限，推送会被远端拒绝。请重新创建 PAT 并勾选 "
                "workflow（及 repo）权限后重新绑定；GitHub App token 需在 App 安装配置中"
                "开启 Workflows 写权限。"
            ),
            "workflow_files": files,
        }
    if scopes is None:
        return {
            "allowed": True,
            "reason": "workflow_scope_unknown",
            "message": (
                "无法确认 GitHub Token 是否具备 workflow scope（X-OAuth-Scopes 缺失，"
                "常见于 fine-grained token / App token）；本次放行，若远端拒绝请改用"
                "勾选 workflow 的 classic PAT。"
            ),
            "workflow_files": files,
        }
    if "workflow" in scopes:
        return {"allowed": True, "reason": "ok", "message": ""}
    return {
        "allowed": False,
        "reason": "workflow_scope_missing",
        "message": (
            f"本次改动包含 {len(files)} 个 .github/workflows 文件，但 GitHub Token 的 "
            "X-OAuth-Scopes 不含 workflow，推送会被远端拒绝。请重新创建 PAT 并勾选 "
            "workflow（及 repo）权限后重新绑定。"
        ),
        "workflow_files": files,
    }


def _workflow_files_changed(wt_dir: str, base_sha: str, local_sha: str) -> list[str]:
    if not local_sha:
        return []
    try:
        from src.domains.runtime.engine.repogit import _run_git
        base = str(base_sha or "").strip()
        if not base:
            r_sym = _run_git(
                ["-C", wt_dir, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                timeout=_WORKFLOW_GIT_TIMEOUT)
            if r_sym is not None and r_sym.returncode == 0 and (r_sym.stdout or "").strip():
                base = (r_sym.stdout or "").strip()
        if not base:
            r_rev = _run_git(["-C", wt_dir, "rev-list", local_sha,
                              "--not", "--remotes=origin"], timeout=_WORKFLOW_GIT_LONG_TIMEOUT)
            if r_rev is None or r_rev.returncode != 0:
                return []
            out = []
            for c in (r_rev.stdout or "").splitlines():
                c = c.strip()
                if not c:
                    continue
                r_dt = _run_git(["-C", wt_dir, "diff-tree", "--no-commit-id",
                                 "--name-only", "-r", "--root", c], timeout=_WORKFLOW_GIT_TIMEOUT)
                if r_dt is None or r_dt.returncode != 0:
                    continue
                for line in (r_dt.stdout or "").splitlines():
                    f = line.strip().replace("\\", "/")
                    if f.startswith(WORKFLOW_PREFIX):
                        out.append(f)
            return sorted(set(out))
        r = _run_git(["-C", wt_dir, "diff", "--name-only", f"{base}..{local_sha}"],
                     timeout=_WORKFLOW_GIT_LONG_TIMEOUT)
        if r is None or r.returncode != 0:
            return []
        out = []
        for line in (r.stdout or "").splitlines():
            f = line.strip().replace("\\", "/")
            if f.startswith(WORKFLOW_PREFIX):
                out.append(f)
        return sorted(set(out))
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow files diff failed {wt_dir}: {e}")
        return []


def check_workflow_scope_push(repo_key: str, wt_dir: str, local_sha: str,
                              remote_sha: str = "", token: str = "",
                              user_id: str = "") -> dict:
    provider = ""
    try:
        from src.kernel.repo_key import parse_repo_key
        provider, _owner, _repo = parse_repo_key(repo_key)
    except Exception:
        provider = ""
    if provider != "github":
        return {"allowed": True, "reason": "ok", "message": ""}
    files = _workflow_files_changed(wt_dir, remote_sha, local_sha)
    if not files:
        return {"allowed": True, "reason": "ok", "message": ""}

    capability = None
    try:
        if str(user_id or "") in ("", "0"):
            from src.domains.mgmt.public import get_host_user_id
            user_id = get_host_user_id(repo_key)
        if str(user_id or "") not in ("", "0"):
            from src.domains.mgmt.public import credential_workflows_write
            capability = credential_workflows_write(user_id, provider)
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow capability read failed {repo_key}: {e}")

    if capability is True:
        return {"allowed": True, "reason": "ok", "message": ""}

    scopes = None
    if capability is not False:
        try:
            if not token:
                from src.domains.mgmt.public import get_github_token
                token = get_github_token(repo_key=repo_key) or ""
            if token:
                from src.domains.mgmt.public import github_token_scopes
                scopes = github_token_scopes(token)
        except Exception as e:
            with contextlib.suppress(Exception):
                log.debug(f"workflow scope probe failed {repo_key}: {e}")

    return decide_workflow_scope_push(provider, files, capability, scopes)


def preflight_push(repo_key: str, head_branch: str, token: str = "",
                   worktree_dir: str = "", local_sha: str = "") -> dict:
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="bg-preflight") as pool:
        f_remote = pool.submit(resolve_remote_head, repo_key, head_branch, token)
        f_pr = pool.submit(fetch_pr_state, repo_key, head_branch, token)
        try:
            remote_sha = f_remote.result()
        except Exception as e:
            log.warning(f"branch guard ls-remote task failed {repo_key}:{head_branch}: {e}")
            remote_sha = ""
        try:
            pr = f_pr.result()
        except Exception as e:
            log.warning(f"branch guard PR task failed {repo_key}:{head_branch}: {e}")
            pr = {"state": ""}
    if worktree_dir and not local_sha:
        local_sha = _resolve_local_head(worktree_dir, token=token)
    expected = reconcile_pending(repo_key, head_branch, remote_sha, repo_dir=worktree_dir)
    verdict = check_push_allowed(
        repo_key, head_branch,
        remote_sha=remote_sha,
        expected_remote_sha=expected,
        pr_state=pr.get("state", ""),
        pr_number=pr.get("number", 0),
        base_branch=pr.get("base", ""),
        local_sha=local_sha,
        repo_dir=worktree_dir,
    )
    if verdict.get("allowed") and verdict.get("refresh_expected"):
        record_remote_sha(repo_key, head_branch, verdict["refresh_expected"])
    verdict["remote_sha"] = remote_sha
    verdict["pr"] = pr
    return verdict


def guarded_push(repo_key: str, head_branch: str, wt_dir: str, token: str = "",
                 run_git=None, requested_branch: str = "") -> dict:
    pre = preflight_push(repo_key, head_branch, token=token, worktree_dir=wt_dir)
    if not pre.get("allowed"):
        log_msg = f"branch guard blocked push {repo_key}:{head_branch}: {pre.get('reason')}"
        if pre.get("reason") == "remote_drift":
            log_msg += " " + _drift_log_fields(pre)
        _block(log_msg, pre.get("message") or "push blocked",
               code=pre.get("code") or ERR_CODE_VERIFICATION_FAILED)
        return {"ok": False, "stage": "preflight",
                "reason": pre.get("reason", "guard_blocked"),
                "message": pre.get("message", "")}
    if run_git is None:
        from src.domains.runtime.engine.repogit import _run_git as run_git
    from src.domains.runtime.engine.repogit import push_branch_with_baseline
    push = push_branch_with_baseline(
        repo_key, wt_dir, head_branch, token=token, run_git=run_git,
        requested_branch=requested_branch, use_no_verify=True)
    if not push.get("ok"):
        return {"ok": False, "stage": push.get("stage", "push"),
                "reason": push.get("reason", "push_failed"),
                "message": push.get("message", "git push failed")}
    sha = push.get("sha") or ""
    if sha:
        record_remote_sha(repo_key, head_branch, sha)
    return {"ok": True, "stage": "pushed", "reason": "ok", "message": "", "sha": sha}


def resolve_remote_head(repo_key: str, head_branch: str, token: str = "") -> str:
    try:
        from src.domains.runtime.engine.repogit import _run_git, clone_url_for
        r = _run_git(["ls-remote", clone_url_for(repo_key),
                      f"refs/heads/{head_branch}"], token=token, timeout=30)
        if r is None or r.returncode != 0:
            return ""
        out = (r.stdout or "").strip()
        return out.split()[0] if out else ""
    except Exception as e:
        log.warning(f"branch guard ls-remote failed {repo_key}:{head_branch}: {e}")
        return ""


def explicit_lease_hint(head_branch: str, remote_sha: str = "") -> str:
    branch = (head_branch or "HEAD").strip() or "HEAD"
    sha = (remote_sha or "").strip()
    if sha:
        return (f"Retry with an explicit lease baseline: "
                f"git push --force-with-lease=refs/heads/{branch}:{sha} origin HEAD")
    return (f"Retry with an explicit lease baseline: "
            f"git push --force-with-lease=refs/heads/{branch}:<remote-sha> origin HEAD "
            f"(resolve <remote-sha> with: grape git ls-remote origin refs/heads/{branch})")


def reconcile_remote_tracking_ref(repo_key: str, head_branch: str, wt_dir: str,
                                  token: str = "") -> dict:
    out = {"applicable": False, "aligned": False, "changed": False,
           "branch": head_branch or "", "remote_sha": "", "previous": "",
           "reason": "", "hint": ""}
    branch = (head_branch or "").strip()
    if not branch or branch == "HEAD" or not wt_dir:
        out["reason"] = "no_branch"
        return out
    out["branch"] = branch
    try:
        from src.domains.runtime.engine.repogit import _run_git
        _orig = _run_git(["-C", wt_dir, "remote", "get-url", "origin"],
                         token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
        if _orig is None or _orig.returncode != 0 or not (_orig.stdout or "").strip():
            out["reason"] = "no_origin"
            return out
        tr = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}"],
                      token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
        previous = (tr.stdout or "").strip() if tr is not None and tr.returncode == 0 else ""
        out["previous"] = previous
        remote = resolve_remote_head(repo_key, branch, token)
        out["remote_sha"] = remote
        if not remote:
            if previous:
                out["applicable"] = True
                out["reason"] = "remote_unreachable"
                out["hint"] = explicit_lease_hint(branch)
            else:
                out["reason"] = "no_remote_branch"
            return out
        if previous == remote:
            out.update(applicable=True, aligned=True, reason="already_aligned")
            return out
        out["applicable"] = True
        fr = _run_git(["-C", wt_dir, "fetch", "--no-tags", "origin",
                       f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
                      token=token, timeout=_LEASE_FETCH_TIMEOUT, repo_key=repo_key)
        if fr is None or fr.returncode != 0:
            ur = _run_git(["-C", wt_dir, "update-ref",
                           f"refs/remotes/origin/{branch}", remote],
                          token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
            if ur is None or ur.returncode != 0:
                out["reason"] = "reconcile_failed"
                out["hint"] = explicit_lease_hint(branch, remote)
                return out
        vr = _run_git(["-C", wt_dir, "rev-parse", "--verify", "--quiet",
                       f"refs/remotes/origin/{branch}"],
                      token=token, timeout=_WORKFLOW_GIT_TIMEOUT)
        if (vr is None or vr.returncode != 0
                or (vr.stdout or "").strip() != remote):
            out["reason"] = "reconcile_verify_failed"
            out["hint"] = explicit_lease_hint(branch, remote)
            return out
        out.update(aligned=True, changed=True, reason="reconciled")
        log.info(f"branch guard lease baseline reconciled {repo_key}:{branch} "
                 f"{previous[:12] or '-'} -> {remote[:12]}")
        return out
    except Exception as e:  # noqa: BLE001 - 对齐失败只降级为显式 lease 指引，不阻断
        log.warning(f"branch guard reconcile remote-tracking ref failed "
                    f"{repo_key}:{branch}: {e}")
        out["applicable"] = bool(out.get("previous"))
        out["reason"] = "exception"
        out["hint"] = explicit_lease_hint(branch, out.get("remote_sha"))
        return out


def _match_pr(items, head_branch: str) -> dict:
    if not isinstance(items, list):
        return {}
    matched = []
    for item in items:
        if not isinstance(item, dict):
            continue
        head = item.get("head") if isinstance(item.get("head"), dict) else {}
        ref = head.get("ref") or item.get("source_branch") or ""
        if ref != head_branch:
            continue
        raw_state = str(item.get("state") or "").lower()
        merged = bool(item.get("merged") or item.get("merged_at")
                      or raw_state == "merged")
        if merged:
            state = "merged"
        elif raw_state in ("closed", "close"):
            state = "closed"
        elif raw_state in ("open", "opened"):
            state = "open"
        else:
            state = raw_state
        base = item.get("base") if isinstance(item.get("base"), dict) else {}
        try:
            number = int(item.get("number") or item.get("iid") or 0)
        except (TypeError, ValueError):
            number = 0
        matched.append({"state": state, "number": number,
                        "base": base.get("ref") or item.get("target_branch") or ""})
    if not matched:
        return {}
    return max(matched, key=lambda m: m["number"])


def fetch_pr_state(repo_key: str, head_branch: str, token: str = "") -> dict:
    if not token:
        return _fetch_pr_state_via_grape(repo_key, head_branch)
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import VcsApiClient
        provider, owner, repo = parse_repo_key(repo_key)
        client = VcsApiClient(provider=provider, token=token, owner=owner, repo=repo)
        items = client.list_prs(state="all", head=head_branch)
        if isinstance(items, dict) and items.get("error"):
            _guard_stage_failed(
                "pr_query",
                f"branch guard PR query failed (fail-open) {repo_key}: {items.get('error')}")
            return {"state": "", "error": items.get("error")}
        return _match_pr(items, head_branch)
    except Exception as e:
        _guard_stage_failed(
            "pr_query", f"branch guard PR query failed (fail-open) {repo_key}: {e}")
        return {"state": "", "error": str(e)}


def _fetch_pr_state_via_grape(repo_key: str, head_branch: str) -> dict:
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import paginate_pages
        provider, owner, repo = parse_repo_key(repo_key)

        def _fetch(page):
            cmd = ["grape", "git-repo", "pulls", "list", "--owner", owner, "--repo", repo,
                   "--state", "all", "--per_page", "100", "--page", str(page), "--json-out"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                _guard_stage_failed(
                    "pr_query",
                    f"branch guard grape PR query failed (fail-open) {repo_key}: "
                    f"{(r.stderr or '')[:200]}")
                return {"error": (r.stderr or "")[:200]}
            return json.loads(r.stdout or "[]")

        items = paginate_pages(_fetch, page_size=100, max_pages=20)
        if isinstance(items, dict) and items.get("error"):
            return {"state": ""}
        return _match_pr(items, head_branch)
    except Exception as e:
        _guard_stage_failed(
            "pr_query", f"branch guard grape PR query failed (fail-open) {repo_key}: {e}")
        return {"state": ""}



def _hooks_dir(wt_dir: str) -> str:
    from src.domains.runtime.engine.repogit import _run_git
    r = _run_git(["-C", wt_dir, "rev-parse", "--git-path", "hooks"], timeout=15)
    if r is None or r.returncode != 0:
        return ""
    path = (r.stdout or "").strip()
    if not path:
        return ""
    return path if os.path.isabs(path) else os.path.join(wt_dir, path)


def _hook_module_path() -> str:
    return os.path.abspath(__file__)


def _hook_module_relpath() -> str:
    return HOOK_MODULE_REL_PATH


def _hook_root() -> str:
    root = _hook_module_path()
    for _ in range(5):
        root = os.path.dirname(root)
    return root


def _resolve_hook_interpreter() -> str:
    cand = os.environ.get("GRAPE_PYTHON", "").strip()
    if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    venv = os.environ.get("VIRTUAL_ENV", "").strip()
    if venv:
        cand = os.path.join(venv, "bin", "python3")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    cand = os.path.join(_hook_root(), ".venv", "bin", "python3")
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return shutil.which("python3") or ""


def _stable_module_root(wt_dir: str) -> str:
    try:
        root = os.path.realpath(_hook_root())
    except Exception:
        return ""
    try:
        wt = os.path.realpath(wt_dir or "")
    except Exception:
        wt = ""
    if wt and (root == wt or root.startswith(wt + os.sep) or wt.startswith(root + os.sep)):
        return ""
    if _ISSUE_WORKTREE_PATH_RE.search(root):
        return ""
    return root


def _existing_hook_usable(existing: str, repo_key: str) -> bool:
    markers = {}
    for line in existing.splitlines():
        for key in ("hook-module-rel", "hook-module-root", "hook-repo-key"):
            prefix = f"# {key}: "
            if line.startswith(prefix):
                markers[key] = line[len(prefix):].strip()
    if len(markers) != 3:
        return False
    if markers["hook-repo-key"] != repo_key:
        return False
    if markers["hook-module-rel"] != _hook_module_relpath():
        return False
    if not _resolve_hook_interpreter():
        return False
    root = markers["hook-module-root"]
    if root:
        return os.path.isfile(os.path.join(root, markers["hook-module-rel"]))
    return os.path.isfile(os.path.join(_hook_root(), markers["hook-module-rel"]))


def _hook_entry_code(root: str, module_path: str) -> str:
    return (
        "import sys, importlib.util; "
        f"sys.path.insert(0, {json.dumps(root)}); "
        "\ntry:\n"
        f"    _spec = importlib.util.spec_from_file_location('grape_branch_guard', {json.dumps(module_path)}); "
        "    _m = importlib.util.module_from_spec(_spec); "
        "    _spec.loader.exec_module(_m)\n"
        "    _rc = _m.hook_main()\n"
"except Exception:\n"
        "    sys.stderr.write('\\n[branch-guard] WARNING 守卫自身异常，"
        "已放行本次 push（fail-open）；如需跳过本钩子可加 --no-verify\\n')\n"
        f"    sys.stderr.write('[branch-guard] WARNING 修复指引: %s\\n' "
        f"% {json.dumps(HOOK_REPAIR_HINT)})\n"
        "    _rc = 0\n"
        "sys.exit(_rc)"
    )


def _hook_runtime_entry_code() -> str:
    rel = _hook_module_relpath()
    return (
        "import sys, os, importlib, importlib.util\n"
        "_root = sys.argv[2] if len(sys.argv) > 2 else ''\n"
        "_guard_root = sys.argv[3] if len(sys.argv) > 3 else ''\n"
        f"_rel = {json.dumps(rel)}\n"
        "_candidates = []\n"
        "if _guard_root:\n"
        "    _candidates.append((_guard_root, os.path.join(_guard_root, _rel)))\n"
        "if _root:\n"
        "    _candidates.append((_root, os.path.join(_root, _rel)))\n"
        "_candidates.append((os.getcwd(), os.path.join(os.getcwd(), _rel)))\n"
        "_hit = next(((r, p) for r, p in _candidates if os.path.isfile(p)), None)\n"
        "_module_root = _hit[0] if _hit else ''\n"
        "_module_path = _hit[1] if _hit else ''\n"
        "try:\n"
        "    if _module_path:\n"
        "        if _module_root and _module_root not in sys.path:\n"
        "            sys.path.insert(0, _module_root)\n"
        "        _spec = importlib.util.spec_from_file_location('grape_branch_guard', _module_path)\n"
        "        if _spec is None or _spec.loader is None:\n"
        "            raise ImportError('cannot load guard module: %s' % _module_path)\n"
        "        _m = importlib.util.module_from_spec(_spec)\n"
        "        _spec.loader.exec_module(_m)\n"
        "    else:\n"
        "        _path = [p for p in sys.path if p not in ('', os.getcwd())]\n"
        "        if _guard_root and _guard_root not in _path:\n"
        "            _path.insert(0, _guard_root)\n"
        "        sys.path[:] = _path\n"
        "        _m = importlib.import_module('src.domains.runtime.engine.branch_guard')\n"
        "    _rc = _m.hook_main()\n"
        "except Exception:\n"
        "    sys.stderr.write('\\n[branch-guard] WARNING 守卫自身异常，已放行本次 push "
        "（fail-open）；如需跳过本钩子可加 --no-verify\\n')\n"
        "    sys.stderr.write('[branch-guard] WARNING 修复指引: %s\\n' "
        f"% {json.dumps(HOOK_REPAIR_HINT)})\n"
        "    _rc = 0\n"
        "sys.exit(_rc)"
    )


def _missing_hook_deps() -> list:
    missing = []
    for name in HOOK_DEP_MODULES:
        try:
            importlib.import_module(name)
        except Exception as e:
            missing.append(name)
            _safe_debug(
                f"branch guard dependency import failed: {name} "
                f"({e.__class__.__name__}: {e})")
    return missing


def _fail_open(reason: str, user_hint: str = "分支守卫降级运行，推送已放行（fail-open）") -> None:
    sys.stderr.write(f"\n[branch-guard] WARNING {user_hint}；如需跳过本钩子可加 --no-verify\n")
    sys.stderr.write(f"[branch-guard] 修复指引: {HOOK_REPAIR_HINT}\n")
    try:
        log.warning(f"branch guard fail-open: {reason}；修复指引: {HOOK_REPAIR_HINT}")
    except Exception:
        return


def _hook_not_upgraded(repo_key: str, wt_dir: str, reason: str) -> None:
    message = f"branch guard hook not upgraded {repo_key} {wt_dir}: {reason}"
    try:
        log.warning(message)
    except Exception as e:
        message = f"{message} (log failed: {e.__class__.__name__}: {e})"
    try:
        sys.stderr.write(f"[branch-guard] WARNING {message}\n")
        sys.stderr.flush()
    except OSError:
        return


def install_pre_push_hook(wt_dir: str, repo_key: str) -> bool:
    if not wt_dir or not repo_key:
        _hook_not_upgraded(
            repo_key, wt_dir, "missing wt_dir/repo_key for hook install")
        return False
    try:
        hooks_dir = _hooks_dir(wt_dir)
        if not hooks_dir:
            _hook_not_upgraded(repo_key, wt_dir, "hooks dir not resolvable")
            return False
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-push")
        preserved = os.path.join(hooks_dir, "pre-push.grape-local")
        if os.path.isfile(hook_path):
            try:
                with open(hook_path, "r", encoding="utf-8", errors="replace") as f:
                    existing = f.read()
                if HOOK_MARKER not in existing:
                    if os.path.isfile(preserved):
                        os.remove(preserved)
                    os.replace(hook_path, preserved)
                elif HOOK_VERSION_LINE in existing:
                    if _existing_hook_usable(existing, repo_key):
                        return True
            except Exception as e:  # noqa: BLE001 - 探针失败按「不可用」继续重写
                log.debug(f"existing hook probe failed {repo_key}: {e}")
        code = _hook_runtime_entry_code()
        module_root = _stable_module_root(wt_dir)
        lines = [
            "#!/bin/sh",
            HOOK_MARKER,
            HOOK_VERSION_LINE,
            f"# hook-module-rel: {_hook_module_relpath()}",
            f"# hook-module-root: {module_root}",
            f"# hook-repo-key: {repo_key}",
            'STDIN_TMP="$(mktemp "${TMPDIR:-/tmp}/grape-pre-push.XXXXXX" 2>/dev/null)" || STDIN_TMP=""',
            'if [ -z "$STDIN_TMP" ]; then STDIN_TMP="${TMPDIR:-/tmp}/grape-pre-push.$$"; fi',
            "trap 'rm -f \"$STDIN_TMP\"' EXIT INT TERM HUP",
            'if ! cat > "$STDIN_TMP" 2>/dev/null; then',
            ('    echo "[branch-guard] WARNING 无法暂存 pre-push stdin（临时目录不可写）；'
             '守卫已放行本次 push（fail-open）。如需跳过本钩子可加 --no-verify" >&2'),
            '    rm -f "$STDIN_TMP" 2>/dev/null || true',
            "    exit 0",
            "fi",
            'LOCAL="$(dirname "$0")/pre-push.grape-local"',
            'if [ -x "$LOCAL" ]; then "$LOCAL" "$@" < "$STDIN_TMP" || exit $?; fi',
            'ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"',
            'PY=""',
            'if [ -n "$GRAPE_PYTHON" ] && [ -x "$GRAPE_PYTHON" ]; then PY="$GRAPE_PYTHON"; fi',
            'if [ -z "$PY" ] && [ -n "$VIRTUAL_ENV" ] && [ -x "$VIRTUAL_ENV/bin/python3" ]; then '
            'PY="$VIRTUAL_ENV/bin/python3"; fi',
            'if [ -z "$PY" ] && [ -n "$ROOT" ] && [ -x "$ROOT/.venv/bin/python3" ]; then '
            'PY="$ROOT/.venv/bin/python3"; fi',
            'if [ -z "$PY" ]; then PY="$(command -v python3 2>/dev/null || true)"; fi',
            'if [ -z "$PY" ]; then',
            ('    echo "[branch-guard] WARNING 未找到可用的 python3 解释器'
             '（GRAPE_PYTHON/VIRTUAL_ENV/.venv/PATH 均未解析到）；守卫已放行本次 push（fail-open）。'
             '如需跳过本钩子可加 --no-verify" >&2'),
            "    exit 0",
            "fi",
            f'"$PY" -c {shlex.quote(code)} {shlex.quote(repo_key)} "$ROOT" '
            f'{shlex.quote(module_root)} < "$STDIN_TMP"',
            "",
        ]
        with open(hook_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        try:
            os.chmod(hook_path, 0o755)
        except Exception as e:  # noqa: BLE001 - 钩子已写出，权限失败只记日志
            log.debug(f"chmod branch-guard hook failed {hook_path}: {e}")
        return True
    except Exception as e:
        _hook_not_upgraded(repo_key, wt_dir, f"{e.__class__.__name__}: {e}")
        return False


def _emit_fail_open_alert(repo_key: str, issues: list) -> None:
    stages = []
    for issue in issues:
        stage = str((issue or {}).get("stage") or "")
        if stage and stage not in stages:
            stages.append(stage)
    if "pr_query" in stages:
        hint = "分支基线核验暂不可用，推送已放行（fail-open）"
    else:
        hint = "分支守卫降级运行，推送已放行（fail-open）"
    _safe_debug(f"branch guard fail-open stages={stages} repo_key={repo_key}")
    try:
        sys.stderr.write(f"[branch-guard] {hint}\n")
        sys.stderr.flush()
    except Exception:
        return


_current_guard_branch = ""


def _set_current_guard_branch(branch: str) -> None:
    global _current_guard_branch
    _current_guard_branch = branch or ""


def hook_main(argv: list | None = None) -> int:
    global _current_guard_branch
    _current_guard_branch = ""
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    issues: list = []
    token = _guard_issue_sink.set(issues)
    refs_token = _hook_refs_ctx.set([])
    try:
        try:
            rc = _hook_main(argv)
        except Exception as e:
            issues.clear()
            port_name = _unverified_port_name(e)
            if port_name:
                branch = _current_guard_branch
                decision = _degraded_allow_decision(repo_key, branch, port_name,
                                                    stage="hook_fallback")
                if decision["allowed"]:
                    _fail_open(
                        f"branch guard cannot verify: kernel port {port_name} not bound",
                        f"[{REASON_CODE_DEGRADED_ALLOWED}] 分支守卫无法校验（kernel port {port_name!r} "
                        f"未绑定），已按 {UNVERIFIED_ALLOW_ENV}=1 且安全前提"
                        f"（{decision['safety_reason']}）显式放行（受控降级）；分支租约/漂移校验失效，"
                        f"放行已写审计（stage=hook_fallback）。{UNVERIFIED_REPAIR_HINT}")
                    rc = 0
                else:
                    _ensure_guard_ports_bound()
                    refs = _hook_refs_ctx.get() or []
                    degraded_ok, why = (_degraded_verify_allowed(_hook_repo_dir(), refs)
                                        if refs else (False, "no_refs"))
                    if degraded_ok:
                        _warn(
                            f"branch guard degraded verify allowed {repo_key}: "
                            f"kernel port {port_name} not bound",
                            _degraded_allowed_message(port_name))
                        rc = 0
                    else:
                        branch_txt = (f"（当前被推分支 {branch}，安全前提："
                                      f"{decision['safety_reason']}）" if branch else "")
                        block_msg = decision["message"] + branch_txt
                        if why:
                            block_msg += f"（只读降级校验未通过：{why}）"
                        _block(
                            f"branch guard blocked push (dependency not assembled) "
                            f"{repo_key}: kernel port {port_name} not bound: {why} "
                            f"safety={decision['safety_reason']}",
                            block_msg,
                            code=ERR_CODE_DEPENDENCY_NOT_ASSEMBLED)
                        rc = 1
            else:
                _fail_open(
                    f"branch guard runtime error {e.__class__.__name__}: {e}",
                    "分支守卫运行异常，推送已放行（fail-open）")
                rc = 0
    finally:
        _guard_issue_sink.reset(token)
        _hook_refs_ctx.reset(refs_token)
    if issues:
        if rc == 0:
            _emit_fail_open_alert(repo_key, list(issues))
        else:
            _stages = ", ".join(sorted({str((i or {}).get("stage") or "") for i in issues} - {""}))
            try:
                log.warning(f"branch guard errors aggregated (push blocked separately) "
                            f"{repo_key}: {_stages}")
            except Exception as e:
                sys.stderr.write(f"\n[branch-guard] WARNING guard errors aggregated "
                                 f"{repo_key}: {_stages} ({e.__class__.__name__}: {e})\n")
    return rc


def _initial_expected(repo_key: str, head_branch: str, remote_sha: str) -> str | None:
    state = load_lease_state(repo_key, head_branch)
    if state.get("expected_remote_sha") or state.get("pending_expected_sha"):
        return None
    return remote_sha or None


def _hook_ensure_delivery_baseline(repo_key: str, repo_dir: str,
                                   head_branch: str = "") -> dict:
    try:
        from src.domains.runtime.engine import repogit
        _base = repogit.repo_base_dir(repo_key)
        if not _base or not repogit._is_git_dir(_base):
            return {"ok": True, "needed": False, "reason": "hook_no_base"}
        requested = (os.environ.get("GRAPE_WORK_BRANCH") or "").strip()
        return repogit.ensure_delivery_baseline(
            repo_key, repo_dir, head_branch=head_branch, token="",
            requested_branch=requested, use_no_verify=True)
    except Exception as e:  # noqa: BLE001 - 守卫自身异常 fail-open（保持既有语义）
        log.warning(f"branch guard delivery baseline backfill error {repo_key}: {e}")
        return {"ok": True, "needed": False, "reason": "hook_error"}


def _hook_main(argv: list | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    if not repo_key:
        return 0
    try:
        data = sys.stdin.read()
    except Exception:
        data = ""
    refs = []
    for raw in (data or "").splitlines():
        parts = raw.split()
        if len(parts) < 4:
            continue
        local_sha, remote_ref, remote_sha = parts[1], parts[2], parts[3]
        if not remote_ref.startswith("refs/heads/"):
            continue
        pushed = remote_ref[len("refs/heads/"):]
        if not pushed:
            continue
        if set(local_sha) <= {"0"}:
            continue
        if set(remote_sha) <= {"0"}:
            remote_sha = ""
        refs.append((pushed, local_sha, remote_sha))
    if not refs:
        return 0

    missing = _missing_hook_deps()
    if missing:
        _fail_open(
            "branch guard dependency missing: " + "; ".join(missing),
            "分支守卫依赖缺失，推送已放行（fail-open）")
        return 0

    held: list[str] = []
    repo_dir = _hook_repo_dir()
    _hook_refs_ctx.set(refs)
    try:
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            lease = acquire_branch_lease(
                repo_key, pushed,
                expected_remote_sha=_initial_expected(repo_key, pushed, remote_sha))
            if not lease.get("ok"):
                if lease.get("reason") == "guard_unverified":
                    degraded_ok, why = _degraded_verify_allowed(
                        repo_dir, [(pushed, local_sha, remote_sha)])
                    if degraded_ok:
                        _warn(f"branch guard degraded verify allowed {repo_key}:{pushed}: "
                              f"reason=dependency-not-assembled",
                              _degraded_allowed_message(lease.get("port", "")))
                        continue
                    _block(
                        f"branch guard blocked push (dependency not assembled) "
                        f"{repo_key}:{pushed}: {why}",
                        _unverified_message(lease.get("port", ""), why),
                        code=ERR_CODE_DEPENDENCY_NOT_ASSEMBLED)
                    return 1
                _block(f"branch lease rejected {repo_key}:{pushed}: "
                       f"reason={REASON_BRANCH_LEASE_REJECTED} "
                       f"cause={lease.get('reason', 'branch_locked')} "
                       f"{lease.get('message', 'branch locked')}",
                       lease.get("message", "branch locked"),
                       code=lease.get("code") or ERR_CODE_VERIFICATION_FAILED)
                return 1
            held.append(pushed)
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            try:
                _wf = check_workflow_scope_push(
                    repo_key, repo_dir or os.getcwd(), local_sha, remote_sha=remote_sha)
                if not _wf.get("allowed"):
                    _block(f"workflow scope blocked push {repo_key}:{pushed}: "
                           f"{_wf.get('reason')}",
                           _wf.get("message") or "workflow scope missing",
                           code=ERR_CODE_VERIFICATION_FAILED)
                    return 1
                _advise_workflow_scope_unknown(_wf, repo_key, pushed)
            except Exception as _wf_e:
                _guard_stage_failed(
                    "workflow_scope",
                    f"branch guard workflow scope check failed {repo_key}:{pushed}: {_wf_e}")
            expected = reconcile_pending(repo_key, pushed, remote_sha, repo_dir=repo_dir)
            pr = _fetch_pr_state_via_grape(repo_key, pushed)
            verdict = check_push_allowed(
                repo_key, pushed, remote_sha=remote_sha,
                expected_remote_sha=expected,
                pr_state=pr.get("state", ""), pr_number=pr.get("number", 0),
                base_branch=pr.get("base", ""),
                local_sha=local_sha, repo_dir=repo_dir)
            if not verdict.get("allowed"):
                log_msg = (f"branch guard blocked push {repo_key}:{pushed}: "
                           f"reason={REASON_BRANCH_LEASE_REJECTED} "
                           f"cause={verdict.get('reason')}")
                if verdict.get("reason") == "remote_drift":
                    log_msg += " " + _drift_log_fields(verdict)
                _block(log_msg, verdict.get("message") or "push blocked",
                       code=verdict.get("code") or ERR_CODE_VERIFICATION_FAILED)
                return 1
            if verdict.get("refresh_expected"):
                record_remote_sha(repo_key, pushed, verdict["refresh_expected"])
        _delivery_refs = [p for p, _ls, _rs in refs if p.startswith("feat/")]
        if _delivery_refs:
            _bp = _hook_ensure_delivery_baseline(repo_key, repo_dir, _delivery_refs[0])
            if not _bp.get("ok"):
                _reason = _bp.get("reason") or "baseline_push_failed"
                _block(f"branch guard baseline backfill failed "
                       f"{repo_key}:{_delivery_refs[0]}: reason={_reason}",
                       _bp.get("message") or
                       f"[{ERR_CODE_BASELINE_PUSH_FAILED}] 交付基线补推失败（{_reason}），"
                       f"本次 push 已阻断，避免远端只剩 feat/* 而后续任务无法建树",
                       code=ERR_CODE_BASELINE_PUSH_FAILED)
                return 1
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            if local_sha:
                record_pending_push(repo_key, pushed, local_sha, prev_remote_sha=remote_sha)
        return 0
    finally:
        for pushed in held:
            try:
                release_branch_lease(repo_key, pushed)
            except Exception as e:
                with contextlib.suppress(Exception):
                    log.warning(f"branch guard release lease failed {repo_key}:{pushed}: {e}")
                sys.stderr.write(f"\n[branch-guard] WARNING release lease failed "
                                 f"{pushed}: {e}\n")


def _block(log_message: str, user_message: str, code: str = "") -> None:
    tag = f"[{code}] " if code else ""
    with contextlib.suppress(Exception):
        log.warning(f"{tag}{log_message}" if tag else log_message)
    user_tag = tag if tag and not user_message.startswith(tag) else ""
    sys.stderr.write(f"\n[branch-guard] {user_tag}{user_message}\n")


def _warn(log_message: str, user_message: str) -> None:
    with contextlib.suppress(Exception):
        log.warning(log_message)
    sys.stderr.write(f"\n[branch-guard] WARNING {user_message}\n")


def _advise_workflow_scope_unknown(verdict: dict, repo_key: str, pushed: str) -> None:
    if not verdict or verdict.get("reason") != "workflow_scope_unknown":
        return
    _warn(f"workflow scope unknown push allowed {repo_key}:{pushed}",
          verdict.get("message") or
          "无法确认 GitHub Token 是否具备 workflow scope，本次放行；"
          "若远端拒绝请改用勾选 workflow 的 classic PAT")


if __name__ == "__main__":
    sys.exit(hook_main())
