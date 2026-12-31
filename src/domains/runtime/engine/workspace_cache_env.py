from __future__ import annotations

import hashlib
import json
import ntpath
import os
import shutil
import socket
import subprocess

from src.domains.runtime.engine import native_arch
from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

ENV_MAVEN_OPTS = "MAVEN_OPTS"
ENV_MAVEN_USER_HOME = "MAVEN_USER_HOME"
ENV_MAVEN_REPO_LOCAL = "GRAPE_MAVEN_REPO_LOCAL"
ENV_MAVEN_USER_HOME_GRAPE = "GRAPE_MAVEN_USER_HOME"
ENV_MAVEN_SEED_HOME = "GRAPE_MAVEN_SEED_HOME"
ENV_MAVEN_SEED_DEPS = "GRAPE_MAVEN_SEED_DEPS"
ENV_MAVEN_READONLY = "GRAPE_MAVEN_REPO_READONLY"
ENV_MAVEN_READONLY_REASON = "GRAPE_MAVEN_REPO_READONLY_REASON"

ENV_JAVA_HOME = "JAVA_HOME"
ENV_JDK_CANDIDATES = "GRAPE_JAVA_HOME_CANDIDATES"
ENV_JDK17_HOME = "GRAPE_JDK17_HOME"

JVM_ROOT = "/usr/lib/jvm"

ENV_PNPM_HOME = "PNPM_HOME"
# store 目录两套前缀都要写：pnpm 读 ``pnpm_config_*``，旧版本/部分工具链只读 npm 形态的
# ``npm_config_*``——实测 pnpm 11 忽略 npm_config_store_dir、认 pnpm_config_store_dir。
ENV_PNPM_STORE_DIR = "npm_config_store_dir"
ENV_PNPM_STORE_DIR_NATIVE = "pnpm_config_store_dir"
ENV_PNPM_STORE_DIR_KEYS = (ENV_PNPM_STORE_DIR, ENV_PNPM_STORE_DIR_NATIVE)
ENV_PNPM_STORE_PATH = "GRAPE_PNPM_STORE_PATH"
ENV_PNPM_STORE_READONLY = "GRAPE_PNPM_STORE_READONLY"
ENV_PNPM_STORE_READONLY_REASON = "GRAPE_PNPM_STORE_READONLY_REASON"
ENV_PNPM_CLI_TIMEOUT = "GRAPE_PNPM_CLI_TIMEOUT_SECONDS"

MAVEN_DIRNAME = ".m2"
MAVEN_REPO_DIRNAME = "repository"

PNPM_HOME_DIRNAME = "pnpm-home"
PNPM_STORE_DIRNAME = "pnpm-store"
# pnpm 未设 PNPM_HOME 时的默认存储根：``~/.local/share/pnpm/store``（worker 上该挂载只读）。
PNPM_DEFAULT_STORE_REL = os.path.join(".local", "share", "pnpm", "store")
# pnpm CLI 探活超时：当前为待决策占位，未配置/非法时不执行外部探活（fail-closed
# 跳过探测，避免无界等待），由调用方回退默认 store 口径。
# 五源登记见 docs/issue-7600/pending-values.md：
#   1. 来源：本单新增 `pnpm store path` 探活超时，非既有配置迁移
#   2. 上游约束：pnpm 未规定 store path 探测耗时上限
#   3. 影响面：过短→慢盘/冷启动误判超时并静默跳过探活；过长→拉长会话启动装配
#   4. 回退路径：env GRAPE_PNPM_CLI_TIMEOUT_SECONDS 可配置（正数秒）；未配置不探活
#   5. 定案证据：需 worker 上 pnpm store path 冷/热启动耗时分布实测来收敛（见下条五源登记）
# 来源=五源登记：<undecided: 需要 worker 上 pnpm store path 冷/热启动耗时分布实测来收敛>；待决策占位，非最终策略值。


