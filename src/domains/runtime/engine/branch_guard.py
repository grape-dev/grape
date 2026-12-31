from __future__ import annotations

import contextvars
import hashlib
import importlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import contextlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import TypedDict

from src.domains.runtime.engine import branch_guard_deps as _deps

class _LazyLog:

    def __getattr__(self, name):
        from src.kernel.config import log as _log
        return getattr(_log, name)


log = _LazyLog()

_guard_issue_sink: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_issue_sink", default=None)
_guard_outcome_ctx: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_outcome", default=None)
_hook_refs_ctx: contextvars.ContextVar = contextvars.ContextVar(
    "branch_guard_hook_refs", default=None)


def _mark_guard_fail_open() -> None:
    _outcome = _guard_outcome_ctx.get()
    if isinstance(_outcome, dict):
        _outcome["fail_open"] = True


def _mark_guard_checked() -> None:
    _outcome = _guard_outcome_ctx.get()
    if isinstance(_outcome, dict):
        _outcome["checked"] = True


def _set_guard_status(status: str, reason: str, extra: str = "") -> None:
    _outcome = _guard_outcome_ctx.get()
    if isinstance(_outcome, dict):
        _outcome["status"] = status
        _outcome["reason"] = reason
        _outcome["extra"] = extra


def _emit_status_line(status: str, reason: str, extra: str = "") -> None:
    line = f"[branch-guard] STATUS={status} reason={reason}"
    if extra:
        line += f" {extra}"
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except Exception:
        return


def _safe_debug(message: str) -> None:
    try:
        log.debug(message)
    except Exception:
        return


def _guard_obs_span(name: str, attrs: dict | None = None):
    """A13: trace span; worker hook closure may lack otel -> no-op, never block."""
    try:
        from src.kernel.otel import feature_span
    except ImportError as _e:
        _safe_debug(f"branch guard otel span unavailable: {type(_e).__name__}")
        return contextlib.nullcontext()
    return feature_span(name, attrs)


def _guard_obs_profile(labels: dict):
    """A13: profile tags; profiling unavailable -> no-op, never block."""
    try:
        from src.kernel.profiling import feature_profile
    except ImportError as _e:
        _safe_debug(f"branch guard profile unavailable: {type(_e).__name__}")
        return contextlib.nullcontext()
    return feature_profile(labels)


def _record_pr_query_metric(outcome: str, reason_code: str = "",
                            cache_hit: bool = False) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_branch_guard_pr_query
    except ImportError as _e:
        _safe_debug(f"branch guard metrics unavailable: {type(_e).__name__}")
        return
    record_branch_guard_pr_query(
        outcome, reason_code=reason_code, cache_hit=cache_hit)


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
ALLOW_UNVERIFIED_ENV = "BRANCH_GUARD_ALLOW_UNVERIFIED"
_ALLOW_UNVERIFIED_VALUES = ("1", "true", "yes", "on")
HOOK_TEMPLATE_VERSION = "2028-21"
HOOK_VERSION_LINE = f"# hook-template-version: {HOOK_TEMPLATE_VERSION}"
_HOOK_LOG_QUIET_CODE = (
    "if not (os.environ.get('GRAPE_LOG_STDERR_LEVEL') or '').strip():\n"
    "    os.environ.setdefault('GRAPE_LOG_QUIET', '1')\n"
)

HOOK_MODULE_REL_PATH = "src/domains/runtime/engine/branch_guard.py"
_ISSUE_WORKTREE_PATH_RE = re.compile(r"(?:^|/)issues/\d+/[^/]+$")
try:
    from src.kernel.hook_deps import HOOK_DEP_MODULES
except ImportError:
    HOOK_DEP_MODULES = ("src.kernel.lock", "src.kernel.session_manager")
try:
    from src.kernel.hook_deps import HOOK_RUNTIME_MODULES
except ImportError:
    HOOK_RUNTIME_MODULES = (*HOOK_DEP_MODULES, "src.api.contracts_wiring")
ERR_CODE_DEPENDENCY_NOT_ASSEMBLED = "dependency-not-assembled"
ERR_CODE_VERIFICATION_FAILED = "verification-failed"
ERR_CODE_BASELINE_PUSH_FAILED = "baseline-push-failed"
ERR_CODE_HEAD_REF_MISMATCH = "branch-head-ref-mismatch"

WORKER_INSTALL_SCRIPT_SOURCE_REL = "scripts/install-worker.sh"
WORKER_REINSTALL_HINT = (
    "重新执行一键安装升级 worker（curl -fsSL <主控地址>/api/runtime/install | "
    "bash -s -- --token <rta_凭据>），或运行 worker 安装根目录下的 "
    "install-worker.sh（如 /opt/grape/install-worker.sh，注意它不在 scripts/ 子目录）")

HOOK_DEGRADED_REPAIR_HINT = (
    "请重装/升级 worker 发行包补齐 src/kernel/lock.py 等关键模块后重试："
    + WORKER_REINSTALL_HINT + "；如为运行库缺表（distributed_locks / "
    "branch_guard_state），请在 worker 安装根目录执行 "
    "python -m src.domains.runtime.distributed_locks_schema --ensure"
    "（等价迁移 202612190004 / 202612240004）")

HOOK_REPAIR_HINT = (HOOK_DEGRADED_REPAIR_HINT
                    + "；仅在确认钩子守卫故障时"
                    "临时用 grape git push --no-verify 推送（分支租约/漂移校验会失效），"
                    "不可日常化使用，推送后必须尽快重装/升级 worker 包。")

REASON_BRANCH_LEASE_REJECTED = "branch_lease_rejected"
UNVERIFIED_REPAIR_HINT = ("请重装/升级 worker 发行包补齐 src/api/contracts_wiring.py "
                          "与 kernel port 依赖后重试：" + WORKER_REINSTALL_HINT +
                          "；守卫无法完成校验时默认阻断，需显式配置降级开关方可放行。")

REASON_CODE_LEASE_REJECTED = "guard_lease_rejected"
STATUS_PASS = "PASS"
STATUS_BLOCKED = "BLOCKED"
STATUS_GUARD_DEGRADED = "GUARD_DEGRADED"
REASON_CODE_PR_MERGED = "guard_pr_merged"
REASON_CODE_PR_CLOSED = "guard_pr_closed"
REASON_CODE_REMOTE_DRIFT = "guard_remote_drift"
FAULT_CLASS_INFRA = "infra_dependency"
FAULT_CLASS_VALIDATION = "validation_failure"

REASON_CODE_SCHEMA_MISSING = "schema-missing"
REASON_CODE_DB_UNAVAILABLE = "db-unavailable"
REASON_CODE_DEPENDENCY_UNAVAILABLE = "dependency-unavailable"
REASON_CODE_DEPENDENCY_TIMEOUT = "dependency-timeout"
REASON_CODE_RUNTIME_ERROR = "runtime-error"
REASON_CODE_LOCK_STORE_READONLY = "lock_store_readonly"
PREFLIGHT_FAIL_OPEN_REASON_CODES = (
    REASON_CODE_SCHEMA_MISSING,
    REASON_CODE_DB_UNAVAILABLE,
    REASON_CODE_DEPENDENCY_UNAVAILABLE,
    REASON_CODE_DEPENDENCY_TIMEOUT,
    REASON_CODE_RUNTIME_ERROR,
)
# Issue #8280 REQ-D14：preflight 与 hook（acquire / check_push）共用同一
# fail-open 原因集，避免调用面遗漏原因码导致放行链路断链。
FAIL_OPEN_REASON_CODES = PREFLIGHT_FAIL_OPEN_REASON_CODES
ALLOW_RESULT_BLOCKED = "blocked"
FAIL_CLOSED_CONCLUSION = "本次推送默认阻断（fail-closed）。"
FAIL_OPEN_CONCLUSION = "本次推送已放行（fail-open）。"


def _append_conclusion(hint: str, conclusion: str) -> str:
    """Issue #8280 CS8-05：按需补分隔符后拼接放行/阻断结论。"""
    text = str(hint or "").rstrip()
    if text and text[-1] not in "。；;.":
        text += "；"
    return text + conclusion


ALLOW_RESULT_FAIL_OPEN = "fail_open"
BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT = "branch_guard_fail_open"
BRANCH_GUARD_ANCHOR_CHANGE_AUDIT_EVENT = "branch_guard_anchor_change"
DEGRADED_REASON_LOCK_STORE_READONLY = "guard_lock_store_readonly"


class BranchGuardStateError(RuntimeError):

    def __init__(self, reason_code: str, message: str, exception_type: str = ""):
        super().__init__(message)
        self.reason_code = reason_code or REASON_CODE_RUNTIME_ERROR
        self.exception_type = str(exception_type or "")


SCHEMA_TABLE_NAMES = ("distributed_locks", "branch_guard_state")


def _missing_schema_tables(exc_or_text) -> list[str]:
    text = str(exc_or_text or "").lower()
    return [name for name in SCHEMA_TABLE_NAMES if name in text]


def _schema_missing_hint(tables=None) -> str:
    """Issue #8280 CS8-05：仅返回修复步骤，放行/阻断结论由调用方按实际结果拼接。"""
    names = "、".join([t for t in (tables or []) if t]) or (
        "distributed_locks / branch_guard_state")
    return (
        f"分支守卫运行库缺表（{names}，reason_code={REASON_CODE_SCHEMA_MISSING}）："
        "请重装/升级 worker 发行包，或在 worker 安装根目录执行 "
        "python -m src.domains.runtime.distributed_locks_schema --ensure"
        "（等价迁移 202612190004 / 202612240004，幂等补建两表）。")


def _is_db_operational_error(exc: Exception) -> bool:
    if _is_missing_schema(exc) or _is_lock_store_readonly(exc):
        return False
    return any(cls.__name__ == "OperationalError" for cls in type(exc).__mro__)


def _db_unavailable_message() -> str:
    """Issue #8280 CS8-05：仅返回修复步骤，放行/阻断结论由调用方按实际结果拼接。"""
    return ("分支守卫无法完成校验：worker 运行库访问失败（OperationalError，非缺表）；"
            "该故障与端口未绑定无关，请检查 worker 运行库连接/权限后重试。")


def _state_error_code(exc: Exception) -> str:
    if _is_lock_store_readonly(exc):
        return REASON_CODE_LOCK_STORE_READONLY
    if _is_missing_schema(exc):
        return REASON_CODE_SCHEMA_MISSING
    if _is_db_operational_error(exc):
        return REASON_CODE_DB_UNAVAILABLE
    if isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc, TimeoutError):
        return REASON_CODE_DEPENDENCY_TIMEOUT
    if isinstance(exc, ImportError) or _unverified_port_name(exc):
        return REASON_CODE_DEPENDENCY_UNAVAILABLE
    return REASON_CODE_RUNTIME_ERROR


def _audit_guard_blocked(reason_code: str, message: str,
                         exception_type: str = "", *, stage: str = "",
                         repo_key: str = "", head_branch: str = "",
                         allow_result: str = ALLOW_RESULT_BLOCKED,
                         missing_tables: list[str] | None = None,
                         extra: dict | None = None) -> None:
    detail = {
        "event": BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT,
        "source": "pre_push_branch_guard",
        "repo_key": repo_key,
        "head_branch": head_branch,
        "reason_code": reason_code or REASON_CODE_RUNTIME_ERROR,
        "exception_type": str(exception_type or ""),
        "error_message": _redact_fail_open(message),
        "fail_open": False,
        "allow_result": allow_result,
        "stage": stage,
    }
    if missing_tables:
        detail["missing_tables"] = list(missing_tables)
    for key in ("lock_store_path", "readonly_reason", "repair_action",
                "fallback_path", "lock_store_backend"):
        if (extra or {}).get(key) is not None:
            detail[key] = extra.get(key)
    _audit_fail_open(detail)
    try:
        log.warning("branch guard blocked " +
                    json.dumps(detail, ensure_ascii=False, sort_keys=True))
    except Exception:
        _safe_debug("branch guard blocked audit log write failed")


def _blocked_guard_result(reason_code: str, reason: str, message: str,
                          *, exception_type: str = "", degraded: bool = False,
                          code: str = "",
                          fault_class: str = FAULT_CLASS_INFRA) -> dict:
    message_text = message
    if reason_code and f"[{reason_code}]" not in message_text:
        message_text = f"[{reason_code}] {message_text}"
    return {
        "ok": False,
        "allowed": False,
        "degraded": bool(degraded),
        "code": code or ERR_CODE_VERIFICATION_FAILED,
        "reason": reason,
        "reason_code": reason_code,
        "fault_class": fault_class,
        "exception_type": str(exception_type or ""),
        "message": message_text,
    }


def _lock_store_readonly_hint() -> str:
    return (
        "锁库只读（reason_code=lock_store_readonly）：worker 本地可写降级库已接管租约/状态；"
        "跨 worker 互斥在降级期内退化为本机互斥。请检查 worker 锁库路径/挂载/权限恢复可写："
        + WORKER_REINSTALL_HINT +
        "；确需临时放行须显式配置 BRANCH_GUARD_ALLOW_UNVERIFIED=1"
        "（放行记为 GUARD_DEGRADED 并写入审计，租约/漂移校验不生效），"
        "推送后须尽快恢复可写锁库。")


def _lock_store_module():
    try:
        from src.domains.runtime import lock_store
        return lock_store
    except ImportError:
        return None
    except Exception as e:
        _safe_debug(f"branch guard lock_store import failed: {e.__class__.__name__}: {e}")
        return None


def _is_lock_store_readonly(exc: Exception | None) -> bool:
    if exc is None:
        return False
    module = _lock_store_module()
    if module is not None:
        return bool(module.is_readonly_error(exc))
    text = str(exc).lower()
    return "readonly database" in text or "read-only database" in text


def _lock_store_degraded() -> bool:
    module = _lock_store_module()
    return bool(module and module.is_degraded())


def _lock_store_degraded_state() -> dict:
    module = _lock_store_module()
    if module is None:
        return {}
    try:
        return module.degraded_state()
    except AttributeError:
        return {}
    except Exception as e:
        _safe_debug(f"branch guard lock_store degraded_state failed: "
                    f"{e.__class__.__name__}: {e}")
        return {}


def _mark_lock_store_degraded(reason: str = "", exception_type: str = "") -> None:
    module = _lock_store_module()
    if module is not None:
        module.mark_degraded(reason, exception_type)


def _reset_lock_store_degraded() -> None:
    module = _lock_store_module()
    if module is not None:
        with contextlib.suppress(Exception):
            module.reset_degraded_state()


def lease_key(repo_key: str, head_branch: str) -> str:
    raw = f"{LEASE_PREFIX}{repo_key}:{head_branch or 'default'}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return f"{LEASE_PREFIX}sha1:{digest}"




def _warn_lease_fallback(exc: Exception) -> None:
    reason = f"branch lease lock module unavailable: {LEASE_LOCK_MODULE} " \
             f"({exc.__class__.__name__}: {exc})"
    sys.stderr.write(f"\n[branch-guard] BLOCKED {reason}；reason_code=dependency-unavailable，"
                     f"本次推送已阻断（fail-closed）\n")
    sys.stderr.write(f"[branch-guard] 修复指引: {HOOK_DEGRADED_REPAIR_HINT}\n")
    try:
        log.warning(f"branch guard lease unavailable (fail-closed): {reason}；"
                    f"修复指引: {HOOK_DEGRADED_REPAIR_HINT}")
    except Exception as e:
        sys.stderr.write(f"[branch-guard] WARNING lease fallback log write failed: {e}\n")


def _lock_module(quiet: bool = False):
    try:
        return importlib.import_module(LEASE_LOCK_MODULE)
    except Exception as e:
        if not quiet:
            _warn_lease_fallback(e)
        return None


def _port_name_from_text(text) -> str:
    m = re.search(r"kernel port ['\"]([^'\"]+)['\"] (?:is not bound|未绑定)",
                  str(text or ""))
    return m.group(1) if m else ""


def _unverified_port_name(exc: Exception) -> str:
    try:
        from src.kernel.ports._base import PortNotBound
    except Exception:
        PortNotBound = None
    if PortNotBound is not None and isinstance(exc, PortNotBound):
        return str(getattr(exc, "name", "") or "")
    return _port_name_from_text(exc)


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


def _unverified_selfcheck(port_name: str) -> str:
    return "会话内自检清单：\n" + "\n".join([
        "1. 确认工作树在目标分支且改动已提交：grape git status",
        "2. 确认本地 tip 是远端 tip 的快进后代：git fetch origin <branch> && "
        "git merge-base --is-ancestor origin/<branch> HEAD（退出码 0 为快进）",
        f"3. 确认任务租约有效：{WORKSPACE_LEASE_FILE} 的 expires_at 未过期",
        f"4. 确认 kernel port 装配：重装/升级 worker（{WORKER_INSTALL_SCRIPT_SOURCE_REL} "
        "由 /api/runtime/install 下发，部署在 worker 安装根目录）",
        "5. 依赖未修复前推送一律阻断；确需临时放行须显式配置 BRANCH_GUARD_ALLOW_UNVERIFIED=1，"
        "放行将记为 GUARD_DEGRADED 且租约/漂移校验不生效，推送后须尽快补齐 worker 发行包。",
    ])


def _unverified_message(port_name: str) -> str:
    port_txt = (f"kernel port {port_name!r} 未绑定" if port_name
                else "守卫依赖的 kernel port 不可用（未获知具体 port 名）")
    return (f"[{ERR_CODE_DEPENDENCY_NOT_ASSEMBLED}][{REASON_CODE_DEPENDENCY_UNAVAILABLE}] "
            f"分支守卫无法完成校验"
            f"（{port_txt}，守卫自身依赖不可用，fault_class={FAULT_CLASS_INFRA}）；"
            f"为避免在无法校验时放过不该推送的分支，本次推送默认阻断（fail-closed）。"
            f"恢复指引：{UNVERIFIED_REPAIR_HINT}"
            f"阻断结果已写入审计日志（fail_open=false）。\n"
            + _unverified_selfcheck(port_name))


def _unverified_lease(repo_key: str, head_branch: str, key: str,
                      port_name: str) -> dict:
    msg = _unverified_message(port_name)
    res = _blocked_guard_result(
        REASON_CODE_DEPENDENCY_UNAVAILABLE, "guard_unverified", msg, degraded=True,
        code=ERR_CODE_DEPENDENCY_NOT_ASSEMBLED)
    res.update({"lock_key": key, "holder": None, "port": port_name,
                "safety_precondition": ""})
    _audit_guard_blocked(REASON_CODE_DEPENDENCY_UNAVAILABLE, msg, "", stage="acquire",
                         repo_key=repo_key, head_branch=head_branch)
    return res


_STATE_SELECT = (
    "SELECT expected_remote_sha, pr_number, base_branch, updated_at, "
    "pending_expected_sha, pending_prev_sha "
    "FROM branch_guard_state WHERE repo_key=? AND head_branch=?")


def _state_from_row(row, repo_key: str, head_branch: str) -> dict:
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


def _load_state_fallback(repo_key: str, head_branch: str) -> dict:
    module = _lock_store_module()
    if module is None:
        raise BranchGuardStateError(
            REASON_CODE_DEPENDENCY_UNAVAILABLE,
            "lock_store module unavailable for degraded guard state", "ImportError")
    try:
        with module.fallback_tx() as c:
            row = c.execute(_STATE_SELECT, (repo_key, head_branch)).fetchone()
        return _state_from_row(row, repo_key, head_branch)
    except BranchGuardStateError:
        raise
    except Exception as e:
        _safe_debug(f"branch guard fallback state read failed "
                    f"{repo_key}:{head_branch}: {e.__class__.__name__}: {e}")
        raise BranchGuardStateError(
            REASON_CODE_LOCK_STORE_READONLY,
            f"branch guard degraded state read failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


def load_lease_state(repo_key: str, head_branch: str) -> dict:
    if _lock_store_degraded():
        raise BranchGuardStateError(
            REASON_CODE_LOCK_STORE_READONLY,
            "lock store degraded to worker-local fallback: cross-worker visibility lost",
            "LockStoreReadonly")
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                _STATE_SELECT, (repo_key, head_branch)).fetchone()
        return _state_from_row(row, repo_key, head_branch)
    except Exception as e:
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
        else:
            stage = ("state_read:missing_schema" if _is_missing_schema(e)
                     else "state_read")
            _guard_stage_failed(
                stage,
                f"branch guard state read failed {repo_key}:{head_branch}: {e}")
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard state read failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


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
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
        else:
            _guard_stage_failed(
                "state_write",
                f"branch guard state write failed {repo_key}:{head_branch}: {e}")
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard state write failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e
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
                      repo_dir: str = "", token: str = "") -> str:
    state = load_lease_state(repo_key, head_branch)
    expected = state.get("expected_remote_sha", "")
    pending = state.get("pending_expected_sha", "")
    prev = state.get("pending_prev_sha", "")
    if not pending:
        if expected and remote_sha and expected != remote_sha \
                and _ancestor_relation(expected, remote_sha, repo_dir,
                                       repo_key=repo_key, target=head_branch,
                                       token=token) is True:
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
    if _lock_store_degraded():
        module = _lock_store_module()
        if module is not None:
            try:
                with module.fallback_tx() as c:
                    row = c.execute(
                        "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
                        (lock_key,)).fetchone()
                if row:
                    return str(row[0] or ""), int(row[1] or 0)
                return "", 0
            except Exception:
                return "", 0
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
                (lock_key,)).fetchone()
        if row:
            return str(row[0] or ""), int(row[1] or 0)
    except Exception as e:
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
            return _peek_holder(lock_key)
        log.warning(f"branch guard peek lock failed {lock_key}: {e}")
    return "", 0


