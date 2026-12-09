"""Dependency injection & pre-execution validation (Cordis inject pattern adapted for Grape).

Before Agent execution starts, validate all required resources are available.
Fail fast with explicit error messages instead of vague exit=1.
"""
import json
import logging
import os
from typing import Optional

log = logging.getLogger("devops-bot")


class DependencyError(Exception):
    """Raised when a required dependency is missing or invalid."""

    def __init__(self, missing: list[str]):
        self.missing = missing
        details = "; ".join(missing)
        super().__init__(f"dependency check failed: {details}")


# Issue #5176：工作区运行时前置检查（git 写权限 + Maven 缓存可写）的常量。
# 交付型 git agent（需要提交/推送）在 git 元数据不可写时必须 fail-closed；
# qa 等只读校验型会话允许只读降级（#2245），因此不在强制集合内。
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
    """Issue #4783: LLM credential injection stage failure with task-level diagnostics.

    Distinguishes transient injection-stage failures (source="env_error") from
    "credentials genuinely unconfigured" (source="repo"/"user"), and prevents the
    stage failure from being flattened by generic DependencyError / catch-all
    env handlers. Carries structured fields:

      task_id: the task whose env assembly failed
      stage:   injection stage that failed — runtime_lookup / scope_route / cred_select
      source:  failure source marker ("env_error" = transient infra failure,
               distinct from "repo"/"user" = credentials absent by configuration)
      cause:   exception type name only — never the raw message or credential
               plaintext (raw messages can carry schema/table names)

    The message keeps the `llm_cred_missing: source=... task=...` prefix so existing
    inspection/alert rules keep matching (spec decision: extend prefix, don't replace).
    """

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
    """Issue #5934: read prompt-source diagnostics from the task env snapshot.

    ``events.py`` 重派终态重建分支把 ``_GRAPE_PROMPT_DIAG``（JSON 文本）写进
    env_extra；worker / direct 两侧经 get_task 解密后都是 dict。缺失或解析失败
    按 ``none`` / 空串兜底，检查器自身故障不得改写失败主路径。
    """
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
    """Pre-execution dependency validation (inject pattern).

    Checks:
    1. Prompt is non-empty (the most common failure cause)
    2. Skill is available (skill_obs_url or skill_files or local skill_dir)
    3. cwd exists or can be created
    4. Repo token is present for git agents
    5. Issue session is valid for git worktree agents
    6. workdir 的 issues/<segment> 与任务 Issue 一致（仅 issues 布局；合成键
       autopilot-* 与既有非 issues 目录不校验，见 #3441）

    Raises DependencyError with a list of missing items if any check fails.
    """
    missing: list[str] = []
    tid = task.get("id", "")
    agent_type = task.get("agent_type") or ""

    # 1. Prompt
    prompt = task.get("prompt") or ""
    if not prompt or not prompt.strip():
        # Issue #5934：历史 a2a 事件重派时 prompt 快照可能为空；重派路径会把
        # 来源/兜底失败原因写入 env_extra._GRAPE_PROMPT_DIAG。带上诊断字段后，
        # classify_blocking_error 可产出 prompt_source / fallback_missed_reason，
        # 区分「真缺配置」与「重派未取到 prompt」。
        _ps, _fm = _prompt_diagnostics(task)
        missing.append(
            f"prompt is empty (task={tid}, prompt_source={_ps}, "
            f"fallback_missed_reason={_fm or 'not_recorded'})")

    # 2. Skill availability - at least one source must exist
    skill_obs_url = task.get("skill_obs_url") or ""
    skill_files = task.get("skill_files") or ""
    skill_name = task.get("skill") or ""
    has_skill_source = bool(skill_obs_url or skill_files or skill_name)
    if not has_skill_source and agent_type not in ("chat", "vod"):
        # chat/vod may not need a skill file
        missing.append(f"skill not configured (skill_obs_url/skill_files/skill all empty, task={tid})")

    # 3. cwd — check if can be created (don't require parent to exist, makedirs will create it)
    cwd = task.get("cwd") or ""
    if cwd and not os.path.isdir(cwd):
        # cwd doesn't exist yet but will be created by makedirs — this is OK
        pass

    # 4. Repo token for git agents (coding/qa/sre need git access)
    # D101 方案二（W12，评审 v2 第 4 点）：检查语义钉死——
    # `repo_key 在册 且 resolve_config_level().level ∉ {"", "user"}`，
    # 只读配置级别**不实际解密 token 值**。resolve 异常/空 level → 跳过
    # 检查项（检查器自身故障不阻断任务，空值由 claim 现取自然暴露）；
    # user level → warning 不拦截（路径 B 任务本就靠 claim 现取注入）。
    # 误报面收敛到"repo 在册但完全无 bot 配置"单一形态。
    _GIT_AGENTS = ("vod", "issue", "coding", "qa", "sre")
    if agent_type in _GIT_AGENTS:
        _rk = task.get("repo_key") or ""
        if not _rk:
            missing.append(f"repo_key is empty for git agent {agent_type} (task={tid})")
        else:
            # worker 进程没有 assembly 层：tokens 端口未绑定 = 本进程不做
            # repo 配置级别判定（token 由 claim 现取注入），跳过整段。
            # 不跳过会在 worker 上对每个 git 类任务刷一条「no repo token
            # config ... likely yield empty token」。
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
                    # 检查器自身故障不阻断任务（跳过，由 claim 现取自然暴露）。
                    # 端口未绑定不是缺陷（worker 无装配层），按 debug 记一条。
                    if "is not bound" in str(_dce):
                        log.debug(f"dependency_check token level probe unavailable "
                                  f"(kernel port unbound, task={tid}): {_dce}")
                    else:
                        log.warning(f"dependency_check token level probe failed "
                                    f"(skipped, task={tid}): {_dce}")

    # 5. Issue session for git worktree agents (warning, not hard fail)
    issue_session_id = task.get("issue_session_id") or ""
    issue_id = task.get("issue_id") or ""
    if agent_type in ("coding", "qa", "sre") and not issue_session_id:
        # Log warning but don't block execution - some tasks may not need worktree
        log.warning(f"issue_session_id is empty for worktree agent {agent_type} (task={tid})")

    # 6. Issue #3441：workdir-Issue 编号一致性校验（fail-fast 硬拦截，不静默继续）。
    #    并发任务曾因错配 workdir 共享同一目录导致提交互相污染；启动入口
    #    比对 workdir 路径中的 issues/<N> 编号与任务 issue_id，不一致即中止。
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
            # 检查器自身故障不阻断任务（与第 4 项 token 探测同口径）
            log.warning(f"workdir issue consistency check failed (skipped, task={tid}): {_wce}")

    if missing:
        log.error(f"Dependency check FAILED for task={tid} agent={agent_type}: {'; '.join(missing)}")
        raise DependencyError(missing)

    log.info(f"Dependency check OK for task={tid} agent={agent_type} engine={engine_name}")


