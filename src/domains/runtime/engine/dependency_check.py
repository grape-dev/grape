import contextlib
import errno
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from src.kernel.workspace_errors import WorkspaceErrorCode

log = logging.getLogger("devops-bot")


class DependencyError(Exception):

    def __init__(self, missing: list[str], *, workspace_error: dict | None = None):
        self.missing = missing
        self.workspace_error = workspace_error or {}
        details = "; ".join(missing)
        super().__init__(f"dependency check failed: {details}")


WORKSPACE_PATH_CODE = WorkspaceErrorCode.WORKSPACE_PATH.value
WORKSPACE_PERMISSION_CODE = WorkspaceErrorCode.WORKSPACE_PERMISSION.value
_WORKSPACE_PERMISSION_ERRNOS = frozenset((
    errno.EACCES, errno.EPERM, errno.EROFS))


def _redact_workspace_text(value) -> str:
    from src.domains.runtime.agents.failure_info import redact_failure_text
    return redact_failure_text(value)


class WorkspacePreflightError(RuntimeError):

    def __init__(self, error_type: str, path: str, reason: str, *,
                 original_error: Exception | None = None, workspace: str = "",
                 root: str = "", expected: str = "", actual: str = "",
                 permission: str = ""):
        self.error_type = error_type
        self.path = path
        self.reason = reason
        self.original_error = original_error
        self.workspace = workspace or path
        self.root = root
        self.expected = expected
        self.actual = actual
        self.permission = permission
        self.original_exception = (
            _redact_workspace_text(f"{type(original_error).__name__}: {original_error}")
            if original_error is not None else "")
        orig = f" ({self.original_exception})" if self.original_exception else ""
        super().__init__(
            f"[{error_type}] workspace={self.workspace} error_code={error_type}: "
            f"{reason}{orig}")

    def to_dict(self) -> dict:
        return {
            "error_type": self.error_type,
            "error_code": self.error_type,
            "workspace": self.workspace,
            "path": self.path,
            "permission": self.permission,
            "reason": self.reason,
            "root": self.root,
            "expected": self.expected,
            "actual": self.actual,
            "original_exception": self.original_exception,
        }


def workspace_preflight_failure(exc: DependencyError) -> dict:
    we = getattr(exc, "workspace_error", None)
    if not isinstance(we, dict) or not we:
        return {}
    code = str(we.get("error_code") or we.get("error_type") or WORKSPACE_PATH_CODE)
    message = _redact_workspace_text(str(exc))
    frame = {
        "frame_type": "error",
        "error_type": code,
        "error_code": code,
        "phase": "workspace",
        "message": message,
        "error_kind": code,
        "error_source": "worker_preflight",
    }
    for key in ("workspace", "path", "permission", "reason", "root",
                "expected", "actual", "original_exception"):
        val = we.get(key)
        if val not in (None, ""):
            frame[key] = val
    return {
        "_error_code": code,
        "error_type": code,
        "workspace_error": we,
        "error_frames": [frame],
        "diagnostics": [dict(we, message=message)],
    }