def _env_session_id(session_id: str = "") -> str:
    """Issue #7705：分支租约的 session 维度（显式入参优先，其次任务环境）。"""
    sid = str(session_id or "").strip()
    if sid:
        return sid
    return str(os.environ.get("GRAPE_ENGINE_SESSION_ID") or "").strip()


def _lease_holder(task_id: str, session_id: str = "") -> str | None:
    """租约 holder：``task_id:session_id:进程 holder``。

    只把 ``task_id`` 当 holder 会让同一任务在不同 worker 上并发写时互相通过
    ``renew_lock``（holder 相等即续期成功），跨实例互斥失效；拼接进程级 holder
    后才能同时满足「同任务同进程可重入」与「同任务跨实例互斥」。
    Issue #7705：带 session_id 时一并入 holder，同任务新旧两个会话语义互斥、
    释放只能由原 holder 完成。

    lock 不可用时返回 None（无租约降级，Issue #2706 fail-open），不上抛。
    """
    sid = _env_session_id(session_id)
    if not task_id and not sid:
        return None
    _lock = _lock_module(quiet=True)
    if _lock is None:
        return None
    parts = [p for p in (str(task_id or ""), sid) if p]
    return ":".join(parts + [str(_lock._holder)])


def _lock_store_diagnostics(exc: Exception | None = None, reason: str = "",
                            exception_type: str = "") -> dict:
    module = _lock_store_module()
    if module is None:
        return {}
    fn = getattr(module, "diagnostics", None)
    if not callable(fn):
        return {}
    try:
        return fn(exc, reason=reason, exception_type=exception_type)
    except Exception as e:
        _safe_debug(f"branch guard lock_store diagnostics failed: "
                    f"{e.__class__.__name__}: {e}")
        return {}


def _lock_store_diag_payload_fields(diag: dict | None) -> dict:
    info = diag or {}
    return {
        "lock_store_path": info.get("lock_store_path", ""),
        "lock_store_backend": (info.get("lock_store_backend")
                               or info.get("backend", "")),
        "readonly_reason": info.get("readonly_reason", ""),
        "repair_action": info.get("repair_action", ""),
        "fallback_path": info.get("fallback_path", ""),
    }


def _resolve_lock_store_diagnostics(diagnostics: dict | None = None,
                                  exception_type: str = "",
                                  exc: Exception | None = None) -> dict:
    info = _lock_store_degraded_state()
    diag = diagnostics or _lock_store_diagnostics(
        exc, reason=info.get("reason", ""),
        exception_type=exception_type or info.get("exception_type", ""))
    fields = _lock_store_diag_payload_fields(diag)
    fields["exception_type"] = (
        exception_type or diag.get("exception_type", "")
        or info.get("exception_type", ""))
    if not fields["fallback_path"]:
        fields["fallback_path"] = info.get("path", "")
    return fields


_LOCK_STORE_DIAG_FIELD_KEYS = (
    "lock_store_path", "lock_store_backend", "readonly_reason",
    "repair_action", "fallback_path")


def _lock_store_diag_payload(fields: dict | None) -> dict:
    info = fields or {}
    return {key: info.get(key, "") for key in _LOCK_STORE_DIAG_FIELD_KEYS}


def lock_store_fail_open_payload(verdict: dict) -> dict:
    return {"fail_open": True, "degraded": True,
            "reason_code": REASON_CODE_LOCK_STORE_READONLY,
            **_lock_store_diag_payload(verdict)}


def _lock_store_readonly_fields(message: str, exception_type: str = "",
                                diagnostics: dict | None = None) -> dict:
    fields = _resolve_lock_store_diagnostics(diagnostics, exception_type)
    exc_type = fields.pop("exception_type", "")
    return {
        "ok": False,
        "allowed": False,
        "degraded": True,
        "reason": DEGRADED_REASON_LOCK_STORE_READONLY,
        "reason_code": REASON_CODE_LOCK_STORE_READONLY,
        "fault_class": FAULT_CLASS_INFRA,
        "exception_type": exc_type,
        "message": f"[DEGRADED][{REASON_CODE_LOCK_STORE_READONLY}] " + message,
        **_lock_store_diag_payload(fields),
    }


def _degraded_lease_state(repo_key: str, head_branch: str,
                          expected_remote_sha: str | None) -> dict:
    try:
        state = _load_state_fallback(repo_key, head_branch) or {}
    except BranchGuardStateError as e:
        _safe_debug(f"branch guard degraded state read failed "
                    f"{repo_key}:{head_branch}: {e.__class__.__name__}: {e}")
        state = {}
    if expected_remote_sha is not None:
        state = dict(state, expected_remote_sha=expected_remote_sha or "")
    return state


def _readonly_degraded_lease(repo_key: str, head_branch: str, key: str,
                             holder: str | None, expected_remote_sha: str | None,
                             message: str = "") -> dict:
    state = _degraded_lease_state(repo_key, head_branch, expected_remote_sha)
    fields = _lock_store_readonly_fields(
        message or ("分支守卫锁库只读，推送被阻断（DEGRADED，跨 worker 互斥退化为本机互斥，"
                    "租约/漂移校验失效）；" + _lock_store_readonly_hint()))
    _audit_guard_blocked(REASON_CODE_LOCK_STORE_READONLY, fields["message"],
                         fields.get("exception_type", ""), stage="acquire",
                         repo_key=repo_key, head_branch=head_branch,
                         extra=fields)
    return {
        "lock_key": key, "holder": holder,
        **fields,
        "expected_remote_sha": state.get("expected_remote_sha", ""),
    }


def _degraded_lock_conflict_lease(repo_key: str, head_branch: str, key: str,
                                  holder: str | None,
                                  expected_remote_sha: str | None) -> dict:
    state = _degraded_lease_state(repo_key, head_branch, expected_remote_sha)
    fields = _resolve_lock_store_diagnostics()
    current, _expires = _peek_holder(key)
    msg = ("分支守卫锁库只读降级期间，本机降级锁库中该分支租约仍被占用，"
           "按租约冲突阻断（不因显式降级开关放行）")
    fallback = fields.get("fallback_path", "")
    if fallback:
        msg += f"；fallback_path={fallback}"
    res = {
        "ok": False,
        "allowed": False,
        "code": ERR_CODE_VERIFICATION_FAILED,
        "reason": "branch_locked",
        "reason_code": REASON_CODE_LEASE_REJECTED,
        "fault_class": FAULT_CLASS_VALIDATION,
        "degraded": True,
        "exception_type": fields.get("exception_type", ""),
        "message": f"[{REASON_CODE_LEASE_REJECTED}] {msg}",
        "lock_key": key,
        "holder": current or holder,
        "expected_remote_sha": state.get("expected_remote_sha", ""),
        **_lock_store_diag_payload(fields),
    }
    _audit_guard_blocked(
        REASON_CODE_LEASE_REJECTED, msg, fields.get("exception_type", ""),
        stage="acquire", repo_key=repo_key, head_branch=head_branch,
        extra=fields)
    return res


def _schema_missing_lease(repo_key: str, head_branch: str, key: str,
                          holder: str | None, exc: Exception) -> dict:
    tables = _missing_schema_tables(exc)
    msg = (f"分支守卫锁表缺失（{'、'.join(tables) or 'distributed_locks / branch_guard_state'}），"
           f"无法获取分支租约，推送已阻断；{_schema_missing_hint(tables)}")
    res = _blocked_guard_result(
        REASON_CODE_SCHEMA_MISSING, "guard_state_unavailable", msg,
        exception_type=exc.__class__.__name__)
    res.update({"lock_key": key, "holder": holder, "missing_tables": tables})
    _audit_guard_blocked(REASON_CODE_SCHEMA_MISSING, str(exc), exc.__class__.__name__,
                         stage="acquire", repo_key=repo_key, head_branch=head_branch,
                         missing_tables=tables)
    return res


def _db_unavailable_lease(repo_key: str, head_branch: str, key: str,
                          holder: str | None, exc: Exception) -> dict:
    res = _blocked_guard_result(
        REASON_CODE_DB_UNAVAILABLE, "guard_state_unavailable",
        _db_unavailable_message() + FAIL_CLOSED_CONCLUSION,
        exception_type=exc.__class__.__name__)
    res.update({"lock_key": key, "holder": holder})
    _audit_guard_blocked(REASON_CODE_DB_UNAVAILABLE, str(exc),
                         exc.__class__.__name__, stage="acquire",
                         repo_key=repo_key, head_branch=head_branch)
    return res


def _acquire_exception_lease(repo_key: str, head_branch: str, key: str,
                             holder: str | None, expected_remote_sha: str | None,
                             exc: Exception) -> dict | None:
    if _is_lock_store_readonly(exc):
        _mark_lock_store_degraded(str(exc), exc.__class__.__name__)
        _safe_debug(f"branch guard lock store readonly {key}: "
                    f"{exc.__class__.__name__}: {exc}")
        return _readonly_degraded_lease(
            repo_key, head_branch, key, holder, expected_remote_sha)
    if _is_missing_schema(exc):
        _guard_stage_failed(
            "acquire", f"branch guard lease acquire schema missing {key}: {exc}")
        return _schema_missing_lease(repo_key, head_branch, key, holder, exc)
    if _is_db_operational_error(exc):
        _guard_stage_failed(
            "acquire", f"branch guard lease acquire db unavailable {key}: {exc}")
        return _db_unavailable_lease(repo_key, head_branch, key, holder, exc)
    return None


def _release_after_blocked_acquire(lock, key: str, holder: str | None) -> None:
    try:
        lock.release_lock(key, holder=holder)
    except Exception:
        _safe_debug("branch guard release after blocked acquire skipped")


def acquire_branch_lease(repo_key: str, head_branch: str,
                         expected_remote_sha: str | None = None,
                         ttl: int = DEFAULT_TTL, task_id: str = "",
                         session_id: str = "") -> dict:
    """获取分支写租约；同 holder 重入视为成功（一次任务内多次 push）。

    ``task_id`` 非空时与进程级 holder 组合作为租约 holder 写入 DB，争用提示可直接
    定位到任务；缺省用进程级 holder（``src.kernel.lock._holder``），兼容手工 push 钩子等
    无任务上下文场景。
    返回 ``{"ok": bool, "lock_key", "holder", "reason", "message", ...}``。

    Issue #2706（守卫文档契约）：lock 模块缺失/初始化异常 → fail-open：打可
    定位 WARNING 后按「无租约」放行（``ok=True, degraded=True,
    reason=guard_lock_unavailable``）——push 通道不得被守卫自身依赖缺陷阻断；
    真实租约争用（branch_locked）与业务 verdict 不受降级影响。
    """
    if not repo_key or not head_branch:
        return {"ok": False, "reason": "invalid_target",
                "message": "分支租约参数缺失（repo_key/head_branch）"}
    _lock = _lock_module()
    key = lease_key(repo_key, head_branch)
    if _lock is None:
        # Issue #2706：lock 模块不可用属守卫自身异常——fail-open 按无租约放行
        # （ok=True + degraded），不得让 ImportError 阻断 push 交付通道；
        # 状态表读取自身已 fail-open，能读则尽量保留漂移校验。
        state = load_lease_state(repo_key, head_branch)
        if expected_remote_sha is not None:
            state = record_remote_sha(repo_key, head_branch, expected_remote_sha)
        return {"ok": True, "degraded": True, "lock_key": key, "holder": None,
                "reason": "guard_lock_unavailable",
                "message": ("分支租约模块不可用，已按无租约放行（fail-open）；"
                            "分支互斥/漂移校验降级失效，请尽快重装/升级 worker 包"),
                "expected_remote_sha": state.get("expected_remote_sha", "")}
    holder = _lease_holder(task_id, session_id)
    # 新获取或同 holder 重入（renew）均视为成功；仅在两者都失败时判定他人持有。
    # Issue #4218/#5986：PortNotBound（kernel port 未绑定 = cannot-verify）先尝试在钩子
    # 进程内补齐装配并重试一次。
    # Issue #6075：仍不可用则归入「依赖未装配」，返回 ``guard_unverified`` 交由调用方
    # 做只读降级校验（任务租约有效 + 快进后代），通过才放行，不通过仍 fail-closed。
    # 真实租约冲突仍返回 branch_locked。
    try:
        acquired = (_lock.acquire_lock(key, ttl=ttl, holder=holder)
                    or _lock.renew_lock(key, ttl=ttl, holder=holder))
    except Exception as e:
        mapped = _acquire_exception_lease(repo_key, head_branch, key, holder,
                                          expected_remote_sha, e)
        if mapped is not None:
            return mapped
        port_name = _unverified_port_name(e)
        if not port_name:
            raise
        _safe_debug(f"branch guard cannot verify (port unbound) {key}: "
                    f"port={port_name} {e.__class__.__name__}: {e}")
        if not _ensure_guard_ports_bound():
            return _unverified_lease(repo_key, head_branch, key, port_name)
        try:
            holder = _lease_holder(task_id, session_id)
            acquired = (_lock.acquire_lock(key, ttl=ttl, holder=holder)
                        or _lock.renew_lock(key, ttl=ttl, holder=holder))
        except Exception as e2:
            mapped = _acquire_exception_lease(repo_key, head_branch, key, holder,
                                              expected_remote_sha, e2)
            if mapped is not None:
                return mapped
            retry_port = _unverified_port_name(e2)
            if not retry_port:
                raise
            port_name = retry_port
            _safe_debug(f"branch guard cannot verify after port bind {key}: "
                        f"port={port_name} {e2.__class__.__name__}: {e2}")
            return _unverified_lease(repo_key, head_branch, key, port_name)
    if not acquired:
        if _lock_store_degraded():
            return _degraded_lock_conflict_lease(
                repo_key, head_branch, key, holder, expected_remote_sha)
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
    lock_degraded = _lock_store_degraded()
    if lock_degraded:
        _release_after_blocked_acquire(_lock, key, holder)
        res = _blocked_guard_result(
            REASON_CODE_LOCK_STORE_READONLY, DEGRADED_REASON_LOCK_STORE_READONLY,
            "主锁库只读，已切 worker 本地可写降级库；推送被阻断（DEGRADED，"
            "跨 worker 互斥退化为本机互斥，不自动升回主库）。" + _lock_store_readonly_hint(),
            degraded=True, exception_type=_lock_store_degraded_state().get(
                "exception_type", ""))
        fields = _lock_store_readonly_fields(res["message"],
                                             res.get("exception_type", ""))
        res.update(fields)
        res.update({"lock_key": key, "holder": holder or _lock._holder,
                    "expected_remote_sha": expected_remote_sha or ""})
        _audit_guard_blocked(REASON_CODE_LOCK_STORE_READONLY, res["message"],
                             res.get("exception_type", ""), stage="acquire",
                             repo_key=repo_key, head_branch=head_branch,
                             extra=res)
        return res
    try:
        state = load_lease_state(repo_key, head_branch)
        if expected_remote_sha is not None:
            state = record_remote_sha(repo_key, head_branch, expected_remote_sha)
    except BranchGuardStateError as e:
        _release_after_blocked_acquire(_lock, key, holder)
        _msg = "分支守卫状态/锁库不可用，无法完成租约/漂移校验，推送已阻断"
        _tables = []
        if e.reason_code == REASON_CODE_SCHEMA_MISSING:
            _tables = _missing_schema_tables(e)
            _msg += f"；{_schema_missing_hint(_tables)}"
        elif e.reason_code == REASON_CODE_DB_UNAVAILABLE:
            _msg = _db_unavailable_message() + FAIL_CLOSED_CONCLUSION
        res = _blocked_guard_result(
            e.reason_code, "guard_state_unavailable", _msg,
            exception_type=e.exception_type, degraded=bool(
                e.reason_code == REASON_CODE_LOCK_STORE_READONLY))
        res.update({"lock_key": key, "holder": holder or _lock._holder,
                    "port": _unverified_port_name(e)})
        if _tables:
            res["missing_tables"] = _tables
        if e.reason_code == REASON_CODE_LOCK_STORE_READONLY:
            res.update(_lock_store_readonly_fields(
                res["message"], e.exception_type))
        _audit_guard_blocked(e.reason_code, str(e), e.exception_type, stage="acquire",
                             repo_key=repo_key, head_branch=head_branch,
                             missing_tables=_tables or None, extra=res)
        return res
    return {"ok": True, "lock_key": key, "holder": holder or _lock._holder,
            "expected_remote_sha": state.get("expected_remote_sha", "")}


def release_branch_lease(repo_key: str, head_branch: str, task_id: str = "",
                         session_id: str = "") -> None:
    """释放分支写租约（Issue #2706：lock 缺失时降级告警后静默返回）。

    release 无可恢复动作（租约 TTL 1800s 自然过期兜底），缺模块只打 WARNING，
    不向上抛——否则 ``_hook_main`` 的 finally 会把真实拦截的 return 1 顶掉
    （#2028 教训）。
    """
    _lock = _lock_module()  # Issue #3414: canonical src.kernel.lock via fail-open convergence point
    if _lock is None:
        return
    try:
        _lock.release_lock(lease_key(repo_key, head_branch),
                           holder=_lease_holder(task_id, session_id))
    except Exception as e:
        if _unverified_port_name(e):
            _safe_debug(f"branch guard release skipped (port unbound) {repo_key}:{head_branch}: "
                        f"{e.__class__.__name__}: {e}")
            return
        if _is_lock_store_readonly(e):
            _mark_lock_store_degraded(str(e), e.__class__.__name__)
            _safe_debug(f"branch guard release skipped (lock store readonly) "
                        f"{repo_key}:{head_branch}: {e.__class__.__name__}: {e}")
            return
        raise


@contextmanager
def branch_lease(repo_key: str, head_branch: str, expected_remote_sha: str | None = None,
                 ttl: int = DEFAULT_TTL, task_id: str = "", session_id: str = ""):
    """持有分支租约的上下文管理器：进入获取、退出释放（未获取不释放）。

    worker 端 ``_submit_linked_repo_prs`` 与 direct 端 ``_submit_direct_linked_prs``
    共用，避免两侧租约生命周期逻辑重复漂移。
    """
    lease = acquire_branch_lease(repo_key, head_branch,
                                 expected_remote_sha=expected_remote_sha,
                                ttl=ttl, task_id=task_id, session_id=session_id)
    if lease.get("reason_code") == REASON_CODE_LOCK_STORE_READONLY \
            and not lease.get("allowed"):
        lease = _apply_lock_store_readonly_decision(lease, repo_key, head_branch)
    try:
        yield lease
    finally:
        if lease.get("ok") and not lease.get("fail_open"):
            release_branch_lease(repo_key, head_branch, task_id=task_id,
                                 session_id=session_id)



SHA_PRECHECK_ENV = "GRAPE_BRANCH_GUARD_SHA_PRECHECK"
SHA_UNAVAILABLE_WINDOW_SECONDS = 60.0
_SHA_UNAVAILABLE_DEDUPER = None
_SHA_UNAVAILABLE_DEDUPER_LOCK = threading.Lock()


def _sha_precheck_enabled() -> bool:
    """可达性预检回滚开关：``GRAPE_BRANCH_GUARD_SHA_PRECHECK=off`` 恢复旧行为。"""
    return (os.environ.get(SHA_PRECHECK_ENV) or "").strip().lower() != "off"


def _sha_unavailable_deduper():
    global _SHA_UNAVAILABLE_DEDUPER
    if _SHA_UNAVAILABLE_DEDUPER is None:
        with _SHA_UNAVAILABLE_DEDUPER_LOCK:
            if _SHA_UNAVAILABLE_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                _SHA_UNAVAILABLE_DEDUPER = WindowDeduper(
                    SHA_UNAVAILABLE_WINDOW_SECONDS, max_keys=4096)
    return _SHA_UNAVAILABLE_DEDUPER


def _worktree_available(repo_dir: str) -> bool:
    if not repo_dir or not os.path.isdir(repo_dir):
        return False
    if not os.access(repo_dir, os.R_OK | os.X_OK):
        return False
    if os.path.exists(os.path.join(repo_dir, ".git")):
        return True
    return (os.path.isfile(os.path.join(repo_dir, "HEAD"))
            and os.path.isdir(os.path.join(repo_dir, "objects")))


def _fetch_missing_commit(sha: str, repo_dir: str, target: str = "",
                          token: str = "", repo_key: str = "") -> bool:
    """对象缺失时按目标 ref/sha 依次向 origin fetch，任一命中即止。"""
    from src.domains.runtime.engine.repogit import _run_git
    candidates: list[str] = []
    _target = str(target or "").strip()
    if _target:
        if _target.startswith("refs/"):
            candidates.append(_target)
        elif (len(_target) == 40
              and all(c in "0123456789abcdef" for c in _target.lower())):
            candidates.append(_target)
        else:
            candidates.append(f"refs/heads/{_target}")
    if str(sha) not in candidates:
        candidates.append(str(sha))
    for ref in candidates:
        try:
            r = _run_git(["-C", repo_dir, "fetch", "--no-tags", "origin", ref],
                         timeout=60, token=token, repo_key=repo_key)
        except Exception as e:
            _safe_debug(f"branch guard fetch missing sha failed "
                        f"{str(sha)[:12]} ref={ref}: {e}")
            continue
        if r is None or r.returncode != 0:
            continue
        if _object_present(str(sha), repo_dir):
            return True
    return False


