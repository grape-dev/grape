import json
import logging
import os
from typing import Optional

log = logging.getLogger("devops-bot")


class DependencyError(Exception):

    def __init__(self, missing: list[str]):
        self.missing = missing
        details = "; ".join(missing)
        super().__init__(f"dependency check failed: {details}")


_WORKSPACE_GIT_AGENTS = ("vod", "issue", "coding", "qa", "sre")
_WORKSPACE_DELIVERY_AGENTS = ("coding", "sre")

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

    _GIT_AGENTS = ("vod", "issue", "coding", "qa", "sre")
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
            except Exception:  # noqa: BLE001 - 端口探测失败按原语义继续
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

    if missing:
        log.error(f"Dependency check FAILED for task={tid} agent={agent_type}: {'; '.join(missing)}")
        raise DependencyError(missing)

    log.info(f"Dependency check OK for task={tid} agent={agent_type} engine={engine_name}")


def validate_workspace_execution_env(task: dict, env: dict | None = None) -> None:
    env = env if isinstance(env, dict) else {}
    tid = task.get("id", "")
    agent_type = task.get("agent_type") or ""
    if agent_type not in _WORKSPACE_GIT_AGENTS:
        return

    missing: list[str] = []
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

    if missing:
        log.error(f"Workspace preflight FAILED for task={tid} agent={agent_type}: "
                  f"{'; '.join(missing)}")
        raise DependencyError(missing)

    log.info(f"Workspace preflight OK for task={tid} agent={agent_type}")