def _workspace_error_type_for_exc(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return WORKSPACE_PERMISSION_CODE
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in _WORKSPACE_PERMISSION_ERRNOS:
        return WORKSPACE_PERMISSION_CODE
    return WORKSPACE_PATH_CODE


def _probe_workspace_dir(path: str, *, purpose: str, root: str,
                        create: bool = False) -> WorkspacePreflightError | None:
    expected = f"{purpose} directory exists and is writable"
    if not path:
        return WorkspacePreflightError(
            WORKSPACE_PATH_CODE, "", f"{purpose} path is empty",
            workspace=path, root=root, expected=expected, actual="empty",
            permission="write")
    if create:
        try:
            os.makedirs(path, exist_ok=True)
        except Exception as exc:
            return WorkspacePreflightError(
                _workspace_error_type_for_exc(exc), path,
                f"cannot create {purpose} directory", original_error=exc,
                workspace=path, root=root, expected=expected,
                actual=_redact_workspace_text(f"{type(exc).__name__}: {exc}"),
                permission="write")
    if not os.path.isdir(path):
        return WorkspacePreflightError(
            WORKSPACE_PATH_CODE, path, f"{purpose} path is not a directory",
            workspace=path, root=root, expected=expected,
            actual="not a directory", permission="write")
    if not os.access(path, os.W_OK | os.X_OK):
        return WorkspacePreflightError(
            WORKSPACE_PERMISSION_CODE, path,
            f"{purpose} directory is not writable",
            workspace=path, root=root, expected=expected,
            actual="not writable", permission="write")
    return None


def check_task_workspace(cwd: str, *, root: str = "",
                         skill_dir: str = "") -> list[WorkspacePreflightError]:
    from src.domains.runtime.engine.os_adapter import resolve_task_root
    _root = root or resolve_task_root()
    errors: list[WorkspacePreflightError] = []
    root_err = _probe_workspace_dir(
        _root, purpose="task root", root=_root, create=True)
    if root_err:
        errors.append(root_err)
    if cwd and os.path.normpath(cwd) != os.path.normpath(_root):
        cwd_err = _probe_workspace_dir(
            cwd, purpose="task workspace", root=_root, create=True)
        if cwd_err:
            errors.append(cwd_err)
    if skill_dir:
        if os.path.exists(skill_dir):
            skill_err = _probe_workspace_dir(
                skill_dir, purpose="skill", root=_root, create=False)
            if skill_err:
                errors.append(skill_err)
            if not skill_err:
                skill_md = os.path.join(skill_dir, "SKILL.md")
                if os.path.exists(skill_md) and not os.access(skill_md, os.R_OK):
                    errors.append(WorkspacePreflightError(
                        WORKSPACE_PERMISSION_CODE, skill_md,
                        "SKILL.md is not readable",
                        workspace=skill_dir, root=_root,
                        expected="SKILL.md readable", actual="not readable",
                        permission="read"))
    return errors


_WORKSPACE_GIT_AGENTS = ("vod", "issue", "coding", "qa", "sre")
_WORKSPACE_DELIVERY_AGENTS = ("coding", "sre")
from src.domains.runtime.engine.skill_materialize import (
    CLI_REFERENCE_ROLES as _CLI_AGENTS,
)
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

_GIT_READONLY_DEGRADE_HINT = (
    "workspace git metadata is read-only and could not be relocated to a session-writable "
    "git dir, so git fetch/commit/push cannot proceed. Degradation: provide a preset "
    "worktree whose gitdir is writable or on the same writable volume as the session "
    "workspace (Issue #2245/#3442), or clone into the session workspace and push with an "
    "explicit lease `git push --force-with-lease=<branch>:<remote-sha> origin HEAD` "
    "(Issue #4972).")
_MAVEN_READONLY_DEGRADE_HINT = (
    "Maven workspace cache is not writable, so ./mvnw / mvn -o would fail with "
    "`Read-only file system` or `not cached`. Degradation: make the session workspace "
    "writable, point MAVEN_OPTS=-Dmaven.repo.local at a writable path, or copy .m2 and run "
    "the test within the same command; optionally set GRAPE_MAVEN_SEED_HOME to a readable "
    "seed cache (Issue #5176).")
_WORKSPACE_MISSING_DEGRADE_HINT = (
    "workspace git dir is missing (the worktree was never created). This is not a "
    "read-only session: provision a preset worktree with a valid .git, or rebuild the "
    "workspace before running git/build commands (Issue #3482).")
# Issue #7600：pnpm store 不可写只告警不阻断（fail-open）——仅影响 Node 依赖安装，
# 且业务侧可用 --config.store-dir 指到可写路径；阻断会误伤同一机器上的非 Node 任务。
# 探活在任务 env 装配阶段（executor）触发并引用这条降级提示，故公开导出。
PNPM_STORE_READONLY_DEGRADE_HINT = (
    "pnpm store is not writable, so `pnpm install` / `pnpm -r typecheck|test` would fail "
    "with `ENOENT mkdir .../pnpm/store` or `Read-only file system`. Degradation: pass "
    "`--config.store-dir=<writable path>` (or export pnpm_config_store_dir=<writable path>, "
    "npm_config_store_dir=<writable path> for older toolchains); the task env normally "
    "points it at <TASK_TMPDIR>/pnpm-store (Issue #7600).")

ENV_NATIVE_BINARY_TARGETS = "GRAPE_NATIVE_BINARY_TARGETS"
ENV_NATIVE_ARCH_CHECK_HOME = "GRAPE_NATIVE_ARCH_CHECK_HOME"
LOCK_STORE_READONLY_CODE = "lock_store_readonly"
LOCK_STORE_PROBE_FAILED_CODE = "lock_store_probe_failed"
LOCK_STORE_RECOVERY_HINT = (
    "锁库恢复指引：确认运行用户对锁库路径及其父目录可写（chown/chmod u+rw）、"
    "锁库所在文件系统非只读挂载，或通过 DEVOPS_DB_PATH 指向可写卷；依赖/装配异常或"
    "仍不可写时重装/升级 worker 包并重新执行自检")


def _lock_store_diagnostic(probe: dict) -> dict:
    repair = str(probe.get("repair_action") or "")
    cause = str(probe.get("readonly_reason") or "")
    default_code = (LOCK_STORE_READONLY_CODE if probe.get("readonly")
                    else LOCK_STORE_PROBE_FAILED_CODE)
    return {
        "code": probe.get("code") or default_code,
        "lock_store_path": str(probe.get("lock_store_path") or ""),
        "lock_store_backend": str(probe.get("backend") or ""),
        "readonly_reason": cause,
        "exception_type": str(probe.get("exception_type") or ""),
        "repair_action": repair,
        "fallback_path": str(probe.get("fallback_path") or ""),
        "error": str(probe.get("error") or "")[:500],
    }


def format_lock_store_diagnostic(diag: dict) -> str:
    text = (
        f"{diag.get('code') or LOCK_STORE_READONLY_CODE}: "
        f"lock_store_path={diag.get('lock_store_path') or '-'} "
        f"backend={diag.get('lock_store_backend') or '-'} "
        f"readonly_reason={diag.get('readonly_reason') or '-'} "
        f"exception_type={diag.get('exception_type') or '-'} "
        f"repair={diag.get('repair_action') or '-'}")
    if diag.get("error"):
        text += f" error={diag.get('error')}"
    return text


def _probe_failure_health(detail: str, exception_type: str = "") -> dict:
    diag = {
        "code": LOCK_STORE_PROBE_FAILED_CODE,
        "lock_store_path": "",
        "lock_store_backend": "",
        "readonly_reason": "",
        "exception_type": exception_type,
        "repair_action": LOCK_STORE_RECOVERY_HINT,
        "fallback_path": "",
        "error": detail[:500],
    }
    return {"ok": False, "status": "unknown", "lock_store_path": "",
            "backend": "", "diagnostic": diag,
            "detail": format_lock_store_diagnostic(diag)}


def probe_lock_store_health(probe_fn=None) -> dict:
    if probe_fn is None:
        from src.domains.runtime import lock_store as _ls
        probe_fn = _ls.probe_writable
    try:
        probe = probe_fn()
    except Exception as e:
        log.warning(f"lock store health probe failed: "
                    f"{e.__class__.__name__}: {e}")
        return _probe_failure_health(f"{e.__class__.__name__}: {e}",
                                     e.__class__.__name__)
    if not isinstance(probe, dict):
        return _probe_failure_health("invalid_probe_result")
    if probe.get("readonly"):
        diag = _lock_store_diagnostic(probe)
        msg = format_lock_store_diagnostic(diag)
        try:
            log.error(f"Dependency lock store unreadable: {msg}")
        except Exception:
            pass
        return {"ok": False, "status": "readonly",
                "lock_store_path": diag["lock_store_path"],
                "backend": diag["lock_store_backend"],
                "diagnostic": diag, "detail": msg}
    if probe.get("writable"):
        return {"ok": True, "status": "writable",
                "lock_store_path": str(probe.get("lock_store_path") or ""),
                "backend": str(probe.get("backend") or ""),
                "diagnostic": None, "detail": ""}
    diag = _lock_store_diagnostic(probe)
    if not diag.get("repair_action"):
        diag["repair_action"] = LOCK_STORE_RECOVERY_HINT
    msg = format_lock_store_diagnostic(diag)
    try:
        log.warning(f"lock store health probe did not report writable: {msg}")
    except Exception:
        pass
    return {"ok": False, "status": "unknown",
            "lock_store_path": diag["lock_store_path"],
            "backend": diag["lock_store_backend"],
            "diagnostic": diag, "detail": msg}


def ensure_lock_store_health(log_sink=None, attempt_repair: bool = True,
                             probe_fn=None) -> dict:
    if attempt_repair:
        try:
            from src.domains.runtime import lock_store as _ls
            repair = _ls.ensure_main_tables()
        except Exception as e:
            log.warning(f"lock store table initialization failed (skipped): "
                        f"{e.__class__.__name__}: {e}")
            repair = {}
        if isinstance(repair, dict) and repair.get("readonly"):
            diag = _lock_store_diagnostic(repair)
            msg = ("lock-store readonly: " + format_lock_store_diagnostic(diag))
            if log_sink is not None:
                log_sink(msg)
            else:
                log.error(msg)
            return {"ok": False, "status": "readonly",
                    "lock_store_path": diag["lock_store_path"],
                    "backend": diag["lock_store_backend"],
                    "diagnostic": diag, "detail": format_lock_store_diagnostic(diag)}
        if isinstance(repair, dict) and repair.get("ok") is False and repair.get("error"):
            log.warning(f"lock store table initialization failed: "
                        f"{repair.get('exception_type') or 'Error'}: {repair.get('error')}")
    result = probe_lock_store_health(probe_fn=probe_fn)
    if not result.get("ok"):
        label = result.get("status") or "unknown"
        msg = (f"lock-store {label}: "
               + format_lock_store_diagnostic(result.get("diagnostic") or {}))
        if log_sink is not None:
            log_sink(msg)
        else:
            log.error(msg)
    return result

ANDROID_TOOLCHAIN_CHECKER = "scripts/check_gradle_android_env.py"
ANDROID_GRADLE_BUILD_FILES = (
    "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
ANDROID_GRADLE_PLUGINS = (
    "com.android.application", "com.android.library", "com.android.test",
    "com.android.dynamic-feature")
ANDROID_PROJECT_SCAN_DEPTH = 2
ANDROID_PROJECT_SKIP_DIRS = ("build", "node_modules")
ANDROID_BUILD_FILE_READ_LIMIT = 256 * 1024
ANDROID_TOOLCHAIN_CHECK_TIMEOUT = 30.0
ANDROID_VERSION_CATALOG = "gradle/libs.versions.toml"
ANDROID_VERSION_CATALOG_ALIAS_REF = re.compile(
    r"alias\s*\(\s*libs\s*\.\s*plugins\s*\.([A-Za-z0-9_.]+)\s*\)")
_TOML_SECTION = re.compile(r"^\[([^\]]+)\]$")
_TOML_PLUGIN_ID = re.compile(r"\bid\s*=\s*[\"']([^\"']+)[\"']")
_TOML_QUOTED = re.compile(r"[\"']([^\"']+)[\"']")


class LLMCredentialInjectionError(Exception):

    def __init__(self, task_id: str = "", stage: str = "", source: str = "env_error",
                 cause: str = ""):
        self.task_id = task_id
        self.stage = stage
        self.source = source
        self.cause = cause
        super().__init__(
            f"llm_cred_missing: source={source} task={task_id} stage={stage} cause={cause}")

    def log_line(self) -> str:
        return (f"llm_cred_missing: source={self.source} task={self.task_id} "
                f"stage={self.stage} cause={self.cause}")


def _prompt_diagnostics(task: dict) -> tuple[str, str]:
    _env = task.get("env_extra")
    if isinstance(_env, str):
        try:
            _env = json.loads(_env)
        except Exception:
            return "none", ""
    if not isinstance(_env, dict):
        return "none", ""
    _raw = _env.get("_GRAPE_PROMPT_DIAG")
    if isinstance(_raw, dict):
        _diag = _raw
    elif isinstance(_raw, str) and _raw.strip():
        try:
            _diag = json.loads(_raw)
        except Exception:
            return "none", ""
    else:
        return "none", ""
    if not isinstance(_diag, dict):
        return "none", ""
    _source = str(_diag.get("prompt_source") or "none") or "none"
    _miss = str(_diag.get("fallback_missed_reason") or "")
    return _source, _miss


_CLI_MISSING_HINT = (
    "runtime CLI dependency missing: the skill's commands are `grape ...` calls, but the "
    "agent can install/download the CLI itself following the bound skill's instructions, "
    "so this is a warning only, not a startup gate. Degradation: install/reinstall the "
    "worker CLI (`install-worker.sh`), or put `grape` on PATH (or GRAPE_CLI_BIN) of the "
    "worker process to avoid the agent-side install round trip (Issue #7052).")


def probe_cli_dependency() -> dict:
    from src.domains.runtime.engine import cli_version_guard as _cv
    from src.kernel.cli_version import resolve_cli_binary
    raw = (os.environ.get("GRAPE_CLI_BIN") or "").strip() or "grape"
    exe = resolve_cli_binary(raw) or ""
    if not exe:
        return {"status": "missing", "binary": raw, "version": "",
                "floor": _cv.format_version(_cv.intercept_floor())}
    version = _cv.probe_cli_version(exe) or ""
    _chk = _cv.check(version=version)
    _status = _chk.get("status") or "unknown"
    if _status not in ("ok", "stale", "unknown"):
        _status = "unknown"
    return {"status": _status, "binary": exe, "version": version,
            "floor": _cv.format_version(_cv.intercept_floor()),
            "detail": _chk.get("detail") or ""}


def validate_task_dependencies(task: dict, engine_name: str = "") -> None:
    missing: list[str] = []
    tid = task.get("id", "")
    agent_type = task.get("agent_type") or ""

    prompt = task.get("prompt") or ""
    if not prompt or not prompt.strip():
        _ps, _fm = _prompt_diagnostics(task)
        missing.append(
            f"prompt is empty (task={tid}, prompt_source={_ps}, "
            f"fallback_missed_reason={_fm or 'not_recorded'})")

    skill_obs_url = task.get("skill_obs_url") or ""
    skill_files = task.get("skill_files") or ""
    skill_name = task.get("skill") or ""
    has_skill_source = bool(skill_obs_url or skill_files or skill_name)
    if not has_skill_source and agent_type not in ("chat", "vod"):
        missing.append(f"skill not configured (skill_obs_url/skill_files/skill all empty, task={tid})")

    cwd = task.get("cwd") or ""
    if cwd and not os.path.isdir(cwd):
        pass

    _GIT_AGENTS = _WORKSPACE_GIT_AGENTS
    if agent_type in _GIT_AGENTS:
        _rk = task.get("repo_key") or ""
        if not _rk:
            missing.append(f"repo_key is empty for git agent {agent_type} (task={tid})")
        else:
            _skip_level_probe = False
            try:
                from src.kernel.ports import tokens as _tokens_port
                if not _tokens_port.is_bound():
                    log.debug(f"dependency_check: tokens port unbound "
                              f"(worker process), repo-level probe skipped (task={tid})")
                    _skip_level_probe = True
            except Exception:
                _skip_level_probe = False
            if not _skip_level_probe:
                try:
                    from src.kernel.token_service import resolve_repo_config_level
                    _lvl = (resolve_repo_config_level(_rk).level or "")
                    if _lvl == "user":
                        log.warning(
                            f"repo token is user-level for git agent {agent_type} "
                            f"(task={tid}) — claim-time injection will provide it")
                    elif _lvl == "":
                        log.warning(
                            f"no repo token config for git agent {agent_type} "
                            f"(task={tid}, repo={_rk}) — claim-time injection "
                            f"will likely yield empty token")
                except Exception as _dce:
                    if "is not bound" in str(_dce):
                        log.debug(f"dependency_check token level probe unavailable "
                                  f"(kernel port unbound, task={tid}): {_dce}")
                    else:
                        log.warning(f"dependency_check token level probe failed "
                                    f"(skipped, task={tid}): {_dce}")

    issue_session_id = task.get("issue_session_id") or ""
    issue_id = task.get("issue_id") or ""
    if agent_type in ("coding", "qa", "sre") and not issue_session_id:
        log.warning(f"issue_session_id is empty for worktree agent {agent_type} (task={tid})")

    if agent_type in _GIT_AGENTS:
        _cwd = task.get("cwd") or ""
        try:
            from src.domains.runtime.engine.worktree_guard import (
                validate_workdir_issue_consistency,
            )
            _ok, _msg = validate_workdir_issue_consistency(_cwd, issue_id, agent_type)
            if not _ok:
                missing.append(_msg)
        except Exception as _wce:
            log.warning(f"workdir issue consistency check failed (skipped, task={tid}): {_wce}")

    if agent_type in _CLI_AGENTS:
        _cli = probe_cli_dependency()
        if _cli.get("status") == "missing":
            log.warning(
                f"runtime CLI 'grape' not found for {agent_type} (task={tid}, "
                f"binary='{_cli.get('binary') or 'PATH'}'): every command in the bound "
                f"skill runs through it; {_CLI_MISSING_HINT}")
        elif _cli.get("status") == "stale":
            log.warning(
                f"runtime CLI 'grape' {_cli.get('version') or 'unknown'} below intercept "
                f"floor {_cli.get('floor') or '?'} (task={tid}, agent={agent_type}): "
                f"{_cli.get('detail') or ''}")
        elif _cli.get("status") == "unknown":
            log.warning(
                f"runtime CLI 'grape' present but version unverifiable "
                f"(task={tid}, agent={agent_type}, binary='{_cli.get('binary') or '?'}'): "
                f"{_cli.get('detail') or 'no --version output'}")

    # Issue #7713：派发/执行前置上游仓库可达性预检。确定不可达（403 Project not found /
    # 权限撤销）时 fail-fast 给出明确原因码；探测不确定或无凭据时 fail-open。
    if agent_type in _GIT_AGENTS:
        _up_rk = task.get("repo_key") or ""
        if _up_rk:
            try:
                from src.domains.runtime.vcs.upstream_repo_runtime import precheck_dispatch_repo
                _up_block = precheck_dispatch_repo(_up_rk, agent_type)
                if _up_block:
                    missing.append(_up_block.get("_error") or (
                        f"[upstream_repo_unavailable] repo={_up_rk} 上游仓库不可达"))
            except Exception as _upe:  # noqa: BLE001 - 预检自身故障不阻断任务
                log.warning(f"upstream repo precheck skipped (task={tid}, repo={_up_rk}): {_upe}")

    if missing:
        log.error(f"Dependency check FAILED for task={tid} agent={agent_type}: {'; '.join(missing)}")
        raise DependencyError(missing)

    log.info(f"Dependency check OK for task={tid} agent={agent_type} engine={engine_name}")


def _workspace_dir(task: dict, env: dict) -> str:
    for key in ("cwd", "worktree_dir"):
        candidate = task.get(key) or ""
        if candidate and os.path.isdir(candidate):
            return candidate
    candidate = env.get("GRAPE_WORKSPACE_DIR") or ""
    return candidate if candidate and os.path.isdir(candidate) else ""


def _native_targets(env: dict) -> list:
    raw = str(env.get(ENV_NATIVE_BINARY_TARGETS) or "")
    return [item.strip() for item in raw.replace(",", os.pathsep).split(os.pathsep)
            if item.strip()]


PLAYWRIGHT_PACKAGE_DIRS = ("playwright", "playwright-core", "@playwright/test")
ENV_BROWSER_DEPENDENCY_PROBE = "GRAPE_BROWSER_DEPENDENCY_PROBE"


def _playwright_installed(workdir: str) -> bool:
    node_modules = os.path.join(workdir, "node_modules")
    return any(os.path.isdir(os.path.join(node_modules, pkg))
               for pkg in PLAYWRIGHT_PACKAGE_DIRS)


def probe_browser_dependencies(workdir: str, env: dict | None = None,
                               *, host: str | None = None,
                               platform_id: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    with feature_span(
            "dependency_check.browser_probe",
            {"feature": "dependency_check", "operation": "browser_probe"}), \
         feature_profile({"feature": "dependency_check",
                          "operation": "browser_probe"}):
        out = _probe_browser_dependencies_impl(
            workdir, env, host=host, platform_id=platform_id)
        _record_browser_probe_metric(out)
        return out


def _record_browser_probe_metric(out: dict) -> None:
    try:
        from src.kernel.runtime_obs_metrics import (
            record_browser_dependency_probe,
        )
    except ImportError as _e:
        log.debug("browser dependency probe metrics unavailable: %s",
                  type(_e).__name__)
        return
    record_browser_dependency_probe(
        str(out.get("node_modules") or ""),
        str(out.get("playwright") or ""),
        str(out.get("browser_source") or ""),
    )


def _probe_browser_dependencies_impl(workdir: str, env: dict,
                                     *, host: str | None = None,
                                     platform_id: str | None = None) -> dict:
    out = {
        "node_modules": "missing",
        "playwright": "missing",
        "browser_path": "",
        "browser_source": "",
        "suggested_action": "",
        "ok": False,
    }
    if not workdir or not os.path.isdir(workdir):
        out["suggested_action"] = "工作区目录不存在，确认任务工作区已创建后复探"
        return out
    from src.domains.runtime.engine.workspace_cache_env import (
        resolve_native_framework_dir,
    )
    if os.path.isdir(os.path.join(workdir, "node_modules")):
        out["node_modules"] = "present"
        if _playwright_installed(workdir):
            out["playwright"] = "present"
    browser_path, source = resolve_native_framework_dir(
        env, "playwright", workdir=workdir, host=host, platform_id=platform_id)
    out["browser_path"] = browser_path
    out["browser_source"] = source
    actions: list = []
    if out["node_modules"] != "present":
        actions.append(f"在 {workdir} 执行 `npm ci` 安装 node_modules 后复探")
    elif out["playwright"] != "present":
        actions.append(f"在 {workdir} 执行 `npm install` 补齐 playwright 依赖后复探")
    if not out["browser_path"]:
        actions.append("执行 `npx playwright install chromium` 安装浏览器后复探")
    out["suggested_action"] = "；".join(actions)
    out["ok"] = not actions
    return out


def _native_arch_missing(task: dict, env: dict) -> list:
    workdir = _workspace_dir(task, env)
    if not workdir:
        return []
    from src.domains.runtime.engine import native_arch
    from src.domains.runtime.engine.workspace_cache_env import (
        ENV_PLAYWRIGHT_BROWSERS_PATH,
        ENV_PUPPETEER_CACHE_DIR,
    )

    cache_dirs = [env.get(ENV_PUPPETEER_CACHE_DIR),
                  env.get(ENV_PLAYWRIGHT_BROWSERS_PATH)]
    cache_dirs = [d for d in cache_dirs if d]
    home = env.get("HOME") or os.path.expanduser("~")
    check_home = str(env.get(ENV_NATIVE_ARCH_CHECK_HOME) or "").strip().lower() in (
        "1", "true", "yes", "on", "y")
    findings = native_arch.scan_native_arch(
        workdir, extra_targets=_native_targets(env),
        home=home if check_home else None, cache_dirs=cache_dirs or None)
    for item in findings["declared_anomalies"]:
        log.warning(
            "native binary runs on host but sits under a wrong-arch label: "
            "path=%s declared=%s actual=%s host=%s (Issue #7358)",
            item["path"], item.get("declared") or "unknown",
            item["actual"], item["host"])
    missing: list = []
    for item in findings["mismatches"]:
        declared = item.get("declared") or "unknown"
        missing.append(
            f"native binary architecture mismatch: path={item['path']} "
            f"declared={declared} actual={item['actual']} host={item['host']} "
            f"(Issue #7358)")
        missing.append(
            f"cleanup: `{native_arch.cleanup_hint(item['path'], workdir)}` then "
            f"reinstall the browser for {item['host']} "
            f"(`npx puppeteer browsers install chrome-headless-shell` or "
            f"`npx playwright install chromium`)")
    return missing


def _android_checker_path() -> str:
    """定位镜像/源码树里的预检脚本；找不到返回空串（调用方跳过，不据此判缺失）。"""
    marker = Path(ANDROID_TOOLCHAIN_CHECKER)
    candidates: list[Path] = []
    app_root = str(os.environ.get("GRAPE_APP_ROOT") or "").strip()
    if app_root:
        candidates.append(Path(app_root) / marker)
    candidates.extend(parent / marker for parent in Path(__file__).resolve().parents)
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return ""


def _version_catalog_path(base: Path) -> Path | None:
    """版本目录文件的落点：工作区根，或工作区所在仓库根的 ``gradle/libs.versions.toml``。

    工作区可能是仓库里的模块目录（别名指向的目录在仓库根），因此按仓库根再找一次。
    """
    direct = base / ANDROID_VERSION_CATALOG
    if direct.is_file():
        return direct
    for parent in base.parents:
        if (parent / ".git").exists():
            candidate = parent / ANDROID_VERSION_CATALOG
            return candidate if candidate.is_file() else None
    return None


def _accessor_path(key: str) -> str:
    """目录键 → Gradle 访问器路径：``-``/``_``/``.`` 在 ``libs.plugins.<path>`` 里都成点。"""
    return re.sub(r"[-_.]+", ".", key.strip().strip("'\""))


def _catalog_android_aliases(catalog: Path) -> set[str]:
    """版本目录 ``[plugins]`` 里插件 id 属于 Android 的条目，按访问器路径返回。

    条目有 ``key = "id"`` 与 ``key = { id = "…" }`` 两种写法，内联表允许跨行。
    """
    try:
        with open(catalog, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read(ANDROID_BUILD_FILE_READ_LIMIT).splitlines()
    except OSError:
        return set()
    aliases: set[str] = set()
    section = ""
    entry = ""
    for raw in lines:
        line = raw.strip()
        if entry:
            entry = f"{entry} {line}"
        else:
            if not line or line.startswith("#"):
                continue
            header = _TOML_SECTION.match(line)
            if header:
                section = header.group(1).strip()
                continue
            entry = line
        if entry.count("{") > entry.count("}"):
            continue
        key, sep, value = entry.partition("=")
        entry = ""
        if section != "plugins" or not sep:
            continue
        ids = _TOML_PLUGIN_ID.findall(value) or _TOML_QUOTED.findall(value)[:1]
        if any(plugin in plugin_id for plugin_id in ids for plugin in ANDROID_GRADLE_PLUGINS):
            aliases.add(_accessor_path(key))
    return aliases


def is_android_gradle_project(cwd: str, depth: int = ANDROID_PROJECT_SCAN_DEPTH) -> bool:
    """工作区是否是 Android 构建：Gradle 构建脚本里声明了 Android 插件。

    插件既可能写成字面量 ``id "com.android.application"``，也可能经版本目录别名
    ``alias(libs.plugins.android.application)`` 声明——后者的判据是目录里登记的 id。
    只看插件声明，不看目录名与仓库名——判定对象是「这次构建需不需要 Android SDK」，
    项目叫什么与它无关。
    """
    try:
        base = Path(cwd)
    except TypeError:
        return False
    if not base.is_dir():
        return False
    catalog = _version_catalog_path(base)
    aliases = _catalog_android_aliases(catalog) if catalog else set()
    level = [base]
    remaining = max(depth, 1)
    while level:
        next_level: list[Path] = []
        for cur in level:
            for name in ANDROID_GRADLE_BUILD_FILES:
                build_file = cur / name
                if not build_file.is_file():
                    continue
                try:
                    with open(build_file, "r", encoding="utf-8", errors="replace") as fh:
                        text = fh.read(ANDROID_BUILD_FILE_READ_LIMIT)
                except OSError:
                    log.debug("suppressed exception")
                    continue
                if any(plugin in text for plugin in ANDROID_GRADLE_PLUGINS):
                    return True
                if aliases:
                    for alias in ANDROID_VERSION_CATALOG_ALIAS_REF.findall(text):
                        if _accessor_path(alias) in aliases:
                            return True
            if remaining:
                try:
                    for entry in cur.iterdir():
                        if (entry.is_dir() and not entry.name.startswith(".")
                                and entry.name not in ANDROID_PROJECT_SKIP_DIRS):
                            next_level.append(entry)
                except OSError:
                    log.debug("suppressed exception")
                    continue
        level = next_level
        remaining -= 1
    return False


def android_toolchain_missing(task: dict, env: dict | None = None, cwd: str = "",
                              run=None) -> str:
    """Android 构建任务缺工具链时返回一条诊断，否则返回空串。

    诊断带上预检脚本给出的 component/expected/hint 与 ``code=env_missing``，让任务失败原因
    与容器入口那条告警同源；其余工程（含普通 JVM Gradle）零副作用，不做任何判定。
    """
    env = env if isinstance(env, dict) else {}
    cwd = cwd or str(task.get("cwd") or "")
    if not cwd or not is_android_gradle_project(cwd):
        return ""
    checker = _android_checker_path()
    if not checker:
        log.warning(f"android toolchain preflight skipped: {ANDROID_TOOLCHAIN_CHECKER} "
                    f"not found (task={task.get('id', '')})")
        return ""
    if run is None:
        def run(argv, timeout):
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                  check=False, env={**os.environ, **env})
    try:
        proc = run([sys.executable, checker, "--json"], ANDROID_TOOLCHAIN_CHECK_TIMEOUT)
    except Exception as exc:
        log.warning(f"android toolchain preflight failed to run (skipped, "
                    f"task={task.get('id', '')}): {exc}")
        return ""
    if int(getattr(proc, "returncode", 1) or 0) == 0:
        return ""
    detail = {}
    try:
        detail = json.loads(getattr(proc, "stdout", "") or "{}")
    except Exception:
        detail = {}
    component = str(detail.get("component") or "toolchain")
    expected = str(detail.get("expected") or "")
    hint = str(detail.get("hint") or (getattr(proc, "stdout", "") or "").strip()[:200])
    return (
        f"Android build toolchain unavailable (code=env_missing, component={component}, "
        f"expected={expected}, exit={getattr(proc, 'returncode', '?')}, task={task.get('id', '')}, "
        f"agent={task.get('agent_type', '')}): {hint}")


def validate_workspace_execution_env(task: dict, env: dict | None = None,
                                     cwd: str = "") -> None:
    env = env if isinstance(env, dict) else {}
    tid = task.get("id", "")
    agent_type = task.get("agent_type") or ""
    missing: list[str] = []
    workspace_errors: list[WorkspacePreflightError] = []
    _cwd = cwd or str(task.get("cwd") or task.get("worktree_dir") or "")
    if _cwd:
        _skill_dir = os.path.join(_cwd, ".skills")
        workspace_errors = check_task_workspace(
            _cwd, skill_dir=_skill_dir)
        missing.extend(str(_we) for _we in workspace_errors)

    if agent_type not in _WORKSPACE_GIT_AGENTS:
        if missing:
            log.error(f"Workspace preflight FAILED for task={tid} agent={agent_type}: "
                      f"{'; '.join(missing)}")
            raise DependencyError(missing, workspace_error=workspace_errors[0].to_dict())
        return
    if env.get("GRAPE_GIT_WORKSPACE_MISSING") == "true":
        missing.append(f"workspace git dir missing (task={tid}, agent={agent_type})")
        missing.append(_WORKSPACE_MISSING_DEGRADE_HINT)
    if env.get("GRAPE_GIT_WORKSPACE_CONFLICT") == "true":
        _code = env.get("GRAPE_GIT_WORKSPACE_ERROR_CODE") or "WORKSPACE_WORKTREE_CONFLICT"
        _reason = env.get("GRAPE_GIT_WORKSPACE_CONFLICT_REASON") or "worktree target conflict"
        missing.append(
            f"workspace build refused to degrade (error_code={_code}: {_reason}, "
            f"task={tid}, agent={agent_type})")
    if env.get("GRAPE_GIT_REPO_MISMATCH") == "true":
        missing.append(
            f"session cwd is not the task repository "
            f"(expected={env.get('GRAPE_GIT_REPO_MISMATCH_EXPECTED') or '?'}, "
            f"actual={env.get('GRAPE_GIT_REPO_MISMATCH_ACTUAL') or 'unknown'}, "
            f"task={tid}, agent={agent_type})")
    if (agent_type in _WORKSPACE_DELIVERY_AGENTS
            and env.get("GRAPE_GIT_WRITABLE") == "false"):
        missing.append(
            f"workspace git metadata is not writable for delivery agent {agent_type} "
            f"(task={tid}, reason={env.get('GRAPE_GIT_READONLY_REASON') or 'read-only'})")
        missing.append(_GIT_READONLY_DEGRADE_HINT)
    if env.get("GRAPE_MAVEN_REPO_READONLY") == "true":
        missing.append(
            f"Maven workspace cache is not writable "
            f"(task={tid}, repo={env.get('GRAPE_MAVEN_REPO_LOCAL') or '?'}, "
            f"reason={env.get('GRAPE_MAVEN_REPO_READONLY_REASON') or 'read-only'})")
        missing.append(_MAVEN_READONLY_DEGRADE_HINT)
    try:
        missing.extend(_native_arch_missing(task, env))
    except Exception as _nae:
        log.warning(f"native arch preflight skipped (task={tid}): {_nae}")

    _workdir = _workspace_dir(task, env)
    if _workdir and os.path.isfile(os.path.join(_workdir, "package.json")):
        try:
            _browser_probe = probe_browser_dependencies(_workdir, env)
            env[ENV_BROWSER_DEPENDENCY_PROBE] = json.dumps(
                _browser_probe, ensure_ascii=False)
            if not _browser_probe.get("ok"):
                log.warning(
                    f"browser dependency preflight incomplete "
                    f"(task={tid}, agent={agent_type}, "
                    f"node_modules={_browser_probe.get('node_modules')}, "
                    f"playwright={_browser_probe.get('playwright')}, "
                    f"browser_path={_browser_probe.get('browser_path') or '-'}, "
                    f"suggested_action={_browser_probe.get('suggested_action') or '-'})")
        except Exception as _bpe:
            log.warning(f"browser dependency preflight skipped (task={tid}): {_bpe}")

    _android_missing = android_toolchain_missing(task, env, cwd=cwd)
    if _android_missing:
        missing.append(_android_missing)

    if missing:
        log.error(f"Workspace preflight FAILED for task={tid} agent={agent_type}: "
                  f"{'; '.join(missing)}")
        raise DependencyError(missing,
                              workspace_error=(workspace_errors[0].to_dict()
                                               if workspace_errors else None))

    log.info(f"Workspace preflight OK for task={tid} agent={agent_type}")


PRE_PUSH_ENV_STRICT_ENV = "GRAPE_PRE_PUSH_ENV_STRICT"
PRE_PUSH_ENV_DEGRADE_ENV = "GRAPE_PRE_PUSH_ENV_DEGRADE"
PRE_PUSH_PROBE_TIMEOUT_ENV = "GRAPE_PRE_PUSH_PROBE_TIMEOUT_S"
PRE_PUSH_TCP_TIMEOUT_ENV = "GRAPE_PRE_PUSH_TCP_TIMEOUT_S"
PRE_PUSH_PROBE_TIMEOUT_DEFAULT = 10.0
PRE_PUSH_TCP_TIMEOUT_DEFAULT = 0.4
PRE_PUSH_PG_HOST_VARS = ("GRAPE_PG_HOST", "PGHOST")
PRE_PUSH_PG_PORT_VARS = ("GRAPE_PG_PORT", "PGPORT")
PRE_PUSH_PG_DEFAULT_HOST = "127.0.0.1"
PRE_PUSH_PG_DEFAULT_PORT = 5432
PRE_PUSH_DB_URL_VARS = ("DATABASE_URL", "GRAPE_DB_URL", "GRAPE_PG_DSN")
PRE_PUSH_DB_USER_VARS = ("PGUSER", "PGPASSWORD")
PRE_PUSH_REASON_PNPM_MISSING = "pnpm_missing"
PRE_PUSH_REASON_POSTGRES_MISSING = "postgres_missing"
PRE_PUSH_REASON_DB_CREDENTIAL_MISSING = "db_credential_missing"
PRE_PUSH_PROBE_PRESENT = "present"
PRE_PUSH_PROBE_MISSING = "missing"
PRE_PUSH_GATE_SKIPPED = "skipped"
PRE_PUSH_GATE_BLOCKED = "blocked"
PRE_PUSH_EVIDENCE_TOKENS = {
    PRE_PUSH_REASON_PNPM_MISSING: ("pnpm: not found", "pnpm: command not found"),
    PRE_PUSH_REASON_POSTGRES_MISSING: (
        "psql:", "could not connect to server", "connection to server at",
        "is the server running on"),
    PRE_PUSH_REASON_DB_CREDENTIAL_MISSING: (
        "password authentication failed", "no password supplied",
        "database_url", "grape_db_url", "grape_pg_dsn", "pguser", "pgpassword"),
}
PRE_PUSH_EVIDENCE_RC = (126, 127)
PRE_PUSH_OUTPUT_TAIL_MAX = 2000
# env_degrade 事实的子项标识（任务诊断槽按 error_code + sub_item 幂等覆盖）。
PRE_PUSH_SUB_ITEM = "pre-push:local-hook"
NPM_REGISTRY_SUB_ITEM = "npm:registry"
ENV_DEGRADE_ERROR_CODE = "env_degrade"
ENV_DEGRADE_WRITE_FAILED_MARKER = "env_degrade_write_failed"
ENV_DEGRADE_KEEP = 5
PRE_PUSH_REPAIR_VERIFY = "补齐后重跑 `grape git push` 复验（或单独跑一次本地钩子命令）"

_TRUTHY = ("1", "true", "yes", "on")


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def pre_push_env_strict(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return _truthy(env.get(PRE_PUSH_ENV_STRICT_ENV))


def pre_push_env_force_degrade(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return _truthy(env.get(PRE_PUSH_ENV_DEGRADE_ENV))


def _float_env(env: dict, name: str, default: float) -> float:
    raw = str(env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _first_env(env: dict, names) -> str:
    for name in names:
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def _pg_endpoint(env: dict) -> tuple:
    host = _first_env(env, PRE_PUSH_PG_HOST_VARS) or PRE_PUSH_PG_DEFAULT_HOST
    raw = _first_env(env, PRE_PUSH_PG_PORT_VARS)
    try:
        port = int(raw) if raw else PRE_PUSH_PG_DEFAULT_PORT
    except (TypeError, ValueError):
        port = PRE_PUSH_PG_DEFAULT_PORT
    return host, port


def _db_credential_present(env: dict) -> bool:
    if _first_env(env, PRE_PUSH_DB_URL_VARS):
        return True
    return all(_first_env(env, (name,)) for name in PRE_PUSH_DB_USER_VARS)


def _probe_run(argv: list, timeout: float) -> tuple:
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                             check=False)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    text = f"{out.stdout or ''}\n{out.stderr or ''}".strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return out.returncode == 0, (first[:120] or f"exit={out.returncode}")


def _probe_tcp(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _missing(code: str, item: str, detail: str, repair: str) -> dict:
    return {"code": code, "item": item, "detail": detail, "repair": repair}


def _pre_push_repair_hint(missing: list) -> str:
    steps = [str(m.get("repair") or "").strip() for m in missing]
    steps = [s for s in steps if s]
    if not steps:
        return ""
    return "；".join(steps) + f"。{PRE_PUSH_REPAIR_VERIFY}"


def probe_pre_push_dependencies(env: dict | None = None, which=None, run=None,
                                tcp=None) -> tuple:
    env = os.environ if env is None else env
    if not hasattr(env, "get"):
        env = {}
    which = which or shutil.which
    run = run or _probe_run
    tcp = tcp or _probe_tcp
    timeout = _float_env(env, PRE_PUSH_PROBE_TIMEOUT_ENV, PRE_PUSH_PROBE_TIMEOUT_DEFAULT)
    tcp_timeout = _float_env(env, PRE_PUSH_TCP_TIMEOUT_ENV, PRE_PUSH_TCP_TIMEOUT_DEFAULT)

    missing: list = []
    pnpm = (which("pnpm") or "").strip()
    if not pnpm:
        missing.append(_missing(
            PRE_PUSH_REASON_PNPM_MISSING, "pnpm",
            "PATH 中未找到 pnpm 可执行文件",
            "安装 pnpm 并确认 `pnpm --version` 退出码 0（`corepack enable pnpm` 或 "
            "`npm i -g pnpm`），确保它在 pre-push 进程的 PATH 中"))
    else:
        ok, detail = run([pnpm, "--version"], timeout)
        if not ok:
            missing.append(_missing(
                PRE_PUSH_REASON_PNPM_MISSING, "pnpm",
                f"pnpm 在 {pnpm} 但 `pnpm --version` 未通过（{detail}）",
                "修复 pnpm 安装/Node 版本使 `pnpm --version` 退出码 0"))

    host, port = _pg_endpoint(env)
    if not tcp(host, port, tcp_timeout):
        client = (which("pg_isready") or which("psql") or "").strip()
        detail = (f"{host}:{port} 不可达"
                  + (f"（{client} 客户端存在，但服务未起）" if client
                     else "（且未找到 psql/pg_isready 客户端）"))
        missing.append(_missing(
            PRE_PUSH_REASON_POSTGRES_MISSING, "PostgreSQL", detail,
            f"在 {host}:{port} 起一个可用的 PostgreSQL，或用 GRAPE_PG_HOST/GRAPE_PG_PORT "
            f"指向工作区已就绪的实例，`pg_isready -h {host} -p {port}` 复验可达"))
    elif not _db_credential_present(env):
        missing.append(_missing(
            PRE_PUSH_REASON_DB_CREDENTIAL_MISSING, "数据库凭据",
            f"{host}:{port} 可达但未设置连接凭据（DATABASE_URL/GRAPE_DB_URL/"
            f"GRAPE_PG_DSN 或 PGUSER+PGPASSWORD 均缺）",
            f"export DATABASE_URL=postgres://<user>:<pass>@{host}:{port}/<db>"
            f"（或 GRAPE_DB_URL / PGUSER+PGPASSWORD），供钩子里依赖数据库的用例连接"))

    return (not missing), missing, _pre_push_repair_hint(missing)


def read_hook_output_tail(path: str, limit: int = PRE_PUSH_OUTPUT_TAIL_MAX) -> str:
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except Exception:
        return ""
    return data.strip()[-limit:]


def pre_push_degrade_corroborated(missing: list, local_rc, output_tail: str) -> bool:
    try:
        if int(local_rc) in PRE_PUSH_EVIDENCE_RC:
            return True
    except (TypeError, ValueError):
        log.debug("suppressed: %s", sys.exc_info()[1])
    tail = (output_tail or "").lower()
    if not tail:
        return False
    for item in missing or []:
        code = str((item or {}).get("code") or "")
        if any(token in tail for token in PRE_PUSH_EVIDENCE_TOKENS.get(code, ())):
            return True
    return False


def pre_push_degrade_report(missing: list, repair_hint: str = "",
                            strict: bool = False, corroborated: bool = True,
                            forced: bool = False, hook_exit_code=None,
                            output_tail: str = "", record: dict | None = None) -> str:
    missing = list(missing or [])
    reasons = ",".join(str((m or {}).get("code") or "") for m in missing)
    items = "；".join(
        f"{(m or {}).get('item') or '?'}（{(m or {}).get('detail') or '?'}）"
        for m in missing)
    if strict:
        head = (
            "[pre-push-env] 本地 pre-push 钩子失败，工作区缺环境依赖，且严格模式"
            f"（{PRE_PUSH_ENV_STRICT_ENV}=1）生效：本次 push 按硬失败阻断"
            f"（{PRE_PUSH_GATE_SKIPPED}_env_missing 降级已关闭）")
        outcome = ("  严格模式后果：本次 push 未放行（不降级、不写 "
                   f"{ENV_DEGRADE_ERROR_CODE} 记录）")
        tail = (f"  {PRE_PUSH_ENV_STRICT_ENV} 置 0/未设置时，同类缺失需失败侧证据"
                "支撑后才降级并记录")
        lines = [
            head,
            f"  缺什么：{items}",
            f"  怎么补：{repair_hint or PRE_PUSH_REPAIR_VERIFY}",
            outcome,
            tail,
        ]
        return "\n".join(lines) + "\n"
    if not corroborated and not forced:
        lines = [
            ("[pre-push-env] 本地 pre-push 钩子失败，工作区缺环境依赖，但失败输出未命中"
             "缺失项、退出码也不是 126/127：无法确认该失败由环境缺失引起，"
             "本次 push 按硬失败阻断（不降级、不写 "
             f"{ENV_DEGRADE_ERROR_CODE} 记录）"),
            (f"  失败侧证据：hook_exit={hook_exit_code}；"
             f"输出尾部={output_tail or '<空>'}"),
            f"  缺什么：{items}",
            f"  怎么补：{repair_hint or PRE_PUSH_REPAIR_VERIFY}",
            (f"  确认是环境缺失：设置 {PRE_PUSH_ENV_DEGRADE_ENV}=1 后重推，"
             "显式按环境缺失降级放行"),
        ]
        return "\n".join(lines) + "\n"
    lines = [
        ("[pre-push-env] 本地 pre-push 钩子失败，工作区缺环境依赖 → "
         f"{PRE_PUSH_GATE_SKIPPED}_env_missing（子项降级，本次 push 放行，分支守卫照常执行）"),
        f"  缺什么：{items}",
        f"  怎么补：{repair_hint or PRE_PUSH_REPAIR_VERIFY}",
        ("  降级后失去什么：本次未通过本地钩子的代码检查（lint/类型/单测等），"
         "推送已放行，代码质量由后续 qa 审查/CI 兜底"),
        (f"  失败侧证据：hook_exit={hook_exit_code}；"
         f"输出尾部={output_tail or '<空>'}"
         + ("（人工确认强制降级）" if forced else "")),
        f"  {ENV_DEGRADE_ERROR_CODE}：reasons={reasons} sub_item={PRE_PUSH_SUB_ITEM}",
    ]
    if (record or {}).get("persisted"):
        lines.append("  记录：已写入任务诊断槽（error_code=env_degrade）")
    elif (record or {}).get("persist_error"):
        lines.append(
            f"  记录：{ENV_DEGRADE_WRITE_FAILED_MARKER} "
            f"reason={record.get('persist_error')}"
            "（诊断槽写失败，已按 marker 留痕）")
    else:
        lines.append("  记录：未写入任务诊断槽（未取得 GRAPE_TASK_ID，"
                     "降级事实只在本诊断输出里可见）")
    lines.append(f"  恢复硬失败：设置 {PRE_PUSH_ENV_STRICT_ENV}=1 后重推")
    return "\n".join(lines) + "\n"


def _redact_env_values(text: str, env: dict) -> str:
    for name in PRE_PUSH_DB_URL_VARS + ("PGPASSWORD",):
        value = str(env.get(name) or "").strip()
        if value and len(value) >= 4:
            text = text.replace(value, "***")
    return text


def record_env_degrade(missing: list, repo_key: str = "", task_id: str = "",
                       hook_exit_code=None, hook_output_tail: str = "",
                       env: dict | None = None,
                       sub_item: str = PRE_PUSH_SUB_ITEM) -> dict:
    """回写 env_degrade 降级事实（stderr 诊断行 + 任务诊断槽，best-effort）。

    降级事实必须可回溯：日志行 ``env_degrade: reasons=... sub_item=...`` 进 stderr/日志
    便于后台按 reason 枚举聚合；任务诊断槽写 ``error_code=env_degrade`` 的一条（同
    error_code + sub_item 幂等覆盖），让任务上下文带着「这次推送是靠降级过的」跑下去。
    记录里保留 ``hook_exit_code`` 与钩子输出尾部，事后可复核归因是否成立。两条通道都
    失败时不影响主流程——推送已放行，观测不得反过来阻断交付；诊断槽写失败会升级为
    固定 marker ``env_degrade_write_failed``（不再 debug 静默）。
    """
    env = os.environ if env is None else env
    if not hasattr(env, "get"):
        env = {}
    sub_item = str(sub_item or PRE_PUSH_SUB_ITEM)
    reasons = [str((m or {}).get("code") or "") for m in (missing or [])]
    reasons = [r for r in reasons if r]
    try:
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc).isoformat()
    except Exception:
        ts = ""
    entry = {
        "error_code": ENV_DEGRADE_ERROR_CODE,
        "reasons": reasons,
        "sub_item": sub_item,
        "repo_key": repo_key or "",
        "hook_exit_code": hook_exit_code,
        "hook_output_tail": _redact_env_values(
            (hook_output_tail or "").strip()[-PRE_PUSH_OUTPUT_TAIL_MAX:], env),
        "missing": [str((m or {}).get("detail") or "") for m in (missing or [])],
        "diagnostic": True,
        "ts": ts,
    }
    task_id = task_id or str(env.get("GRAPE_TASK_ID") or "").strip()
    persist_error = ""
    if task_id:
        persist_error = _persist_env_degrade(task_id, entry)
    entry["persisted"] = bool(task_id) and not persist_error
    entry["persist_error"] = persist_error
    with contextlib.suppress(Exception):
        log.warning(f"{ENV_DEGRADE_ERROR_CODE}: reasons={','.join(reasons)} "
                    f"sub_item={sub_item} repo={repo_key or '-'} "
                    f"task={task_id or '-'} hook_exit={hook_exit_code}")
    if persist_error:
        _emit_env_degrade_write_failed(task_id, persist_error)
    return entry


def _emit_env_degrade_write_failed(task_id: str, reason: str) -> None:
    marker = (f"{ENV_DEGRADE_WRITE_FAILED_MARKER} task={task_id or '-'} "
              f"reason={reason}")
    with contextlib.suppress(Exception):
        log.warning(marker)
    with contextlib.suppress(Exception):
        sys.stderr.write(marker + "\n")
        sys.stderr.flush()


def _persist_env_degrade(task_id: str, entry: dict) -> str:
    try:
        from src.domains.runtime.engine.env_extra_security import (
            _nested_under_process_db_lock,
            runtime_agent_tasks_write,
        )
        if _nested_under_process_db_lock():
            return "nested_db_lock"
        with runtime_agent_tasks_write() as _db:
            cur = _db.cursor()
            cur.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = cur.fetchone()
            if not row:
                return "task_row_missing"
            existing: list = []
            if row[0]:
                try:
                    parsed = json.loads(row[0])
                    existing = parsed if isinstance(parsed, list) else [row[0]]
                except Exception:
                    existing = [row[0]]
            existing = [e for e in existing
                        if not (isinstance(e, dict)
                                and e.get("error_code") == ENV_DEGRADE_ERROR_CODE
                                and str(e.get("sub_item") or PRE_PUSH_SUB_ITEM) == str(
                                    entry.get("sub_item") or PRE_PUSH_SUB_ITEM))]
            existing = (existing + [entry])[-ENV_DEGRADE_KEEP:]
            cur.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                        (json.dumps(existing, ensure_ascii=False), task_id))
            _db.commit()
        return ""
    except Exception as e:
        return f"{type(e).__name__}: {e}"


# ===================== Issue #7735: npm registry 探测与结果归类 =====================
NPM_REGISTRY_PROBE_TIMEOUT_ENV = "GRAPE_NPM_REGISTRY_PROBE_TIMEOUT_S"
# B2 five-source: 行业标准 — npm registry CDN p99 < 500ms; 3s = 6× safety margin,
# consistent with npm fetch-timeout(30s) ÷ 10 for HEAD probe.
# See docs/issue-7714/default-values-rationale.md for full registration.
NPM_REGISTRY_PROBE_TIMEOUT_DEFAULT = 3.0
NPM_REGISTRY_REASON_UNREACHABLE = "npm_registry_unreachable"
NPM_ENV_DEGRADE_TASK_KEY = "_npm_env_degrade"
NPM_ENV_DEGRADE_ENV = "GRAPE_NPM_ENV_DEGRADE"
NPM_ENV_DEGRADE_REASON_ENV = "GRAPE_NPM_ENV_DEGRADE_REASON"
NPM_ENV_DEGRADE_DETAIL_ENV = "GRAPE_NPM_ENV_DEGRADE_DETAIL"
NPM_ENV_DEGRADE_REPAIR_ENV = "GRAPE_NPM_ENV_DEGRADE_REPAIR"
NPM_BUILD_ENV_UNAVAILABLE = "env_unavailable"
NPM_BUILD_CODE_FAILURE = "code_failure"
_NPM_NETWORK_EVIDENCE_TOKENS = (
    "econnrefused", "enotfound", "etimedout", "econnreset", "eai_again",
    "getaddrinfo", "could not resolve host", "network request to",
    "failed, reason: connect", "npm err! network", "socket hang up",
)
_NPM_CODE_EVIDENCE_TOKENS = (
    "error ts", "ts2", "typeerror", "syntaxerror", "compilation failed",
    "transform failed", "rollup failed", "esbuild", "failed to compile",
)


def _probe_npm_registry_http(url: str, timeout: float) -> tuple:
    """HTTP HEAD 连通性探测；任何 HTTP 响应都只证明网络可达。"""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        str(url), method="HEAD", headers={"User-Agent": "grape-npm-preflight"})
    _t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _status = getattr(resp, 'status', 200)
            log.info(f"npm probe: url={url} status=HTTP {_status} elapsed={time.time()-_t0:.2f}s")
            return True, f"HTTP {_status}"
    except urllib.error.HTTPError as exc:
        log.info(f"npm probe: url={url} status=HTTP {exc.code} elapsed={time.time()-_t0:.2f}s")
        return True, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - 探测异常一律按不可达
        log.warning(f"npm probe: url={url} failed={type(exc).__name__}: {exc} elapsed={time.time()-_t0:.2f}s")
        return False, f"{type(exc).__name__}: {exc}"


def _run_npm_probe(probe, url: str, timeout: float) -> tuple:
    try:
        result = probe(url, timeout)
    except Exception as exc:  # noqa: BLE001 - 探针自身异常不得上抛
        return False, f"{type(exc).__name__}: {exc}"
    if isinstance(result, dict):
        return bool(result.get("ok")), str(
            result.get("detail") or result.get("reason") or "")
    if isinstance(result, (tuple, list)) and len(result) >= 2:
        return bool(result[0]), str(result[1])
    return bool(result), ("" if result else "unreachable")


def _npm_registry_repair_hint() -> str:
    return (
        "设置 GRAPE_NPM_REGISTRY=<可达 registry> 覆盖，或 "
        "GRAPE_NPM_REGISTRY_MAP=<原 registry>=<代理地址> 映射，或 "
        "GRAPE_NPM_REGISTRY_FALLBACK=<回退镜像> 回退（均不改动仓库 .npmrc）；"
        "临时也可 export npm_config_registry=<可达 registry>")


def probe_npm_registry_health(workdir: str, env: dict | None = None,
                              probe=None, timeout: float | None = None,
                              registry: str | None = None) -> dict:
    """解析仓库 .npmrc（含子目录工程）registry 并按优先级探测可达性。

    返回 ``{"applicable", "ok", "missing", "probed", "timeout_s"}``。探测异常一律
    折成不可达，不向上抛；未配置任何 registry 的工程视为无需探测。
    """
    from src.domains.runtime.engine import workspace_cache_env as _wce

    env = env if isinstance(env, dict) else {}
    probe = probe or _probe_npm_registry_http
    if timeout is None:
        timeout = _float_env(
            env, NPM_REGISTRY_PROBE_TIMEOUT_ENV, NPM_REGISTRY_PROBE_TIMEOUT_DEFAULT)
    cfg = _wce.discover_npm_config(workdir) if workdir else {
        "projects": [], "lockfiles": [], "registries": []}
    entries = list(cfg.get("registries") or [])
    if registry:
        entries = [{"npmrc": "", "registry": registry}]
    out = {
        "applicable": bool(cfg.get("projects") or entries),
        "ok": True,
        "missing": [],
        "probed": [],
        "timeout_s": timeout,
    }
    cache = {}
    for item in entries:
        repo_registry = str((item or {}).get("registry") or "").strip()
        if not repo_registry:
            continue
        effective, source = _wce.resolve_npm_registry(repo_registry, env)
        if not effective:
            continue
        if effective not in cache:
            # A13: trace + profile for npm registry probe
            with feature_span("dependency_check.npm_registry_probe",
                              {"registry": str(effective)[:60]}), \
                 feature_profile({"feature": "dependency_check", "operation": "npm_registry_probe"}):
                cache[effective] = _run_npm_probe(probe, effective, timeout)
        ok, detail = cache[effective]
        try:
            from src.kernel.runtime_obs_metrics import record_npm_registry_probe
            record_npm_registry_probe("ok" if ok else "unreachable")
        except Exception:
            pass
        npmrc = str((item or {}).get("npmrc") or "")
        probed = {
            "npmrc": npmrc,
            "registry": repo_registry,
            "effective_registry": effective,
            "source": source,
            "ok": ok,
            "detail": detail,
            "timeout_s": timeout,
        }
        out["probed"].append(probed)
        if not ok:
            where = f"{npmrc}: " if npmrc else ""
            out["missing"].append(_missing(
                NPM_REGISTRY_REASON_UNREACHABLE, "npm registry",
                f"{where}registry={effective}（原值={repo_registry}, "
                f"来源={source or 'repo'}, 探测={detail}, timeout={timeout}s）",
                _npm_registry_repair_hint()))
    out["ok"] = not out["missing"]
    return out


def npm_registry_degrade_report(probe_result: dict,
                                record: dict | None = None) -> str:
    missing = list((probe_result or {}).get("missing") or [])
    reasons = ",".join(
        str((m or {}).get("code") or NPM_REGISTRY_REASON_UNREACHABLE)
        for m in missing)
    items = "；".join(
        f"{(m or {}).get('item') or 'npm registry'}（{(m or {}).get('detail') or '?'}）"
        for m in missing)
    lines = [
        ("[npm-env] npm registry 不可达：依赖拉取会失败（环境不可达，"
         "不等同于代码构建失败）"),
        f"  缺什么：{items}",
        f"  怎么改：{_npm_registry_repair_hint()}",
        f"  {ENV_DEGRADE_ERROR_CODE}：reasons={reasons} sub_item={NPM_REGISTRY_SUB_ITEM}",
    ]
    if (record or {}).get("persisted"):
        lines.append("  记录：已写入任务诊断槽（error_code=env_degrade）")
    elif (record or {}).get("persist_error"):
        lines.append(
            f"  记录：{ENV_DEGRADE_WRITE_FAILED_MARKER} "
            f"reason={record.get('persist_error')}")
    else:
        lines.append("  记录：未写入任务诊断槽（任务日志已保留告警）")
    return "\n".join(lines) + "\n"


def _store_npm_degrade(task, env: dict, *, detail: str = "",
                       repair: str = "", reasons: str = "") -> dict:
    marker = {
        NPM_ENV_DEGRADE_ENV: "true",
        NPM_ENV_DEGRADE_REASON_ENV: NPM_REGISTRY_REASON_UNREACHABLE,
        NPM_ENV_DEGRADE_DETAIL_ENV: (detail or "")[-400:],
        NPM_ENV_DEGRADE_REPAIR_ENV: (repair or _npm_registry_repair_hint())[-400:],
        "reasons": reasons or NPM_REGISTRY_REASON_UNREACHABLE,
    }
    if isinstance(env, dict):
        env[NPM_ENV_DEGRADE_ENV] = "true"
        env[NPM_ENV_DEGRADE_REASON_ENV] = marker[NPM_ENV_DEGRADE_REASON_ENV]
        env[NPM_ENV_DEGRADE_DETAIL_ENV] = marker[NPM_ENV_DEGRADE_DETAIL_ENV]
        env[NPM_ENV_DEGRADE_REPAIR_ENV] = marker[NPM_ENV_DEGRADE_REPAIR_ENV]
    if isinstance(task, dict):
        task[NPM_ENV_DEGRADE_TASK_KEY] = marker
    return marker


def preflight_npm_registry(task: dict | None, env: dict | None = None, *,
                           workdir: str | None = None, probe=None,
                           timeout: float | None = None) -> dict:
    """任务启动/构建前的 npm registry 预检；不可达时告警并写 env_degrade，不阻断任务。"""
    task = task if isinstance(task, dict) else {}
    env = env if isinstance(env, dict) else {}
    workdir = workdir or _workspace_dir(task, env)
    out = {"applicable": False, "ok": True, "missing": [], "probed": []}
    if not workdir:
        return out
    # A13: trace + profile for npm registry preflight
    with feature_span("dependency_check.npm_preflight",
                      {"workdir": str(workdir)[:60]}), \
         feature_profile({"feature": "dependency_check", "operation": "npm_preflight"}):
        try:
            from src.domains.runtime.engine import workspace_cache_env as _wce
            if not _wce.is_npm_project(workdir):
                return out
            probe_result = probe_npm_registry_health(
                workdir, env, probe=probe, timeout=timeout)
            out.update(probe_result)
            out["applicable"] = True
            if probe_result.get("ok"):
                return out
            missing = probe_result.get("missing") or []
            reasons = ",".join(
                str((m or {}).get("code") or NPM_REGISTRY_REASON_UNREACHABLE)
                for m in missing)
            detail = "；".join(
                str((m or {}).get("detail") or "") for m in missing)
            record = record_env_degrade(
                missing,
                repo_key=str(task.get("repo_key") or env.get("REPO_KEY") or ""),
                task_id=str(task.get("id") or env.get("GRAPE_TASK_ID") or ""),
                env=env, sub_item=NPM_REGISTRY_SUB_ITEM)
            report = npm_registry_degrade_report(probe_result, record)
            out["record"] = record
            out["report"] = report
            _store_npm_degrade(
                task, env, detail=detail, repair=_npm_registry_repair_hint(),
                reasons=reasons)
            with contextlib.suppress(Exception):
                log.warning(report.rstrip())
        except Exception as exc:  # noqa: BLE001 - 预检故障不得阻断任务
            log.warning(f"npm registry preflight skipped: {exc}")
    return out


def npm_degrade_marker(env_or_task) -> str:
    source = env_or_task if isinstance(env_or_task, dict) else {}
    nested = source.get(NPM_ENV_DEGRADE_TASK_KEY)
    if isinstance(nested, dict):
        values = nested
    else:
        values = source
    if str(values.get(NPM_ENV_DEGRADE_ENV) or "") != "true":
        return ""
    reason = str(values.get(NPM_ENV_DEGRADE_REASON_ENV)
                 or NPM_REGISTRY_REASON_UNREACHABLE)
    detail = str(values.get(NPM_ENV_DEGRADE_DETAIL_ENV) or "")
    repair = str(values.get(NPM_ENV_DEGRADE_REPAIR_ENV) or "")
    parts = [f"[env_degrade] {reason}"]
    if detail:
        parts.append(detail)
    if repair:
        parts.append(f"覆盖方式：{repair}")
    return "；".join(parts)


def annotate_npm_degrade_text(env_or_task, text: str) -> str:
    marker = npm_degrade_marker(env_or_task)
    if not marker:
        return text or ""
    body = text or ""
    if marker in body:
        return body
    return f"{marker}\n\n{body}" if body else marker


def classify_npm_build_failure(probe_result: dict | None = None,
                               output_tail: str = "", returncode=None,
                               registry_url: str = "") -> dict:
    """区分 npm 构建失败归因：仅 registry/网络不可达证据成立时归环境不可用。"""
    tail = str(output_tail or "")
    lower = tail.lower()
    evidence = "none"
    network_hit = any(tok in lower for tok in _NPM_NETWORK_EVIDENCE_TOKENS)
    if registry_url:
        host = str(registry_url).split("://", 1)[-1].split("/", 1)[0].lower()
        if host and host in lower and any(
                word in lower for word in ("timeout", "timed out", "refused",
                                           "unreachable", "failed", "error")):
            network_hit = True
    code_hit = any(tok in lower for tok in _NPM_CODE_EVIDENCE_TOKENS)
    probe_unreachable = bool(
        isinstance(probe_result, dict) and probe_result.get("missing"))
    if network_hit:
        evidence = "output"
    elif probe_unreachable and not code_hit:
        evidence = "probe"
    if probe_unreachable and evidence == "output":
        evidence = "probe+output"
    if evidence != "none":
        return {
            "classification": NPM_BUILD_ENV_UNAVAILABLE,
            "reason": NPM_REGISTRY_REASON_UNREACHABLE,
            "env_degrade": True,
            "evidence": evidence,
            "returncode": returncode,
        }
    return {
        "classification": NPM_BUILD_CODE_FAILURE,
        "reason": "code_build_failure",
        "env_degrade": False,
        "evidence": "insufficient",
        "returncode": returncode,
    }