def _pnpm_cli_timeout() -> float | None:
    raw = (os.environ.get(ENV_PNPM_CLI_TIMEOUT) or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        log.warning(f"{ENV_PNPM_CLI_TIMEOUT}={raw!r} not numeric; "
                    "pnpm store path probe skipped (pending measurement)")
        return None
    if val <= 0:
        log.warning(f"{ENV_PNPM_CLI_TIMEOUT}={raw!r} non-positive; "
                    "pnpm store path probe skipped (pending measurement)")
        return None
    return val

# 预热依赖锚点：``repository`` = ``<MAVEN_USER_HOME>/repository``（本地仓库），
# ``home`` = ``<MAVEN_USER_HOME>``（wrapper 发行版缓存所在）。
SEED_SCOPE_REPOSITORY = "repository"
SEED_SCOPE_HOME = "home"

DEFAULT_SEED_DEPS = (
    (SEED_SCOPE_REPOSITORY, "com/h2database/h2"),
    (SEED_SCOPE_HOME, "wrapper"),
)


def workspace_maven_home(workdir: str) -> str:
    return os.path.join(workdir, MAVEN_DIRNAME) if workdir else ""


def workspace_maven_repo_local(workdir: str) -> str:
    home = workspace_maven_home(workdir)
    return os.path.join(home, MAVEN_REPO_DIRNAME) if home else ""


def is_maven_project(workdir: str) -> bool:
    if not workdir or not os.path.isdir(workdir):
        return False
    for name in ("pom.xml", "mvnw", "mvnw.cmd", ".mvn"):
        if os.path.exists(os.path.join(workdir, name)):
            return True
    return False


def _probe_path_writable(path: str) -> tuple[bool, str]:
    if not path:
        return False, "empty path"
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return False, (e.strerror or str(e))
    probe = os.path.join(path, f".grape-cache-probe-{os.getpid()}")
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True, ""
    except OSError as e:
        return False, (e.strerror or str(e))


def _resolve_home(env: dict, workdir: str, user_home: str | None) -> str:
    if user_home:
        return user_home
    declared = (env.get(ENV_MAVEN_USER_HOME) or "").strip()
    if declared and _probe_path_writable(declared)[0]:
        return declared
    return workspace_maven_home(workdir)


def inject_maven_workspace_env(env: dict, workdir: str, *,
                               repo_local: str | None = None,
                               user_home: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    if not workdir:
        return env
    home = _resolve_home(env, workdir, user_home)
    repo = repo_local or os.path.join(home, MAVEN_REPO_DIRNAME)
    existing = (env.get(ENV_MAVEN_OPTS) or "").strip()
    opt = f"-Dmaven.repo.local={repo}"
    if opt not in existing:
        env[ENV_MAVEN_OPTS] = f"{existing} {opt}".strip()
    declared_home = (env.get(ENV_MAVEN_USER_HOME) or "").strip()
    if not declared_home or declared_home != home:
        env[ENV_MAVEN_USER_HOME] = home
    env[ENV_MAVEN_REPO_LOCAL] = repo
    env[ENV_MAVEN_USER_HOME_GRAPE] = home
    ok, why = _probe_path_writable(home)
    if not ok:
        env[ENV_MAVEN_READONLY] = "true"
        env[ENV_MAVEN_READONLY_REASON] = why
    else:
        env.pop(ENV_MAVEN_READONLY, None)
        env.pop(ENV_MAVEN_READONLY_REASON, None)
    return env


def _resolve_seed_home(seed_home: str | None, env: dict) -> str:
    if seed_home:
        return seed_home
    declared = (env.get(ENV_MAVEN_SEED_HOME) or "").strip()
    if declared:
        return declared
    return os.path.expanduser(os.path.join("~", MAVEN_DIRNAME))


def _normalize_seed_dep(dep) -> tuple[str, str]:
    if isinstance(dep, (tuple, list)) and len(dep) == 2:
        scope, rel = dep
        return str(scope), str(rel)
    return SEED_SCOPE_REPOSITORY, str(dep)


def _resolve_seed_deps(deps, env: dict) -> tuple:
    if deps is not None:
        return tuple(deps)
    raw = (env.get(ENV_MAVEN_SEED_DEPS) or "").strip()
    if raw:
        return tuple(p.strip() for p in raw.split(",") if p.strip())
    return DEFAULT_SEED_DEPS


def preseed_maven_repo(env: dict, workdir: str, *,
                       seed_home: str | None = None,
                       deps=None) -> dict:
    env = env if isinstance(env, dict) else {}
    out = {"seeded": False, "target": "", "seed": "", "copied": [], "missing": []}
    if not workdir:
        return out
    repo = (env.get(ENV_MAVEN_REPO_LOCAL) or "").strip() or workspace_maven_repo_local(workdir)
    home = (env.get(ENV_MAVEN_USER_HOME_GRAPE) or "").strip() or workspace_maven_home(workdir)
    out["target"] = repo
    seed_root = _resolve_seed_home(seed_home, env)
    out["seed"] = seed_root
    if not os.path.isdir(seed_root):
        log.info("maven preseed: seed home not found, skip (%s)", seed_root)
        return out
    roots = {
        SEED_SCOPE_REPOSITORY: (os.path.join(seed_root, MAVEN_REPO_DIRNAME), repo),
        SEED_SCOPE_HOME: (seed_root, home),
    }
    try:
        os.makedirs(repo, exist_ok=True)
        if home and home != repo:
            os.makedirs(home, exist_ok=True)
    except OSError as e:
        log.warning("maven preseed: cannot create target home %s: %s", home, e)
        return out
    for dep in _resolve_seed_deps(deps, env):
        scope, rel = _normalize_seed_dep(dep)
        seed_base, target_base = roots.get(scope, roots[SEED_SCOPE_REPOSITORY])
        src = os.path.join(seed_base, rel)
        dst = os.path.join(target_base, rel)
        if not os.path.isdir(src):
            out["missing"].append(rel)
            continue
        if os.path.isdir(dst):
            continue
        try:
            shutil.copytree(src, dst, dirs_exist_ok=True)
            out["copied"].append(rel)
        except Exception as e:
            log.warning("maven preseed: copy %s:%s failed: %s", scope, rel, e)
    if out["copied"]:
        out["seeded"] = True
        log.info("maven preseed: copied %s -> %s", out["copied"], home)
    return out


def detect_jdk_candidates(jvm_root: str | None = None) -> list[tuple[int, str]]:
    """扫描 JVM 安装根（默认 /usr/lib/jvm），按目录名解析 JDK 主版本，升序返回。

    目录命名约定为 ``java-<major>-openjdk-<arch>``（Debian 系 openjdk 打包规范，
    也覆盖 ``java-21-openjdk`` 这类省 arch 的形态）。无法解析出主版本序数的
    目录（``jvm``/``jre-1.8.0-...``/杂项）一律忽略，探测失败视为无候选。

    返回 ``[(major, java_home_path), ...]``；同一版本只保留字典序首个目录
    （Debian 打包下同版本多目录属残留态，取其一即可供 JAVA_HOME 使用）。
    """
    root = jvm_root or JVM_ROOT
    if not root or not os.path.isdir(root):
        return []
    found: list[tuple[int, str]] = []
    seen_versions: set[int] = set()
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        parts = name.split("-")
        if len(parts) < 2 or parts[0] != "java":
            continue
        try:
            major = int(parts[1])
        except ValueError:
            log.debug("suppressed exception")
            continue
        if major in seen_versions:
            continue
        seen_versions.add(major)
        found.append((major, path))
    return found


def inject_jdk_env(env: dict, workdir: str) -> dict:
    """Issue #6568：为 Maven 项目会话注入可用 JDK 候选清单（不切默认）。

    - ``GRAPE_JAVA_HOME_CANDIDATES``：``os.pathsep`` 连接的候选路径，高版本在前
      （17 优先于 11），供会话在门禁前选择正确版本；
    - ``GRAPE_JDK17_HOME``：17 的 JAVA_HOME（存在时），``export JAVA_HOME=<它>``
      即可让 target=17 工程通过 mvn 编译/测试门禁；
    - 会话已显式设置 ``JAVA_HOME`` 时尊重既有选择：不注入候选键、不改写
      ``JAVA_HOME``（``respected_java_home`` 回显，向后兼容硬约束）；
    - 非 Maven 项目 / 无候选 / 空 workdir 零副作用。

    Returns: ``{"applicable", "jdk17_home", "candidates", "respected_java_home"}``。
    """
    env = env if isinstance(env, dict) else {}
    out = {"applicable": False, "jdk17_home": "", "candidates": [],
           "respected_java_home": ""}
    if not workdir or not is_maven_project(workdir):
        return out
    out["applicable"] = True
    explicit = (env.get(ENV_JAVA_HOME) or "").strip()
    if explicit:
        out["respected_java_home"] = explicit
        return out
    cands = detect_jdk_candidates()
    out["candidates"] = [p for _, p in cands]
    if not cands:
        return out
    ordered = sorted(cands, key=lambda c: -c[0])
    env[ENV_JDK_CANDIDATES] = os.pathsep.join(p for _, p in ordered)
    for major, path in ordered:
        if major == 17:
            env[ENV_JDK17_HOME] = path
            out["jdk17_home"] = path
            break
    return out


def maybe_inject_maven_env(env: dict, workdir: str, *,
                           seed_home: str | None = None,
                           deps=None) -> dict:
    """按需为 Maven 项目注入 workspace 缓存并预热；非 Maven 项目零副作用。

    Returns: ``{"applicable", "repo_local", "user_home", "preseed", "readonly",
    "jdk17_home", "jdk_candidates", "jdk_java_home_respected"}``。
    """
    out = {"applicable": False, "repo_local": "", "user_home": "",
           "preseed": {}, "readonly": False,
           "jdk17_home": "", "jdk_candidates": [], "jdk_java_home_respected": ""}
    if not workdir or not is_maven_project(workdir):
        return out
    inject_maven_workspace_env(env, workdir)
    _jdk = inject_jdk_env(env, workdir)
    out["applicable"] = True
    out["repo_local"] = (env.get(ENV_MAVEN_REPO_LOCAL) or "").strip()
    out["user_home"] = (env.get(ENV_MAVEN_USER_HOME) or "").strip()
    out["readonly"] = (env.get(ENV_MAVEN_READONLY) == "true")
    out["jdk17_home"] = _jdk.get("jdk17_home") or ""
    out["jdk_candidates"] = _jdk.get("candidates") or []
    out["jdk_java_home_respected"] = _jdk.get("respected_java_home") or ""
    if not out["readonly"]:
        out["preseed"] = preseed_maven_repo(env, workdir, seed_home=seed_home, deps=deps)
    return out


# Issue #7735：npm/pnpm/yarn 依赖源与按锁文件离线缓存。registry 覆盖走进程级
# npm_config_* / yarn / pnpm 环境变量，不修改仓库内 .npmrc。
ENV_NPM_REGISTRY = "GRAPE_NPM_REGISTRY"
ENV_NPM_REGISTRY_MAP = "GRAPE_NPM_REGISTRY_MAP"
ENV_NPM_REGISTRY_FALLBACK = "GRAPE_NPM_REGISTRY_FALLBACK"
ENV_NPM_CACHE_DIR = "GRAPE_NPM_CACHE_DIR"
ENV_NPM_SEED_HOME = "GRAPE_NPM_SEED_HOME"
ENV_NPM_REGISTRY_EFFECTIVE = "GRAPE_NPM_REGISTRY_EFFECTIVE"
ENV_NPM_REGISTRY_SOURCE = "GRAPE_NPM_REGISTRY_SOURCE"
ENV_NPM_CACHE_READONLY = "GRAPE_NPM_CACHE_READONLY"
ENV_NPM_CACHE_READONLY_REASON = "GRAPE_NPM_CACHE_READONLY_REASON"
NPM_DIRNAME = ".npm-cache"
NPM_SEED_HOME_DEFAULT = os.path.join("~", ".grape-npm-seed")
NPM_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
_NPM_PROJECT_FILES = ("package.json", ".npmrc") + NPM_LOCKFILES
_NPM_SCAN_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "__pycache__", ".next", "dist", "build",
    ".cache", NPM_DIRNAME,
})
# B2: npm scan depth — env-driven, None=disabled (no five-source for default).
# Set GRAPE_NPM_SCAN_MAX_DEPTH env var to enable (e.g. "4" for typical monorepo).
# CS3-08: bare int() wrapped in try/except for env validation.
_NPM_SCAN_MAX_DEPTH: int | None = None
try:
    _raw_depth = int(os.environ.get("GRAPE_NPM_SCAN_MAX_DEPTH") or 0)
    if _raw_depth > 0:
        _NPM_SCAN_MAX_DEPTH = _raw_depth
