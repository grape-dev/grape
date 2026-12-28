"""把 npm 全局 bin 幂等并入 agent 会话 PATH，并自检声明的全局 CLI 可执行性。

背景（Issue #7066）：`gallery-sdd apply` 等工具经 `npm install -g` 装进 npm 全局
bin，但会话 env 的 PATH 不含该目录——安装成功、`command -v` 仍 not found，新
worktree 首次 `npm run build:test` 在 check:specs-strict 阶段必红，需人工
`export PATH=$(npm prefix -g)/bin` 才能过。

本模块只承担装配层职责：产出「PATH 已含 npm 全局 bin」这一事实，并给出
「声明的全局命令是否可执行」这一自检结论，不改变下游消费方契约。

- 目录来源：运行时探测 `npm prefix -g`，不写死路径（worker 上 node 前缀随
  系统包 / nvm / 容器镜像而变）；POSIX 取 `<prefix>/bin`，Windows 取 `<prefix>`。
- 探测在装配所在主机执行并进程内缓存成功结果；失败不缓存（下一任务重探测）、
  记 warning 并降级跳过注入，绝不让会话启动失败。
- 注入只在目录缺席时前置，已有条目顺序不变、重复装配不叠加。
- 自检对象来自工作区 `package.json` 脚本的段首命令或显式声明；无声明则不作检查。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading

from src.kernel.config import log

# npm 探测超时：装配在任务启动关键路径上，探测卡死比缺目录更糟。
_PROBE_TIMEOUT_SECONDS = 5

# 进程内缓存：worker 上 npm 前缀在同进程生命周期内不变化，多个任务共享一次探测。
_probe_lock = threading.Lock()
_probe_cache: dict = {"resolved": False, "bin_dir": ""}

# package.json 脚本段首里不是「全局 CLI」的常见命令：包管理器/运行时/壳内建/ npm 动词。
_NON_GLOBAL_COMMANDS = frozenset({
    "npm", "npx", "yarn", "pnpm", "corepack", "node", "bun", "deno",
    "sh", "bash", "zsh", "dash", "fish", "env", "exec", "eval",
    "cd", "echo", "set", "export", "unset", "true", "false", "test", "if", "then",
    "run", "install", "ci", "start", "build", "add", "remove",
})

# 段分隔符：一个 npm script 用这些算子串起多条命令，逐段只取段首命令。
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\||\n")

# 合法 CLI 名形态：避免把路径、脚本文件、带变量的片段当命令。
_CLI_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SCRIPT_FILE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".json", ".sh", ".ps1")


def _probe_npm_global_bin_dir() -> str:
    """在锁外执行一次 npm 全局前缀探测；失败返回空串（调用方降级跳过）。"""
    try:
        if os.name == "nt":
            cmd = ["cmd", "/c", "npm", "prefix", "-g"]
        else:
            cmd = ["npm", "prefix", "-g"]
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT_SECONDS, check=False, text=True,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if proc.returncode != 0 or not lines:
            log.warning(
                f"npm global bin probe failed: returncode={proc.returncode}, "
                f"stdout_empty={not lines}（下次装配重试）"
            )
            return ""
        prefix = lines[-1]
        return prefix if os.name == "nt" else os.path.join(prefix, "bin")
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning(
            f"npm global bin probe skipped: {type(exc).__name__}: {exc}（下次装配重试）"
        )
        return ""


def _npm_global_bin_dir() -> str:
    """探测 npm 全局 bin 目录；探测失败返回空串（调用方降级跳过）。

    探测只读：不安装 npm、不改 npm 前缀。stdout 取最后一个非空行以防 npm 在
    stdout 前置提示；stderr 丢弃（npm 自身告警不淹没装配日志）。

    锁只保护缓存双检写入，子进程探测在锁外进行：并发装配不再因一次最长 5s 的
    探测互相串行。只缓存成功结果：worker 长驻，一次瞬时失败（npm 暂不可用、
    PATH 未就绪）若与「成功」共用 resolved 位，会让注入在整个进程生命周期内
    静默失效，正是本单要修的那类故障。
    """
    if _probe_cache["resolved"]:
        return _probe_cache["bin_dir"]
    candidate = _probe_npm_global_bin_dir()
    if not candidate:
        return ""
    with _probe_lock:
        if _probe_cache["resolved"]:
            return _probe_cache["bin_dir"]
        _probe_cache["bin_dir"] = candidate
        _probe_cache["resolved"] = True
        return candidate


def _path_entries(path: str) -> list:
    return [entry for entry in (path or "").split(os.pathsep) if entry]


def _same_dir(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def ensure_npm_global_bin_on_path(env: dict) -> str:
    """幂等把 npm 全局 bin 前置到 env['PATH']；返回本次注入目录（未注入为空串）。

    已在 PATH 中（任意位置）时不动，保留原有条目顺序；重复调用不叠加。
    只在 env 自带非空 PATH 时前置：缺 PATH 的 env（如远程沙箱只下发任务变量）
    若被写成单条目录，子进程会丢失默认搜索路径——此时交回调用方，由其自身
    的环境决定默认 PATH，探测结果不能作为跨主机的 PATH 基线。
    """
    if not isinstance(env, dict):
        return ""
    current = env.get("PATH")
    if not isinstance(current, str) or not current:
        return ""
    bin_dir = _npm_global_bin_dir()
    if not bin_dir:
        return ""
    if any(_same_dir(entry, bin_dir) for entry in _path_entries(current)):
        return ""
    env["PATH"] = bin_dir + os.pathsep + current
    return bin_dir


def _declared_global_clis(env: dict, cwd: str) -> list:
    """收集本工作区声明、应从全局 PATH 解析的命令名（保持声明顺序、去重）。

    来源一：显式声明 ``GRAPE_REQUIRED_CLIS``（逗号/空白分隔，内部注入用）。
    来源二：``<cwd>/package.json`` 的 scripts——逐段取段首命令，剔除脚本名、
    包管理器/运行时/壳内建与脚本文件，剩下的就是直接调用的全局 CLI。
    """
    names: list = []
    seen: set = set()

    def _add(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            names.append(name)

    raw_decl = env.get("GRAPE_REQUIRED_CLIS") if isinstance(env, dict) else ""
    for name in re.split(r"[,\s]+", raw_decl or ""):
        if _CLI_NAME.match(name) and name.lower() not in _NON_GLOBAL_COMMANDS:
            _add(name)

    if not cwd:
        return names
    package_json = os.path.join(cwd, "package.json")
    try:
        with open(package_json, encoding="utf-8") as fh:
            manifest = json.load(fh) or {}
    except (OSError, ValueError) as exc:
        log.debug(f"read package.json scripts skipped: {type(exc).__name__}: {exc}")
        return names
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    if not isinstance(scripts, dict):
        return names

    # 本地依赖提供的命令由 `npm run` 自动从 node_modules/.bin 解析，不算全局 CLI；
    # 依赖名即其 bin 名是 npm 生态的常见形态，据此剔除可避免把本地工具误报为缺失。
    dependency_names: set = set()
    for field in ("dependencies", "devDependencies", "optionalDependencies",
                  "peerDependencies"):
        deps = manifest.get(field)
        if isinstance(deps, dict):
            dependency_names.update(str(k) for k in deps)

    script_names = {str(k) for k in scripts}
    for body in scripts.values():
        if not isinstance(body, str):
            continue
        for segment in _SEGMENT_SPLIT.split(body):
            tokens = segment.strip().split()
            head = tokens[0] if tokens else ""
            # 跳过前置变量赋值（FOO=bar cmd）——真正的命令是赋值之后的第一个 token
            if "=" in head:
                head = next((t for t in tokens if "=" not in t), "")
            if not head or head.startswith("-") or "/" in head or "\\" in head:
                continue
            if head.lower().endswith(_SCRIPT_FILE_SUFFIXES):
                continue
            if head in script_names or head in dependency_names:
                continue
            if head.lower() in _NON_GLOBAL_COMMANDS:
                continue
            if _CLI_NAME.match(head):
                _add(head)
    return names


def check_declared_global_clis(env: dict, cwd: str = "", label: str = "") -> list:
    """对声明的全局 CLI 做 ``command -v`` 自检；缺失返回缺失名单并告警，不阻断。

    自检用 env 里的 PATH——即真正交给 agent shell 的那份——而不是宿主机 PATH，
    否则装配注入失效时仍会「自检通过」。
    """
    declared = _declared_global_clis(env, cwd)
    if not declared:
        return []
    path = (env or {}).get("PATH") or ""
    if not path:
        return []
    missing = [name for name in declared if shutil.which(name, path=path) is None]
    if missing:
        bin_dir = _npm_global_bin_dir()
        if not bin_dir:
            reason = "未探测到 npm 全局 bin 目录"
        elif any(_same_dir(entry, bin_dir) for entry in _path_entries(path)):
            reason = f"npm 全局 bin（{bin_dir}）已在 PATH，但声明的全局命令不可执行"
        else:
            reason = f"PATH 缺 npm 全局 bin（{bin_dir}）"
        log.warning(
            f"{label}{reason}：命令未安装或不可执行 {missing}；"
            f"请检查 npm 全局安装与 PATH 装配（不阻断任务）"
        )
    return missing


def finalize_agent_path(env: dict, *, cwd: str = "", label: str = "") -> list:
    """装配末尾对最终 env 执行 PATH 收口：幂等注入 npm 全局 bin + 声明 CLI 自检。

    供唯一发布点在各 transport 入口统一调用，避免逐入口各拼一段。
    """
    ensure_npm_global_bin_on_path(env)
    return check_declared_global_clis(env, cwd=cwd, label=label)