def _warn_sha_unavailable(repo: str, missing: list, target: str,
                          ancestor: str, descendant: str, repo_dir: str) -> None:
    """输出 ``guard_sha_unavailable`` 三元组告警；同三元组按窗口节流。"""
    key = f"{repo_dir}|{ancestor}|{descendant}"
    decision = _sha_unavailable_deduper().note(key)
    sha_txt = ",".join(str(s) for s in missing) or str(ancestor)
    target_txt = target or "-"
    if not decision.emit_full:
        _safe_debug(
            f"branch guard guard_sha_unavailable suppressed repo={repo} "
            f"sha={sha_txt} target={target_txt} folded={decision.folded}")
        return
    if decision.folded:
        log.warning(
            f"branch guard guard_sha_unavailable summary repo={repo} "
            f"sha={sha_txt} target={target_txt} folded={decision.folded}")
    log.warning(
        f"branch guard guard_sha_unavailable repo={repo} sha={sha_txt} "
        f"target={target_txt} ancestor={str(ancestor)[:12]} "
        f"descendant={str(descendant)[:12]}")


def _ensure_sha_objects_available(ancestor: str, descendant: str, repo_dir: str,
                                  *, repo_key: str = "", target: str = "",
                                  token: str = "") -> bool:
    """对象库缺失时探测 token 并补拉缺失提交；不可用时告警并返回 False。"""
    if not _worktree_available(repo_dir):
        log.warning(
            f"branch guard guard_worktree_unavailable "
            f"repo={repo_key or repo_dir or '-'} path={repo_dir or '-'}")
        return False
    missing = [s for s in (str(ancestor), str(descendant))
               if not _object_present(s, repo_dir)]
    if missing:
        _token = str(token or "")
        if not _token and repo_key:
            try:
                from src.domains.mgmt.public import workflow_probe_token
                _token = workflow_probe_token(repo_key) or ""
            except Exception as _e:
                log.debug(
                    f"branch guard token probe unavailable "
                    f"repo={repo_key}: {type(_e).__name__}: {_e}")
                _token = ""
        _fetch_missing_commit(missing[0], repo_dir, target,
                              token=_token, repo_key=repo_key)
        missing = [s for s in missing if not _object_present(s, repo_dir)]
    if missing:
        _warn_sha_unavailable(repo_key or repo_dir, missing, target,
                              str(ancestor), str(descendant), repo_dir)
        return False
    return True


def _ancestor_relation(ancestor: str, descendant: str, repo_dir: str = "",
                       *, repo_key: str = "", target: str = "",
                       token: str = "") -> bool | None:
    """判定 ``ancestor`` 是否为 ``descendant`` 的祖先（``git merge-base --is-ancestor``）。

    Issue #2314：漂移判定从「sha 等值比较」改为「祖先关系」，必须能区分三种结果，
    且**拿不准就不能放行**：

    - True：祖先关系成立（remote 只是落后于本地 → 合法 fast-forward）；
    - False：两者线性无关（真分叉 → 阻断）；
    - None：无法判定（无 ``repo_dir``、对象不在本地对象库、git 异常/超时）→ 调用方
      按 fail-closed 处理，等价于旧行为「不一致即阻断」，不放大风险。
    """
    if not ancestor or not descendant:
        return None
    if _sha_precheck_enabled():
        if not _ensure_sha_objects_available(
                ancestor, descendant, repo_dir, repo_key=repo_key,
                target=target, token=token):
            return None
    elif not repo_dir:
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


def _contract_scan_root() -> str:
    path = os.path.abspath(__file__)
    for _ in range(5):
        path = os.path.dirname(path)
    return path


def _contract_scan_files() -> list[str]:
    src_root = os.path.join(_contract_scan_root(), "src")
    if not os.path.isdir(src_root):
        return [os.path.abspath(__file__)]
    files: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(src_root):
        for name in filenames:
            if not name.endswith(".py"):
                continue
            fp = os.path.join(dirpath, name)
            try:
                with open(fp, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError as _e:
                log.debug(f"branch guard contract scan skip {fp}: {_e}")
                continue
            if "_ancestor_relation" in text:
                files.append(fp)
    return sorted(files) or [os.path.abspath(__file__)]


def ancestor_relation_contract_violations(source: str | None = None) -> list[str]:
    import ast as _ast
    import inspect
    violations: list[str] = []
    try:
        sig = inspect.signature(_ancestor_relation)
        sig.bind("ancestor", "descendant", "", repo_key="", target="", token="")
    except TypeError as e:
        violations.append(f"definition: {e}")
        return violations
    sources: list[tuple[str, str]] = []
    if source is not None:
        sources.append(("source", source))
    else:
        for fp in _contract_scan_files():
            try:
                with open(fp, encoding="utf-8") as fh:
                    sources.append((fp, fh.read()))
            except OSError as e:
                violations.append(f"{fp}: {e.__class__.__name__}: {e}")
    if not sources:
        return violations + ["source: no files scanned"]
    for label, text in sources:
        try:
            tree = _ast.parse(text)
        except SyntaxError as e:
            violations.append(f"{label}: {e}")
            continue
        for node in _ast.walk(tree):
            if not isinstance(node, _ast.Call):
                continue
            if not (isinstance(node.func, _ast.Name)
                    and node.func.id == "_ancestor_relation"):
                continue
            if any(isinstance(a, _ast.Starred) for a in node.args):
                continue
            if any(k.arg is None for k in node.keywords):
                continue
            try:
                sig.bind(*([None] * len(node.args)),
                         **{k.arg: None for k in node.keywords})
            except TypeError as e:
                violations.append(f"{label}:{node.lineno}: {e}")
    return violations


def assert_ancestor_relation_contract() -> None:
    violations = ancestor_relation_contract_violations()
    if violations:
        raise RuntimeError(
            "branch guard ancestor contract mismatch: " + "; ".join(violations))


def _object_present(sha: str, repo_dir: str) -> bool:
    """``sha`` 是否已在本地对象库（祖先关系判定的前提，缺失即不可判定）。"""
    if not sha or not repo_dir:
        return False
    try:
        from src.domains.runtime.engine.repogit import _run_git
        r = _run_git(["-C", repo_dir, "rev-parse", "--verify", "--quiet",
                      f"{sha}^{{commit}}"], timeout=15)
    except Exception as e:  # noqa: BLE001 - 查询失败按不可判定处理
        log.warning(f"branch guard object probe failed {str(sha)[:12]}: {e}")
        return False
    return r is not None and r.returncode == 0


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


def _check_state_unavailable(exc: BranchGuardStateError, repo_key: str,
                             head_branch: str) -> dict:
    tables = (_missing_schema_tables(exc)
              if exc.reason_code == REASON_CODE_SCHEMA_MISSING else [])
    msg = (f"分支守卫状态/锁库不可用（{repo_key}:{head_branch}），"
           "无法完成租约/漂移校验，推送已阻断")
    if tables or exc.reason_code == REASON_CODE_SCHEMA_MISSING:
        msg += f"；{_schema_missing_hint(tables)}"
    elif exc.reason_code == REASON_CODE_DB_UNAVAILABLE:
        msg = _db_unavailable_message() + FAIL_CLOSED_CONCLUSION
    elif exc.reason_code == REASON_CODE_DEPENDENCY_TIMEOUT:
        msg = (f"分支守卫 PR 状态查询超时（{repo_key}:{head_branch}，"
               f"reason_code={REASON_CODE_DEPENDENCY_TIMEOUT}），无法完成租约/漂移校验；"
               "可重试推送，或调整查询超时/重试/缓存配置；"
               f"依赖持续不可用时需显式配置 {ALLOW_UNVERIFIED_ENV}=1 放行")
    verdict = _blocked_guard_result(
        exc.reason_code, "guard_state_unavailable",
        msg,
        exception_type=exc.exception_type,
        degraded=bool(exc.reason_code == REASON_CODE_LOCK_STORE_READONLY),
        code=ERR_CODE_VERIFICATION_FAILED,
        fault_class=FAULT_CLASS_INFRA)
    verdict["port"] = _unverified_port_name(exc)
    if tables:
        verdict["missing_tables"] = tables
    if exc.reason_code == REASON_CODE_LOCK_STORE_READONLY:
        verdict.update(_resolve_lock_store_diagnostics(
            exception_type=exc.exception_type))
    return verdict


def _lock_store_state_verdict(exc: BranchGuardStateError, repo_key: str,
                              head_branch: str) -> dict:
    verdict = _check_state_unavailable(exc, repo_key, head_branch)
    if verdict.get("reason_code") == REASON_CODE_LOCK_STORE_READONLY:
        verdict = _apply_lock_store_readonly_decision(
            verdict, repo_key, head_branch)
    return verdict


def _preflight_query_result(future, stage: str, repo_key: str,
                            head_branch: str):
    try:
        return future.result()
    except BranchGuardStateError:
        raise
    except Exception as e:
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard {stage} query failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e


WORKSPACE_MARKER_FILE = ".grape-workspace.json"
REASON_HEAD_REF_MISMATCH = "head_ref_mismatch"
REASON_ANCHOR_REBOUND = "anchor_rebound"

_ISSUE_TOKEN_RE = re.compile(r"(?:^|[/_-])issue-(\d+)(?=$|[/_-])", re.IGNORECASE)


def branch_issue_number(branch: str) -> str:
    match = _ISSUE_TOKEN_RE.search(str(branch or "").strip())
    return match.group(1) if match else ""


def _branch_belongs_to_issue(branch: str, issue_number) -> bool:
    issue = str(issue_number or "").strip().lstrip("#")
    num = branch_issue_number(branch)
    return bool(issue and num and num == issue)


def _branch_is_other_issue(branch: str, issue_number) -> bool:
    issue = str(issue_number or "").strip().lstrip("#")
    num = branch_issue_number(branch)
    return bool(issue and num and num != issue)


def _read_workspace_marker_doc(repo_dir: str) -> tuple[str, dict]:
    if not repo_dir:
        return "absent", {}
    path = os.path.join(repo_dir, WORKSPACE_MARKER_FILE)
    if not os.path.isfile(path):
        return "absent", {}
    try:
        with open(path, encoding="utf-8") as f:
            marker = json.load(f)
    except Exception as e:
        log.warning(f"branch guard workspace marker read failed {path}: {e}")
        return "error", {}
    if not isinstance(marker, dict):
        log.warning(f"branch guard workspace marker malformed {path}")
        return "error", {}
    return "ok", marker


def read_workspace_head_ref(repo_dir: str) -> tuple[str, str]:
    status, marker = _read_workspace_marker_doc(repo_dir)
    if status != "ok":
        return status, ""
    return "ok", str(marker.get("pr_head_ref") or "").strip()


MARKER_PR_HEAD_CLEANUP_KEY = "marker_pr_head_cleanup"


def _marker_lock_base(repo_dir: str, repo_key: str = "") -> str:
    if repo_key:
        try:
            from src.domains.runtime.engine.repogit import repo_base_dir
            base = repo_base_dir(repo_key)
            if base:
                return base
        except Exception as e:
            log.debug(f"branch guard marker lock base resolve failed {repo_key}: {e}")
    return repo_dir


def _clear_marker_pr_head(repo_dir: str, head_branch: str = "",
                          repo_key: str = "") -> bool:
    if not repo_dir:
        return False
    try:
        from src.domains.runtime.engine.repogit import (
            clear_workspace_pr_head_marker)
    except Exception as e:
        log.warning(f"branch guard workspace marker helpers unavailable: {e}")
        return False
    return clear_workspace_pr_head_marker(
        repo_dir, head_branch, lock_base=_marker_lock_base(repo_dir, repo_key))


def apply_marker_pr_head_cleanup(verdict: dict, repo_dir: str,
                                 repo_key: str = "") -> bool:
    head_ref = str((verdict or {}).get(MARKER_PR_HEAD_CLEANUP_KEY) or "")
    if not head_ref or not repo_dir:
        return False
    return _clear_marker_pr_head(repo_dir, head_ref, repo_key=repo_key)


def _marker_pr_terminal_verdict(head_ref: str, repo_key: str,
                                token: str = "",
                                terminal_cache: dict | None = None) -> dict:
    cache = terminal_cache if isinstance(terminal_cache, dict) else None
    if cache is not None and head_ref in cache:
        cached = cache[head_ref]
        return dict(cached) if cached else {}
    try:
        pr = fetch_pr_state(repo_key, head_ref, token=token)
    except BranchGuardStateError:
        result = {"checked": True, "ok": False, "reason": "pr_state_unavailable",
                  "head_ref": head_ref,
                  "message": "无法确认 PR 目标分支当前状态，已阻断推送（fail-closed）"}
        if cache is not None:
            cache[head_ref] = dict(result)
        return result
    if not pr:
        result = {"checked": False, "ok": True, "reason": "no_open_pr",
                  "head_ref": head_ref}
        if cache is not None:
            cache[head_ref] = dict(result)
        return result
    pr_state = str(pr.get("state") or "").lower()
    if pr_state in ("merged", "closed"):
        result = {"checked": True, "ok": True, "reason": "pr_terminal",
                  "head_ref": head_ref, "pr_state": pr_state,
                  MARKER_PR_HEAD_CLEANUP_KEY: head_ref}
        if cache is not None:
            cache[head_ref] = dict(result)
        return result
    if cache is not None:
        cache[head_ref] = {}
    return {}


def fetch_pr_state_by_number(repo_key: str, pr_number, token: str = "") -> dict:
    from src.domains.runtime.engine.repogit import resolve_pr_state_from_api
    state = resolve_pr_state_from_api(repo_key, pr_number, token=token,
                                      attempts=3, use_cli=not bool(token))
    error_class = str(state.get("error_class") or "")
    return {
        "found": bool(state.get("found")),
        "rejected": error_class in ("missing", "rejected", "invalid"),
        "state": str(state.get("state") or ""),
        "number": int(state.get("number") or 0),
        "head_ref": str(state.get("head_ref") or ""),
        "base_ref": str(state.get("base_ref") or ""),
        "error_class": error_class,
        "reason": str(state.get("reason") or ""),
    }


def validate_workspace_anchor(marker: dict, pushed: str, *, repo_key: str = "",
                              token: str = "") -> dict:
    head_ref = str(marker.get("pr_head_ref") or "").strip()
    issue = str(marker.get("issue_number") or "").strip().lstrip("#")
    if not head_ref or not issue:
        return {"ok": False, "reason": "anchor_unverifiable"}
    if not _branch_belongs_to_issue(pushed, issue):
        return {"ok": False, "reason": "pushed_branch_other_issue"}
    if _branch_is_other_issue(head_ref, issue):
        return {"ok": True, "anchor_reason": "anchor_head_other_issue",
                "detached_head_ref": head_ref}
    pr_num = str(marker.get("pr_number") or "").strip().lstrip("#")
    if not repo_key:
        return {"ok": False, "reason": "anchor_unverified"}
    if not pr_num.isdigit() or int(pr_num) <= 0:
        return {"ok": True, "anchor_reason": "anchor_pr_missing",
                "detached_head_ref": head_ref}
    try:
        pr_state = fetch_pr_state_by_number(repo_key, pr_num, token=token)
    except Exception as e:
        log.warning(f"branch guard anchor PR query failed {repo_key}#{pr_num}: {e}")
        return {"ok": False, "reason": "anchor_query_failed"}
    if not pr_state.get("found"):
        error_class = str(pr_state.get("error_class") or "")
        if error_class in ("missing", "invalid", "transient", "rejected") \
                or pr_state.get("rejected"):
            log.warning(f"branch guard anchor PR state unavailable "
                        f"{repo_key}#{pr_num} error_class={error_class or '-'} "
                        f"(keep anchor)")
        return {"ok": False, "reason": "anchor_pr_unverified"}
    state = str(pr_state.get("state") or "").strip().lower()
    if state == "merged":
        return {"ok": True, "anchor_reason": "anchor_pr_merged",
                "detached_head_ref": head_ref}
    if state == "closed":
        return {"ok": True, "anchor_reason": "anchor_pr_closed",
                "detached_head_ref": head_ref}
    live_head = str(pr_state.get("head_ref") or "").strip()
    if live_head and _branch_is_other_issue(live_head, issue):
        return {"ok": True, "anchor_reason": "anchor_head_other_issue",
                "detached_head_ref": head_ref}
    if live_head and live_head != head_ref:
        return {"ok": True, "anchor_reason": "anchor_head_moved",
                "detached_head_ref": head_ref}
    return {"ok": False, "reason": "anchor_open_owned"}


def _apply_workspace_anchor_marker(repo_dir: str, marker: dict, *, branch: str,
                                    pr_number: str, pr_head_sha: str) -> dict:
    """Rewrite the workspace marker with the anchor fields.

    Reads the original file first so a failed lease sync can roll it back.
    Returns the marker path, normalized anchor fields, original text and a
    failure reason ("" on success).
    """
    path = os.path.join(repo_dir, WORKSPACE_MARKER_FILE)
    result = {"path": path, "original": "", "reason": ""}
    try:
        with open(path, encoding="utf-8") as f:
            result["original"] = f.read()
    except Exception as e:
        log.warning(f"branch guard workspace anchor read failed {path}: {e}")
        result["reason"] = "marker_unreadable"
        return result
    marker["branch"] = branch
    marker["pr_number"] = pr_number
    marker["pr_head_ref"] = branch
    marker["pr_head_sha"] = pr_head_sha
    marker["pr_head_available"] = bool(pr_head_sha)
    marker.pop("pr_head_head_check", None)
    marker.pop("pr_head_hint", None)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(marker, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log.warning(f"branch guard workspace anchor write failed {path}: {e}")
        result["reason"] = "marker_write_failed"
    return result


def _sync_anchor_lease(repo_key: str, branch: str, *, pr_number: str,
                       base_branch: str = "", marker: dict | None = None,
                       expected_remote_sha: str | None = None,
                       path: str = "", original: str = "") -> bool:
    """Sync the anchor lease state; roll the marker file back on failure."""
    fields = {"pr_number": int(pr_number) if pr_number.isdigit() else 0}
    _bb = str(base_branch or (marker or {}).get("baseline") or "").strip()
    if _bb:
        fields["base_branch"] = _bb
    if expected_remote_sha is not None:
        fields["expected_remote_sha"] = str(expected_remote_sha or "")
    try:
        save_lease_state(repo_key, branch, **fields)
        return True
    except Exception as e:
        log.warning(f"branch guard anchor lease sync failed "
                    f"{repo_key}:{branch}: {e}")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)
        except Exception as re:
            log.warning(f"branch guard workspace anchor rollback failed "
                        f"{path}: {re}")
        return False


def register_workspace_anchor(repo_dir: str, branch: str, *, pr_number="",
                              pr_head_sha: str = "", base_branch: str = "",
                              expected_remote_sha: str | None = None,
                              repo_key: str = "") -> dict:
    out = {"ok": False, "head_ref": "", "pr_number": "",
           "lease_synced": False, "reason": ""}
    _branch = str(branch or "").strip()
    if _branch.startswith("refs/heads/"):
        _branch = _branch[len("refs/heads/"):].strip()
    if not repo_dir or not _branch:
        out["reason"] = "invalid_target"
        return out
    status, marker = _read_workspace_marker_doc(repo_dir)
    if status != "ok":
        out["reason"] = "marker_unreadable" if status == "error" else "marker_absent"
        return out
    from src.kernel.pr_scope import normalize_pr_number
    _pr = normalize_pr_number(pr_number)
    written = _apply_workspace_anchor_marker(
        repo_dir, marker, branch=_branch, pr_number=_pr,
        pr_head_sha=str(pr_head_sha or "").strip())
    if written["reason"]:
        out["reason"] = written["reason"]
        return out
    if repo_key and not _sync_anchor_lease(
            repo_key, _branch, pr_number=_pr, base_branch=base_branch,
            marker=marker, expected_remote_sha=expected_remote_sha,
            path=written["path"], original=written["original"]):
        out["reason"] = "lease_sync_failed"
        return out
    out["ok"] = True
    out["head_ref"] = _branch
    out["pr_number"] = _pr
    out["lease_synced"] = bool(repo_key)
    return out


def _head_ref_mismatch_message(local_branch: str, head_ref: str) -> str:
    return (f"[{ERR_CODE_HEAD_REF_MISMATCH}] 本地分支 {local_branch} 与 PR 目标分支 "
            f"{head_ref} 不一致，继续推送会在远端新建游离分支；请改用 "
            f"`git push origin HEAD:refs/heads/{head_ref}` 重定向到目标分支"
            f"（或先 checkout 到 {head_ref} 再推送）")


def _audit_anchor_change(action: str, *, repo_key: str = "", issue: str = "",
                         old_head_ref: str = "", new_head_ref: str = "",
                         reason: str = "", lease_synced: bool | None = None,
                         **extra) -> None:
    """Record workspace anchor rebind/unbind with its own audit event."""
    detail = {
        "event": BRANCH_GUARD_ANCHOR_CHANGE_AUDIT_EVENT,
        "source": "pre_push_branch_guard",
        "repo_key": repo_key or _current_guard_repo,
        "head_branch": new_head_ref or old_head_ref or _current_guard_branch,
        "issue": str(issue or ""),
        "anchor_action": action,
        "old_head_ref": str(old_head_ref or ""),
        "new_head_ref": str(new_head_ref or ""),
        "reason": str(reason or ""),
    }
    if lease_synced is not None:
        detail["lease_synced"] = bool(lease_synced)
    for key, value in extra.items():
        if value not in (None, ""):
            detail[key] = value
    _audit_anchor_change_event(detail)


def _rebind_workspace_anchor(repo_dir: str, pushed: str, marker: dict,
                             verdict: dict, *, repo_key: str = "",
                             remote_sha: str = "") -> dict:
    registered = register_workspace_anchor(
        repo_dir, pushed, pr_number="", pr_head_sha="", base_branch="",
        expected_remote_sha=(remote_sha or None), repo_key=repo_key)
    if not registered.get("ok"):
        return registered
    old_head_ref = str(marker.get("pr_head_ref") or "")
    anchor_reason = str(verdict.get("anchor_reason") or "")
    log.info(f"branch guard anchor rebound {repo_dir}: "
             f"{marker.get('pr_head_ref') or '-'} -> {pushed} "
             f"reason={verdict.get('anchor_reason') or '-'} "
             f"lease_synced={bool(registered.get('lease_synced'))}")
    _audit_anchor_change(
        "rebind", repo_key=repo_key,
        issue=str(marker.get("issue_number") or ""),
        old_head_ref=old_head_ref, new_head_ref=str(pushed or ""),
        reason=anchor_reason,
        lease_synced=bool(registered.get("lease_synced")))
    return registered


def check_pushed_head_ref(pushed: str, repo_dir: str, repo_key: str = "",
                          token: str = "", *,
                          remote_sha: str = "",
                          terminal_cache: dict | None = None) -> dict:
    status, marker = _read_workspace_marker_doc(repo_dir)
    if status == "absent":
        return {"checked": False, "ok": True, "reason": "no_marker", "head_ref": ""}
    if status == "error":
        return {"checked": True, "ok": False, "reason": "marker_unreadable",
                "head_ref": "",
                "message": "无法读取工作区标记以确定 PR 目标分支，已阻断推送（fail-closed）"}
    head_ref = str(marker.get("pr_head_ref") or "").strip()
    if not head_ref:
        return {"checked": False, "ok": True, "reason": "no_pr", "head_ref": ""}
    if (pushed or "").strip() == head_ref:
        return {"checked": True, "ok": True, "reason": "ok", "head_ref": head_ref}
    verdict = validate_workspace_anchor(marker, pushed, repo_key=repo_key,
                                        token=token)
    if verdict.get("ok"):
        registered = _rebind_workspace_anchor(repo_dir, pushed, marker, verdict,
                                              repo_key=repo_key,
                                              remote_sha=remote_sha)
        if registered.get("ok"):
            return {"checked": True, "ok": True, "reason": REASON_ANCHOR_REBOUND,
                    "head_ref": pushed, "previous_head_ref": head_ref,
                    "anchor_reason": verdict.get("anchor_reason") or "",
                    "lease_synced": bool(registered.get("lease_synced"))}
        log.warning(f"branch guard anchor rebind failed {repo_dir}: "
                    f"reason={registered.get('reason') or '-'}")
    elif verdict.get("reason") == "anchor_unverifiable" and repo_key:
        terminal = _marker_pr_terminal_verdict(head_ref, repo_key,
                                               token=token,
                                               terminal_cache=terminal_cache)
        if terminal:
            return terminal
    return {"checked": True, "ok": False, "reason": REASON_HEAD_REF_MISMATCH,
            "head_ref": head_ref,
            "message": _head_ref_mismatch_message(pushed, head_ref)}


def parse_receive_pack_refs(header: bytes) -> list[str]:
    refs: list[str] = []
    i = 0
    n = len(header or b"")
    while i + 4 <= n:
        try:
            size = int((header[i:i + 4]).decode("ascii"), 16)
        except (ValueError, UnicodeDecodeError):
            break
        if size == 0:
            break
        if size < 4 or i + size > n:
            break
        payload = header[i + 4:i + size]
        i += size
        text = payload.rstrip(b"\n").split(b"\x00", 1)[0]
        parts = text.split()
        if len(parts) >= 3:
            refs.append(parts[2].decode("utf-8", "replace"))
    return refs


def check_receive_pack_refs(ref_names: list[str], repo_dir: str,
                            repo_key: str = "", token: str = "", *,
                            terminal_cache: dict | None = None) -> dict:
    status, marker = _read_workspace_marker_doc(repo_dir)
    if status == "absent":
        return {"checked": False, "ok": True, "head_ref": ""}
    if status == "error":
        return {"checked": True, "ok": False, "reason": "marker_unreadable", "head_ref": "",
                "message": "无法读取工作区标记以确定 PR 目标分支，已阻断推送（fail-closed）"}
    head_ref = str(marker.get("pr_head_ref") or "").strip()
    if not head_ref:
        return {"checked": False, "ok": True, "head_ref": ""}
    _cache = terminal_cache if isinstance(terminal_cache, dict) else {}
    _cleanup_head_ref = ""
    rebound_from = ""
    pending_rebind = None
    for ref in ref_names or []:
        if not ref.startswith("refs/heads/"):
            continue
        pushed = ref[len("refs/heads/"):]
        if pushed == head_ref:
            continue
        if pending_rebind and pending_rebind[0] != pushed:
            return {"checked": True, "ok": False, "reason": REASON_HEAD_REF_MISMATCH,
                    "head_ref": head_ref, "pushed": pushed,
                    "message": _head_ref_mismatch_message(pushed, head_ref)}
        verdict = validate_workspace_anchor(marker, pushed, repo_key=repo_key,
                                            token=token)
        if verdict.get("ok"):
            if not pending_rebind:
                pending_rebind = (pushed, verdict)
            continue
        if verdict.get("reason") == "anchor_unverifiable" and repo_key:
            terminal = _marker_pr_terminal_verdict(head_ref, repo_key,
                                                   token=token,
                                                   terminal_cache=_cache)
            if terminal:
                if terminal.get("ok"):
                    _cleanup_head_ref = str(
                        terminal.get(MARKER_PR_HEAD_CLEANUP_KEY) or head_ref)
                    continue
                return terminal
        return {"checked": True, "ok": False, "reason": REASON_HEAD_REF_MISMATCH,
                "head_ref": head_ref, "pushed": pushed,
                "message": _head_ref_mismatch_message(pushed, head_ref)}
    if pending_rebind:
        pushed, verdict = pending_rebind
        registered = _rebind_workspace_anchor(repo_dir, pushed, marker, verdict,
                                              repo_key=repo_key)
        if not registered.get("ok"):
            log.warning(f"branch guard anchor rebind failed {repo_dir}: "
                        f"reason={registered.get('reason') or '-'}")
            return {"checked": True, "ok": False, "reason": REASON_HEAD_REF_MISMATCH,
                    "head_ref": head_ref, "pushed": pushed,
                    "message": _head_ref_mismatch_message(pushed, head_ref)}
        rebound_from = head_ref
        head_ref = pushed
    result = {"checked": True, "ok": True, "head_ref": head_ref}
    if _cleanup_head_ref:
        result[MARKER_PR_HEAD_CLEANUP_KEY] = _cleanup_head_ref
    if rebound_from:
        result["reason"] = REASON_ANCHOR_REBOUND
        result["previous_head_ref"] = rebound_from
    return result


def check_push_allowed(repo_key: str, head_branch: str, *, remote_sha: str = "",
                       expected_remote_sha: str | None = None, pr_state: str = "",
                       pr_number: int = 0, base_branch: str = "",
                       local_sha: str = "", repo_dir: str = "",
                       token: str = "") -> dict:
    state = pr_state or ""
    if state == "merged":
        msg = (f"PR #{pr_number or '?'} 已合并，继续向 {head_branch} push 的修复不会进入基线；"
               f"请从 {base_branch or '目标基线'} 新建分支并开新 PR")
        return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
                "reason": "pr_merged", "message": msg,
                "reason_code": REASON_CODE_PR_MERGED,
                "fault_class": FAULT_CLASS_VALIDATION,
                "pr_number": pr_number, "base_branch": base_branch,
                MARKER_PR_HEAD_CLEANUP_KEY: head_branch}
    if state == "closed":
        msg = (f"PR #{pr_number or '?'} 已关闭，继续向 {head_branch} push 不会进入基线；"
               f"请从 {base_branch or '目标基线'} 新建分支并开新 PR")
        return {"allowed": False, "code": ERR_CODE_VERIFICATION_FAILED,
                "reason": "pr_closed", "message": msg,
                "reason_code": REASON_CODE_PR_CLOSED,
                "fault_class": FAULT_CLASS_VALIDATION,
                "pr_number": pr_number, "base_branch": base_branch,
                MARKER_PR_HEAD_CLEANUP_KEY: head_branch}
    state_row = {}
    expected = expected_remote_sha
    if expected is None:
        try:
            state_row = load_lease_state(repo_key, head_branch)
        except BranchGuardStateError as e:
            return _lock_store_state_verdict(e, repo_key, head_branch)
        expected = state_row.get("expected_remote_sha", "")
    if not expected or not remote_sha or expected == remote_sha:
        return {"allowed": True, "reason": "ok", "message": ""}

    if local_sha:
        forward = _ancestor_relation(remote_sha, local_sha, repo_dir,
                                     repo_key=repo_key, target=head_branch,
                                     token=token)
        basis = "remote_is_ancestor_of_local"
    else:
        forward = _ancestor_relation(expected, remote_sha, repo_dir,
                                     repo_key=repo_key, target=head_branch,
                                     token=token)
        basis = "expected_is_ancestor_of_remote"
    if forward is True:
        msg = (f"远端 {head_branch} 仅在合法 fast-forward 上前进：租约期望 "
               f"{str(expected)[:12]} → 当前 {str(remote_sha)[:12]}，"
               f"按 fast-forward 放行并前移租约期望")
        return {"allowed": True, "reason": "fast_forward", "message": msg,
                "expected_remote_sha": expected, "remote_sha": remote_sha,
                "refresh_expected": remote_sha, "ancestor_basis": basis}

    if not state_row:
        try:
            state_row = load_lease_state(repo_key, head_branch)
        except BranchGuardStateError as e:
            return _lock_store_state_verdict(e, repo_key, head_branch)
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