except (TypeError, ValueError):
    pass


def workspace_npm_cache(workdir: str) -> str:
    return os.path.join(workdir, NPM_DIRNAME) if workdir else ""


def _walk_npm_dirs(workdir: str):
    base = os.path.abspath(workdir)
    for root, dirs, files in os.walk(base):
        rel = os.path.relpath(root, base)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        dirs[:] = [d for d in dirs if d not in _NPM_SCAN_SKIP_DIRS]
        # B2: None = no depth limit (feature disabled → scan everything);
        # when env sets a positive int, prune at that depth.
        if _NPM_SCAN_MAX_DEPTH is not None and depth >= _NPM_SCAN_MAX_DEPTH:
            dirs[:] = []
        yield base, root, files


def parse_npmrc_registry(text: str) -> str:
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().lower() != "registry":
            continue
        value = value.strip().strip('"').strip("'")
        if value:
            return value
    return ""


def discover_npm_config(workdir: str) -> dict:
    out = {"projects": [], "lockfiles": [], "registries": []}
    if not workdir or not os.path.isdir(workdir):
        return out
    base = os.path.abspath(workdir)
    # A13: trace + profile for npm config discovery
    with feature_span("workspace_cache.discover_npm", {"workdir": str(workdir)[:60]}), \
         feature_profile({"feature": "workspace_cache", "operation": "discover_npm"}):
        for _base, root, files in _walk_npm_dirs(workdir):
            rel_dir = os.path.relpath(root, base)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            file_set = set(files)
            if any(name in file_set for name in _NPM_PROJECT_FILES):
                out["projects"].append(rel_dir or ".")
            for name in NPM_LOCKFILES:
                if name in files:
                    out["lockfiles"].append(
                        f"{rel_dir}/{name}" if rel_dir else name)
            if ".npmrc" in files:
                path = os.path.join(root, ".npmrc")
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        registry = parse_npmrc_registry(fh.read())
                except OSError as exc:
                    log.warning("npm config: read %s failed: %s", path, exc)
                    registry = ""
                if registry:
                    out["registries"].append({
                        "npmrc": f"{rel_dir}/.npmrc" if rel_dir else ".npmrc",
                        "registry": registry,
                    })
    out["projects"].sort()
    out["lockfiles"].sort()
    out["registries"].sort(key=lambda item: (item["npmrc"], item["registry"]))
    return out


