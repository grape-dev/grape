import contextlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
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
#: 全部命令经 `grape` CLI 执行的技能角色（域技能 SKILL.md 均声明 tools: grape）。
# 直接取职责命令卡的同一份角色定义：额外角色（如 chat）自动纳入 CLI fail-closed，
# 不另起字面量，避免集合漂移。
from src.domains.runtime.engine.skill_materialize import (  # noqa: E402
    CLI_REFERENCE_ROLES as _CLI_AGENTS,
)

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

# Issue #7358：原生二进制架构校验的显式探测目标（os.pathsep 或逗号分隔，
# 相对路径按工作区解析）。扫描范围是浏览器工具实际写入的缓存根与环境显式目标，
# 不做全树扫描。
ENV_NATIVE_BINARY_TARGETS = "GRAPE_NATIVE_BINARY_TARGETS"
# 显式开启时把 home 缓存（puppeteer/playwright 默认下载点）也纳入校验。
ENV_NATIVE_ARCH_CHECK_HOME = "GRAPE_NATIVE_ARCH_CHECK_HOME"

# ===================== Issue #7697：Android 构建任务的工具链快失败 =====================
# 容器入口的预检只写一行告警：缺工具链不是启动阻断条件。真正被浪费的是构建阶段——
# 缺分发包/SDK 时 gradlew 要么从公网拉包、要么跑满构建超时，任务白占着执行池若干分钟
# 才记 BLOCKED。判定只走 scripts/check_gradle_android_env.py 的退出码，本模块不复制
# 它的判据（工具链口径只在那个脚本里变化）。
ANDROID_TOOLCHAIN_CHECKER = "scripts/check_gradle_android_env.py"
ANDROID_GRADLE_BUILD_FILES = (
    "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
# Android 插件声明即「需要 SDK」的判据：普通 JVM Gradle 工程同样要 JDK 与分发包，
# 但不需要 android-<sdk>/build-tools，按「是 Gradle 工程」一律要求会把它们全部拦掉。
ANDROID_GRADLE_PLUGINS = (
    "com.android.application", "com.android.library", "com.android.test",
    "com.android.dynamic-feature")
# 模块常见于根目录下一层（settings.gradle 的 include），再深一层覆盖嵌套模块。
ANDROID_PROJECT_SCAN_DEPTH = 2
ANDROID_PROJECT_SKIP_DIRS = ("build", "node_modules")
ANDROID_BUILD_FILE_READ_LIMIT = 256 * 1024
ANDROID_TOOLCHAIN_CHECK_TIMEOUT = 30.0
# 插件也可经版本目录别名声明（alias(libs.plugins.android.application)）：构建脚本里
# 没有插件 id，只有别名，判据必须落到目录里那条插件定义上。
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
    """运行域 CLI 依赖核对（Issue #7052 §4）：存在性 + 版本。

    `grape` CLI 是 vod/issue/coding/qa/sre 全部技能的运行时依赖，技能包各自只声明
    `tools: [grape]`，不声明路径。任务启动入口集中核对一次用于留痕：缺二进制不再
    fail-closed（agent 可按 skill 指导自行下载/安装 CLI），只告警；版本低于拦截线 =
    可用但会踩已知兼容洞（告警，不阻断）。
    """
    from src.domains.runtime.engine import cli_version_guard as _cv
    from src.kernel.cli_version import resolve_cli_binary
    raw = (os.environ.get("GRAPE_CLI_BIN") or "").strip() or "grape"
    exe = resolve_cli_binary(raw) or ""
    if not exe:
        return {"status": "missing", "binary": raw, "version": "",
                "floor": _cv.format_version(_cv.intercept_floor())}
    # probe_cli_version 自身吞掉异常并返回 ""；不可解析版本由 check() 判 unknown，
    # 不折叠成 ok（Issue #7052）。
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
    _GIT_AGENTS = _WORKSPACE_GIT_AGENTS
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

    if agent_type in _CLI_AGENTS:
        _cli = probe_cli_dependency()
        if _cli.get("status") == "missing":
            # 缺 CLI 不阻断：agent 可按 skill 指导自行下载/安装 grape CLI。
            # 只告警留痕，避免排障时误以为是环境缺陷导致的整任务失败。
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
            # 二进制在、--version 探活失败/不可解析：不阻断，但必须留痕，否则版本核对静默失效。
            log.warning(
                f"runtime CLI 'grape' present but version unverifiable "
                f"(task={tid}, agent={agent_type}, binary='{_cli.get('binary') or '?'}'): "
                f"{_cli.get('detail') or 'no --version output'}")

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
    # 源码树里 scripts/ 与本文件所在目录同级：逐级上溯查找，不依赖文件层级深度。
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
    except Exception as exc:  # noqa: BLE001 - 预检自身故障不阻断任务，交给构建阶段暴露
        log.warning(f"android toolchain preflight failed to run (skipped, "
                    f"task={task.get('id', '')}): {exc}")
        return ""
    if int(getattr(proc, "returncode", 1) or 0) == 0:
        return ""
    detail = {}
    try:
        detail = json.loads(getattr(proc, "stdout", "") or "{}")
    except Exception:  # noqa: BLE001 - 非 JSON 出参只留原始首行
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
    try:
        missing.extend(_native_arch_missing(task, env))
    except Exception as _nae:  # noqa: BLE001 - 校验器故障按跳过处理，不阻断任务
        # 探测失败不等于产物架构错误，校验器自身故障不阻断任务。
        log.warning(f"native arch preflight skipped (task={tid}): {_nae}")

    # Issue #7697：Android 构建缺工具链时在此收口（env_missing），不让一次注定超时的
    # 构建占住执行池；非 Android 工程不产生任何判定。
    _android_missing = android_toolchain_missing(task, env, cwd=cwd)
    if _android_missing:
        missing.append(_android_missing)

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
# 显式确认通道：失败输出无法佐证环境缺失时，人工确认后据此强制降级。
PRE_PUSH_ENV_DEGRADE_ENV = "GRAPE_PRE_PUSH_ENV_DEGRADE"
PRE_PUSH_PROBE_TIMEOUT_ENV = "GRAPE_PRE_PUSH_PROBE_TIMEOUT_S"
PRE_PUSH_TCP_TIMEOUT_ENV = "GRAPE_PRE_PUSH_TCP_TIMEOUT_S"
# [五源 rationale 2026-12-16 架构守护 B2] pnpm --version 的进程墙钟上限：Policy 初值
# 10s（同 delivery_verify.py 的 CODEARTS_GIT_PROBE_TIMEOUT_SECONDS「冷启动/慢盘工作区
# 未做 P99 实测前不收紧」口径）；env 可覆盖以便实测后按分布调参。
PRE_PUSH_PROBE_TIMEOUT_DEFAULT = 10.0
# [五源 rationale 2026-12-16 架构守护 B2] 0.4s = 本机 loopback 连接建立上界（探测只判
# 「服务在不在」，无跨网段场景；对齐 install.py 的 _port_open 既有 0.4s 口径）。
PRE_PUSH_TCP_TIMEOUT_DEFAULT = 0.4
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
# 门禁协议结论词：Python 子进程 stdout 产出、shell 层消费；两处引用同一常量来源。
PRE_PUSH_PROBE_PRESENT = "present"
PRE_PUSH_PROBE_MISSING = "missing"
PRE_PUSH_GATE_SKIPPED = "skipped"
PRE_PUSH_GATE_BLOCKED = "blocked"
# 降级必须有失败侧一手证据：只有本地钩子输出命中「被缺的那一项自己」的服务/命令标识，
# 才算本次失败由它引起。退出码 126/127（不可执行/命令不存在）本身即一手证据，无需匹配。
# token 一律绑定缺失项自己的名字，不收 ``database`` / ``password`` / ``connection refused``
# 这类任何失败都可能带上的泛词：泛词会把真实 lint/单测失败当成环境缺失放行（QA F1）。
# 不产出 libpq 短语的客户端（如 node ``pg`` 的 ECONNREFUSED）其失败按证据不足硬拦，
# 由显式确认通道 ``GRAPE_PRE_PUSH_ENV_DEGRADE=1`` 人工放行。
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
# 本地钩子输出尾部留存上限：只作事后归因复核，防止把整段测试日志塞进诊断槽。
PRE_PUSH_OUTPUT_TAIL_MAX = 2000
# env_degrade 事实的子项标识（任务诊断槽按 error_code 幂等覆盖）。
PRE_PUSH_SUB_ITEM = "pre-push:local-hook"
ENV_DEGRADE_ERROR_CODE = "env_degrade"
# 写失败的可聚合 marker（固定前缀 + task/reason，后台可 grep/计数）。
ENV_DEGRADE_WRITE_FAILED_MARKER = "env_degrade_write_failed"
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


def pre_push_env_force_degrade(env: dict | None = None) -> bool:
    """显式确认降级（``GRAPE_PRE_PUSH_ENV_DEGRADE=1``）：跳过失败侧证据校验。

    仅用于失败输出无法佐证、但人工确认失败确由环境缺失引起的场景；严格模式优先。
    """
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
    """跑一条探测命令，返回 ``(ok, 首行摘要)``；异常按失败返回（不向上抛）。"""
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                             check=False)
    except Exception as e:  # noqa: BLE001 - 探测失败即「不可用」，不让异常逃逸
        return False, f"{type(e).__name__}: {e}"
    text = f"{out.stdout or ''}\n{out.stderr or ''}".strip()
    # 诊断首行只取 120 字符：探测结论只需可辨认的首个错误行，完整输出留在失败侧。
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