# ===================== Issue #7120：push 前派发快照基线校验 =====================
#
# 背景：同一 Issue 的多个编码会话共享 `feat/issue-<n>`；若某个会话基于别的/更旧的
# 基线提交后推送，会把分叉结果覆盖到远端。派发卡片已固化目标 base sha 快照
# （#5514，任务 env `GRAPE_TARGET_BASE_SHA`），push 前据此校验交付分支是否仍包含
# 该快照即可拦截分叉覆盖。
# 判定只取快照、不查实时 tip：快照不变时同一提交的祖先关系恒定，不会像实时 tip
# 那样在基线推进后把已通过的校验翻回 False。

SNAPSHOT_ENV = "GRAPE_TARGET_BASE_SHA"
SNAPSHOT_REF_ENV = "GRAPE_TARGET_BASE_REF"
TASK_ISSUE_ENV = "ISSUE_NUMBER"
REASON_BASE_FORK = "base_fork"
_DELIVERY_BRANCH_PREFIX = "feat/"


def _snapshot_branch_for_issue(branch: str, issue_number) -> bool:
    """交付分支是否属于当前任务的 Issue（任务 env 的快照只描述本单基线）。

    无 Issue 锚点时不做归属过滤；有锚点时按 ``feat/issue-<n>`` 边界匹配，避免同一
    工作树 shell 推送其它 Issue 分支时被本单快照误判。
    """
    _num = str(issue_number or "").strip().lstrip("#")
    if not _num:
        return True
    _base = f"feat/issue-{_num}"
    _ref = str(branch or "").strip()
    return _ref == _base or _ref.startswith(_base + "-")


def check_target_base_snapshot(repo_key: str, head_branch: str,
                               local_sha: str = "", repo_dir: str = "",
                               snapshot_sha: str = "",
                               snapshot_ref: str = "",
                               issue_number: str = "") -> dict:
    """以派发快照校验交付分支基线，防分叉覆盖（Issue #7120）。

    交付分支必须包含快照提交（``merge-base --is-ancestor snapshot local``）：
    包含则说明它基于快照或其后的基线，放行；不包含则说明它基于别的/更旧的基线，
    继续推送会覆盖分叉结果，阻断并提示按快照 rebase。

    返回 ``{allowed, reason, message, snapshot, snapshot_ref, cannot_verify}``：
    - 非 ``feat/*`` 分支 / 无快照 → 放行（``not_delivery_branch`` /
      ``skipped_no_snapshot``），不改变非交付推送行为；
    - 本地对象库缺快照或祖先关系不可判定 → fail-open 放行并标 ``cannot_verify``，
      守卫自身不可判定不吞掉正常交付；
    - 快照不是祖先 → 阻断（``base_fork``，HTTP/CLI 错误码沿用 verification-failed）。
    """
    branch = str(head_branch or "").strip()
    snap = str(snapshot_sha or os.environ.get(SNAPSHOT_ENV) or "").strip()
    ref = str(snapshot_ref or os.environ.get(SNAPSHOT_REF_ENV) or "").strip()
    out = {"allowed": True, "reason": "ok", "message": "",
           "snapshot": snap, "snapshot_ref": ref}
    if not branch.startswith(_DELIVERY_BRANCH_PREFIX):
        out["reason"] = "not_delivery_branch"
        return out
    # Issue #7722: an empty-repo baseline is only valid while the remote still
    # has no refs; probe the remote so a stale env flag cannot skip the snapshot
    # gate after the first push creates a remote branch.
    try:
        from src.kernel.sha_snapshot import empty_repo_env_enabled
        if empty_repo_env_enabled():
            from src.domains.runtime.engine.repogit import repo_remote_is_empty
            if repo_remote_is_empty(
                    repo_key, worktree_dir=repo_dir) is True:
                out["reason"] = "empty_repo"
                return out
    except Exception as _empty_e:  # noqa: BLE001 - probe failure falls through
        log.debug(f"branch guard empty-repo probe failed {repo_key}: {_empty_e}")
    if not snap:
        out["reason"] = "skipped_no_snapshot"
        return out
    _issue = str(issue_number or os.environ.get(TASK_ISSUE_ENV) or "").strip()
    if not _snapshot_branch_for_issue(branch, _issue):
        out["reason"] = "not_current_issue_branch"
        return out
    local = str(local_sha or "").strip() or _resolve_local_head(repo_dir)
    if not local or not repo_dir:
        out.update(reason="cannot_verify", cannot_verify="missing_local_or_repo")
        log.warning(f"branch guard base snapshot cannot verify "
                    f"{repo_key}:{branch}: missing local sha or repo dir")
        return out
    if not _object_present(snap, repo_dir):
        out.update(reason="cannot_verify", cannot_verify="snapshot_object_missing")
        log.warning(f"branch guard base snapshot not in local object db "
                    f"{repo_key}:{branch} snapshot={snap[:12]}")
        return out
    forward = _ancestor_relation(snap, local, repo_dir)
    if forward is None:
        out.update(reason="cannot_verify", cannot_verify="ancestor_undetermined")
        return out
    if forward is True:
        return out
    out.update(
        allowed=False,
        reason=REASON_BASE_FORK,
        code=ERR_CODE_VERIFICATION_FAILED,
        message=(f"交付分支 {branch} 不含派发快照基线 {snap[:12]}"
                 + (f"（{ref}）" if ref else "")
                 + "：本地提交基于其它/更旧的基线，继续推送会覆盖分叉结果；"
                   f"请先基于快照 fetch 后 rebase（git rebase {snap[:12]}）再重推。"))
    return out


# ===================== Issue #3386/#6174：workflow scope 推送预检 =====================
#
# 背景：托管平台对「改动 .github/workflows/**」的 push 可能强制要求推送凭据具备
# workflow 写能力，否则远端直接拒绝（裸拒绝无指引，Agent 只会反复试错）。等推送
# 失败再暴露成本高，因此在 pre-push 阶段（真正传输之前）做一次本地能力判定：
#   - 门禁平台由平台卡 workflows_write 决定（Issue #6174：不再有平台名字面量分支），
#     且本次 diff 命中 .github/workflows/**；
#   - 显式能力位 True → 放行；显式 False → 阻断并给修复指引；
#   - scope 未知（无 X-OAuth-Scopes 头 / 探测失败）→ 默认 fail-open + 提示；
#     但仓库显式声明 `requires_workflow_write` 时 fail-closed（未知按不具备处理）；
#   - 仅当 scope 明确缺少 workflow 时阻断；
#   - 阻断回执统一带 error_code=WORKFLOW_SCOPE_REQUIRED（与换券端点同一个码）。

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


def _workflow_gate_active(provider: str) -> bool:
    try:
        from src.domains.runtime.vcs.platform_card import platform_gates_workflow_write
        return bool(platform_gates_workflow_write(provider))
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow gate read failed {provider}: {e}")
        return False


def _workflow_platform_name(provider: str) -> str:
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        card = get_platform_card(provider)
        if card is not None and card.name:
            return str(card.name)
    except Exception:
        pass
    return provider or "该平台"


def _workflow_scope_denied(files: list, provider: str, *,
                           explicit: bool, required: bool,
                           capability_source: str = "") -> dict:
    error_code = "WORKFLOW_SCOPE_REQUIRED"
    try:
        from src.kernel.credential_errors import workflow_scope_required_detail
        message = workflow_scope_required_detail(
            _workflow_platform_name(provider),
            capability_source=capability_source or ("push_precheck" if not explicit else "declared_restricted"),
            requirement="push_precheck" + ("+required" if required else ""),
            workflow_files=files,
        )["message"]
    except Exception:
        message = (
            f"本次改动包含 {len(files)} 个 .github/workflows 文件，但当前推送凭据的 "
            "workflow 写能力未被确认具备，推送会被远端拒绝；补齐对应 scope 后重新绑定，"
            "不要重复重试同一推送。")
    return {
        "allowed": False,
        "reason": "workflow_scope_required" if required else "workflow_scope_missing",
        "error_code": error_code,
        "message": message,
        "workflow_files": files,
    }