def is_npm_project(workdir: str) -> bool:
    return bool(discover_npm_config(workdir)["projects"])


def _normalize_registry_url(url: str) -> str:
    return str(url or "").strip().rstrip("/")


def parse_npm_registry_map(raw: str) -> dict:
    text = str(raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return {}
        if isinstance(data, dict):
            return {_normalize_registry_url(k): _normalize_registry_url(v)
                    for k, v in data.items() if str(k).strip() and str(v).strip()}
        return {}
    mapping = {}
    for item in text.replace(";", ",").split(","):
        if "=" not in item:
            continue
        src, dst = item.split("=", 1)
        src = _normalize_registry_url(src)
        dst = _normalize_registry_url(dst)
        if src and dst:
            mapping[src] = dst
    return mapping


def _explicit_registry(env: dict) -> str:
    declared = str(env.get(ENV_NPM_REGISTRY) or "").strip()
    if declared:
        return declared
    if not str(env.get(ENV_NPM_REGISTRY_SOURCE) or "").strip():
        for key in ("npm_config_registry", "NPM_CONFIG_REGISTRY"):
            value = str(env.get(key) or "").strip()
            if value:
                return value
    return ""


def resolve_npm_registry(repo_registry: str, env: dict | None = None) -> tuple:
    env = env if isinstance(env, dict) else {}
    repo_registry = str(repo_registry or "").strip()
    explicit = _explicit_registry(env)
    if explicit:
        return explicit, "explicit"
    mapped = parse_npm_registry_map(env.get(ENV_NPM_REGISTRY_MAP)).get(
        _normalize_registry_url(repo_registry))
    if mapped:
        return mapped, "mapped"
    fallback = str(env.get(ENV_NPM_REGISTRY_FALLBACK) or "").strip()
    if fallback:
        return fallback, "fallback"
    if repo_registry:
        return repo_registry, "repo"
    return "", ""


def _resolve_npm_cache_dir(env: dict, workdir: str, cache_dir: str | None) -> str:
    if cache_dir:
        return cache_dir
    declared = str(env.get(ENV_NPM_CACHE_DIR) or "").strip()
    if declared and _probe_path_writable(declared)[0]:
        return declared
    return workspace_npm_cache(workdir)


def inject_npm_workspace_env(env: dict, workdir: str, *,
                             registry: str | None = None,
                             cache_dir: str | None = None) -> dict:
    env = env if isinstance(env, dict) else {}
    if not workdir:
        return env
    cache = _resolve_npm_cache_dir(env, workdir, cache_dir)
    cfg = discover_npm_config(workdir)
    if registry is None:
        repo_registry = (cfg["registries"][0]["registry"]
                         if cfg.get("registries") else "")
    else:
        repo_registry = registry
    effective, source = resolve_npm_registry(repo_registry, env)
    env[ENV_NPM_CACHE_DIR] = cache
    env["npm_config_cache"] = cache
    env["NPM_CONFIG_CACHE"] = cache
    env["YARN_CACHE_FOLDER"] = os.path.join(cache, "yarn")
    env["pnpm_config_store_dir"] = os.path.join(cache, "pnpm-store")
    env["PNPM_CONFIG_STORE_DIR"] = os.path.join(cache, "pnpm-store")
    if effective:
        for key in ("npm_config_registry", "NPM_CONFIG_REGISTRY",
                    "YARN_REGISTRY", "YARN_NPM_REGISTRY_SERVER",
                    "pnpm_config_registry", "PNPM_CONFIG_REGISTRY"):
            env[key] = effective
        env[ENV_NPM_REGISTRY_EFFECTIVE] = effective
        env[ENV_NPM_REGISTRY_SOURCE] = source
    ok, why = _probe_path_writable(cache)
    if not ok:
        env[ENV_NPM_CACHE_READONLY] = "true"
        env[ENV_NPM_CACHE_READONLY_REASON] = why
    else:
        env.pop(ENV_NPM_CACHE_READONLY, None)
        env.pop(ENV_NPM_CACHE_READONLY_REASON, None)
    return env


def _lockfile_cache_key(lock_path: str) -> str:
    name = os.path.basename(lock_path)
    try:
        with open(lock_path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        digest = ""
    # B2: cache key truncation — sha256[:16] gives 64 bits of collision resistance.
    # Probability of collision among 10^6 lockfiles ≈ 2.7e-6 (birthday bound).
    # Configurable via GRAPE_NPM_CACHE_KEY_LEN for environments with higher cardinality.
    # CS3-08: bare int() wrapped in try/except for env validation.
    _key_len = 16
    try:
        _kl = int(os.environ.get("GRAPE_NPM_CACHE_KEY_LEN") or 0)
        if _kl > 0:
            _key_len = _kl
    except (TypeError, ValueError):
        pass
    return f"{name}-{digest[:_key_len]}" if digest else name


def _resolve_npm_seed_home(seed_home: str | None, env: dict) -> str:
    if seed_home:
        return seed_home
    declared = str(env.get(ENV_NPM_SEED_HOME) or "").strip()
    if declared:
        return declared
    return os.path.expanduser(NPM_SEED_HOME_DEFAULT)


def preseed_npm_cache(env: dict, workdir: str, *,
                      seed_home: str | None = None,
                      lockfiles=None) -> dict:
    env = env if isinstance(env, dict) else {}
    out = {"seeded": False, "target": "", "seed": "", "copied": [],
           "missing": [], "locks": []}
    if not workdir:
        return out
    cache = (str(env.get(ENV_NPM_CACHE_DIR) or "").strip()
             or workspace_npm_cache(workdir))
    out["target"] = cache
    seed_root = _resolve_npm_seed_home(seed_home, env)
    out["seed"] = seed_root
    cfg = discover_npm_config(workdir)
    lock_items = list(lockfiles) if lockfiles is not None else list(cfg["lockfiles"])
    try:
        os.makedirs(cache, exist_ok=True)
    except OSError as exc:
        log.warning("npm preseed: cannot create target cache %s: %s", cache, exc)
        return out
    for item in lock_items:
        rel = str(item)
        path = rel if os.path.isabs(rel) else os.path.join(workdir, rel)
        key = _lockfile_cache_key(path)
        seed_dir = os.path.join(seed_root, key)
        entry = {"lockfile": rel, "key": key, "seed": seed_dir,
                 "copied": [], "missing": False}
        out["locks"].append(entry)
        if not os.path.isdir(seed_dir):
            entry["missing"] = True
            out["missing"].append(rel)
            continue
        copied = []
        try:
            for name in sorted(os.listdir(seed_dir)):
                src = os.path.join(seed_dir, name)
                dst = os.path.join(cache, name)
                if os.path.exists(dst):
                    continue
                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)
                copied.append(name)
        except Exception as exc:  # noqa: BLE001 - 缓存预热失败不阻断构建
            log.warning("npm preseed: copy %s -> %s failed: %s", seed_dir, cache, exc)
        entry["copied"] = copied
        if copied:
            out["seeded"] = True
            out["copied"].append(key)
    if out["seeded"]:
        log.info("npm preseed: copied %s -> %s", out["copied"], cache)
    return out


def maybe_inject_npm_env(env: dict, workdir: str, *,
                         seed_home: str | None = None,
                         registry: str | None = None,
                         cache_dir: str | None = None) -> dict:
    out = {"applicable": False, "cache_dir": "", "readonly": False,
           "registries": [], "effective_registry": "", "registry_source": "",
           "lockfiles": [], "preseed": {}}
    if not workdir or not is_npm_project(workdir):
        return out
    # A13: trace + profile for npm env injection
    with feature_span("workspace_cache.inject_npm", {"workdir": str(workdir)[:60]}), \
         feature_profile({"feature": "workspace_cache", "operation": "inject_npm"}):
        inject_npm_workspace_env(env, workdir, registry=registry, cache_dir=cache_dir)
    cfg = discover_npm_config(workdir)
    out.update({
        "applicable": True,
        "cache_dir": str((env or {}).get(ENV_NPM_CACHE_DIR) or ""),
        "readonly": str((env or {}).get(ENV_NPM_CACHE_READONLY) or "") == "true",
        "registries": cfg["registries"],
        "lockfiles": cfg["lockfiles"],
        "effective_registry": str((env or {}).get(ENV_NPM_REGISTRY_EFFECTIVE) or ""),
        "registry_source": str((env or {}).get(ENV_NPM_REGISTRY_SOURCE) or ""),
    })
    if not out["readonly"]:
        out["preseed"] = preseed_npm_cache(
            env, workdir, seed_home=seed_home)
    return out


# Issue #7358：原生二进制缓存/分发按架构分目录——架构进入缓存身份，异架构存量
# 缓存不会被复用。puppeteer / playwright 只认各自的缓存根变量，故直接把这些变量
# 指向 `.native-cache/<arch>/`。目录布局与清理口径统一由 native_arch 定义。
ENV_PUPPETEER_CACHE_DIR = "PUPPETEER_CACHE_DIR"
ENV_PLAYWRIGHT_BROWSERS_PATH = "PLAYWRIGHT_BROWSERS_PATH"
NATIVE_CACHE_DIRNAME = native_arch.NATIVE_CACHE_DIRNAME


def native_cache_root(workdir: str) -> str:
    return native_arch.native_cache_root(workdir)


def native_cache_dir(workdir: str, arch: str | None = None) -> str:
    return native_arch.native_cache_dir(workdir, arch)


ENV_HOME = "HOME"
ENV_NATIVE_CACHE_ALLOW_LOCAL = "GRAPE_NATIVE_CACHE_ALLOW_LOCAL"
_NATIVE_FRAMEWORK_ENV_VARS = {
    "puppeteer": ENV_PUPPETEER_CACHE_DIR,
    "playwright": ENV_PLAYWRIGHT_BROWSERS_PATH,
}
_LOCAL_CACHE_TRUTHY = ("1", "true", "yes", "on", "y")


def native_cache_host_id() -> str:
    """Identify the host whose HOME-local browser cache would be injected."""
    return (str(os.environ.get("GRAPE_HOSTNAME") or "").strip()
            or (socket.gethostname() or "").strip() or "unknown")


def _local_cache_allowed(env: dict, allow_local: bool) -> bool:
    if allow_local:
        return True
    raw = str(env.get(ENV_NATIVE_CACHE_ALLOW_LOCAL) or "").strip().lower()
    return raw in _LOCAL_CACHE_TRUTHY


def resolve_native_framework_dir(env: dict, framework: str, *,
                                 workdir: str = "",
                                 host: str | None = None,
                                 platform_id: str | None = None,
                                 allow_local: bool = False) -> tuple[str, str]:
    with feature_span(
            "workspace_cache.browser_cache_resolve",
            {"feature": "workspace_cache",
             "operation": "browser_cache_resolve",
             "framework": str(framework or "")}), \
         feature_profile({"feature": "workspace_cache",
                          "operation": "browser_cache_resolve",
                          "framework": str(framework or "")}):
        path, source = _resolve_native_framework_dir_impl(
            env, framework, workdir=workdir, host=host,
            platform_id=platform_id, allow_local=allow_local)
        _record_browser_cache_resolve(framework, source)
        return path, source


def _record_browser_cache_resolve(framework: str, source: str) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_browser_cache_resolve
    except ImportError as _e:
        log.debug("browser cache resolve metrics unavailable: %s",
                  type(_e).__name__)
        return
    record_browser_cache_resolve(str(framework or ""), str(source or ""))


def _resolve_native_framework_dir_impl(
        env: dict, framework: str, *, workdir: str = "",
        host: str | None = None, platform_id: str | None = None,
        allow_local: bool = False) -> tuple[str, str]:
    env_name = _NATIVE_FRAMEWORK_ENV_VARS[framework]
    expected = host or native_arch.host_arch()
    existing = str(env.get(env_name) or "").strip()
    if existing and native_arch.usable_browser_binary(
            existing, host=expected, platform_id=platform_id):
        return existing, "existing"
    default_dir = ""
    if workdir:
        default_dir = native_arch.native_framework_cache_dirs(
            workdir, expected)[framework]
        if default_dir and native_arch.usable_browser_binary(
                default_dir, host=expected, platform_id=platform_id):
            return default_dir, "workspace"
    # Issue #8289 / CS5-16: the HOME-local cache path is only visible on the
    # host that runs this injection process. It must never be injected into a
    # task env by default (tasks may run on a remote/sandbox worker); callers
    # opt in explicitly via allow_local or GRAPE_NATIVE_CACHE_ALLOW_LOCAL.
    if _local_cache_allowed(env, allow_local):
        home = str(env.get(ENV_HOME) or "").strip() or None
        local = native_arch.detect_local_browser_cache(
            framework, home=home, host=expected, platform_id=platform_id)
        if local:
            return local, "local"
    return "", "default"


def inject_native_cache_env(env: dict, workdir: str) -> dict:
    env = env if isinstance(env, dict) else {}
    out = {"applicable": False, "arch": "", "root": "", "dir": "",
           "playwright": "", "puppeteer": "", "sources": {}}
    if not workdir:
        return out
    arch = native_arch.host_arch()
    cache_dir = native_cache_dir(workdir, arch)
    framework_dirs = native_arch.native_framework_cache_dirs(workdir, arch)
    out.update({
        "applicable": True,
        "arch": arch or native_arch.cache_arch_tag(),
        "root": native_cache_root(workdir),
        "dir": cache_dir,
    })
    for framework, env_name in _NATIVE_FRAMEWORK_ENV_VARS.items():
        resolved, source = resolve_native_framework_dir(
            env, framework, workdir=workdir, host=arch)
        target = resolved or framework_dirs[framework]
        if target:
            env[env_name] = target
        # CS2-04: out[framework] mirrors the value actually injected into env
        # (including the default workspace fallback path).
        out[framework] = target
        out["sources"][framework] = source
    out["sources"]["host"] = native_cache_host_id()
    return out


def prune_mismatched_native_cache(workdir: str, arch: str | None = None) -> dict:
    return native_arch.cleanup_mismatched_cache(native_cache_root(workdir), host=arch)


def maybe_inject_native_cache_env(env: dict, workdir: str, *,
                                  prune: bool = True) -> dict:
    out = inject_native_cache_env(env, workdir)
    if not out["applicable"] or not prune:
        return out
    out["pruned"] = prune_mismatched_native_cache(workdir, out["arch"])
    return out


def maybe_inject_native_cache_env_logged(env: dict, workdir: str,
                                         log, tag: str) -> dict:
    try:
        out = maybe_inject_native_cache_env(env, workdir)
        if out.get("applicable"):
            log.info(f"{tag}: native cache wired arch={out.get('arch')} "
                     f"dir={out.get('dir')}")
        return out
    except Exception as exc:
        log.warning(f"{tag}: native cache env inject failed: {exc}")
        return {}

def _session_writable_base(env: dict) -> str:
    """会话可写根：任务暂存目录（``ensure_session_tmpdir`` 已做可写/持久回退）。"""
    for key in ("TASK_TMPDIR", "SESSION_DIR"):
        val = str((env or {}).get(key) or "").strip()
        if val:
            return val
    return ""


def _ensure_dir(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except OSError as e:
        log.warning("pnpm store dir not creatable %s: %s", path, e)
        return False


def _declared_pnpm_store_path(env: dict) -> str:
    """env 里显式声明的 store 目录（两套前缀取先有值者），未声明返回空串。

    注入、解析、探活共用这一判据：新增前缀时只改 ``ENV_PNPM_STORE_DIR_KEYS``，
    三处不会对同一 env 得出不同结论。
    """
    for key in ENV_PNPM_STORE_DIR_KEYS:
        val = str((env or {}).get(key) or "").strip()
        if val:
            return val
    return ""


def inject_pnpm_store_env(env: dict, base: str | None = None) -> dict:
    """未显式指定时把 pnpm store / home 落到会话可写目录（Issue #7600）。

    pnpm 的默认存储根是 ``$PNPM_HOME/store``（未设 PNPM_HOME 时 ``~/.local/share/pnpm``
    ——worker 上该挂载只读），且 store 与项目不同盘时 pnpm 会自行改到项目内 ``.pnpm-store``。
    显式 store 目录优先级最高，故两套前缀都写同一可写路径；已有显式值的键不覆盖：
    用户只写了其中一套时，另一套补成同一个路径，避免不同 pnpm 版本读到不同 store。
    """
    env = env if isinstance(env, dict) else {}
    root = (base or _session_writable_base(env)).strip()
    declared = _declared_pnpm_store_path(env)
    if declared:
        for key in ENV_PNPM_STORE_DIR_KEYS:
            env.setdefault(key, declared)
    elif root:
        store = os.path.join(root, PNPM_STORE_DIRNAME)
        if _ensure_dir(store):
            for key in ENV_PNPM_STORE_DIR_KEYS:
                env[key] = store
    if root and not (env.get(ENV_PNPM_HOME) or "").strip():
        home = os.path.join(root, PNPM_HOME_DIRNAME)
        if _ensure_dir(home):
            env[ENV_PNPM_HOME] = home
    return env


def _is_windows_drive_path(val: str) -> bool:
    """Windows 盘符绝对路径（``C:\\...`` / ``C:/...``）——POSIX ``os.path.isabs`` 不识别。"""
    drive, rest = ntpath.splitdrive(val)
    return bool(drive) and rest.startswith(("\\", "/"))


def _pnpm_from_cli(env: dict) -> str:
    """``pnpm store path``（env PATH 内可执行时）——与 pnpm 自身默认口径一致。"""
    exe = shutil.which("pnpm", path=str((env or {}).get("PATH") or "") or None)
    if not exe:
        return ""
    timeout = _pnpm_cli_timeout()
    if timeout is None:
        log.debug("pnpm store path probe skipped: %s unset/invalid "
                  "(pending measurement, docs/issue-7600/pending-values.md)",
                  ENV_PNPM_CLI_TIMEOUT)
        return ""
    try:
        r = subprocess.run([exe, "store", "path"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace",
                           timeout=timeout)
    except Exception as e:  # noqa: BLE001 - 探活失败不阻断任务
        log.debug("pnpm store path probe failed: %s", e)
        return ""
    for line in reversed((r.stdout or "").strip().splitlines()):
        val = line.strip()
        if val and (os.path.isabs(val) or _is_windows_drive_path(val)):
            return val
    return ""


def resolve_pnpm_store_path(env: dict) -> str:
    env = env if isinstance(env, dict) else {}
    declared = _declared_pnpm_store_path(env)
    if declared:
        return declared
    home = (env.get(ENV_PNPM_HOME) or "").strip()
    if home:
        return os.path.join(home, "store")
    cli_path = _pnpm_from_cli(env)
    if cli_path:
        return cli_path
    return os.path.expanduser(os.path.join("~", PNPM_DEFAULT_STORE_REL))


def probe_pnpm_store(env: dict) -> dict:
    """pnpm store 可写性探活（启动期，Issue #7600）。

    既未声明 store/home 且 PATH 上无 pnpm 时跳过（不适用，零副作用）；解析出路径
    （显式 store、PNPM_HOME，或 pnpm 默认）即建/删临时文件验证可写性，失败写
    ``GRAPE_PNPM_STORE_READONLY`` 标记供装配阶段告警。
    """
    env = env if isinstance(env, dict) else {}
    declared = bool(_declared_pnpm_store_path(env)
                    or (env.get(ENV_PNPM_HOME) or "").strip())
    out = {"applicable": False, "path": "", "readonly": False, "reason": ""}
    if not declared and not shutil.which(
            "pnpm", path=str(env.get("PATH") or "") or None):
        return out
    path = resolve_pnpm_store_path(env)
    if not path:
        return out
    out["applicable"] = True
    out["path"] = path
    env[ENV_PNPM_STORE_PATH] = path
    ok, why = _probe_path_writable(path)
    if ok:
        env.pop(ENV_PNPM_STORE_READONLY, None)
        env.pop(ENV_PNPM_STORE_READONLY_REASON, None)
        return out
    out["readonly"] = True
    out["reason"] = why
    env[ENV_PNPM_STORE_READONLY] = "true"
    env[ENV_PNPM_STORE_READONLY_REASON] = why
    return out
