import contextlib
import json
import logging
import os
import shutil
import socket
import subprocess
from typing import Optional

log = logging.getLogger("devops-bot")


class DependencyError(Exception):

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
        # Issue #5934：历史 a2a 事件重派时 prompt 快照可能为空；重派路径会把
        # 来源/兜底失败原因写入 env_extra._GRAPE_PROMPT_DIAG。带上诊断字段后，
        # classify_blocking_error 可产出 prompt_source / fallback_missed_reason，
        # 区分「真缺配置」与「重派未取到 prompt」。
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

    issue_session_id = task.get("issue_session_id") or ""
    issue_id = task.get("issue_id") or ""
    if agent_type in ("coding", "qa", "sre") and not issue_session_id:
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


# ===================== Issue #7112：pre-push 环境依赖探测与降级 =====================
# coding 工作区的 pre-push 会执行目标仓库自带的钩子（安装时保留为
# ``pre-push.grape-local``，如 ``pnpm verify:fast``）。它依赖本机 pnpm /
# PostgreSQL / 数据库凭据；工作区未预置时钩子必然失败，门禁按硬失败拦掉整条 push
# （Issue #7112）。
#
# 探测事实只用于给「已经失败的本地钩子」归因，不用于执行前跳过：平台无从知道某个
# 仓库的钩子是否真用得到这三类依赖，若按探测结果先跳过，「不用 DB 且 pnpm 缺失」的
# 仓库会无差别丢掉本地检查。依赖齐全时的失败仍按真实代码/测试失败硬拦。
PRE_PUSH_ENV_STRICT_ENV = "GRAPE_PRE_PUSH_ENV_STRICT"
PRE_PUSH_PROBE_TIMEOUT_ENV = "GRAPE_PRE_PUSH_PROBE_TIMEOUT_S"
PRE_PUSH_TCP_TIMEOUT_ENV = "GRAPE_PRE_PUSH_TCP_TIMEOUT_S"
PRE_PUSH_PROBE_TIMEOUT_DEFAULT = 10.0
PRE_PUSH_TCP_TIMEOUT_DEFAULT = 0.5
PRE_PUSH_PG_HOST_VARS = ("GRAPE_PG_HOST", "PGHOST")
PRE_PUSH_PG_PORT_VARS = ("GRAPE_PG_PORT", "PGPORT")
PRE_PUSH_PG_DEFAULT_HOST = "127.0.0.1"
PRE_PUSH_PG_DEFAULT_PORT = 5432
# 数据库连接凭据：URL 形态任一存在即算有凭据；`PGUSER`+`PGPASSWORD` 成对才算。
PRE_PUSH_DB_URL_VARS = ("DATABASE_URL", "GRAPE_DB_URL", "GRAPE_PG_DSN")
PRE_PUSH_DB_USER_VARS = ("PGUSER", "PGPASSWORD")
PRE_PUSH_REASON_PNPM_MISSING = "pnpm_missing"
PRE_PUSH_REASON_POSTGRES_MISSING = "postgres_missing"
PRE_PUSH_REASON_DB_CREDENTIAL_MISSING = "db_credential_missing"
# env_degrade 事实的子项标识（后台按 reason 枚举聚合，与本仓诊断槽对齐）。
PRE_PUSH_SUB_ITEM = "pre-push:local-hook"
ENV_DEGRADE_ERROR_CODE = "env_degrade"
# 诊断槽按 error_code 幂等覆盖，只留最近若干条（与交付降级诊断同口径）。
ENV_DEGRADE_KEEP = 5
PRE_PUSH_REPAIR_VERIFY = "补齐后重跑 `grape git push` 复验（或单独跑一次本地钩子命令）"