def decide_workflow_scope_push(provider: str, workflow_files: list,
                               capability, scopes, required: bool = False) -> dict:
    files = [
        str(f).replace("\\", "/")
        for f in (workflow_files or [])
        if str(f).replace("\\", "/").startswith(WORKFLOW_PREFIX)
    ]
    if not files or not _workflow_gate_active(provider):
        return {"allowed": True, "reason": "ok", "message": ""}
    if capability is True:
        return {"allowed": True, "reason": "ok", "message": ""}
    if capability is False:
        return _workflow_scope_denied(files, provider, explicit=True, required=required,
                                      capability_source="declared_restricted")
    if scopes is not None:
        if "workflow" in scopes:
            return {"allowed": True, "reason": "ok", "message": ""}
        return _workflow_scope_denied(files, provider, explicit=True, required=required,
                                      capability_source="scope_probe")
    if required:
        return _workflow_scope_denied(files, provider, explicit=False, required=True,
                                      capability_source="unknown")
    return {
        "allowed": True,
        "reason": "workflow_scope_unknown",
        "message": (
            f"无法确认 {_workflow_platform_name(provider)} Token 是否具备 workflow 写权限"
            "（X-OAuth-Scopes 缺失，常见于 fine-grained token / App token）；本次放行，"
            "若远端拒绝请改用勾选 workflow 权限的 classic PAT，或将该仓库声明为 "
            "requires_workflow_write 以获得提交前的确定性阻断。"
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
    if not _workflow_gate_active(provider):
        return {"allowed": True, "reason": "ok", "message": ""}
    files = _workflow_files_changed(wt_dir, remote_sha, local_sha)
    if not files:
        return {"allowed": True, "reason": "ok", "message": ""}

    required = False
    try:
        from src.domains.mgmt.public import repo_requires_workflow_write
        required = bool(repo_requires_workflow_write(repo_key))
    except Exception as e:
        with contextlib.suppress(Exception):
            log.debug(f"workflow requirement read failed {repo_key}: {e}")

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
                from src.domains.mgmt.public import workflow_probe_token
                token = workflow_probe_token(repo_key) or ""
            if token:
                from src.domains.mgmt.public import workflow_token_scopes
                scopes = workflow_token_scopes(provider, token)
        except Exception as e:
            with contextlib.suppress(Exception):
                log.debug(f"workflow scope probe failed {repo_key}: {e}")

    verdict = decide_workflow_scope_push(provider, files, capability, scopes,
                                        required=required)
    if required:
        verdict["requirement"] = "repo_switch"
    return verdict


def preflight_push(repo_key: str, head_branch: str, token: str = "",
                   worktree_dir: str = "", local_sha: str = "") -> dict:
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="bg-preflight") as pool:
        f_remote = pool.submit(resolve_remote_head, repo_key, head_branch, token)
        f_pr = pool.submit(fetch_pr_state, repo_key, head_branch, token)
        try:
            remote_sha = _preflight_query_result(
                f_remote, "ls-remote", repo_key, head_branch)
            pr = _preflight_query_result(
                f_pr, "pr_query", repo_key, head_branch)
        except BranchGuardStateError as e:
            verdict = _lock_store_state_verdict(e, repo_key, head_branch)
            verdict["remote_sha"] = ""
            verdict["pr"] = {}
            return verdict
    if worktree_dir and not local_sha:
        local_sha = _resolve_local_head(worktree_dir, token=token)
    try:
        expected = reconcile_pending(repo_key, head_branch, remote_sha,
                                     repo_dir=worktree_dir, token=token)
    except BranchGuardStateError as e:
        verdict = _lock_store_state_verdict(e, repo_key, head_branch)
        verdict["remote_sha"] = remote_sha
        verdict["pr"] = pr
        return verdict
    verdict = check_push_allowed(
        repo_key, head_branch,
        remote_sha=remote_sha,
        expected_remote_sha=expected,
        pr_state=pr.get("state", ""),
        pr_number=pr.get("number", 0),
        base_branch=pr.get("base", ""),
        local_sha=local_sha,
        repo_dir=worktree_dir,
        token=token,
    )
    if verdict.get("reason_code") == REASON_CODE_LOCK_STORE_READONLY:
        verdict["remote_sha"] = remote_sha
        verdict["pr"] = pr
        return verdict
    if verdict.get("allowed"):
        _snap = check_target_base_snapshot(
            repo_key, head_branch, local_sha, worktree_dir)
        if not _snap.get("allowed"):
            verdict = dict(_snap)
            verdict["remote_sha"] = remote_sha
            verdict["pr"] = pr
            return verdict
        if _snap.get("reason") == "cannot_verify":
            log.warning(f"branch guard base snapshot cannot verify "
                        f"{repo_key}:{head_branch}: {_snap.get('cannot_verify')}")
    if verdict.get("allowed") and verdict.get("refresh_expected"):
        try:
            record_remote_sha(repo_key, head_branch, verdict["refresh_expected"])
        except BranchGuardStateError as e:
            verdict = _lock_store_state_verdict(e, repo_key, head_branch)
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
        if (pre.get("reason_code") in PREFLIGHT_FAIL_OPEN_REASON_CODES
                and _allow_unverified()):
            _fail_open(
                log_msg,
                f"守卫无法完成校验，已按 {ALLOW_UNVERIFIED_ENV}=1 显式降级放行",
                reason_code=pre.get("reason_code") or "", stage="preflight",
                exception_type=pre.get("exception_type", ""),
                repo_key=repo_key, head_branch=head_branch)
        else:
            _block(log_msg, pre.get("message") or "push blocked",
                   code=pre.get("code") or ERR_CODE_VERIFICATION_FAILED)
            if pre.get("reason_code") in (
                    REASON_CODE_SCHEMA_MISSING, REASON_CODE_DB_UNAVAILABLE,
                    REASON_CODE_LOCK_STORE_READONLY,
                    REASON_CODE_DEPENDENCY_UNAVAILABLE,
                    REASON_CODE_DEPENDENCY_TIMEOUT,
                    REASON_CODE_RUNTIME_ERROR):
                _audit_guard_blocked(
                    pre.get("reason_code") or "", pre.get("message") or log_msg,
                    pre.get("exception_type", ""), stage="preflight",
                    repo_key=repo_key, head_branch=head_branch, extra=pre)
            out = {"ok": False, "stage": "preflight",
                   "reason": pre.get("reason", "guard_blocked"),
                   "reason_code": pre.get("reason_code", ""),
                   "fault_class": pre.get("fault_class", ""),
                   "exception_type": pre.get("exception_type", ""),
                   "message": pre.get("message", "")}
            out.update(_lock_store_diag_payload(pre))
            return out
    fail_open = bool(pre.get("fail_open"))
    if run_git is None:
        from src.domains.runtime.engine.repogit import _run_git as run_git
    from src.domains.runtime.engine.repogit import push_branch_with_baseline
    push = push_branch_with_baseline(
        repo_key, wt_dir, head_branch, token=token, run_git=run_git,
        requested_branch=requested_branch, use_no_verify=True)
    if not push.get("ok"):
        return {"ok": False, "stage": push.get("stage", "push"),
                "reason": push.get("reason", "push_failed"),
                "message": push.get("message", "git push failed"),
                "error_code": push.get("error_code", "")}
    sha = push.get("sha") or ""
    if sha and not fail_open:
        try:
            record_remote_sha(repo_key, head_branch, sha)
        except BranchGuardStateError as e:
            _audit_guard_blocked(e.reason_code, str(e), e.exception_type,
                                 stage="record_state",
                                 repo_key=repo_key, head_branch=head_branch)
            return {"ok": False, "stage": "state_write",
                    "reason": "guard_state_unavailable",
                    "reason_code": e.reason_code,
                    "fault_class": FAULT_CLASS_INFRA,
                    "exception_type": e.exception_type,
                    "message": f"[{e.reason_code}] 推送已发出但守卫状态写回失败：{e}",
                    "sha": sha}
    out = {"ok": True, "stage": "pushed", "reason": "ok", "message": "", "sha": sha}
    if fail_open:
        out.update(lock_store_fail_open_payload(pre))
    return out


def resolve_remote_head(repo_key: str, head_branch: str, token: str = "") -> str:
    try:
        from src.domains.runtime.engine.repogit import _run_git, clone_url_for
        r = _run_git(["ls-remote", clone_url_for(repo_key),
                      f"refs/heads/{head_branch}"], token=token, timeout=30)
    except Exception as e:
        raise BranchGuardStateError(
            _state_error_code(e),
            f"branch guard ls-remote failed {repo_key}:{head_branch}: {e}",
            e.__class__.__name__) from e
    if r is None:
        raise BranchGuardStateError(
            REASON_CODE_RUNTIME_ERROR,
            f"branch guard ls-remote returned no result {repo_key}:{head_branch}",
            "NoResult")
    if r.returncode != 0:
        raise BranchGuardStateError(
            REASON_CODE_RUNTIME_ERROR,
            f"branch guard ls-remote failed {repo_key}:{head_branch}: "
            f"rc={r.returncode} {(r.stderr or '')[:200]}",
            "GitCommandError")
    out = (r.stdout or "").strip()
    return out.split()[0] if out else ""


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
    except Exception as e:
        log.warning(f"branch guard reconcile remote-tracking ref failed "
                    f"{repo_key}:{branch}: {e}")
        out["applicable"] = bool(out.get("previous"))
        out["reason"] = "exception"
        out["hint"] = explicit_lease_hint(branch, out.get("remote_sha"))
        return out


def _match_pr(items, head_branch: str) -> dict:
    if not isinstance(items, list):
        return {}
    from src.domains.runtime.engine.repogit import normalize_pr_state
    matched = []
    for item in items:
        if not isinstance(item, dict):
            continue
        norm = normalize_pr_state(item)
        if norm["head_ref"] != head_branch:
            continue
        matched.append({"state": norm["state"], "number": norm["number"],
                        "base": norm["base_ref"]})
    if not matched:
        return {}
    return max(matched, key=lambda m: m["number"])


def _pr_query_reason_code(exc: Exception | None = None, *,
                          error_code: str = "", status_code=None,
                          message: str = "") -> str:
    if exc is not None:
        if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            return REASON_CODE_DEPENDENCY_TIMEOUT
        if isinstance(exc, (OSError, ConnectionError)):
            return REASON_CODE_DEPENDENCY_UNAVAILABLE
        if isinstance(exc, ImportError) or _unverified_port_name(exc):
            return REASON_CODE_DEPENDENCY_UNAVAILABLE
    code = str(error_code or "").strip().lower()
    try:
        status = int(status_code) if status_code is not None else 0
    except (TypeError, ValueError):
        status = 0
    text = str(message or "").lower()
    if (code in ("timeout", "timed_out") or status in (408, 504)
            or (code == "network_error"
                and ("timeout" in text or "timed out" in text))):
        return REASON_CODE_DEPENDENCY_TIMEOUT
    if (code in ("network_error", "upstream_error", "rate_limited")
            or status >= 500 or status == 429):
        return REASON_CODE_DEPENDENCY_UNAVAILABLE
    return REASON_CODE_RUNTIME_ERROR


def _log_pr_query_interface(*, source: str, repo_key: str, head_branch: str,
                            attempt: int, outcome: str, elapsed_ms: float,
                            page: int = 0, rc=None, reason_code: str = "",
                            exception_type: str = "",
                            cache_hit: bool = False) -> None:
    payload = {
        "event": "branch_guard_pr_query",
        "source": source,
        "repo_key": repo_key,
        "head_branch": head_branch,
        "page": page,
        "attempt": attempt,
        "outcome": outcome,
        "elapsed_ms": round(float(elapsed_ms), 1),
        "rc": rc,
        "reason_code": reason_code,
        "exception_type": exception_type,
        "cache_hit": bool(cache_hit),
    }
    try:
        log.info("branch_guard_pr_query " +
                 json.dumps(payload, ensure_ascii=False, sort_keys=True))
    except Exception:
        _safe_debug("branch guard PR query interface log failed")
    _record_pr_query_metric(
        outcome=outcome, reason_code=reason_code, cache_hit=cache_hit)


def fetch_pr_state(repo_key: str, head_branch: str, token: str = "") -> dict:
    if not token:
        return _fetch_pr_state_via_grape(repo_key, head_branch)
    return _fetch_pr_state_via_api(repo_key, head_branch, token)


PR_QUERY_CACHE: dict = {}
PR_QUERY_CACHE_LOCK = threading.Lock()


def clear_pr_query_cache() -> None:
    with PR_QUERY_CACHE_LOCK:
        PR_QUERY_CACHE.clear()


def _pr_query_cache_retention(ttl: int) -> int:
    stale_ttl = _deps.pr_query_cache_stale_ttl() or 0
    return max(int(ttl), int(stale_ttl))


def _prune_pr_query_cache_locked(now: float) -> None:
    expired = []
    for key, entry in PR_QUERY_CACHE.items():
        stored_at = float(entry.get("stored_at", 0.0))
        ttl = int(entry.get("ttl", 0) or 0)
        if ttl <= 0 or now - stored_at > _pr_query_cache_retention(ttl):
            expired.append(key)
    for key in expired:
        PR_QUERY_CACHE.pop(key, None)
    max_entries = _deps.pr_query_cache_max_entries()
    if max_entries is not None:
        while len(PR_QUERY_CACHE) > max_entries:
            oldest = min(PR_QUERY_CACHE,
                         key=lambda k: float(PR_QUERY_CACHE[k].get("stored_at", 0.0)))
            PR_QUERY_CACHE.pop(oldest, None)


def _pr_query_cache_get(repo_key: str, head_branch: str, ttl, *,
                        stale: bool = False):
    if not ttl:
        return None
    now = time.monotonic()
    with PR_QUERY_CACHE_LOCK:
        _prune_pr_query_cache_locked(now)
        entry = PR_QUERY_CACHE.get((repo_key, head_branch))
        if not entry:
            return None
        limit = int(ttl)
        if stale:
            stale_ttl = _deps.pr_query_cache_stale_ttl()
            if not stale_ttl:
                return None
            limit = int(stale_ttl)
        if now - float(entry.get("stored_at", 0.0)) > limit:
            return None
        return dict(entry.get("value") or {})


def _pr_query_cache_put(repo_key: str, head_branch: str, value: dict,
                        ttl) -> None:
    if not ttl:
        return
    now = time.monotonic()
    with PR_QUERY_CACHE_LOCK:
        PR_QUERY_CACHE[(repo_key, head_branch)] = {
            "stored_at": now,
            "ttl": int(ttl),
            "value": dict(value or {}),
        }
        _prune_pr_query_cache_locked(now)


class _PrQueryCtx(TypedDict):
    source: str
    repo_key: str
    head_branch: str
    page: int
    attempt: int
    started: float


def _pr_query_failure(*, source: str, repo_key: str, head_branch: str,
                      reason_code: str, message: str, started: float,
                      attempt: int, page: int = 0, rc=None,
                      exception_type: str = "",
                      cause: Exception | None = None):
    exc_type = exception_type or (
        cause.__class__.__name__ if cause is not None else "")
    _log_pr_query_interface(
        source=source, repo_key=repo_key, head_branch=head_branch,
        page=page, attempt=attempt, outcome="error",
        elapsed_ms=(time.monotonic() - started) * 1000.0,
        rc=rc, reason_code=reason_code, exception_type=exc_type)
    err = BranchGuardStateError(reason_code, message, exc_type)
    if cause is not None:
        raise err from cause
    raise err


def _grape_pulls_list_cmd(owner: str, repo: str, page: int) -> list:
    return ["grape", "git-repo", "pulls", "list", "--owner", owner,
            "--repo", repo, "--state", "all", "--per_page", "100",
            "--page", str(page), "--json-out"]


def _classify_grape_pulls_error(parsed: dict) -> tuple:
    error_code = str(parsed.get("error_code") or "").strip()
    message = " ".join(
        str(item) for item in (parsed.get("error"), parsed.get("message"),
                               parsed.get("detail")) if item)
    if not error_code:
        lowered = message.lower()
        error_code = ("timeout" if ("timeout" in lowered
                                    or "timed out" in lowered)
                      else "upstream_error")
    return error_code, message


def _grape_pulls_list_page(repo_key: str, head_branch: str, owner: str,
                           repo: str, page: int, timeout: float,
                           attempt: int = 1) -> list:
    cmd = _grape_pulls_list_cmd(owner, repo, page)
    started = time.monotonic()
    common: _PrQueryCtx = dict(
        source="grape", repo_key=repo_key, head_branch=head_branch,
        page=page, attempt=attempt, started=started)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        _pr_query_failure(
            **common, reason_code=_pr_query_reason_code(exc=e), cause=e,
            message=(f"branch guard grape PR query timed out "
                     f"{repo_key}:{head_branch} page={page} timeout={timeout}s"))
    except OSError as e:
        _pr_query_failure(
            **common, reason_code=_pr_query_reason_code(exc=e), cause=e,
            message=(f"branch guard grape PR query unavailable "
                     f"{repo_key}:{head_branch}: {e}"))
    if r.returncode != 0:
        _pr_query_failure(
            **common, rc=r.returncode, exception_type="GraperCliError",
            reason_code=_pr_query_reason_code(error_code="upstream_error"),
            message=(f"branch guard grape PR query failed {repo_key}:{head_branch} "
                     f"page={page} rc={r.returncode}: {(r.stderr or '')[:200]}"))
    try:
        parsed = json.loads(r.stdout or "[]")
    except ValueError as e:
        _pr_query_failure(
            **common, rc=r.returncode, cause=e,
            reason_code=_pr_query_reason_code(exc=e),
            message=(f"branch guard grape PR query invalid response "
                     f"{repo_key}:{head_branch} page={page}: {e}"))
    if isinstance(parsed, dict) and parsed.get("error"):
        error_code, error_text = _classify_grape_pulls_error(parsed)
        _pr_query_failure(
            **common, rc=r.returncode,
            exception_type=str(parsed.get("error_code") or "GraperCliError"),
            reason_code=_pr_query_reason_code(
                error_code=error_code, status_code=parsed.get("status_code"),
                message=error_text),
            message=(f"branch guard grape PR query failed {repo_key}:{head_branch} "
                     f"page={page}: {parsed.get('error')}"))
    _log_pr_query_interface(
        source="grape", repo_key=repo_key, head_branch=head_branch,
        page=page, attempt=attempt, outcome="ok",
        elapsed_ms=(time.monotonic() - started) * 1000.0, rc=r.returncode)
    return parsed


def _fetch_pr_state_resilient(repo_key: str, head_branch: str,
                              fetch_items, *, source: str = "") -> dict:
    source_tag = source or "unknown"
    attrs = {"feature": "branch_guard", "operation": "pr_query",
             "source": source_tag}
    with _guard_obs_span("branch_guard.pr_query", attrs), \
            _guard_obs_profile({"feature": "branch_guard",
                                "operation": "pr_query",
                                "source": source_tag}):
        return _fetch_pr_state_resilient_impl(
            repo_key, head_branch, fetch_items, source=source_tag)


def _fetch_pr_state_resilient_impl(repo_key: str, head_branch: str,
                                   fetch_items, *, source: str = "") -> dict:
    ttl = _deps.pr_query_cache_ttl()
    cached = _pr_query_cache_get(repo_key, head_branch, ttl)
    if cached is not None:
        _log_pr_query_interface(
            source="cache", repo_key=repo_key, head_branch=head_branch,
            attempt=0, outcome="cache_hit", elapsed_ms=0.0, cache_hit=True)
        return cached
    retries = _deps.pr_query_retries()
    backoff = _deps.pr_query_backoff()
    attempts = 1 + max(0, int(retries or 0))
    attempt = 0
    try:
        while True:
            attempt += 1
            try:
                items = fetch_items(attempt)
                break
            except BranchGuardStateError as e:
                if e.reason_code not in (
                        REASON_CODE_DEPENDENCY_TIMEOUT,
                        REASON_CODE_DEPENDENCY_UNAVAILABLE) or attempt >= attempts:
                    raise
                _safe_debug(
                    f"branch guard PR query retry {repo_key}:{head_branch} "
                    f"attempt={attempt}/{attempts} reason_code={e.reason_code}")
                _record_pr_query_metric(
                    outcome="retry", reason_code=e.reason_code, cache_hit=False)
                if backoff is not None and backoff > 0:
                    time.sleep(backoff * attempt)
            except Exception as e:
                code = _pr_query_reason_code(exc=e, message=str(e))
                wrapped = BranchGuardStateError(
                    code,
                    f"branch guard PR query failed {repo_key}:{head_branch}: {e}",
                    e.__class__.__name__)
                if code not in (
                        REASON_CODE_DEPENDENCY_TIMEOUT,
                        REASON_CODE_DEPENDENCY_UNAVAILABLE) or attempt >= attempts:
                    raise wrapped from e
                _record_pr_query_metric(
                    outcome="retry", reason_code=code, cache_hit=False)
                if backoff is not None and backoff > 0:
                    time.sleep(backoff * attempt)
        result = _match_pr(items, head_branch)
    except BranchGuardStateError as e:
        if e.reason_code in (
                REASON_CODE_DEPENDENCY_TIMEOUT,
                REASON_CODE_DEPENDENCY_UNAVAILABLE):
            stale = _pr_query_cache_get(
                repo_key, head_branch, ttl, stale=True)
            if stale is not None:
                _log_pr_query_interface(
                    source="cache", repo_key=repo_key, head_branch=head_branch,
                    attempt=attempt, outcome="cache_stale_fallback",
                    elapsed_ms=0.0, reason_code=e.reason_code,
                    cache_hit=True)
                _safe_debug(
                    f"branch guard PR query dependency failure "
                    f"({e.reason_code}) {repo_key}:{head_branch}; using cached result")
                return stale
        raise
    _pr_query_cache_put(repo_key, head_branch, result, ttl)
    return result


def _fetch_pr_state_via_grape(repo_key: str, head_branch: str) -> dict:
    def _fetch_items(attempt: int) -> list:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import paginate_pages
        provider, owner, repo = parse_repo_key(repo_key)
        timeout = _deps.pr_query_timeout()
        return paginate_pages(
            lambda page: _grape_pulls_list_page(
                repo_key, head_branch, owner, repo, page, timeout,
                attempt=attempt),
            page_size=100, max_pages=20)
    return _fetch_pr_state_resilient(
        repo_key, head_branch, _fetch_items, source="grape")


def _fetch_pr_state_via_api(repo_key: str, head_branch: str,
                            token: str) -> dict:
    from src.kernel.repo_key import parse_repo_key
    from src.domains.runtime.vcs.api_client import VcsApiClient
    provider, owner, repo = parse_repo_key(repo_key)
    client = VcsApiClient(provider=provider, token=token, owner=owner, repo=repo)

    def _fetch_items(attempt: int) -> list:
        timeout = _deps.pr_query_timeout()
        started = time.monotonic()
        try:
            items = client.list_prs(
                state="all", head=head_branch, timeout=timeout)
        except BranchGuardStateError:
            raise
        except Exception as e:
            _pr_query_failure(
                source="api", repo_key=repo_key, head_branch=head_branch,
                page=1, attempt=attempt, started=started, cause=e,
                reason_code=_pr_query_reason_code(exc=e, message=str(e)),
                message=(f"branch guard PR query failed {repo_key}:{head_branch}: {e}"))
        if isinstance(items, dict) and items.get("error"):
            _pr_query_failure(
                source="api", repo_key=repo_key, head_branch=head_branch,
                page=1, attempt=attempt, started=started,
                exception_type=str(items.get("error_code") or "VcsApiError"),
                reason_code=_pr_query_reason_code(
                    error_code=items.get("error_code", ""),
                    status_code=items.get("status_code"),
                    message=f"{items.get('error')} {items.get('detail', '')}"),
                message=(f"branch guard PR query failed {repo_key}:{head_branch}: "
                         f"{items.get('error')}"))
        _log_pr_query_interface(
            source="api", repo_key=repo_key, head_branch=head_branch,
            page=1, attempt=attempt, outcome="ok",
            elapsed_ms=(time.monotonic() - started) * 1000.0)
        return items
    return _fetch_pr_state_resilient(
        repo_key, head_branch, _fetch_items, source="api")

def _hooks_dir(wt_dir: str) -> str:
    from src.domains.runtime.engine.repogit import _run_git
    # Resolve from the git common dir: repogit's hardening pins
    # `-c core.hooksPath=/dev/null`, so `--git-path hooks` would return /dev/null.
    r = _run_git(["-C", wt_dir, "rev-parse", "--git-common-dir"], timeout=15)
    if r is None or r.returncode != 0:
        return ""
    path = (r.stdout or "").strip()
    if not path:
        return ""
    common_dir = path if os.path.isabs(path) else os.path.join(wt_dir, path)
    return os.path.join(common_dir, "hooks")


def _hook_module_path() -> str:
    return os.path.abspath(__file__)


def _hook_module_relpath() -> str:
    return HOOK_MODULE_REL_PATH


def _hook_root() -> str:
    root = _hook_module_path()
    for _ in range(5):
        root = os.path.dirname(root)
    return root


def _is_windowsapps_shim(path: str) -> bool:
    return _deps.windowsapps_shim(path)


def _is_windows_runtime() -> bool:
    return _deps.is_windows_runtime()


def _interpreter_usable(path: str, args=()) -> bool:
    return _deps.interpreter_usable(path, args, debug=_safe_debug)


def _interpreter_candidates() -> list:
    return _deps.interpreter_candidates(_hook_root())


def _resolve_hook_interpreter() -> str:
    return _deps.resolve_hook_interpreter(_hook_root(), debug=_safe_debug)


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
        "import sys, os, importlib.util\n"
        + _HOOK_LOG_QUIET_CODE
        + f"sys.path.insert(0, {json.dumps(root)})\n"
        "\ntry:\n"
        f"    _spec = importlib.util.spec_from_file_location('grape_branch_guard', {json.dumps(module_path)}); "
        "    _m = importlib.util.module_from_spec(_spec); "
        "    _spec.loader.exec_module(_m)\n"
        "    _rc = _m.hook_main()\n"
        "except Exception:\n"
        "    _allow = (os.environ.get('BRANCH_GUARD_ALLOW_UNVERIFIED') or '').strip().lower() in ('1','true','yes','on')\n"
        "    if _allow:\n"
        "        sys.stderr.write('\\n[branch-guard] WARNING 守卫自身异常，已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）\\n')\n"
        "        sys.stderr.write('[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable\\n')\n"
        f"        sys.stderr.write('[branch-guard] 修复指引: %s\\n' % {json.dumps(HOOK_DEGRADED_REPAIR_HINT)})\n"
        "        _rc = 0\n"
        "    else:\n"
        "        sys.stderr.write('\\n[branch-guard] BLOCKED 守卫自身异常，已阻断本次 push（reason_code=dependency-unavailable）\\n')\n"
        "        sys.stderr.write('[branch-guard] STATUS=BLOCKED reason=dependency-unavailable\\n')\n"
        f"        sys.stderr.write('[branch-guard] 修复指引: %s\\n' % {json.dumps(HOOK_DEGRADED_REPAIR_HINT)})\n"
        "        _rc = 1\n"
        "sys.exit(_rc)"
    )