def read_hook_output_tail(path: str, limit: int = PRE_PUSH_OUTPUT_TAIL_MAX) -> str:
    """读本地钩子输出尾部（失败侧一手证据）；读不到返回空串，不向上抛。"""
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except Exception:  # noqa: BLE001 - 取证失败按无证据处理（保持硬失败）
        return ""
    return data.strip()[-limit:]


def pre_push_degrade_corroborated(missing: list, local_rc, output_tail: str) -> bool:
    """失败侧证据是否支撑「本次钩子失败由探测到的缺失项引起」。

    ``local_rc`` 为 126/127 直接成立（shell 无法执行钩子/命令）；否则要求输出命中某
    缺失项自己的服务/命令标识。无证据时由调用方维持硬失败，避免把真实代码/测试失败
    误判成环境缺失放行（QA F1）。
    """
    try:
        if int(local_rc) in PRE_PUSH_EVIDENCE_RC:
            return True
    except (TypeError, ValueError):
        pass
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
    """环境缺失的诊断文案（缺什么 / 怎么补 / 结果），单一产出口。

    各装配点只调用本函数、不自行拼文案：诊断口径只在这里变化。``corroborated=False``
    时输出「证据不足、维持硬失败」并给出显式确认通道；降级分支只在落库完成后打印，且
    记录状态取自 ``record``（``record_env_degrade`` 的返回值）——未落库时不得声称已写入
    （QA F2）。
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
    """把钩子输出里出现的数据库凭据值替换成占位，避免原始输出把密钥带进诊断槽。"""
    for name in PRE_PUSH_DB_URL_VARS + ("PGPASSWORD",):
        value = str(env.get(name) or "").strip()
        if value and len(value) >= 4:
            text = text.replace(value, "***")
    return text


def record_env_degrade(missing: list, repo_key: str = "", task_id: str = "",
                       hook_exit_code=None, hook_output_tail: str = "",
                       env: dict | None = None) -> dict:
    """回写 env_degrade 降级事实（stderr 诊断行 + 任务诊断槽，best-effort）。

    降级事实必须可回溯：日志行 ``env_degrade: reasons=... sub_item=...`` 进 stderr/日志
    便于后台按 reason 枚举聚合；任务诊断槽写 ``error_code=env_degrade`` 的一条（同
    error_code 幂等覆盖），让任务上下文带着「这次推送是靠降级过的」跑下去。记录里保留
    ``hook_exit_code`` 与钩子输出尾部，事后可复核归因是否成立。两条通道都失败时不影响
    主流程——推送已放行，观测不得反过来阻断交付；诊断槽写失败会升级为固定 marker
    ``env_degrade_write_failed``（不再 debug 静默）。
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
    # 落库之后再输出日志/marker：观测文案不得先于实际结果承诺「已记录」。
    with contextlib.suppress(Exception):
        log.warning(f"{ENV_DEGRADE_ERROR_CODE}: reasons={','.join(reasons)} "
                    f"sub_item={PRE_PUSH_SUB_ITEM} repo={repo_key or '-'} "
                    f"task={task_id or '-'} hook_exit={hook_exit_code}")
    if persist_error:
        _emit_env_degrade_write_failed(task_id, persist_error)
    return entry