_TRUTHY = ("1", "true", "yes", "on")


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def pre_push_env_strict(env: dict | None = None) -> bool:
    """严格模式开关：环境依赖缺失时恢复硬失败语义（``GRAPE_PRE_PUSH_ENV_STRICT=1``）。"""
    env = os.environ if env is None else env
    return _truthy(env.get(PRE_PUSH_ENV_STRICT_ENV))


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
    """跑一条探测命令，返回 ``(ok, 首行摘要)``；异常按失败返回（不向上抛）。"""
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                             check=False)
    except Exception as e:  # noqa: BLE001 - 探测失败即「不可用」，不让异常逃逸
        return False, f"{type(e).__name__}: {e}"
    text = f"{out.stdout or ''}\n{out.stderr or ''}".strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return out.returncode == 0, (first[:120] or f"exit={out.returncode}")


def _probe_tcp(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:  # noqa: BLE001 - 不可达即「缺失」，探测异常不得上抛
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
    """探测 pre-push 本地钩子的环境依赖，返回 ``(ok, missing, repair_hint)``。

    ``missing`` 每项为 ``{"code", "item", "detail", "repair"}``，``code`` 即 env_degrade
    的 reason 枚举（``pnpm_missing`` / ``postgres_missing`` / ``db_credential_missing``）。
    探测项按序：pnpm（可执行 + ``--version``）、PostgreSQL（``host:port`` 可达，复用
    工作区已在跑的实例，本仓不做服务编排）、数据库凭据（PG 可达时要求连接凭据存在——
    服务都没起时无法区分「没凭据」与「没库」两个事实，只报前者可达下的确定结论）。

    ``which`` / ``run`` / ``tcp`` 为注入点（单测替换为确定性探针）。探测自身的失败
    一律折成「该项缺失」并写进 ``detail``，绝不向上抛：探测故障不得把一次真实失败
    变成降级放行。
    """
    env = os.environ if env is None else env
    # ``os.environ`` 是 MutableMapping 而非 dict：按 dict 判定会把整份进程环境丢掉。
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


def pre_push_degrade_report(missing: list, repair_hint: str = "",
                            strict: bool = False) -> str:
    """环境缺失的降级诊断文案（缺什么 / 怎么补 / 降级后失去什么），单一产出口。

    各装配点只调用本函数、不自行拼文案：诊断口径只在这里变化。
    """
    missing = list(missing or [])
    reasons = ",".join(str((m or {}).get("code") or "") for m in missing)
    items = "；".join(
        f"{(m or {}).get('item') or '?'}（{(m or {}).get('detail') or '?'}）"
        for m in missing)
    if strict:
        head = (
            "[pre-push-env] 本地 pre-push 钩子失败，工作区缺环境依赖，且严格模式"
            f"（{PRE_PUSH_ENV_STRICT_ENV}=1）生效：本次 push 按硬失败阻断"
            f"（skipped_env_missing 降级已关闭）")
        outcome = ("  严格模式后果：本次 push 未放行（不降级、不写 "
                   f"{ENV_DEGRADE_ERROR_CODE} 记录）")
        tail = (f"  {PRE_PUSH_ENV_STRICT_ENV} 置 0/未设置时，同类缺失只降级并按 "
                f"skipped_env_missing 记录")
        lines = [
            head,
            f"  缺什么：{items}",
            f"  怎么补：{repair_hint or PRE_PUSH_REPAIR_VERIFY}",
            outcome,
            tail,
        ]
        return "\n".join(lines) + "\n"
    lines = [
        ("[pre-push-env] 本地 pre-push 钩子失败，工作区缺环境依赖 → "
         "skipped_env_missing（子项降级，本次 push 放行，分支守卫照常执行）"),
        f"  缺什么：{items}",
        f"  怎么补：{repair_hint or PRE_PUSH_REPAIR_VERIFY}",
        ("  降级后失去什么：本次未通过本地钩子的代码检查（lint/类型/单测等），"
         "推送已放行，代码质量由后续 qa 审查/CI 兜底"),
        f"  {ENV_DEGRADE_ERROR_CODE}：reasons={reasons} sub_item={PRE_PUSH_SUB_ITEM}",
        f"  恢复硬失败：设置 {PRE_PUSH_ENV_STRICT_ENV}=1 后重推",
    ]
    return "\n".join(lines) + "\n"


def record_env_degrade(missing: list, repo_key: str = "", task_id: str = "",
                       hook_exit_code=None, env: dict | None = None) -> dict:
    """回写 env_degrade 降级事实（结构化日志 + 任务诊断槽，best-effort）。

    降级事实必须可聚合可回溯：日志行 ``env_degrade: reasons=... sub_item=...`` 供
    后台按 reason 枚举聚合；任务诊断槽写 ``error_code=env_degrade`` 的一条（同
    error_code 幂等覆盖），让任务上下文带着「这次推送是靠降级过的」跑下去。
    两条通道都失败时不影响主流程——推送已放行，观测不得反过来阻断交付。
    """
    env = os.environ if env is None else env
    # ``os.environ`` 是 MutableMapping 而非 dict：按 dict 判定会把整份进程环境丢掉。
    if not hasattr(env, "get"):
        env = {}
    reasons = [str((m or {}).get("code") or "") for m in (missing or [])]
    reasons = [r for r in reasons if r]
    try:
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc).isoformat()
    except Exception:  # noqa: BLE001 - 时间仅用于诊断，取不到留空
        ts = ""
    entry = {
        "error_code": ENV_DEGRADE_ERROR_CODE,
        "reasons": reasons,
        "sub_item": PRE_PUSH_SUB_ITEM,
        "repo_key": repo_key or "",
        "hook_exit_code": hook_exit_code,
        "missing": [str((m or {}).get("detail") or "") for m in (missing or [])],
        "diagnostic": True,
        "ts": ts,
    }
    task_id = task_id or str(env.get("GRAPE_TASK_ID") or "").strip()
    # 日志通道故障不得影响推送：观测失败不能反过来阻断交付。
    with contextlib.suppress(Exception):
        log.warning(f"{ENV_DEGRADE_ERROR_CODE}: reasons={','.join(reasons)} "
                    f"sub_item={PRE_PUSH_SUB_ITEM} repo={repo_key or '-'} "
                    f"task={task_id or '-'} hook_exit={hook_exit_code}")
    if task_id:
        _persist_env_degrade(task_id, entry)
    return entry