def _hook_runtime_entry_code() -> str:
    rel = _hook_module_relpath()
    return (
        "import sys, os, importlib, importlib.util\n"
        + _HOOK_LOG_QUIET_CODE
        + "_argv = sys.argv[1:]\n"
        "_mode = _argv[0] if _argv and _argv[0] in (\"--probe\", \"--env-degrade\") else \"\"\n"
        "_args = _argv[1:] if _mode else _argv\n"
        "_root = _args[1] if len(_args) > 1 else \"\"\n"
        "_guard_root = _args[2] if len(_args) > 2 else \"\"\n"
        f"_rel = {json.dumps(rel)}\n"
        f"_deps = {json.dumps(list(HOOK_RUNTIME_MODULES))}\n"
        "_candidates = []\n"
        "if _guard_root:\n"
        "    _candidates.append((_guard_root, os.path.join(_guard_root, _rel)))\n"
        "if _root:\n"
        "    _candidates.append((_root, os.path.join(_root, _rel)))\n"
        "_candidates.append((os.getcwd(), os.path.join(os.getcwd(), _rel)))\n"
        "_hit = next(((r, p) for r, p in _candidates if os.path.isfile(p)), None)\n"
        "_module_root = _hit[0] if _hit else \"\"\n"
        "_module_path = _hit[1] if _hit else \"\"\n"
        "_fail_root = _module_root or _guard_root or _root or os.getcwd()\n"
        "_missing = [\n"
        "    _m for _m in _deps\n"
        "    if not os.path.isfile(os.path.join(_fail_root, _m.replace('.', '/') + '.py'))\n"
        "]\n"
        "_missing_text = ','.join(_missing) or 'unknown'\n"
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
        "    if _mode == \"--probe\":\n"
        "        sys.exit(_m.pre_push_env_probe_main())\n"
        "    if _mode == \"--env-degrade\":\n"
        "        sys.exit(_m.pre_push_env_degrade_main(_args))\n"
        "    _rc = _m.hook_main()\n"
        "except Exception:\n"
        "    if _mode:\n"
        "        sys.exit(0)\n"
        "    _allow = (os.environ.get('BRANCH_GUARD_ALLOW_UNVERIFIED') or '').strip().lower() in ('1','true','yes','on')\n"
        "    if _allow:\n"
        "        sys.stderr.write('\\n[branch-guard] WARNING 守卫自身异常，已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）\\n')\n"
        "        sys.stderr.write('[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable missing_deps=%s\\n' % _missing_text)\n"
        f"        sys.stderr.write('[branch-guard] 修复指引: %s\\n' % {json.dumps(HOOK_DEGRADED_REPAIR_HINT)})\n"
        "        _rc = 0\n"
        "    else:\n"
        "        sys.stderr.write('\\n[branch-guard] BLOCKED 守卫自身异常，已阻断本次 push（reason_code=dependency-unavailable；缺失依赖：%s）\\n' % _missing_text)\n"
        "        sys.stderr.write('[branch-guard] STATUS=BLOCKED reason=dependency-unavailable missing_deps=%s\\n' % _missing_text)\n"
        f"        sys.stderr.write('[branch-guard] 修复指引: %s\\n' % {json.dumps(HOOK_DEGRADED_REPAIR_HINT)})\n"
        "        _rc = 1\n"
        "sys.exit(_rc)"
    )


def pre_push_env_probe_main() -> int:
    try:
        from src.domains.runtime.engine.dependency_check import (
            PRE_PUSH_PROBE_MISSING, PRE_PUSH_PROBE_PRESENT,
            probe_pre_push_dependencies,
        )
        ok, _missing, _hint = probe_pre_push_dependencies()
        sys.stdout.write(f"{PRE_PUSH_PROBE_PRESENT if ok else PRE_PUSH_PROBE_MISSING}\n")
        sys.stdout.flush()
    except Exception as e:
        _safe_debug(f"pre-push env probe failed: {e.__class__.__name__}: {e}")
    return 0


def pre_push_env_degrade_main(argv: list | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    local_rc = _hook_local_exit_code(args)
    output_path = args[4] if len(args) > 4 else ""
    state = "blocked"
    try:
        from src.domains.runtime.engine import dependency_check as dep
        ok, missing, hint = dep.probe_pre_push_dependencies()
        output_tail = dep.read_hook_output_tail(output_path)
        if missing and not ok:
            strict = dep.pre_push_env_strict()
            forced = dep.pre_push_env_force_degrade()
            corroborated = dep.pre_push_degrade_corroborated(
                missing, local_rc, output_tail)
            if not strict and (corroborated or forced):
                entry = dep.record_env_degrade(
                    missing, repo_key=repo_key, hook_exit_code=local_rc,
                    hook_output_tail=output_tail)
                sys.stderr.write(dep.pre_push_degrade_report(
                    missing, hint, corroborated=corroborated, forced=forced,
                    hook_exit_code=local_rc, output_tail=output_tail,
                    record=entry))
                sys.stderr.flush()
                state = dep.PRE_PUSH_GATE_SKIPPED
            else:
                sys.stderr.write(dep.pre_push_degrade_report(
                    missing, hint, strict=strict, corroborated=corroborated,
                    forced=forced, hook_exit_code=local_rc,
                    output_tail=output_tail))
                sys.stderr.flush()
                state = dep.PRE_PUSH_GATE_BLOCKED
        else:
            state = dep.PRE_PUSH_GATE_BLOCKED
    except Exception as e:
        _safe_debug(f"pre-push env degrade failed: {e.__class__.__name__}: {e}")
        state = "blocked"
    sys.stdout.write(f"{state}\n")
    sys.stdout.flush()
    return 0


def _hook_local_exit_code(args: list) -> int | None:
    try:
        return int(str(args[3]).strip()) if len(args) > 3 else None
    except (TypeError, ValueError):
        return None


def _missing_hook_deps() -> list:
    return _deps.missing_hook_deps(HOOK_DEP_MODULES, debug=_safe_debug)


GUARD_DEP_UNAVAILABLE_REASON = _deps.GUARD_DEP_UNAVAILABLE_REASON


def _classify_branch_strength(ref) -> str:
    return _deps.classify_branch_strength(ref)


def _distributed_locks_queryable() -> bool:
    return _deps.distributed_locks_queryable(debug=_safe_debug)


def _probe_distributed_locks_table(c) -> bool:
    return _deps.probe_distributed_locks_table(c)


def _distributed_locks_table_missing() -> bool:
    return _deps.distributed_locks_table_missing(
        _is_missing_schema, debug=_safe_debug)


def _distributed_locks_store_readonly() -> bool:
    return _deps.distributed_locks_store_readonly(
        _is_lock_store_readonly, _lock_store_degraded, debug=_safe_debug)


def _guard_port_binding_status() -> dict:
    return _deps.guard_port_binding_status(debug=_safe_debug)


def _precheck_guard_deps() -> dict:
    return _deps.precheck_guard_deps(
        _missing_hook_deps, _distributed_locks_queryable,
        _guard_port_binding_status)


def _ensure_local_guard_tables() -> bool:
    return _deps.ensure_local_guard_tables(debug=_safe_debug)


def _repair_and_recheck_guard_deps() -> dict:
    return _deps.repair_and_recheck_guard_deps(
        _precheck_guard_deps, _ensure_local_guard_tables,
        _ensure_guard_ports_bound)


def _record_guard_degraded(reason: str, level: str) -> None:
    try:
        log.warning(f"branch guard degraded level={level} reason={reason}")
    except Exception:
        return


# Issue #7649：worker 启动期依赖预检状态。守卫依赖 distributed_locks 表与 kernel
# 端口装配；缺失时启动不阻断，但要留下含依赖名的 WARNING 并把守卫标为不可用，
# 由 /health、/health/realtime 等诊断面读取，避免依赖缺失只表现为一次不知情的 fail-open。
GUARD_DEPENDENCY_PORTS = ("pipeline",)
GUARD_DEPENDENCY_STATE: dict = {
    "checked": False, "available": None, "missing": [],
    "checked_at": "", "reason": "",
}


def _probe_distributed_locks() -> str:
    """探测 distributed_locks 表可读；返回空串=可读，否则返回依赖名。"""
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            cur = db.cursor()
            cur.execute("SELECT 1 FROM distributed_locks LIMIT 1")
            cur.fetchone()
        return ""
    except Exception as e:  # noqa: BLE001 - 探测失败按依赖缺失上报
        _safe_debug(f"branch guard distributed_locks probe failed: "
                    f"{e.__class__.__name__}: {e}")
        return "distributed_locks"


def _probe_guard_ports() -> list[str]:
    """探测守卫经 kernel 端口调用的原语是否已装配；返回缺失端口名。"""
    missing = []
    for name in GUARD_DEPENDENCY_PORTS:
        try:
            mod = importlib.import_module(f"src.kernel.ports.{name}")
            if not mod.is_bound():
                missing.append(f"kernel-port:{name}")
        except Exception as e:  # noqa: BLE001 - 导入失败即端口不可用
            _safe_debug(f"branch guard kernel port probe failed: {name}: "
                        f"{e.__class__.__name__}: {e}")
            missing.append(f"kernel-port:{name}")
    return missing


def record_dependency_preflight(missing: list) -> dict:
    """记录一次依赖预检结果，并在缺失时输出含依赖名的 WARNING。"""
    missing = [str(m) for m in missing if str(m)]
    stamp = datetime.now(timezone.utc).isoformat()
    GUARD_DEPENDENCY_STATE.update({
        "checked": True,
        "available": not missing,
        "missing": missing,
        "checked_at": stamp,
        "reason": "" if not missing else ERR_CODE_DEPENDENCY_NOT_ASSEMBLED,
    })
    if missing:
        try:
            log.warning(
                "branch guard dependency not assembled: "
                f"{', '.join(missing)} reason={ERR_CODE_DEPENDENCY_NOT_ASSEMBLED}; "
                "guard marked unavailable")
        except Exception:  # noqa: BLE001 - 告警失败不影响启动
            pass
    return guard_availability()


def dependency_preflight() -> dict:
    """启动期预检守卫依赖（模块 / distributed_locks 表 / kernel 端口）。"""
    missing = _missing_hook_deps()
    lock_missing = _probe_distributed_locks()
    if lock_missing:
        missing.append(lock_missing)
    for port_name in _probe_guard_ports():
        if port_name not in missing:
            missing.append(port_name)
    return record_dependency_preflight(missing)


def guard_availability() -> dict:
    """返回当前记录的守卫依赖可用性（供健康/诊断面读取）。"""
    return {
        "checked": bool(GUARD_DEPENDENCY_STATE["checked"]),
        "available": GUARD_DEPENDENCY_STATE["available"],
        "missing": list(GUARD_DEPENDENCY_STATE["missing"]),
        "checked_at": GUARD_DEPENDENCY_STATE["checked_at"],
        "reason": GUARD_DEPENDENCY_STATE["reason"],
    }


def _fail_open(reason: str, user_hint: str = "分支守卫降级运行，推送已放行（fail-open）",
               *, reason_code: str = "guard_error", stage: str = "",
               port_name: str = "", exception_type: str = "",
               diagnostics: dict | None = None,
               exc: Exception | None = None,
               repo_key: str = "", head_branch: str = "",
               missing_tables: list[str] | None = None) -> None:
    resolved_code = reason_code or "guard_error"
    exc_type = str(exception_type or "")
    fields = {}
    if resolved_code == REASON_CODE_LOCK_STORE_READONLY:
        diag = diagnostics if diagnostics is not None else _lock_store_diagnostics(
            exc, exception_type=exc_type)
        fields = _lock_store_diag_payload_fields(diag)
        if not exc_type:
            exc_type = str((diag or {}).get("exception_type", ""))
    structured = _structured_degraded_alert(
        resolved_code, port_name, stage=stage, exception_type=exc_type)
    alert = {
        "event": BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT,
        "source": "pre_push_branch_guard",
        "repo_key": repo_key or _current_guard_repo,
        "head_branch": head_branch or _current_guard_branch,
        "reason_code": resolved_code,
        "exception_type": exc_type,
        "error_message": _redact_fail_open(reason),
        "fail_open": True,
        "allow_result": ALLOW_RESULT_FAIL_OPEN,
        "allow_switch": ALLOW_UNVERIFIED_ENV,
    }
    if stage:
        alert["stage"] = stage
    if missing_tables:
        alert["missing_tables"] = list(missing_tables)
    if fields:
        alert.update(fields)
    restore_hint = _fail_open_restore_hint(resolved_code)
    repair_hint = fields.get("repair_action") or _repair_hint_for_reason(resolved_code)
    sys.stderr.write(f"\n[branch-guard] WARNING guard=fail-open (skipped) "
                     f"reason_code={resolved_code} reason={resolved_code} "
                     f"{user_hint} [{structured}]；{restore_hint}\n")
    if fields.get("lock_store_path") or fields.get("readonly_reason"):
        sys.stderr.write(
            f"[branch-guard] 锁库诊断: lock_store_path={fields.get('lock_store_path') or '-'} "
            f"lock_store_backend={fields.get('lock_store_backend') or '-'} "
            f"readonly_reason={fields.get('readonly_reason') or '-'} "
            f"fallback_path={fields.get('fallback_path') or '-'} "
            f"exception_type={exc_type or '-'}\n")
    sys.stderr.write("[branch-guard] 修复指引: "
                     f"{_append_conclusion(repair_hint, FAIL_OPEN_CONCLUSION)}\n")
    _mark_guard_fail_open()
    _set_guard_status(STATUS_GUARD_DEGRADED, resolved_code)
    try:
        log.warning(f"branch guard fail-open {json.dumps(alert, ensure_ascii=False, sort_keys=True)}"
                    f" [{structured}]；修复指引: "
                    f"{_append_conclusion(repair_hint, FAIL_OPEN_CONCLUSION)}")
    except Exception:
        _safe_debug("branch guard fail-open log write failed")
    _audit_fail_open(alert)


_STRUCTURED_REASON = {
    REASON_CODE_SCHEMA_MISSING: "missing_schema",
    REASON_CODE_DB_UNAVAILABLE: "db_unavailable",
    REASON_CODE_LOCK_STORE_READONLY: "lock_store_readonly",
    REASON_CODE_DEPENDENCY_TIMEOUT: "dependency_timeout",
    REASON_CODE_RUNTIME_ERROR: "runtime_error",
}

_STRUCTURED_REPAIR = {
    REASON_CODE_DEPENDENCY_UNAVAILABLE: "reinstall_worker",
    REASON_CODE_DEPENDENCY_TIMEOUT: "retry_push_or_check_upstream",
    REASON_CODE_SCHEMA_MISSING: "ensure_schema",
    REASON_CODE_DB_UNAVAILABLE: "check_db",
    REASON_CODE_LOCK_STORE_READONLY: "restore_lock_store",
    REASON_CODE_RUNTIME_ERROR: "check_logs",
}

DEPENDENCY_TIMEOUT_REPAIR_HINT = (
    "分支守卫 PR 状态查询超时（reason_code=dependency-timeout）："
    "可重试推送，或通过 BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS / "
    "BRANCH_GUARD_PR_QUERY_RETRIES / BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS "
    "调整超时、重试与缓存；依赖持续不可用时需显式配置 "
    f"{ALLOW_UNVERIFIED_ENV}=1 放行（记为 fail-open 审计）。")


def _fail_open_restore_hint(reason_code: str) -> str:
    """Issue #8280 CS8-05：fail-open 结论行按原因码给出对应降级指引。"""
    if reason_code == REASON_CODE_DEPENDENCY_TIMEOUT:
        return "PR 查询超时，可重试推送或调整查询超时/重试/缓存配置"
    if reason_code == REASON_CODE_DB_UNAVAILABLE:
        return "请检查 worker 运行库连接/权限后重试"
    if reason_code == REASON_CODE_SCHEMA_MISSING:
        return "请重装/升级 worker 包或补建守卫运行库表后重试"
    return "请重装/升级 worker 包以恢复守卫校验"


def _repair_hint_for_reason(reason_code: str, tables=None) -> str:
    """Issue #8280 CS8-05/CS1-14：按原因码返回单一来源修复指引（不含结论）。"""
    if reason_code == REASON_CODE_DEPENDENCY_TIMEOUT:
        return DEPENDENCY_TIMEOUT_REPAIR_HINT
    if reason_code == REASON_CODE_SCHEMA_MISSING:
        return _schema_missing_hint(tables)
    if reason_code == REASON_CODE_DB_UNAVAILABLE:
        return _db_unavailable_message()
    return HOOK_DEGRADED_REPAIR_HINT


def _structured_reason(reason_code: str, port_name: str = "") -> str:
    if reason_code == REASON_CODE_DEPENDENCY_UNAVAILABLE:
        return "port_unbound" if port_name else "dependency_unavailable"
    return _STRUCTURED_REASON.get(reason_code, reason_code or "unknown")


def _structured_degraded_alert(reason_code: str, port_name: str = "", *,
                               stage: str = "", detail: str = "",
                               exception_type: str = "") -> str:
    """Issue #6013：降级/阻断场景的脱敏结构化告警单行（stderr 与日志通道复用同一文本）。

    字段用 ``key=value`` 单行输出：
    - reason：故障类别（``port_unbound`` / ``dependency_unavailable`` /
      ``missing_schema`` / ``db_unavailable`` / ``lock_store_readonly`` /
      ``runtime_error``）；
    - port：缺失端口名（无端口取 ``-``）；
    - reason_code：原始原因码（空值取 ``-``）；
    - stage：触发阶段（空值取 ``-``）；
    - exception_type：异常类型名（空值取 ``-``）；
    - repair：可执行修复短值（已脱敏，不含路径与空白）；
    - detail：白名单化的附带信息（如缺表表名），不含原始异常文本。
    """
    reason = _structured_reason(reason_code, port_name)
    repair = _STRUCTURED_REPAIR.get(reason_code, "manual")
    return (f"reason_code={reason_code or '-'} reason={reason} "
            f"stage={stage or '-'} exception_type={exception_type or '-'} "
            f"port={port_name or '-'} repair={repair} detail={detail or '-'}")


def _fail_closed(reason: str, user_hint: str,
                 *, reason_code: str = "", exc: Exception | None = None,
                 exception_type: str = "", stage: str = "",
                 missing_tables: list[str] | None = None,
                 port_name: str = "",
                 diagnostics: dict | None = None,
                 repo_key: str = "", head_branch: str = "") -> dict:
    resolved_code = reason_code or _reason_code_for_exception(exc)
    alert = {
        "event": BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT,
        "source": "pre_push_branch_guard",
        "repo_key": repo_key or _current_guard_repo,
        "head_branch": head_branch or _current_guard_branch,
        "reason_code": resolved_code,
        "exception_type": (exc.__class__.__name__ if exc is not None
                           else str(exception_type or "")),
        "error_message": _redact_fail_open(reason),
        "fail_open": False,
        "allow_result": ALLOW_RESULT_BLOCKED,
    }
    if resolved_code == REASON_CODE_LOCK_STORE_READONLY:
        fields = _resolve_lock_store_diagnostics(
            diagnostics, alert["exception_type"], exc=exc)
        if not alert["exception_type"]:
            alert["exception_type"] = fields.pop("exception_type", "")
        else:
            fields.pop("exception_type", None)
        alert.update(fields)
    if stage:
        alert["stage"] = stage
    if alert["reason_code"] == REASON_CODE_SCHEMA_MISSING:
        tables = list(missing_tables or _missing_schema_tables(
            exc if exc is not None else reason))
        if tables:
            alert["missing_tables"] = tables
    repair_hint = _repair_hint_for_reason(
        alert["reason_code"], alert.get("missing_tables"))
    exc_field = (f"，exception_type={alert['exception_type']}"
                 if alert["exception_type"] else "")
    tables_field = (f"，tables={','.join(alert['missing_tables'])}"
                    if alert.get("missing_tables") else "")
    port_name = (port_name
                 or (_unverified_port_name(exc) if exc is not None else "")
                 or _port_name_from_text(reason))
    structured = _structured_degraded_alert(
        alert["reason_code"], port_name, stage=stage,
        detail=",".join(alert.get("missing_tables") or []),
        exception_type=alert["exception_type"])
    sys.stderr.write(
        f"\n[branch-guard] BLOCKED {user_hint}"
        f"；reason_code={alert['reason_code']}{exc_field}{tables_field} [{structured}]\n")
    if alert.get("lock_store_path") or alert.get("readonly_reason"):
        sys.stderr.write(
            f"[branch-guard] 锁库诊断: lock_store_path={alert.get('lock_store_path') or '-'} "
            f"lock_store_backend={alert.get('lock_store_backend') or '-'} "
            f"readonly_reason={alert.get('readonly_reason') or '-'} "
            f"fallback_path={alert.get('fallback_path') or '-'} "
            f"exception_type={alert.get('exception_type') or '-'}\n")
    if alert.get("repair_action"):
        sys.stderr.write("[branch-guard] 修复指引: "
                         f"{_append_conclusion(str(alert['repair_action']), FAIL_CLOSED_CONCLUSION)}\n")
    else:
        sys.stderr.write("[branch-guard] 修复指引: "
                         f"{_append_conclusion(repair_hint, FAIL_CLOSED_CONCLUSION)}\n")
    try:
        log.warning(f"branch guard blocked "
                    f"{json.dumps(alert, ensure_ascii=False, sort_keys=True)}"
                    f" [{structured}]；修复指引: "
                    f"{_append_conclusion(repair_hint, FAIL_CLOSED_CONCLUSION)}")
    except Exception:
        _safe_debug("branch guard blocked log write failed")
    _audit_fail_open(alert)
    _set_guard_status(STATUS_BLOCKED, alert["reason_code"],
                      f"exception_type={alert['exception_type']}"
                      if alert["exception_type"] else "")
    return alert


def _allow_unverified() -> bool:
    return ((os.environ.get(ALLOW_UNVERIFIED_ENV) or "").strip().lower()
            in _ALLOW_UNVERIFIED_VALUES)


def _handle_guard_failure(reason: str, user_hint: str, *,
                          reason_code: str = "", exc: Exception | None = None,
                          exception_type: str = "", stage: str = "",
                          missing_tables: list[str] | None = None,
                          port_name: str = "", repo_key: str = "",
                          head_branch: str = "",
                          diagnostics: dict | None = None) -> int:
    exc_type = exception_type or (exc.__class__.__name__ if exc is not None else "")
    if _allow_unverified():
        code = reason_code or _reason_code_for_exception(exc)
        _fail_open(
            reason,
            f"守卫无法完成校验，已按 {ALLOW_UNVERIFIED_ENV}=1 显式降级放行",
            reason_code=code,
            stage=stage, port_name=port_name,
            exception_type=exc_type, diagnostics=diagnostics, exc=exc,
            missing_tables=missing_tables,
            repo_key=repo_key, head_branch=head_branch)
        return 0
    _fail_closed(reason, user_hint, reason_code=reason_code, exc=exc,
                 exception_type=exception_type, stage=stage,
                 missing_tables=missing_tables, port_name=port_name,
                 diagnostics=diagnostics,
                 repo_key=repo_key, head_branch=head_branch)
    return 1


def _reason_code_for_exception(exc: Exception | None) -> str:
    if exc is not None:
        if _is_lock_store_readonly(exc):
            return REASON_CODE_LOCK_STORE_READONLY
        if _is_missing_schema(exc):
            return REASON_CODE_SCHEMA_MISSING
        if _is_db_operational_error(exc):
            return REASON_CODE_DB_UNAVAILABLE
        if isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc, TimeoutError):
            return REASON_CODE_DEPENDENCY_TIMEOUT
        if _unverified_port_name(exc):
            return REASON_CODE_DEPENDENCY_UNAVAILABLE
    return REASON_CODE_RUNTIME_ERROR