def _emit_env_degrade_write_failed(task_id: str, reason: str) -> None:
    """诊断槽写失败的固定可聚合 marker（stderr + 日志，不改变推送结果）。"""
    marker = (f"{ENV_DEGRADE_WRITE_FAILED_MARKER} task={task_id or '-'} "
              f"reason={reason}")
    with contextlib.suppress(Exception):
        log.warning(marker)
    with contextlib.suppress(Exception):
        sys.stderr.write(marker + "\n")
        sys.stderr.flush()


def _persist_env_degrade(task_id: str, entry: dict) -> str:
    """把 env_degrade 追加进 ``agent_tasks.errors``（同 error_code 幂等覆盖）。

    返回空串表示写入成功（或无需写）；非空为失败原因，由调用方升级成可聚合 marker。
    写通道与交付降级诊断同源（``env_extra_security.runtime_agent_tasks_write``，单库/同域
    拓扑只持 ``session_manager.db_lock``、三库拓扑只持 ``owner_lock("runtime")``）。刻意
    不复用 ``repogit._persist_delivery_degraded_diag``：那是交付链路专用写点，pre-push
    钩子进程导入 repogit 会把整条交付链路拖进每一次 push。

    pre-push 钩子是独立进程、装配层可能缺端口，全程 best-effort：写失败上报 marker，
    不拖垮推送；已在进程 db_lock / 域锁临界区内时不重入（锁序由调用方负责）。
    """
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
                # 钩子进程可能连到不含该任务的库（三库拓扑回落）：不能静默当成功。
                return "task_row_missing"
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
        return ""
    except Exception as e:  # noqa: BLE001 - 诊断写失败上报 marker，不拖垮推送
        return f"{type(e).__name__}: {e}"