def validate_workspace_execution_env(task: dict, env: dict | None = None) -> None:
    """Issue #5176：工作区运行时前置检查（gitdir/Maven 缓存不可写 → fail-closed）。

    在 **worktree 建好、env 完成 git/Maven 上下文注入之后**调用（此时
    ``inject_git_write_context`` 已写入 ``GRAPE_GIT_WRITABLE`` /
    ``GRAPE_GIT_WORKSPACE_MISSING`` / ``GRAPE_GIT_WORKSPACE_CONFLICT`` /
    ``GRAPE_GIT_REPO_MISMATCH``，``workspace_cache_env`` 已写入
    ``GRAPE_MAVEN_REPO_READONLY``）。与 ``validate_task_dependencies`` 的分工：

    - ``validate_task_dependencies``：建树**之前**的静态前置（prompt/skill/token/工位一致性）；
    - 本函数：建树之后、启动引擎之前，按**实际工作区可用性**决定是否 fail-closed，
      把「只读 gitdir 继续跑、中途报底层 IO 错误」收敛为前置显式失败 + 降级指引。

    失败判据：
    - 工作区缺失 / 真冲突 / CWD 错仓 → 一律失败（对齐 #3482/#3752）；
    - 交付型 agent（coding/sre）git 元数据不可写 → 失败（无法提交/推送交付）；
    - Maven 本地仓库不可写 → 失败（``./mvnw``/``mvn -o`` 必然失败）。

    只读校验型会话（qa）的 gitdir 只读是 #2245 支持的降级形态，不在此拦截；
    非 git agent 或空 env 零副作用。
    """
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