def _is_missing_schema(exc: Exception) -> bool:
    try:
        from src.kernel.db_errors import missing_schema
        return bool(missing_schema(exc))
    except Exception as e:
        _safe_debug(f"branch guard missing_schema classifier unavailable: "
                    f"{e.__class__.__name__}: {e}")
        return False


def _redact_fail_open(message: str) -> str:
    try:
        from src.domains.runtime.engine.payload_guard import redact
        return redact(str(message or ""))
    except Exception:
        return ""


def _write_guard_audit(event_type: str, detail: dict, label: str) -> None:
    try:
        from src.domains.mgmt import public as mgmt_public
        mgmt_public.log_audit(
            event_type, user_id="0", operator_id="0", detail=detail)
    except Exception as e:
        try:
            log.warning(f"branch guard {label} audit write failed: "
                        f"{e.__class__.__name__}: {e}")
        except Exception:
            _safe_debug(f"branch guard {label} audit write failed")


def _audit_fail_open(alert: dict) -> None:
    _write_guard_audit(
        alert.get("event") or BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT,
        alert, "fail-open")


def _audit_anchor_change_event(detail: dict) -> None:
    _write_guard_audit(
        BRANCH_GUARD_ANCHOR_CHANGE_AUDIT_EVENT, detail, "anchor-change")


def _lease_lock_store_diagnostics(lease: dict) -> dict:
    return {
        "code": lease.get("reason_code", ""),
        "lock_store_path": lease.get("lock_store_path", ""),
        "backend": lease.get("lock_store_backend", ""),
        "lock_store_backend": lease.get("lock_store_backend", ""),
        "readonly_reason": lease.get("readonly_reason", ""),
        "exception_type": lease.get("exception_type", ""),
        "repair_action": lease.get("repair_action", ""),
        "fallback_path": lease.get("fallback_path", ""),
    }


def _lock_store_readonly_decision(repo_key: str, head_branch: str,
                                  reason: str = "",
                                  exception_type: str = "",
                                  diagnostics: dict | None = None,
                                  message: str = "") -> dict:
    if diagnostics is None:
        diag = _lock_store_diagnostics(reason=reason,
                                       exception_type=exception_type)
    else:
        diag = diagnostics
    diag_exc_type = str((diag or {}).get("exception_type", "") or exception_type)
    allowed = _allow_unverified()
    if allowed:
        _fail_open(
            f"branch guard lock store readonly {repo_key}:{head_branch or '-'}: {reason}",
            "[DEGRADED] 分支守卫锁库只读，已按 "
            f"{ALLOW_UNVERIFIED_ENV}=1 显式降级放行本次 push（fail-open）；"
            "跨 worker 互斥退化为本机互斥，租约/漂移校验不生效",
            reason_code=REASON_CODE_LOCK_STORE_READONLY,
            exception_type=diag_exc_type, stage="lock_store_readonly",
            diagnostics=diag, repo_key=repo_key, head_branch=head_branch)
    else:
        _fail_closed(
            f"branch guard lock store readonly {repo_key}:{head_branch or '-'}: {reason}",
            "[DEGRADED] 分支守卫锁库只读，推送已阻断"
            f"（reason_code={REASON_CODE_LOCK_STORE_READONLY}；"
            "跨 worker 互斥退化为本机互斥，不自动升回主库）",
            reason_code=REASON_CODE_LOCK_STORE_READONLY,
            exception_type=exception_type, stage="lock_store_readonly",
            diagnostics=diag, repo_key=repo_key, head_branch=head_branch)
    fields = _resolve_lock_store_diagnostics(diag, diag_exc_type)
    exc_type = fields.pop("exception_type", diag_exc_type)
    return {
        "ok": allowed,
        "allowed": allowed,
        "degraded": True,
        "fail_open": allowed,
        "reason": DEGRADED_REASON_LOCK_STORE_READONLY,
        "reason_code": REASON_CODE_LOCK_STORE_READONLY,
        "fault_class": FAULT_CLASS_INFRA,
        "exception_type": exc_type,
        "message": (
            f"[DEGRADED][{REASON_CODE_LOCK_STORE_READONLY}] 分支守卫锁库只读，"
            f"已按 {ALLOW_UNVERIFIED_ENV}=1 显式降级放行（fail-open）"
            if allowed else (message or (
                f"[DEGRADED][{REASON_CODE_LOCK_STORE_READONLY}] 分支守卫锁库只读，推送已阻断"))),
        **_lock_store_diag_payload(fields),
    }


def _apply_lock_store_readonly_decision(result: dict, repo_key: str,
                                        head_branch: str) -> dict:
    decision = _lock_store_readonly_decision(
        repo_key, head_branch,
        result.get("reason", ""), result.get("exception_type", ""),
        diagnostics=_lease_lock_store_diagnostics(result),
        message=result.get("message", ""))
    out = dict(result)
    out.update(decision)
    return out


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


def _pre_push_tmpdir_template() -> list[str]:
    return [
        '_allow_unverified() {',
        '    _au=$(printf "%s" "$BRANCH_GUARD_ALLOW_UNVERIFIED" | tr "[:upper:]" "[:lower:]" 2>/dev/null || printf "%s" "$BRANCH_GUARD_ALLOW_UNVERIFIED")',
        '    case "$_au" in 1|true|yes|on) return 0 ;; esac',
        '    return 1',
        '}',
        'ROOT="$(git rev-parse --show-toplevel 2>/dev/null || true)"',
        'STDIN_TMP=""',
        'OUT_TMP=""',
        'ERR_TMP=""',
        'W_TMP_DIR=""',
        'TMP_FILE=""',
        'TMP_ATTEMPTED=""',
        '_grape_probe_write() {',
        '    ( printf x > "$1" ) 2>/dev/null',
        '}',
        '_grape_make_tmp() {',
        '    _d="$1"',
        '    _tag="$2"',
        '    TMP_FILE=""',
        '    [ -n "$_d" ] || return 1',
        '    case "$_d" in */) _pfx="$_d" ;; *) _pfx="$_d/" ;; esac',
        '    if command -v mktemp >/dev/null 2>&1; then',
        '        TMP_FILE="$(mktemp "${_pfx}grape-pre-push-${_tag}.XXXXXX" 2>/dev/null)" || TMP_FILE=""',
        '    fi',
        '    if [ -n "$TMP_FILE" ]; then',
        '        if _grape_probe_write "$TMP_FILE"; then return 0; fi',
        '        rm -f "$TMP_FILE" 2>/dev/null || true',
        '        TMP_FILE=""',
        '    fi',
        '    _i=0',
        '    while :; do',
        '        _p="${_pfx}grape-pre-push-${_tag}.$$.$_i"',
        '        if ( set -C; : > "$_p" ) 2>/dev/null; then',
        '            if _grape_probe_write "$_p"; then TMP_FILE="$_p"; return 0; fi',
        '            rm -f "$_p" 2>/dev/null || true',
        '            return 1',
        '        fi',
        '        [ -e "$_p" ] || [ -L "$_p" ] || return 1',
        '        _i=$((_i + 1))',
        '    done',
        '}',
        '_grape_try_tmpdir() {',
        '    _raw="$1"',
        '    [ -n "$_raw" ] || return 1',
        "    _cand=\"$(printf '%s' \"$_raw\" | tr '\\\\' '/')\"",
        '    while [ "${_cand%/}" != "$_cand" ] && [ "$_cand" != "/" ]; do _cand="${_cand%/}"; done',
        '    [ -n "$_cand" ] || return 1',
        '    case ";$TMP_ATTEMPTED;" in *";$_cand;"*) return 1 ;; esac',
        '    TMP_ATTEMPTED="${TMP_ATTEMPTED}${TMP_ATTEMPTED:+;}${_cand}"',
        '    mkdir -p "$_cand" 2>/dev/null || return 1',
        '    _grape_make_tmp "$_cand" "in" || return 1',
        '    W_TMP_DIR="$_cand"',
        '    return 0',
        '}',
        '_grape_select_tmpdir() {',
        '    _grape_try_tmpdir "$TASK_TMPDIR" && return 0',
        '    _grape_try_tmpdir "$GRAPE_TASK_TMPDIR_MSYS" && return 0',
        '    _grape_try_tmpdir "$SESSION_DIR" && return 0',
        '    _grape_try_tmpdir "$GRAPE_SESSION_DIR_MSYS" && return 0',
        '    _grape_try_tmpdir "$TMPDIR" && return 0',
        '    _grape_try_tmpdir "$TEMP" && return 0',
        '    _grape_try_tmpdir "$TMP" && return 0',
        '    if [ -n "$ROOT" ]; then',
        '        _grape_try_tmpdir "$ROOT/.tmp" && return 0',
        '        _grape_try_tmpdir "$ROOT/.git" && return 0',
        '    fi',
        '    return 1',
        '}',
        '_grape_cleanup() {',
        '    [ -z "$STDIN_TMP" ] || rm -f "$STDIN_TMP" 2>/dev/null || true',
        '    [ -z "$OUT_TMP" ] || rm -f "$OUT_TMP" 2>/dev/null || true',
        '    [ -z "$ERR_TMP" ] || rm -f "$ERR_TMP" 2>/dev/null || true',
        '}',
        'if ! _grape_select_tmpdir; then',
        ('    _tmp_err="[branch-guard] ERROR guard=blocked '
         'reason=pre_push_tmpdir_unwritable reason_detail=all_candidates_unwritable '
         'attempted_dirs=${TMP_ATTEMPTED:-none} '
         'hint=无法创建可写临时目录暂存 pre-push stdin，租约/漂移校验无法执行；'
         '请检查 TMPDIR/TEMP/TMP 与工作树写权限"'),
        '    if _allow_unverified; then',
        '        echo "$_tmp_err；已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）" >&2',
        '        echo "[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable" >&2',
        f'        echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
        '        exit 0',
        '    fi',
        '    echo "$_tmp_err；推送已阻断（fail-closed）" >&2',
        '    echo "[branch-guard] STATUS=BLOCKED reason=dependency-unavailable" >&2',
        f'    echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
        '    exit 1',
        'fi',
        'STDIN_TMP="$TMP_FILE"',
        'if _grape_make_tmp "$W_TMP_DIR" "out"; then OUT_TMP="$TMP_FILE"; fi',
        'if _grape_make_tmp "$W_TMP_DIR" "err"; then ERR_TMP="$TMP_FILE"; fi',
        'trap _grape_cleanup EXIT INT TERM HUP',
        'if ! cat > "$STDIN_TMP" 2>/dev/null; then',
        ('    _stdin_err="[branch-guard] ERROR guard=blocked '
         'reason=pre_push_stdin_stage_failed '
         'tmp_dir=$W_TMP_DIR '
         'hint=无法暂存 pre-push stdin，租约/漂移校验无法执行；'
         '请检查临时目录空间与权限"'),
        '    if _allow_unverified; then',
        '        echo "$_stdin_err；已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）" >&2',
        '        echo "[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable" >&2',
        f'        echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
        '        exit 0',
        '    fi',
        '    echo "$_stdin_err；推送已阻断（fail-closed）" >&2',
        '    echo "[branch-guard] STATUS=BLOCKED reason=dependency-unavailable" >&2',
        f'    echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
        '    exit 1',
        'fi',
    ]


def render_pre_push_hook_content(wt_dir: str, repo_key: str) -> str:
    from src.domains.runtime.engine.dependency_check import (
        PRE_PUSH_GATE_SKIPPED,
        PRE_PUSH_PROBE_MISSING,
    )
    code = _hook_runtime_entry_code()
    module_root = _stable_module_root(wt_dir)
    lines = [
            "#!/bin/sh",
            HOOK_MARKER,
            HOOK_VERSION_LINE,
            f"# hook-module-rel: {_hook_module_relpath()}",
            f"# hook-module-root: {module_root}",
            f"# hook-repo-key: {repo_key}",
            f"GUARD_CODE={shlex.quote(code)}",
            *_pre_push_tmpdir_template(),
            'PY=""',
            'PYARG=""',
            'HAD_CANDIDATE=""',
            'TRIED=""',
            '_is_shim() {',
            '    _lc=$(printf "%s" "$1" | tr "\\\\" "/" | tr "[:upper:]" "[:lower:]" 2>/dev/null || printf "%s" "$1")',
            '    case "/$_lc/" in */windowsapps/*) return 0 ;; esac',
            '    return 1',
            '}',
            '_probe_py() {',
            '    _p="$1"; _a="$2"; _name="$3"',
            '    if [ -z "$_p" ]; then TRIED="$TRIED $_name=<unset>"; return 1; fi',
            '    if [ ! -x "$_p" ]; then TRIED="$TRIED $_name=$_p(not-executable)"; return 1; fi',
            '    HAD_CANDIDATE=1',
            '    if _is_shim "$_p"; then TRIED="$TRIED $_name=$_p(WindowsApps-shim)"; return 1; fi',
            '    _o=$("$_p" $_a --version 2>&1); _rc=$?',
            '    if [ "$_rc" -ne 0 ]; then TRIED="$TRIED $_name=$_p(rc=$_rc)"; return 1; fi',
            '    if [ -z "$_o" ]; then TRIED="$TRIED $_name=$_p(no-version)"; return 1; fi',
            '    PY="$_p"; PYARG="$_a"; return 0',
            '}',
            'if [ -z "$PY" ]; then _probe_py "$GRAPE_PYTHON" "" GRAPE_PYTHON; fi',
            'if [ -z "$PY" ] && [ -n "$VIRTUAL_ENV" ]; then _probe_py "$VIRTUAL_ENV/bin/python3" "" VIRTUAL_ENV; fi',
            'if [ -z "$PY" ] && [ -n "$ROOT" ]; then _probe_py "$ROOT/.venv/bin/python3" "" .venv; fi',
            'if [ -z "$PY" ] && [ "$OS" = "Windows_NT" ] && [ -n "$VIRTUAL_ENV" ]; then _probe_py "$VIRTUAL_ENV/Scripts/python.exe" "" VIRTUAL_ENV-win; fi',
            'if [ -z "$PY" ] && [ "$OS" = "Windows_NT" ] && [ -n "$ROOT" ]; then _probe_py "$ROOT/.venv/Scripts/python.exe" "" .venv-win; fi',
            'if [ -z "$PY" ] && [ "$OS" = "Windows_NT" ]; then',
            '    _P=$(command -v py 2>/dev/null || true)',
            '    if [ -n "$_P" ]; then _probe_py "$_P" "-3" "py -3"; fi',
            'fi',
            'if [ -z "$PY" ]; then _P=$(command -v python3 2>/dev/null || true); _probe_py "$_P" "" python3; fi',
            'if [ -z "$PY" ]; then _P=$(command -v python 2>/dev/null || true); _probe_py "$_P" "" python; fi',
            'LOCAL="$(dirname "$0")/pre-push.grape-local"',
            'if [ -x "$LOCAL" ]; then',
            '    DEP_STATE=""',
            '    if [ -n "$PY" ]; then',
            f'        DEP_STATE="$("$PY" $PYARG -c "$GUARD_CODE" --probe {shlex.quote(repo_key)} '
            f'"$ROOT" {shlex.quote(module_root)} < /dev/null)"',
            "    fi",
            '    LOCAL_RC=0',
            '    if [ -n "$OUT_TMP" ]; then',
            '        "$LOCAL" "$@" < "$STDIN_TMP" > "$OUT_TMP" 2>&1',
            "        LOCAL_RC=$?",
            '        cat "$OUT_TMP" >&2',
            "    else",
            '        "$LOCAL" "$@" < "$STDIN_TMP"',
            "        LOCAL_RC=$?",
            "    fi",
            '    if [ "$LOCAL_RC" -ne 0 ]; then',
            '        GATE_STATE=""',
            f'        if [ "$DEP_STATE" = "{PRE_PUSH_PROBE_MISSING}" ] && [ -n "$PY" ]; then',
            f'            GATE_STATE="$("$PY" $PYARG -c "$GUARD_CODE" --env-degrade '
            f'{shlex.quote(repo_key)} "$ROOT" {shlex.quote(module_root)} '
            f'"$LOCAL_RC" "$OUT_TMP" < /dev/null)"',
            "        fi",
            f'        if [ "$GATE_STATE" != "{PRE_PUSH_GATE_SKIPPED}" ]; then',
            '            exit "$LOCAL_RC"',
            "        fi",
            "    fi",
            "fi",
            'if [ -z "$PY" ]; then',
            '    if [ -n "$HAD_CANDIDATE" ]; then',
            ('        _py_err="[branch-guard] WARNING 未找到可用的 python 解释器（已尝试:$TRIED'
             '；需 --version 退出码 0 且有版本输出，WindowsApps 存根已排除）"'),
            '        if _allow_unverified; then',
            '            echo "$_py_err；已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）" >&2',
            '            echo "[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable" >&2',
            f'            echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
            '            exit 0',
            '        fi',
            '        echo "$_py_err；推送已阻断（fail-closed）" >&2',
            '        echo "[branch-guard] STATUS=BLOCKED reason=dependency-unavailable" >&2',
            f'        echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
            "        exit 1",
            "    fi",
            ('    _py_missing="[branch-guard] BLOCKED 未找到可用的 python 解释器'
             '（GRAPE_PYTHON/VIRTUAL_ENV/.venv 的 bin/python3 与 Scripts/python.exe、python/py -3 均未解析到）；'
             'reason_code=dependency-unavailable；请重装/升级 worker 包或设置 GRAPE_PYTHON"'),
            '    if _allow_unverified; then',
            '        echo "$_py_missing；已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）" >&2',
            '        echo "[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable" >&2',
            f'        echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
            '        exit 0',
            '    fi',
            '    echo "$_py_missing；推送已阻断（fail-closed）" >&2',
            '    echo "[branch-guard] STATUS=BLOCKED reason=dependency-unavailable" >&2',
            f'    echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
            "    exit 1",
            "fi",
            'if [ -n "$ERR_TMP" ]; then',
            f'    "$PY" $PYARG -c "$GUARD_CODE" {shlex.quote(repo_key)} "$ROOT" '
            f'    {shlex.quote(module_root)} < "$STDIN_TMP" 2>"$ERR_TMP"',
            "else",
            f'    "$PY" $PYARG -c "$GUARD_CODE" {shlex.quote(repo_key)} "$ROOT" '
            f'    {shlex.quote(module_root)} < "$STDIN_TMP"',
            "fi",
            'RC=$?',
            'if [ -s "$ERR_TMP" ]; then cat "$ERR_TMP" >&2; fi',
            'if [ "$RC" -ne 0 ] && [ "$RC" -ne 1 ]; then',
            '    _err_summary=""',
            '    if [ -s "$ERR_TMP" ]; then IFS= read -r _err_summary < "$ERR_TMP"; fi',
            ('    _rc_err="[branch-guard] WARNING 守卫解释器调用失败（解释器=$PY $PYARG，'
             '退出码=$RC，stderr摘要=$_err_summary）"'),
            '    if _allow_unverified; then',
            '        echo "$_rc_err；已按 BRANCH_GUARD_ALLOW_UNVERIFIED=1 显式降级放行本次 push（fail-open）" >&2',
            '        echo "[branch-guard] STATUS=GUARD_DEGRADED reason=dependency-unavailable" >&2',
            f'        echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
            '        exit 0',
            '    fi',
            '    echo "$_rc_err；推送已阻断（fail-closed）" >&2',
            '    echo "[branch-guard] STATUS=BLOCKED reason=dependency-unavailable" >&2',
            f'    echo {shlex.quote("[branch-guard] 修复指引: " + HOOK_DEGRADED_REPAIR_HINT)} >&2',
            "    exit 1",
            "fi",
            'exit "$RC"',
            "",
    ]
    return "\n".join(lines)


