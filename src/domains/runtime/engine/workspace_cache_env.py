from __future__ import annotations

import os
import shutil

from src.domains.runtime.engine import native_arch
from src.kernel.config import log

ENV_MAVEN_OPTS = "MAVEN_OPTS"
ENV_MAVEN_USER_HOME = "MAVEN_USER_HOME"
ENV_MAVEN_REPO_LOCAL = "GRAPE_MAVEN_REPO_LOCAL"
ENV_MAVEN_USER_HOME_GRAPE = "GRAPE_MAVEN_USER_HOME"
ENV_MAVEN_SEED_HOME = "GRAPE_MAVEN_SEED_HOME"
ENV_MAVEN_SEED_DEPS = "GRAPE_MAVEN_SEED_DEPS"
ENV_MAVEN_READONLY = "GRAPE_MAVEN_REPO_READONLY"
ENV_MAVEN_READONLY_REASON = "GRAPE_MAVEN_REPO_READONLY_REASON"

# Issue #6568：JDK 候选探测与 JAVA_HOME 切换支持。
ENV_JAVA_HOME = "JAVA_HOME"
ENV_JDK_CANDIDATES = "GRAPE_JAVA_HOME_CANDIDATES"
ENV_JDK17_HOME = "GRAPE_JDK17_HOME"

# /usr/lib/jvm 是 Debian 系 openjdk 打包的规范安装根（java-17-openjdk-amd64/
# java-11-openjdk-arm64 等）；单测以模块属性替换注入假根。
JVM_ROOT = "/usr/lib/jvm"

MAVEN_DIRNAME = ".m2"
MAVEN_REPO_DIRNAME = "repository"

# 预热依赖锚点：``repository`` = ``<MAVEN_USER_HOME>/repository``（本地仓库），
# ``home`` = ``<MAVEN_USER_HOME>``（wrapper 发行版缓存所在）。
SEED_SCOPE_REPOSITORY = "repository"
SEED_SCOPE_HOME = "home"

# 默认预热依赖，以 ``(scope, rel)`` 描述各自真实布局。h2 是用户反馈里 `mvn -o test`
# 缺失的常用件，位于本地仓库 ``repository/com/h2database/h2``；wrapper 是 `./mvnw`
# 首次运行所需的 Maven 发行版缓存，实际落在 ``<MAVEN_USER_HOME>/wrapper``（不在
# ``repository/`` 下），故按 home 锚点预热。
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
    probe = os.path.join(path, f".grape-mvn-probe-{os.getpid()}")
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
    # 进程级 MAVEN_USER_HOME 必须与解析出的 home 一致：任务 env 预置的 MAVEN_USER_HOME
    # 若不可写（如只读 /root/.m2），``./mvnw`` 仍会写 ``<declared>/wrapper`` 而报只读，
    # 故此处把不可写的已声明值改写到 workspace home（可写/显式指定时保持原值）。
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
        except Exception as e:  # noqa: BLE001 - 预热失败不阻断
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
    # 高版本在前（17 优先于 11）：门禁场景需要的通常是不低于默认的新版本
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


def inject_native_cache_env(env: dict, workdir: str) -> dict:
    env = env if isinstance(env, dict) else {}
    out = {"applicable": False, "arch": "", "root": "", "dir": ""}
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
    env[ENV_PUPPETEER_CACHE_DIR] = framework_dirs["puppeteer"]
    env[ENV_PLAYWRIGHT_BROWSERS_PATH] = framework_dirs["playwright"]
    return out


def prune_mismatched_native_cache(workdir: str, arch: str | None = None) -> dict:
    return native_arch.cleanup_mismatched_cache(native_cache_root(workdir), host=arch)


def maybe_inject_native_cache_env(env: dict, workdir: str, *,
                                  prune: bool = True) -> dict:
    out = inject_native_cache_env(env, workdir)
    if not out["applicable"] or not prune:
        return out
    # prune 时删除与本机架构不符的 .native-cache 子目录，返回 root/hits/removed 结果。
    out["pruned"] = prune_mismatched_native_cache(workdir, out["arch"])
    return out


def maybe_inject_native_cache_env_logged(env: dict, workdir: str,
                                         log, tag: str) -> dict:
    """Wire the native cache roots into a task env with one log line, never raising."""
    try:
        out = maybe_inject_native_cache_env(env, workdir)
        if out.get("applicable"):
            log.info(f"{tag}: native cache wired arch={out.get('arch')} "
                     f"dir={out.get('dir')}")
        return out
    except Exception as exc:
        log.warning(f"{tag}: native cache env inject failed: {exc}")
        return {}