def _persist_env_degrade(task_id: str, entry: dict) -> None:
    """把 env_degrade 追加进 ``agent_tasks.errors``（同 error_code 幂等覆盖）。

    写通道与交付降级诊断同源（``env_extra_security.runtime_agent_tasks_write``，单库/同域
    拓扑只持 ``session_manager.db_lock``、三库拓扑只持 ``owner_lock("runtime")``）。刻意
    不复用 ``repogit._persist_delivery_degraded_diag``：那是交付链路专用写点，pre-push
    钩子进程导入 repogit 会把整条交付链路拖进每一次 push。

    pre-push 钩子是独立进程、装配层可能缺端口，全程 best-effort：写失败只降 debug，
    不拖垮推送；已在进程 db_lock / 域锁临界区内时不重入（锁序由调用方负责）。
    """
    try:
        from src.domains.runtime.engine.env_extra_security import (
            _nested_under_process_db_lock,
            runtime_agent_tasks_write,
        )
        if _nested_under_process_db_lock():
            return
        with runtime_agent_tasks_write() as _db:
            cur = _db.cursor()
            cur.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = cur.fetchone()
            if not row:
                return
            existing: list = []
            if row[0]:
                try:
                    parsed = json.loads(row[0])
                    existing = parsed if isinstance(parsed, list) else [row[0]]
                except Exception:  # noqa: BLE001 - 存量非 JSON 时按单条文本保留
                    existing = [row[0]]
            existing = [e for e in existing
                        if not (isinstance(e, dict)
                                and e.get("error_code") == ENV_DEGRADE_ERROR_CODE)]
            existing = (existing + [entry])[-ENV_DEGRADE_KEEP:]
            cur.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                        (json.dumps(existing, ensure_ascii=False), task_id))
            _db.commit()
    except Exception as e:  # noqa: BLE001 - 诊断写失败只降级日志，不拖垮推送
        try:
            log.debug(f"env_degrade diagnostic write failed task={task_id}: {e}")
        except Exception:  # noqa: BLE001 - 日志通道同样不可用时放弃留痕
            return