def hook_template_version_violations(content: str) -> list[str]:
    lines = [ln for ln in (content or "").splitlines()
             if ln.startswith("# hook-template-version:")]
    expected = f"# hook-template-version: {HOOK_TEMPLATE_VERSION}"
    if lines != [expected]:
        return [f"version line {lines!r} != {expected!r}"]
    return []


def assert_hook_template_version(content: str) -> None:
    violations = hook_template_version_violations(content)
    if violations:
        raise RuntimeError(
            "branch guard hook template version mismatch: " + "; ".join(violations))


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
            except Exception as e:
                log.debug(f"existing hook probe failed {repo_key}: {e}")
        content = render_pre_push_hook_content(wt_dir, repo_key)
        with open(hook_path, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            os.chmod(hook_path, 0o755)
        except Exception as e:
            log.debug(f"chmod branch-guard hook failed {hook_path}: {e}")
        return True
    except Exception as e:
        _hook_not_upgraded(repo_key, wt_dir, f"{e.__class__.__name__}: {e}")
        return False


def _stage_structured_alerts(issues: list) -> list[str]:
    alerts: list[str] = []
    for issue in issues:
        stage = str((issue or {}).get("stage") or "")
        if not stage.endswith(":missing_schema"):
            continue
        alert = _structured_degraded_alert(
            REASON_CODE_SCHEMA_MISSING, "", stage=stage.split(":")[0])
        if alert not in alerts:
            alerts.append(alert)
    return alerts


def _emit_stage_degrade_alert(repo_key: str, issues: list) -> None:
    stages = []
    for issue in issues:
        stage = str((issue or {}).get("stage") or "")
        if stage and stage not in stages:
            stages.append(stage)
    release_only = bool(stages) and all(
        s.startswith("release_lease") for s in stages)
    tail = ("推送已完成但本地租约释放校验失败" if release_only
            else "本次推送未包含该校验")
    hint = f"分支守卫环节降级（{'/'.join(stages) or 'unknown'}），{tail}"
    lines = [hint] + _stage_structured_alerts(issues)
    _safe_debug(f"branch guard degraded stages={stages} repo_key={repo_key}")
    try:
        for line in lines:
            sys.stderr.write(f"[branch-guard] {line}\n")
        sys.stderr.flush()
    except Exception:
        pass
    try:
        log.warning(f"branch guard degraded repo_key={repo_key} "
                    + " | ".join(lines))
    except Exception:
        return


_current_guard_branch = ""
_current_guard_repo = ""


def _set_current_guard_branch(branch: str) -> None:
    global _current_guard_branch
    _current_guard_branch = branch or ""


def _set_current_guard_repo(repo_key: str) -> None:
    global _current_guard_repo
    _current_guard_repo = repo_key or ""


def hook_main(argv: list | None = None) -> int:
    global _current_guard_branch, _current_guard_repo
    _current_guard_branch = ""
    _current_guard_repo = ""
    _reset_lock_store_degraded()
    clear_pr_query_cache()
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    _set_current_guard_repo(repo_key)
    issues: list = []
    rc = 0
    outcome: dict = {}
    token = _guard_issue_sink.set(issues)
    outcome_token = _guard_outcome_ctx.set(outcome)
    try:
        try:
            rc = _hook_main(argv)
        except Exception as e:
            failed_stages = [str((i or {}).get("stage") or "") for i in issues]
            issues.clear()
            if isinstance(e, BranchGuardStateError):
                code = e.reason_code
                exc_type = e.exception_type or e.__class__.__name__
            else:
                if _is_lock_store_readonly(e) or _lock_store_degraded():
                    if _is_lock_store_readonly(e) or not _lock_store_degraded():
                        _mark_lock_store_degraded(str(e), e.__class__.__name__)
                    code = REASON_CODE_LOCK_STORE_READONLY
                else:
                    code = _state_error_code(e)
                exc_type = e.__class__.__name__
            if code == REASON_CODE_LOCK_STORE_READONLY:
                decision = _lock_store_readonly_decision(
                    repo_key, _current_guard_branch, str(e), exc_type)
                rc = 0 if decision["allowed"] else 1
            else:
                if code == REASON_CODE_DEPENDENCY_UNAVAILABLE:
                    _ensure_guard_ports_bound()
                port_name = _unverified_port_name(e)
                user_hint = ("分支守卫无法完成校验（依赖/缺表/运行异常），推送已阻断")
                if code == REASON_CODE_DB_UNAVAILABLE:
                    user_hint = _db_unavailable_message() + "\n" + FAIL_CLOSED_CONCLUSION
                elif code == REASON_CODE_DEPENDENCY_UNAVAILABLE and port_name:
                    user_hint = _unverified_message(port_name) + "\n推送已阻断"
                stage = "hook_fallback"
                for failed_stage in failed_stages:
                    if failed_stage.endswith(":missing_schema"):
                        stage = failed_stage.split(":")[0]
                        break
                rc = _handle_guard_failure(
                    f"branch guard hook failed {e.__class__.__name__}: {e}",
                    user_hint,
                    reason_code=code, exc=e, exception_type=exc_type,
                    stage=stage, port_name=port_name,
                    repo_key=repo_key, head_branch=_current_guard_branch)
    finally:
        _guard_issue_sink.reset(token)
        _guard_outcome_ctx.reset(outcome_token)
    stages = sorted({str((i or {}).get("stage") or "") for i in issues} - {""})
    if issues:
        if rc == 0:
            _emit_stage_degrade_alert(repo_key, list(issues))
        else:
            _joined = ", ".join(stages)
            _alerts = _stage_structured_alerts(issues)
            _extra = (" [" + "; ".join(_alerts) + "]") if _alerts else ""
            try:
                log.warning(f"branch guard errors aggregated (push blocked separately) "
                            f"{repo_key}: {_joined}{_extra}")
            except Exception as e:
                sys.stderr.write(f"\n[branch-guard] WARNING guard errors aggregated "
                                 f"{repo_key}: {_joined}{_extra} "
                                 f"({e.__class__.__name__}: {e})\n")
    elif rc == 0 and outcome.get("checked") and not outcome.get("fail_open"):
        sys.stderr.write("[branch-guard] guard=passed\n")
    status = outcome.get("status")
    reason = outcome.get("reason") or ""
    extra = outcome.get("extra", "")
    if not status:
        if rc != 0:
            status, reason = STATUS_BLOCKED, reason or "push_blocked"
        elif issues:
            status, reason = STATUS_GUARD_DEGRADED, "guard_degraded_stages"
            extra = f"stages={','.join(stages)}" if stages else ""
        elif outcome.get("fail_open"):
            status, reason = STATUS_GUARD_DEGRADED, "guard_fail_open"
        else:
            status, reason = STATUS_PASS, "ok"
    _emit_status_line(status, reason, extra)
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
    except Exception as e:
        log.warning(f"branch guard delivery baseline backfill error {repo_key}: {e}")
        return {"ok": False, "needed": False, "reason": "hook_error",
                "message": f"[{ERR_CODE_BASELINE_PUSH_FAILED}] 交付基线补推自身异常"
                           f"（{e.__class__.__name__}），本次 push 已阻断"}


def _hook_main(argv: list | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    repo_key = args[0] if len(args) > 0 else ""
    if not repo_key:
        return 0
    _set_current_guard_repo(repo_key)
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
    _mark_guard_checked()

    deps = _repair_and_recheck_guard_deps()
    if not deps.get("ok"):
        _set_current_guard_branch(refs[0][0] if refs else "")
        problems = ", ".join(deps.get("problems") or [])
        missing_modules = list(deps.get("missing_modules") or [])
        missing_ports = list(deps.get("missing_ports") or [])
        port_name = missing_ports[0] if missing_ports else ""
        baseline_refs = [p for p, _l, _r in refs
                         if _classify_branch_strength(p) == "baseline"]
        if baseline_refs:
            _record_guard_degraded(GUARD_DEP_UNAVAILABLE_REASON, "baseline")
            return _handle_guard_failure(
                f"branch guard dependency unavailable (baseline) {repo_key}: "
                f"branches={','.join(baseline_refs)} problems={problems}",
                "分支守卫依赖不可用（fail-closed），本次包含基线分支 "
                f"({', '.join(baseline_refs)})，为避免绕过基线保护保持阻断；"
                f"缺失项：{problems or 'unknown'}；请重装/升级 worker 包补齐依赖后重试",
                reason_code=REASON_CODE_DEPENDENCY_UNAVAILABLE,
                stage="dependency_check",
                port_name=port_name,
                repo_key=repo_key, head_branch=_current_guard_branch)
        _record_guard_degraded(GUARD_DEP_UNAVAILABLE_REASON, "dev")
        if missing_modules:
            missing_files = "、".join(m.replace(".", "/") + ".py" for m in missing_modules)
            return _handle_guard_failure(
                "branch guard dependency missing: " + "; ".join(missing_modules),
                f"分支守卫依赖缺失（缺失文件：{missing_files}），推送已阻断；"
                "请在 worker 安装根目录核对这些文件并重装/升级 worker 包",
                reason_code=REASON_CODE_DEPENDENCY_UNAVAILABLE,
                stage="dependency_check",
                repo_key=repo_key, head_branch=_current_guard_branch)
        if ("distributed_locks" in (deps.get("problems") or [])
                and _distributed_locks_table_missing()):
            return _handle_guard_failure(
                "branch guard dependency missing: distributed_locks table absent",
                "分支守卫依赖缺失（distributed_locks 锁表缺失，schema-missing），推送已阻断；"
                "请重装/升级 worker 包或在 worker 安装根目录核对锁库迁移",
                reason_code=REASON_CODE_SCHEMA_MISSING,
                stage="dependency_check",
                repo_key=repo_key, head_branch=_current_guard_branch)
        if ("distributed_locks" in (deps.get("problems") or [])
                and _distributed_locks_store_readonly()):
            _reset_lock_store_degraded()
            pass
        else:
            return _handle_guard_failure(
                "branch guard dependency missing: " + (problems or "unknown"),
                f"分支守卫依赖不可用（{problems or 'unknown'}），推送已阻断；"
                "请重装/升级 worker 包补齐 kernel port 依赖",
                reason_code=REASON_CODE_DEPENDENCY_UNAVAILABLE,
                stage="dependency_check",
                port_name=port_name,
                repo_key=repo_key, head_branch=_current_guard_branch)

    held: list[str] = []
    repo_dir = _hook_repo_dir()

    _hook_refs_ctx.set(refs)
    _terminal_cache: dict = {}
    _cleanup_head_refs: list[str] = []
    for pushed, local_sha, remote_sha in refs:
        _mismatch = check_pushed_head_ref(pushed, repo_dir,
                                          repo_key=repo_key,
                                          remote_sha=remote_sha,
                                          terminal_cache=_terminal_cache)
        if _mismatch.get(MARKER_PR_HEAD_CLEANUP_KEY):
            _cleanup_head_refs.append(_mismatch[MARKER_PR_HEAD_CLEANUP_KEY])
        if _mismatch.get("checked") and not _mismatch.get("ok"):
            _block(f"branch guard blocked push {repo_key}:{pushed}: "
                   f"reason={_mismatch.get('reason')} head_ref={_mismatch.get('head_ref') or '-'}",
                   _mismatch.get("message") or "branch head.ref mismatch",
                   code=ERR_CODE_HEAD_REF_MISMATCH,
                   reason=str(_mismatch.get("reason") or "head_ref_mismatch"))
            return 1
    for _hr in _cleanup_head_refs:
        _clear_marker_pr_head(repo_dir, _hr, repo_key=repo_key)
    try:
        for pushed, local_sha, remote_sha in refs:
            _set_current_guard_branch(pushed)
            lease = acquire_branch_lease(
                repo_key, pushed,
                expected_remote_sha=_initial_expected(repo_key, pushed, remote_sha))
            if lease.get("reason_code") == REASON_CODE_LOCK_STORE_READONLY:
                decision = _lock_store_readonly_decision(
                    repo_key, pushed, lease.get("reason", ""),
                    lease.get("exception_type", ""),
                    diagnostics=_lease_lock_store_diagnostics(lease),
                    message=lease.get("message", ""))
                return 0 if decision["allowed"] else 1
            if not lease.get("ok"):
                reason_code = lease.get("reason_code", "")
                if reason_code in FAIL_OPEN_REASON_CODES:
                    return _handle_guard_failure(
                        f"branch lease rejected {repo_key}:{pushed}: "
                        f"reason={REASON_BRANCH_LEASE_REJECTED} "
                        f"cause={lease.get('reason', 'guard_unavailable')} "
                        f"reason_code={reason_code}",
                        lease.get("message") or "branch lease unavailable",
                        reason_code=reason_code,
                        exception_type=lease.get("exception_type", ""),
                        stage="acquire",
                        missing_tables=lease.get("missing_tables"),
                        port_name=lease.get("port", ""),
                        repo_key=repo_key, head_branch=pushed)
                _block(f"branch lease rejected {repo_key}:{pushed}: "
                       f"reason={REASON_BRANCH_LEASE_REJECTED} "
                       f"cause={lease.get('reason', 'branch_locked')} "
                       f"{lease.get('message', 'branch locked')}",
                       lease.get("message", "branch locked"),
                       code=lease.get("code") or ERR_CODE_VERIFICATION_FAILED,
                       reason=str(lease.get("reason") or "branch_locked"))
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
                           code=_wf.get("error_code") or _wf.get("code")
                           or ERR_CODE_VERIFICATION_FAILED,
                           reason=str(_wf.get("reason") or "workflow_scope_missing"))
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
                apply_marker_pr_head_cleanup(verdict, repo_dir, repo_key=repo_key)
                log_msg = (f"branch guard blocked push {repo_key}:{pushed}: "
                           f"reason={REASON_BRANCH_LEASE_REJECTED} "
                           f"cause={verdict.get('reason')}")
                if verdict.get("reason") == "remote_drift":
                    log_msg += " " + _drift_log_fields(verdict)
                if verdict.get("reason_code") == REASON_CODE_LOCK_STORE_READONLY:
                    decision = _lock_store_readonly_decision(
                        repo_key, pushed, log_msg,
                        verdict.get("exception_type", ""),
                        diagnostics=_lease_lock_store_diagnostics(verdict),
                        message=verdict.get("message", ""))
                    return 0 if decision["allowed"] else 1
                if verdict.get("reason_code") in FAIL_OPEN_REASON_CODES:
                    return _handle_guard_failure(
                        log_msg,
                        verdict.get("message") or "push blocked",
                        reason_code=verdict.get("reason_code", ""),
                        exception_type=verdict.get("exception_type", ""),
                        stage="check_push",
                        missing_tables=verdict.get("missing_tables"),
                        port_name=verdict.get("port", ""),
                        repo_key=repo_key, head_branch=pushed)
                else:
                    _block(log_msg, verdict.get("message") or "push blocked",
                           code=verdict.get("code") or ERR_CODE_VERIFICATION_FAILED,
                           reason=str(verdict.get("reason") or "push_blocked"))
                return 1
            _snap = check_target_base_snapshot(
                repo_key, pushed, local_sha, repo_dir)
            if not _snap.get("allowed"):
                _block(
                    f"branch guard base snapshot mismatch {repo_key}:{pushed}: "
                    f"reason={_snap.get('reason')} "
                    f"snapshot={str(_snap.get('snapshot') or '')[:12]}",
                    _snap.get("message") or "base snapshot mismatch",
                    code=_snap.get("code") or ERR_CODE_VERIFICATION_FAILED,
                    reason=str(_snap.get("reason") or "base_snapshot_mismatch"))
                return 1
            # Issue #7120：交付分支必须以派发快照为基线，否则推送会覆盖分叉结果。
            _snap = check_target_base_snapshot(
                repo_key, pushed, local_sha, repo_dir)
            if not _snap.get("allowed"):
                _block(
                    f"branch guard base snapshot mismatch {repo_key}:{pushed}: "
                    f"reason={_snap.get('reason')} "
                    f"snapshot={str(_snap.get('snapshot') or '')[:12]}",
                    _snap.get("message") or "base snapshot mismatch",
                    code=_snap.get("code") or ERR_CODE_VERIFICATION_FAILED)
                return 1
            if _snap.get("reason") == "cannot_verify":
                # 不可判定按 fail-open：只落结构化日志，不追加 stderr 结论行
                # （#2890：每次 push 仅一条 [branch-guard] 用户可见结论）。
                log.warning(f"branch guard base snapshot cannot verify "
                            f"{repo_key}:{pushed}: {_snap.get('cannot_verify')}")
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
                       code=ERR_CODE_BASELINE_PUSH_FAILED,
                       reason=str(_reason))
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
                if _is_missing_schema(e):
                    _guard_stage_failed(
                        "release_lease:missing_schema",
                        f"branch guard release lease failed {repo_key}:{pushed}: {e}")
                else:
                    with contextlib.suppress(Exception):
                        log.warning(f"branch guard release lease failed {repo_key}:{pushed}: {e}")
                    sys.stderr.write(f"\n[branch-guard] WARNING release lease failed "
                                     f"{pushed}: {e}\n")


def _block(log_message: str, user_message: str, code: str = "", reason: str = "") -> None:
    _set_guard_status(STATUS_BLOCKED, reason or code or "push_blocked")
    tag = f"[{code}] " if code else ""
    with contextlib.suppress(Exception):
        log.warning(f"{tag}{log_message}" if tag else log_message)
    user_tag = tag if tag and not user_message.startswith(tag) else ""
    sys.stderr.write(f"\n[branch-guard] {user_tag}{user_message}\n")
    sys.stderr.write(f"[branch-guard] 修复指引：{HOOK_DEGRADED_REPAIR_HINT}\n")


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
