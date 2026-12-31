import ast, contextlib, errno, hashlib, io, os, re, shutil, subprocess, sys, tarfile, threading, urllib.request

try:
    import fcntl
except Exception:
    fcntl = None

from src.kernel.config import log
from src.kernel.cli_version import (
    GRAPE_CLI_MIN_VERSION, parse_version, version_below)
from src.kernel.hook_deps import HOOK_DEP_MODULES, HOOK_RUNTIME_MODULES

ROOT = os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
CACHE_DIR = os.path.join(ROOT, "data", "cache", "worker-package")
PKG_PATH = os.path.join(CACHE_DIR, "grape-worker.tar.gz")
VERSION_PATH = os.path.join(CACHE_DIR, "VERSION")
WHEELS_DIR = os.path.join(CACHE_DIR, "wheels")
PYPROJECT_PATH = os.path.join(ROOT, "pyproject.toml")
PIP_INDEX = os.environ.get("PIP_INDEX_URL", "https://pypi.tuna.tsinghua.edu.cn/simple")
GRAPE_CLI_REPO = os.environ.get("GRAPE_CLI_REPO", "https://gitcode.com/grape-dev/grape-cli.git")
UV_PYTHON_DIR = os.path.expanduser(os.environ.get("UV_PYTHON_DIR", "~/.local/share/uv/python"))

LEGACY_ENTRY_SRC = os.path.join(ROOT, "packaging", "legacy-entry-src")
LEGACY_ENTRY_FILES = (
    "runtime/__init__.py",
    "runtime/agent.py",
    "runtime/cloud_worker.py",
    "lock.py",
)


def legacy_entry_members() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for rel in LEGACY_ENTRY_FILES:
        fp = os.path.join(LEGACY_ENTRY_SRC, rel)
        if os.path.isfile(fp):
            out.append((f"src/{rel}", fp))
    return out


def require_legacy_entry_members() -> list[tuple[str, str]]:
    members = legacy_entry_members()
    got = {arc for arc, _ in members}
    missing = [f"src/{rel}" for rel in LEGACY_ENTRY_FILES if f"src/{rel}" not in got]
    if missing:
        raise RuntimeError(
            "worker_package: legacy 入口 shim 源缺失: " + ", ".join(missing)
            + f"（源目录 {LEGACY_ENTRY_SRC}）。缺了它打出的包不带 src/runtime/*，"
            "旧启动脚本（-m src.runtime.agent / cloud_worker）的设备换代码后即 "
            "ModuleNotFoundError。请检查部署是否漏拷 packaging/。"
        )
    return members

MANIFEST = [
    "src/__init__.py",
    "src/kernel/",
    "src/domains/",
    "src/domains/mgmt/user/__init__.py",
    "src/domains/mgmt/user/db.py",
    "src/domains/mgmt/auth/",
    "src/api/__init__.py",
    "src/api/routing.py",
    "src/api/event_rule.py",
    "src/kernel/time_utils.py",
    "src/domains/runtime/event_store.py",
    "src/api/pipeline_constants.py",
    "src/domains/runtime/pipeline_status.py",
    "src/api/session_store.py",
    "src/domains/mgmt/knowledge.py",
    "src/api/merge_gate.py",
    "src/api/contracts_wiring.py",
    "src/api/deps.py",
    "src/api/auth_caps.py",
    "src/api/a2a_dispatch_idempotency.py",
    "src/api/a2a_skip_nodes.py",
    "src/api/authz_local.py",
    "src/api/chat_session_env.py",
    "src/api/code_version.py",
    "src/api/contract_versioning.py",
    "src/api/contract_headers.py",
    "src/api/errors.py",
    "src/api/event_rule.py",
    "src/api/exception_handlers.py",
    "src/api/feedback_status.py",
    "src/api/health_capabilities.py",
    "src/api/oauth_token.py",
    "src/api/patrol.py",
    "src/api/scene_targets.py",
    "src/api/session_repo_scope.py",
    "src/api/startup_selfcheck.py",
    "src/domains/runtime/agents/",
    "src/domains/runtime/engine/",
    "src/domains/runtime/vcs/",
    "docs/deployment/model-gateway-alignment.md",
    "docs/deployment/windows-worker-autostart.md",

    "pyproject.toml",
    "scripts/install-codegraph.sh",
    "scripts/codearts_cli_data_provision.sh",
    "scripts/go_toolchain_probe.py",
    "scripts/pwsh_toolchain_probe.sh",
]

_DEFAULT_MANIFEST = MANIFEST

_build_lock = threading.Lock()
# 进程内单飞状态：重活不持 _build_lock；同 variant 同时只允许一个构建线程，其余等待并复用结果。
_build_sf_cond = threading.Condition()
_build_sf_active: set[str] = set()


@contextlib.contextmanager
def _crossproc_lock():
    if fcntl is None:
        yield
        return
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        _fd = os.open(PKG_PATH + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    except Exception as e:
        log.warning(f"worker_package: cross-process lock unavailable: {e}")
        yield
        return
    try:
        fcntl.flock(_fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(_fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(_fd)


def _snapshot_wheels(whl_dir: str, py_version: str = "") -> tuple[str, list[str]]:
    snap = f"{whl_dir}.snap.{os.getpid()}.{threading.get_ident()}"
    os.makedirs(snap, exist_ok=True)
    try:
        names = os.listdir(whl_dir)
    except OSError as e:
        shutil.rmtree(snap, ignore_errors=True)
        raise RuntimeError(
            f"worker_package: cannot snapshot wheels from {whl_dir}: {e}") from e
    missing: list[str] = []
    for f in names:
        if not f.endswith(".whl"):
            continue
        src = os.path.join(whl_dir, f)
        dst = os.path.join(snap, f)
        try:
            os.link(src, dst)
            continue
        except OSError as e:
            link_err = e
        try:
            shutil.copy2(src, dst)
        except OSError as copy_err:
            if link_err.errno == errno.ENOENT and copy_err.errno == errno.ENOENT:
                if not _wheel_supports_python(f, py_version):
                    continue
                if (_wheel_superseded(whl_dir, f)
                        and _snapshot_superseding_wheel(whl_dir, snap, f)):
                    continue
            missing.append(f)
    if missing:
        log.warning(
            f"worker_package: wheel snapshot incomplete, "
            f"missing {len(missing)}: {', '.join(sorted(missing)[:10])}")
    return snap, missing


def _wheel_tag_key(whl_name: str):
    parts = whl_name[:-4].split("-")
    if len(parts) < 5:
        return None
    return (parts[0].lower(), parts[-3].lower(), parts[-2].lower(), parts[-1].lower())


def _tag_group_wheels(whl_dir: str, key) -> list[str] | None:
    try:
        names = os.listdir(whl_dir)
    except OSError:
        return None
    return [f for f in names if f.endswith(".whl") and _wheel_tag_key(f) == key]


def _highest_versioned(names: list[str], start_name: str,
                       start_ver) -> tuple[str, tuple[int, ...] | None]:
    name, ver = start_name, start_ver
    for other in names:
        over = _wheel_version(other)
        if over is not None and (ver is None or over > ver):
            name, ver = other, over
    return name, ver


def _wheel_superseded(whl_dir: str, whl_name: str) -> bool:
    key = _wheel_tag_key(whl_name)
    ver = _wheel_version(whl_name)
    if key is None or ver is None:
        return False
    names = _tag_group_wheels(whl_dir, key)
    if not names:
        return False
    _, highest = _highest_versioned(names, whl_name, ver)
    return highest is not None and highest > ver


_SNAPSHOT_BACKFILL_MAX_ATTEMPTS = 3


def _snapshot_superseding_wheel(whl_dir: str, snap_dir: str, whl_name: str,
                                attempts: int = _SNAPSHOT_BACKFILL_MAX_ATTEMPTS) -> bool:
    key = _wheel_tag_key(whl_name)
    if key is None:
        return False
    for _ in range(attempts):
        names = _tag_group_wheels(whl_dir, key)
        if not names:
            return False
        name, _ver = _highest_versioned(names, whl_name, _wheel_version(whl_name))
        dst = os.path.join(snap_dir, name)
        if os.path.exists(dst):
            return True
        src = os.path.join(whl_dir, name)
        try:
            os.link(src, dst)
            return True
        except OSError:
            pass
        try:
            shutil.copy2(src, dst)
            return True
        except OSError:
            continue
    return False


def _recycle_superseded_wheels(dest_dir: str) -> None:
    try:
        names = [f for f in os.listdir(dest_dir) if f.endswith(".whl")]
    except OSError:
        return
    groups: dict[tuple, list[tuple[tuple[int, ...], str]]] = {}
    for f in names:
        key = _wheel_tag_key(f)
        ver = _wheel_version(f)
        if key is None or ver is None:
            continue
        groups.setdefault(key, []).append((ver, f))
    for entries in groups.values():
        if len(entries) < 2:
            continue
        top = max(ver for ver, _ in entries)
        for ver, f in entries:
            if ver >= top:
                continue
            try:
                os.remove(os.path.join(dest_dir, f))
            except OSError as e:
                log.warning(f"worker_package: drop superseded wheel {f} failed: {e}")


def _promote_wheels(stage_dir: str, dest_dir: str, py_version: str = "") -> None:
    try:
        names = os.listdir(stage_dir)
    except OSError:
        return
    for f in names:
        if not f.endswith(".whl"):
            continue
        try:
            os.replace(os.path.join(stage_dir, f), os.path.join(dest_dir, f))
        except OSError as e:
            log.warning(f"worker_package: promote wheel {f} failed: {e}")
    _recycle_superseded_wheels(dest_dir)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _cleanup_stale_tmp(pkg_path: str = PKG_PATH) -> None:
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return
    prefixes = (
        os.path.basename(f"{pkg_path}.tmp."),
        os.path.basename(f"{WHEELS_DIR}.snap."),
        os.path.basename(f"{WHEELS_DIR}.stage."),
        os.path.basename(f"{WHEELS_DIR}.grape-stage."),
    )
    for name in names:
        prefix = next((p for p in prefixes if name.startswith(p)), None)
        if prefix is None:
            continue
        path = os.path.join(CACHE_DIR, name)
        try:
            pid = int(name[len(prefix):].split(".", 1)[0])
        except ValueError:
            pid = 0
        if _pid_alive(pid):
            continue
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
        except OSError:
            pass


def _is_excluded_arcname(arcname: str) -> bool:
    parts = [p for p in arcname.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    for seg in parts[:-1]:
        if seg in _EXCLUDE_DIR_NAMES:
            return True
    return _is_runtime_state_file("", parts[-1])


def _tar_filter(ti: tarfile.TarInfo):
    if "__pycache__" in ti.name or ti.name.endswith(".pyc"):
        return None
    if _is_backup_artifact(ti.name.rsplit("/", 1)[-1]):
        return None
    if _is_excluded_arcname(ti.name):
        return None
    return ti


def _git(args: list[str]) -> None:
    subprocess.run(
        ["git", "-c", "url.https://Jason7602@gitcode.com/.insteadOf=https://gitcode.com/"] + args,
        check=True, capture_output=True, text=True, timeout=300,
    )


_GIT_NETWORK_ERR_RE = re.compile(
    r"(could not resolve|connection (timed out|refused|reset by peer)|failed to connect|"
    r"http/2|rpc failed|the remote end hung up|early eof|operation timed out|"
    r"unable to access|network is unreachable|ssl connect|timed out|could not read from remote repository)", re.IGNORECASE)
_GIT_AUTH_ERR_RE = re.compile(r"returned error: (401|403|404)")


def _git_retry(args: list[str], retries: int = 3, base_delay: float = 1.0) -> None:
    import time as _time
    delay = base_delay
    for attempt in range(retries):
        try:
            _git(args)
            return
        except subprocess.CalledProcessError as e:
            err = ((e.stderr or "") + "\n" + (e.stdout or ""))
            if _GIT_AUTH_ERR_RE.search(err) or not _GIT_NETWORK_ERR_RE.search(err):
                raise
            if attempt < retries - 1:
                log.warning(
                    f"worker_package git failed (attempt {attempt + 1}/{retries}), retrying in {delay:.1f}s: {err[:200]}")
                _time.sleep(delay)
                delay *= 2
            else:
                raise


def _grape_wheel_files(whl_dir: str) -> list[str]:
    """wheels/ 下的 grape CLI 轮子（发行名 `grape` 或 `grape_cli`），排除依赖轮子。"""
    out = []
    for f in os.listdir(whl_dir):
        if not f.endswith(".whl"):
            continue
        base = f.split("-", 1)[0].lower()
        if base in ("grape", "grape_cli"):
            out.append(f)
    return out
def _below_floor_grape_wheels(whl_dir: str) -> list[str]:
    return [f for f in _grape_wheel_files(whl_dir)
            if version_below(_wheel_version(f), GRAPE_CLI_MIN_VERSION)]


def _ensure_grape_cli_wheel(whl_dir: str) -> str:
    return _ensure_grape_cli_wheel_impl(whl_dir)


def _ensure_grape_cli_wheel_impl(whl_dir: str) -> str:
    marker = os.path.join(whl_dir, ".grape-cli-built")
    have = bool(_grape_wheel_files(whl_dir)) and not _below_floor_grape_wheels(whl_dir)
    if have and os.path.isfile(marker):
        return whl_dir
    src = os.path.join(CACHE_DIR, "grape-cli-src")
    try:
        if not os.path.isdir(os.path.join(src, ".git")):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            _git_retry(["clone", "--depth", "1", GRAPE_CLI_REPO, src])
            log.info(f"worker_package: cloned grape-cli -> {src}")
        else:
            try:
                _git_retry(["-C", src, "pull", "--ff-only"])
            except Exception:
                pass
        stage = f"{whl_dir}.grape-stage.{os.getpid()}.{threading.get_ident()}"
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-cache-dir", src,
                 "--no-deps", "-w", stage],
                check=True, capture_output=True, text=True, timeout=600,
            )
            _promote_wheels(stage, whl_dir)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        for f in _below_floor_grape_wheels(whl_dir):
            try:
                os.remove(os.path.join(whl_dir, f))
                log.warning(
                    f"worker_package: removed grape wheel below deploy floor "
                    f"{f} (< {'.'.join(map(str, GRAPE_CLI_MIN_VERSION))})")
            except Exception as e:
                log.warning(f"worker_package: failed to remove below-floor grape wheel {f}: {e}")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("built")
        log.info(f"worker_package: grape-cli wheel built into {whl_dir}")
    except Exception as e:
        log.warning(f"worker_package: grape-cli wheel build failed (fallback online install): {e}")
    return whl_dir


_EXCLUDE_DIR_NAMES = {"__pycache__", "data", "logs", "log", "cache", "tmp", "run"}
_EXCLUDE_FILE_SUFFIXES = (
    ".pyc", ".pyo", ".pyd", ".log", ".db", ".db-wal", ".db-shm",
    ".sqlite", ".sqlite3", ".pid", ".sock", ".lock", ".tmp",
)
_EXCLUDE_JSON_RE = re.compile(r"(^|[._-])(state|runtime_state|mode|status)([._-]|$)", re.IGNORECASE)

_BACKUP_ARTIFACT_RE = re.compile(r"(\.bak|\.orig|\.rej)([.-]|$)", re.IGNORECASE)


def _is_backup_artifact(name: str) -> bool:
    n = (name or "").strip()
    if not n:
        return False
    if n.endswith("~"):
        return True
    return bool(_BACKUP_ARTIFACT_RE.search(n))


def _is_runtime_state_file(path: str, name: str) -> bool:
    try:
        rel = os.path.relpath(path, ROOT) if path else ""
    except (ValueError, OSError):
        rel = ""
    if rel and not rel.startswith(".."):
        segs = [x for x in rel.replace("\\", "/").split("/") if x and x != "."]
        if any(seg in _EXCLUDE_DIR_NAMES for seg in segs):
            return True
    if name.endswith(_EXCLUDE_FILE_SUFFIXES):
        return True
    if _is_backup_artifact(name):
        return True
    if name.endswith(".json") and _EXCLUDE_JSON_RE.search(name[: -len(".json")]):
        return True
    return False


def _legacy_fingerprint_members() -> list[tuple[str, str]]:
    build_members = legacy_entry_members()
    if build_members:
        return sorted(build_members)
    installed_root = os.path.join(ROOT, "src")
    installed_runtime = os.path.join(installed_root, "runtime")
    out: dict[str, str] = {}
    if os.path.isdir(installed_runtime):
        for root, dirs, files in os.walk(installed_runtime):
            dirs[:] = sorted(d for d in dirs if d not in _EXCLUDE_DIR_NAMES)
            for f in sorted(files):
                if _is_runtime_state_file(root, f):
                    continue
                fp = os.path.join(root, f)
                arc = os.path.relpath(fp, ROOT).replace(os.sep, "/")
                out[arc] = fp
    for rel in LEGACY_ENTRY_FILES:
        fp = os.path.join(installed_root, rel)
        if os.path.isfile(fp):
            out[f"src/{rel}"] = fp
    return sorted(out.items())


def _manifest_version() -> str:
    h = hashlib.sha256()
    for item in MANIFEST:
        path = os.path.join(ROOT, item)
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(d for d in dirs if d not in _EXCLUDE_DIR_NAMES)
                for f in sorted(files):
                    if _is_runtime_state_file(root, f):
                        continue
                    fp = os.path.join(root, f)
                    arc = os.path.relpath(fp, ROOT).replace(os.sep, "/")
                    h.update(arc.encode("utf-8"))
                    try:
                        with open(fp, "rb") as fh:
                            h.update(hashlib.sha256(fh.read()).hexdigest().encode("utf-8"))
                    except Exception:
                        h.update(b"unreadable")
        elif os.path.isfile(path):
            if _is_runtime_state_file(os.path.dirname(path), os.path.basename(path)):
                continue
            h.update(item.replace(os.sep, "/").encode("utf-8"))
            try:
                with open(path, "rb") as fh:
                    h.update(hashlib.sha256(fh.read()).hexdigest().encode("utf-8"))
            except Exception:
                h.update(b"unreadable")
    for arc, fp in _legacy_fingerprint_members():
        h.update(arc.encode("utf-8"))
        try:
            with open(fp, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).hexdigest().encode("utf-8"))
        except Exception:
            h.update(b"unreadable")
    return h.hexdigest()[:16]


def _requirements_hash() -> str:
    h = hashlib.sha256()
    try:
        if os.path.isfile(PYPROJECT_PATH):
            h.update(open(PYPROJECT_PATH, "rb").read())
    except Exception:
        pass
    h.update("\n".join(_wheel_download_requirements()).encode("utf-8"))
    return h.hexdigest()[:16]


def _python_subset_entries(py_root: str) -> list[str]:
    out: list[str] = []
    for base, dirs, files in os.walk(py_root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = os.path.relpath(base, py_root)
        if rel == ".":
            dirs[:] = [d for d in dirs if d in ("bin", "lib")]
            files[:] = []
            continue
        parts = rel.split(os.sep)
        if parts[0] == "bin":
            files = [f for f in files if f.startswith("python")]
        elif parts[0] == "lib":
            if len(parts) == 1:
                files = [f for f in files if f.startswith("libpython")]
                dirs[:] = [d for d in dirs
                           if d.startswith("python3.") and d[len("python3."):].isdigit()]
            else:
                pass
        else:
            dirs[:] = []
            files[:] = []
            continue
        for f in sorted(files):
            if f.endswith(".pyc"):
                continue
            fp = os.path.join(base, f)
            r = os.path.relpath(fp, py_root)
            if os.path.isfile(fp) or os.path.islink(fp):
                out.append(r)
    return sorted(out)


PY_ARCH_ALIASES = {
    "x86_64": "x86_64", "amd64": "x86_64",
    "aarch64": "aarch64", "arm64": "aarch64",
}
_UV_INSTALL_REQUEST = "3.12"

#: 受限网络兜底：运行包按架构携带静态 jq（包内 jq-<arch>/jq，沿用 python-<arch>/ 布局）。
#: 包管理器路径被镜像不可达阻断时，安装脚本仍能用包内 jq 完成升级（Issue #6422 复审）。
#: 构建机有 GitHub 出口且希望随包下发时置 GRAPE_JQ_BUNDLE=1（默认不下载：构建机常无
#: 该出口，硬等下载会把「打包」变成新的挂起点）。GRAPE_JQ_BIN_DIR 内已存在的二进制
#: 无论开关都会打包。
JQ_BIN_DIR = os.path.expanduser(os.environ.get("GRAPE_JQ_BIN_DIR", "~/.local/share/grape/jq"))
JQ_VERSION = os.environ.get("GRAPE_JQ_VERSION", "1.7.1")
_JQ_RELEASE_URL = "https://github.com/jqlang/jq/releases/download/jq-{ver}/jq-linux-{suffix}"
_JQ_ARCH_SUFFIX = {"x86_64": "amd64", "aarch64": "arm64"}
_JQ_ELF_MACHINE = {"x86_64": 0x3E, "aarch64": 0xB7}
# ELF 规范常量（source: ELF specification：e_ident EI_MAG 位于偏移 0 长 4 字节；
# e_machine 位于偏移 18 起 2 字节小端；ELF32/ELF64 头布局一致）。
_ELF_MAGIC = b"\x7fELF"     # 魔数（EI_MAG，偏移 0 起 4 字节）
_ELF_HEADER_BYTES = 20      # 覆盖至 e_machine 末端（18 + 2）
_ELF_MAGIC_OFFSET = 0       # 魔数起始偏移
_ELF_MACHINE_OFFSET = 18    # e_machine 起始偏移
_ELF_MACHINE_BYTES = 2      # e_machine 字段长度
# 来源=五源登记：<undecided: 需要 jq 1.7.1 各架构发布二进制实际体积分布的测量>。
# INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（挡 HTML 错误页/半截下载），
# 无 env 覆盖；登记见 docs/issue-6422/pending-values.md。
_JQ_MIN_BYTES = 500_000
#: 进程内短路：首轮补下载失败后，同进程其余打包不再重复等待网络（构建机常无 GitHub 出口）。
_JQ_FETCH_DISABLED = False


def _py_ver_key(py_root: str) -> tuple:
    try:
        return tuple(int(x) for x in os.path.basename(py_root).split("-")[1].split("."))
    except Exception:
        return (0, 0, 0)


def _arch_label(parts: list[str]) -> str | None:
    for p in parts:
        if p in PY_ARCH_ALIASES:
            return PY_ARCH_ALIASES[p]
    return None


def _scan_pythons() -> dict[str, str]:
    found: dict[str, str] = {}
    _pinned_ver = _uv_request_version()
    exact: dict[str, str] = {}
    try:
        if os.path.isdir(UV_PYTHON_DIR):
            for d in os.listdir(UV_PYTHON_DIR):
                full = os.path.join(UV_PYTHON_DIR, d)
                if not os.path.isdir(full) or not d.startswith("cpython-"):
                    continue
                parts = d.split("-")
                try:
                    ver = tuple(int(x) for x in parts[1].split(".")[:2])
                except Exception:
                    continue
                if "linux" not in parts or ver < (3, 10):
                    continue
                arch = _arch_label(parts)
                if arch is None:
                    continue
                if not os.path.isfile(os.path.join(full, "bin", "python3")):
                    continue
                if arch not in found or _py_ver_key(full) > _py_ver_key(found[arch]):
                    found[arch] = full
                if (_pinned_ver and _py_ver_key(full)[:2] == _pinned_ver
                        and (arch not in exact or _py_ver_key(full) > _py_ver_key(exact[arch]))):
                    exact[arch] = full
    except Exception as e:
        log.warning(f"worker_package: scan python dir failed: {e}")
    for _arch, _root in exact.items():
        if found.get(_arch) != _root:
            log.info(
                "worker_package: bundling %s python %s (pinned to %s, was %s)",
                _arch, _py_ver_key(_root), _UV_INSTALL_REQUEST, _py_ver_key(found[_arch]))
        found[_arch] = _root
    return found


def _uv_request_version() -> tuple[int, int] | None:
    try:
        parts = str(_UV_INSTALL_REQUEST).split(".")
        return (int(parts[0]), int(parts[1]))
    except Exception:
        return None


def _find_pythons() -> dict[str, str]:
    found = _scan_pythons()
    if set(found) == set(PY_ARCH_ALIASES.values()):
        return found
    uv = shutil.which("uv")
    if uv:
        for arch in sorted(PY_ARCH_ALIASES.values()):
            if arch in found:
                continue
            request = f"cpython-{_UV_INSTALL_REQUEST}-linux-{arch}-gnu"
            try:
                r = subprocess.run([uv, "python", "install", request],
                                   capture_output=True, text=True, timeout=300)
                if r.returncode != 0:
                    log.warning(
                        f"worker_package: uv python install ({request}) failed "
                        f"with rc={r.returncode}: {(r.stderr or '')[-300:]}")
            except Exception as e:
                log.warning(f"worker_package: uv python install ({request}) failed: {e}")
        found = _scan_pythons()
    if not found:
        log.warning("worker_package: no bundled Python found; package will rely on system Python>=3.10")
    return found


def _python_fingerprint(py_root: str | None) -> str:
    h = hashlib.sha256()
    if not py_root:
        return "none"
    try:
        for r in _python_subset_entries(py_root):
            fp = os.path.join(py_root, r)
            try:
                st = os.lstat(fp)
            except Exception:
                continue
            h.update(r.encode("utf-8"))
            h.update(str(st.st_size).encode())
            h.update(str(int(st.st_mtime)).encode())
    except Exception:
        pass
    return h.hexdigest()[:8]


def _pythons_fingerprint(pythons: dict[str, str]) -> str:
    h = hashlib.sha256()
    for arch in sorted(pythons):
        h.update(arch.encode("utf-8"))
        h.update(_python_fingerprint(pythons[arch]).encode("utf-8"))
    return h.hexdigest()[:8]


def _jq_binary_ok(path: str, arch: str) -> bool:
    """静态 jq 是否为该架构的完整体：ELF 魔数 + e_machine 与架构一致 + 体积下界。

    构建机无法执行交叉架构的二进制（aarch64 机跑不了 x86_64 jq），只能静态校验；
    体积下界挡住 HTML 错误页/半截下载。
    """
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < _JQ_MIN_BYTES:
            return False
        with open(path, "rb") as fh:
            head = fh.read(_ELF_HEADER_BYTES)
        magic_end = _ELF_MAGIC_OFFSET + len(_ELF_MAGIC)
        if len(head) < _ELF_HEADER_BYTES or head[_ELF_MAGIC_OFFSET:magic_end] != _ELF_MAGIC:
            return False
        machine = int.from_bytes(
            head[_ELF_MACHINE_OFFSET:_ELF_MACHINE_OFFSET + _ELF_MACHINE_BYTES], "little")
        return machine == _JQ_ELF_MACHINE.get(arch)
    except Exception:
        return False


def _scan_jq_binaries() -> dict[str, str]:
    """扫描 GRAPE_JQ_BIN_DIR，返回 {arch: jq 路径}（支持 jq-<arch> 与 <arch>/jq 两种布局）。"""
    found: dict[str, str] = {}
    if not os.path.isdir(JQ_BIN_DIR):
        return found
    for arch in sorted(_JQ_ARCH_SUFFIX):
        for cand in (os.path.join(JQ_BIN_DIR, f"jq-{arch}"),
                     os.path.join(JQ_BIN_DIR, arch, "jq")):
            if _jq_binary_ok(cand, arch):
                found[arch] = cand
                break
    return found


def _fetch_jq(url: str, dest: str, timeout: int = 60) -> None:
    """下载静态 jq 到 dest：优先 curl（--max-time 硬上界），无 curl 退回 urllib。

    来源=五源登记：timeout=60 / curl --connect-timeout 5 / 子进程 timeout+10 均
    <undecided: 需要 GitHub release 下载在受限网络下的时延分布测量>，
    INSUFFICIENT DATA TO VERIFY。当前值仅作安全兼容默认（单次下载封顶），
    无 env 覆盖（内部默认参数）；登记见 docs/issue-6422/pending-values.md。
    """
    curl = shutil.which("curl")
    if curl:
        # --connect-timeout 5（undecided，无 env 覆盖）；子进程 timeout+10 为
        # 给 curl 在 --max-time 后留出报错退出余量的下限（undecided，无 env 覆盖），
        # 两者登记见函数 docstring 与本文件 _JQ_MIN_BYTES 同款 docs/issue-6422/pending-values.md。
        r = subprocess.run(
            [curl, "-fsSL", "--connect-timeout", "5", "--max-time", str(timeout), "-o", dest, url],
            check=False, capture_output=True, text=True, timeout=timeout + 10)
        if r.returncode != 0:
            raise RuntimeError(f"curl rc={r.returncode}: {(r.stderr or '')[-200:]}")
        return
    req = urllib.request.Request(url, headers={"User-Agent": "grape-worker-packager"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def _find_jq_binaries() -> dict[str, str]:
    """定位可打包的静态 jq（按架构）；缺失架构尝试从官方 release 补下载，失败仅告警。

    下载/校验失败不阻断打包：安装脚本在包内无 jq 时回退在线包管理器，仍可完成升级。
    """
    global _JQ_FETCH_DISABLED
    found = _scan_jq_binaries()
    missing = [a for a in sorted(_JQ_ARCH_SUFFIX) if a not in found]
    if not missing or _JQ_FETCH_DISABLED \
            or (os.environ.get("GRAPE_JQ_BUNDLE", "").strip().lower() not in ("1", "true", "yes")):
        return found
    try:
        os.makedirs(JQ_BIN_DIR, exist_ok=True)
    except Exception as e:
        log.warning(f"worker_package: cannot create jq dir {JQ_BIN_DIR}: {e}")
        return found
    for arch in missing:
        if _JQ_FETCH_DISABLED:
            break
        url = _JQ_RELEASE_URL.format(ver=JQ_VERSION, suffix=_JQ_ARCH_SUFFIX[arch])
        dest = os.path.join(JQ_BIN_DIR, f"jq-{arch}")
        tmp = f"{dest}.tmp.{os.getpid()}"
        try:
            _fetch_jq(url, tmp)
            os.replace(tmp, dest)
            os.chmod(dest, 0o755)
            if _jq_binary_ok(dest, arch):
                found[arch] = dest
                log.info(f"worker_package: fetched static jq {arch} from {url}")
            else:
                log.warning(f"worker_package: static jq {arch} failed ELF check ({url})")
                try:
                    os.remove(dest)
                except OSError:
                    pass
        except Exception as e:
            _JQ_FETCH_DISABLED = True
            log.warning(f"worker_package: fetch static jq {arch} failed: {e}")
            try:
                os.remove(tmp)
            except OSError:
                pass
    return found


def _jq_fingerprint(bins: dict[str, str]) -> str:
    """静态 jq 指纹（架构 + 文件 size/mtime），任一变化触发包重建。"""
    h = hashlib.sha256()
    for arch in sorted(bins):
        try:
            st = os.stat(bins[arch])
        except Exception:
            continue
        h.update(arch.encode("utf-8"))
        h.update(str(st.st_size).encode())
        h.update(str(int(st.st_mtime)).encode())
    return h.hexdigest()[:8]


WHEEL_PLATFORMS = [
    ("manylinux2014_x86_64", "linux x86_64"),
    ("manylinux2014_aarch64", "linux aarch64"),
    ("win_amd64", "windows amd64"),
]


WORKER_DEPS = ["aiohttp>=3.9", "bcrypt>=4.0", "click>=8.0", "httpx>=0.24",
               "cubesandbox>=0.7", "requests>=2.31", "cryptography>=42",
               "fastapi>=0.110",
               "pyyaml>=6.0",
               "pymysql>=1.1",
               "devbox-sdk>=0.1",
               "DBUtils>=3.0",
               "prometheus_client>=0.20",
               "psutil>=5.9",
               "ruff>=0.6,<0.18",
               "opentelemetry-sdk>=1.27,<2",
               "opentelemetry-exporter-otlp-proto-http>=1.27,<2",
               "lark-oapi>=1.0"]

_GIT_WHEEL_SOURCES: dict[str, str] = {
    "devbox-sdk":
        "git+https://github.com/huaweicloud/devspace-devbox@dev#subdirectory=python-sdk",
}


def _dep_base_name(dep: str) -> str:
    base = re.split(r"[><=!~;\[ ]", dep, maxsplit=1)[0].strip().lower()
    return base.replace("-", "_").replace(".", "_")


_SPEC_RE = re.compile(r"(>=|<=|==|!=|~=|<|>)\s*([0-9][0-9A-Za-z.*+-]*)")


def _version_tuple(text: str) -> tuple[int, ...]:
    out: list[int] = []
    for seg in re.split(r"[.\-+]", text):
        m = re.match(r"\d+", seg)
        if not m:
            break
        out.append(int(m.group()))
    return tuple(out)


def _wheel_version(whl_name: str) -> tuple[int, ...] | None:
    parts = whl_name[:-4].split("-")
    if len(parts) < 2:
        return None
    ver = _version_tuple(parts[1])
    return ver or None


def _wheel_satisfies_dep(whl_name: str, dep: str) -> bool:
    specs = _SPEC_RE.findall(dep)
    if not specs:
        return True
    ver = _wheel_version(whl_name)
    if ver is None:
        return False
    for op, target in specs:
        tgt = _version_tuple(target)
        if not tgt:
            continue
        if op == ">=" and not ver >= tgt:
            return False
        if op == ">" and not ver > tgt:
            return False
        if op == "<=" and not ver <= tgt:
            return False
        if op == "<" and not ver < tgt:
            return False
        if op == "==" and not ver == tgt:
            return False
        if op == "!=" and not ver != tgt:
            return False
        if op == "~=" and not ver >= tgt:
            return False
    return True


def _wheel_supports_python(whl_name: str, py_version: str) -> bool:
    if not py_version:
        return True
    parts = whl_name[:-4].split("-")
    if len(parts) < 5:
        return False
    py_tag, abi_tag = parts[-3], parts[-2]
    try:
        major_s, minor_s = py_version.split(".")[:2]
        target = (int(major_s), int(minor_s))
    except (ValueError, AttributeError):
        return True

    def _tag_version(tag: str, prefix: str) -> tuple[int, int] | None:
        num = tag[len(prefix):].rstrip("m")
        if not num.isdigit():
            return None
        if len(num) == 1:
            return (int(num), 0)
        return (int(num[0]), int(num[1:]))

    for tag in py_tag.split("."):
        if tag.startswith("py"):
            ver = _tag_version(tag, "py")
            if ver and ver[0] == target[0] and ver <= target:
                return True
        elif tag.startswith("cp"):
            ver = _tag_version(tag, "cp")
            if not ver:
                continue
            if abi_tag == "abi3":
                if ver[0] == target[0] and ver <= target:
                    return True
            elif ver == target:
                return True
    return False


def _list_wheel_names(whl_dir: str) -> list[str] | None:
    try:
        return [f.lower() for f in os.listdir(whl_dir) if f.endswith(".whl")]
    except Exception:
        return None


def _missing_dep_wheels_from_names(names: list[str] | None,
                                   py_version: str = "") -> list[str]:
    if names is None:
        return list(WORKER_DEPS)
    missing = []
    for dep in WORKER_DEPS:
        base = _dep_base_name(dep)
        if not any(n.startswith(base + "-") and _wheel_supports_python(n, py_version)
                   and _wheel_satisfies_dep(n, dep) for n in names):
            missing.append(dep)
    return missing


def _missing_dep_wheels(whl_dir: str, py_version: str = "") -> list[str]:
    return _missing_dep_wheels_from_names(_list_wheel_names(whl_dir), py_version)


def _wheel_supports_platform(whl_name: str, platform: str) -> bool:
    parts = whl_name[:-4].split("-")
    if len(parts) < 5:
        return False
    tags = parts[-1].split(".")
    return "any" in tags or platform in tags


def _missing_platform_wheels(whl_dir: str, py_version: str = "") -> list[str]:
    labels = {plat: label for plat, label in WHEEL_PLATFORMS}
    try:
        wheels = [f.lower() for f in os.listdir(whl_dir) if f.endswith(".whl")]
    except Exception:
        return [f"{_dep_base_name(dep)}[{label}]"
                for dep in WORKER_DEPS for label in labels.values()]
    missing = []
    for dep in WORKER_DEPS:
        base = _dep_base_name(dep)
        dep_wheels = [w for w in wheels if w.startswith(base + "-")
                      and _wheel_supports_python(w, py_version)
                      and _wheel_satisfies_dep(w, dep)]
        for plat, label in labels.items():
            if not any(_wheel_supports_platform(w, plat) for w in dep_wheels):
                missing.append(f"{base}[{label}]")
    return missing


def _log_platform_wheel_gaps(py_version: str = "") -> None:
    gaps = _missing_platform_wheels(WHEELS_DIR, py_version)
    if gaps:
        log.warning(
            f"worker_package: bundled wheels lack platform coverage for {gaps}; "
            f"offline installs on those platforms will fall back online "
            f"(check PIP_INDEX={PIP_INDEX} has a compatible wheel for this Python version)")


def _wheel_download_requirements() -> list[str]:
    return list(WORKER_DEPS)


def _pip_download_wheels(dest: str, platform_args: list[str], py_version: str) -> int:
    deps = list(_wheel_download_requirements())
    cmd = [sys.executable, "-m", "pip", "download"] + deps + [
           "-d", dest,
           "--only-binary=:all:", "--retries", "3", "--timeout", "30",
           "-i", PIP_INDEX]
    if py_version:
        cmd += ["--python-version", py_version]
    cmd += platform_args
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            log.warning(f"worker_package: pip download wheels failed: {r.stderr[-400:]}")
        return r.returncode
    except Exception as e:
        log.warning(f"worker_package: pip download wheels exception: {e}")
        return 1


def _build_local_wheel_git(dest: str) -> bool:
    for base, src in _GIT_WHEEL_SOURCES.items():
        names = [f.lower() for f in os.listdir(dest) if f.endswith(".whl")]
        if any(n.startswith(base.replace("-", "_") + "-") for n in names):
            continue
        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", dest, src]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                log.warning(f"worker_package: pip wheel for {base} failed: {r.stderr[-300:]}")
                return False
            log.info(f"worker_package: built wheel for {base} from git source")
        except Exception as e:
            log.warning(f"worker_package: pip wheel for {base} exception: {e}")
            return False
    return True


def _wheels_cache_key(py_version: str) -> str:
    h = hashlib.sha256("|".join(sorted(WORKER_DEPS)).encode("utf-8")).hexdigest()[:16]
    return f"{py_version}:{'|'.join(p for p, _ in WHEEL_PLATFORMS)}:{_requirements_hash()}:{h}"


def _ensure_wheels(py_version: str = "") -> str:
    return _ensure_wheels_impl(py_version)


def _ensure_wheels_impl(py_version: str = "") -> str:
    os.makedirs(WHEELS_DIR, exist_ok=True)
    marker = os.path.join(WHEELS_DIR, ".req-hash")
    cur = _wheels_cache_key(py_version)
    dl_py = py_version or f"{sys.version_info.major}.{sys.version_info.minor}"
    old = ""
    try:
        old = open(marker, encoding="utf-8").read().strip()
    except Exception:
        pass
    has_whl = any(f.endswith(".whl") for f in os.listdir(WHEELS_DIR))
    if cur == old and has_whl:
        _missing = _missing_dep_wheels(WHEELS_DIR, dl_py)
        if not _missing:
            _log_platform_wheel_gaps(dl_py)
            return WHEELS_DIR
        log.warning(
            f"worker_package: wheels cache hit but missing dep wheels "
            f"{_missing}, redownloading (stale cache would break offline install)")
        cur = ""
    log.info(
        f"worker_package: downloading wheels for platforms "
        f"{[label for _, label in WHEEL_PLATFORMS]} (py={dl_py}, index={PIP_INDEX})"
    )
    stage = f"{WHEELS_DIR}.stage.{os.getpid()}.{threading.get_ident()}"
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    try:
        for plat, label in WHEEL_PLATFORMS:
            rc = _pip_download_wheels(stage, ["--platform", plat], dl_py)
            if rc == 0:
                log.info(f"worker_package: wheels ready for {label}")
            else:
                log.warning(f"worker_package: wheels download failed for {label} (install side will fall back online)")
        _build_local_wheel_git(stage)
        _promote_wheels(stage, WHEELS_DIR, dl_py)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    _missing = _missing_dep_wheels(WHEELS_DIR, dl_py)
    if _missing:
        log.error(
            f"worker_package: wheels incomplete after download, missing deps: "
            f"{_missing} (offline installs of these will fall back online; "
            f"check PIP_INDEX={PIP_INDEX} reachability)")
    else:
        _log_platform_wheel_gaps(dl_py)
    with open(marker, "w", encoding="utf-8") as f:
        f.write(cur or _wheels_cache_key(py_version))
    return WHEELS_DIR


def ensure_wheels(py_version: str = "") -> str:
    """公开入口：准备 worker 依赖 wheel 缓存并返回目录路径。"""
    return _ensure_wheels(py_version)


def ensure_grape_cli_wheel(whl_dir: str) -> str:
    """公开入口：确保 wheels 目录内存在满足下限的 grape-cli 轮子。"""
    return _ensure_grape_cli_wheel(whl_dir)


def grape_wheel_files(whl_dir: str) -> list[str]:
    """公开入口：列出 wheels 目录中的 grape / grape_cli 轮子文件名。"""
    return _grape_wheel_files(whl_dir)


def wheel_version(whl_name: str) -> tuple[int, ...] | None:
    """公开入口：解析 wheel 文件名中的发行版本号。"""
    return _wheel_version(whl_name)


def _wheels_fingerprint() -> str:
    h = hashlib.sha256()
    try:
        for f in sorted(os.listdir(WHEELS_DIR)):
            if f.endswith(".whl"):
                h.update(f.encode("utf-8"))
                try:
                    h.update(str(os.path.getsize(os.path.join(WHEELS_DIR, f))).encode("utf-8"))
                except Exception:
                    pass
    except Exception:
        pass
    return h.hexdigest()[:8]


_VARIANT_DEFAULT = "linux"


def normalize_variant(platform: str | None) -> str:
    """把请求平台归一为打包变体（空/未知 → 默认 Linux 双架构）。"""
    p = (platform or "").strip().lower()
    if p in ("windows", "win", "win32", "win64", "win_amd64", "windows_amd64"):
        return "windows"
    return _VARIANT_DEFAULT


def _bundles_pythons(variant: str) -> bool:
    """该变体是否捆绑 Linux standalone Python（仅 Windows 变体剥离）。"""
    return variant != "windows"


def _variant_artifact(variant: str) -> tuple[str, str]:
    """变体对应的缓存包与 VERSION 锚点。

    默认 Linux 变体沿用既有的 PKG_PATH/VERSION_PATH（存量缓存与预热链路不变）；
    其它变体各自独立文件，防止两个变体互相覆盖缓存。
    """
    if variant == _VARIANT_DEFAULT:
        return PKG_PATH, VERSION_PATH
    return (os.path.join(CACHE_DIR, f"grape-worker-{variant}.tar.gz"),
            os.path.join(CACHE_DIR, f"VERSION-{variant}"))


def _bundle_py_version(pythons: dict[str, str]) -> str:
    """包内解释器版本（取最高，如 "3.12"）；无内置解释器返回空串（按构建机版本）。"""
    import re as _re
    _vers = []
    for py_root in pythons.values():
        _m = _re.search(r"(\d+\.\d+)", os.path.basename(os.path.normpath(py_root)) or "")
        if _m:
            _vers.append(tuple(int(x) for x in _m.group(1).split(".")))
    return ".".join(str(x) for x in max(_vers)) if _vers else ""


def _package_version_for(variant: str, force: bool = False) -> str:
    """按变体取包版本；默认变体走 ``package_version``（保持单参调用契约）。"""
    if variant == _VARIANT_DEFAULT:
        return package_version(force=force)
    return package_version(force=force, variant=variant)


_cached_package_version = ""
_cached_package_version_ts = 0.0
_PACKAGE_VERSION_TTL = float(os.environ.get("PACKAGE_VERSION_TTL", "60"))


def package_version(force: bool = False, *, variant: str = _VARIANT_DEFAULT) -> str:
    import time
    global _cached_package_version, _cached_package_version_ts
    _now = time.monotonic()
    if variant == _VARIANT_DEFAULT and not force and _cached_package_version \
            and (_now - _cached_package_version_ts) < _PACKAGE_VERSION_TTL:
        return _cached_package_version
    base = ""
    try:
        if os.path.isdir(os.path.join(ROOT, ".git")) or os.path.isfile(os.path.join(ROOT, ".git")):
            r = subprocess.run(
                ["git", "-C", ROOT, "rev-parse", "--short=12", "HEAD"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0 and r.stdout.strip():
                base = "git-" + r.stdout.strip()
    except Exception:
        pass
    if not base:
        base = "h-" + _manifest_version()
    if _bundles_pythons(variant):
        py = _pythons_fingerprint(_scan_pythons())
        ver = f"{base}-w{_wheels_fingerprint()}-p{py}"
    else:
        ver = f"{base}-w{_wheels_fingerprint()}-{variant}"
    if variant == _VARIANT_DEFAULT:
        _cached_package_version = ver
        _cached_package_version_ts = _now
    return ver

_cached_code_version = ""
_cached_code_version_ts = 0.0

def worker_code_version() -> str:
    import time
    global _cached_code_version, _cached_code_version_ts
    _now = time.monotonic()
    if _cached_code_version and (_now - _cached_code_version_ts) < _PACKAGE_VERSION_TTL:
        return _cached_code_version
    ver = _compute_worker_code_version()
    _cached_code_version = ver
    _cached_code_version_ts = _now
    return ver


def _compute_worker_code_version() -> str:
    return "h-" + _manifest_version()[:12]


def normalize_worker_version(ver: str) -> str:
    if not ver:
        return ""
    ver = ver.strip()
    import re as _re
    ver = _re.split(r'-w[a-f0-9]+-p[a-f0-9]+', ver, maxsplit=1)[0]
    if ver.startswith("h-") and len(ver) > 14:
        ver = "h-" + ver[2:14]
    return ver


def _write_sha256sums(tar: tarfile.TarFile, members: list[tuple[str, bytes]]):
    lines = []
    for arcname, data in members:
        if arcname.endswith("/SHA256SUMS"):
            continue
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {arcname}")
    content = ("\n".join(lines) + "\n").encode("utf-8")
    info = tarfile.TarInfo("grape-worker/SHA256SUMS")
    info.size = len(content)
    tar.addfile(info, io.BytesIO(content))


_BUILD_SLOW_SECONDS = float(os.environ.get("WORKER_PACKAGE_BUILD_SLOW_SECONDS", "10"))


def _rebuild_trigger_stamp() -> str:
    h = hashlib.sha256()
    try:
        with open(__file__, "rb") as fh:
            h.update(hashlib.sha256(fh.read()).hexdigest().encode("utf-8"))
    except Exception:
        h.update(b"unreadable")
    h.update(_pythons_fingerprint(_scan_pythons()).encode("utf-8"))
    h.update(_wheels_fingerprint().encode("utf-8"))
    return h.hexdigest()[:16]


def _stamp_marker_path(variant: str = _VARIANT_DEFAULT) -> str:
    if variant == _VARIANT_DEFAULT:
        return os.path.join(CACHE_DIR, ".rebuild-stamp")
    return os.path.join(CACHE_DIR, f".rebuild-stamp-{variant}")


def _fresh_stamp_value() -> str:
    return f"{_rebuild_trigger_stamp()}:{_compute_worker_code_version()}"


def _write_stamp_marker(*, marker_path: str | None = None, value: str | None = None) -> None:
    try:
        if marker_path is None:
            marker_path = _stamp_marker_path()
        os.makedirs(os.path.dirname(marker_path) or CACHE_DIR, exist_ok=True)
        with open(marker_path, "w", encoding="utf-8") as f:
            f.write(value if value is not None else _fresh_stamp_value())
    except Exception as e:
        log.warning(f"worker_package: write stamp marker failed: {e}")


def _current_stamp_value() -> str:
    return _fresh_stamp_value()


def _obs_distribution_enabled() -> bool:
    try:
        from src.domains.runtime.storage.worker_package_obs import is_obs_source
        return is_obs_source()
    except Exception:
        return False


def published_worker_version() -> str:
    if not _obs_distribution_enabled():
        return worker_code_version()
    try:
        from src.domains.runtime.storage import worker_package_obs as wpo
        return wpo.published_version_or_code(worker_code_version, normalize_worker_version)
    except Exception as exc:
        log.warning(f"worker_package: 已发布版本读取失败，回落本机代码版本: {exc}")
        return worker_code_version()


def cache_stamp_stale(variant: str = _VARIANT_DEFAULT) -> bool:
    if _obs_distribution_enabled():
        return False
    pkg_path, _ = _variant_artifact(variant)
    if not os.path.isfile(pkg_path):
        return True
    try:
        with open(_stamp_marker_path(variant), encoding="utf-8") as f:
            cur = f.read().strip()
    except Exception:
        return True
    return cur != _fresh_stamp_value()


_bg_build_lock = threading.Lock()
_bg_build_state = {"state": "idle", "since": 0.0, "gen": 0, "error": ""}
_BG_BUILD_STALE_SECONDS = float(os.environ.get("WORKER_PACKAGE_BG_BUILD_STALE_SECONDS", "900"))


def background_build_status() -> dict:
    with _bg_build_lock:
        return dict(_bg_build_state)


def _finish_bg_build(gen: int, state: str, error: str) -> None:
    with _bg_build_lock:
        if _bg_build_state.get("gen") == gen:
            _bg_build_state.update(state=state, error=error)


def _bg_build_worker(gen: int) -> None:
    try:
        build_package()
    except Exception as e:
        log.error(
            f"worker_package: background build failed: {e}"
            f" (code={_compute_worker_code_version()})")
        _finish_bg_build(gen, "failed", str(e)[:200])
    except BaseException as e:
        log.error(f"worker_package: background build aborted: {type(e).__name__}: {e}")
        _finish_bg_build(gen, "failed", f"{type(e).__name__}: {e}"[:200])
        raise
    else:
        _finish_bg_build(gen, "ok", "")


def start_background_build() -> dict:
    import time as _time
    if _obs_distribution_enabled():
        with _bg_build_lock:
            return dict(_bg_build_state)
    with _bg_build_lock:
        if _bg_build_state["state"] == "building":
            age = _time.monotonic() - float(_bg_build_state.get("since") or 0.0)
            if age <= _BG_BUILD_STALE_SECONDS:
                return dict(_bg_build_state)
            log.warning(
                f"worker_package: background build running {age:.0f}s > "
                f"{_BG_BUILD_STALE_SECONDS:.0f}s, treat as stuck and take over")
        gen = int(_bg_build_state.get("gen") or 0) + 1
        _bg_build_state.update(state="building", since=_time.monotonic(), gen=gen, error="")
        snapshot = dict(_bg_build_state)
    threading.Thread(target=_bg_build_worker, args=(gen,), daemon=True,
                     name="worker-pkg-bgbuild").start()
    return snapshot


def ensure_package_ready():
    if _obs_distribution_enabled():
        return
    if os.path.isfile(PKG_PATH) and not cache_stamp_stale():
        return
    start_background_build()


def _cached_pkg_code_version(pkg_path: str = PKG_PATH) -> str:
    try:
        import gzip
        with tarfile.open(pkg_path, "r:gz") as tar:
            member = tar.extractfile("grape-worker/VERSION")
            if member is None:
                return ""
            return member.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


WORKER_ENTRY_MODULE = "src.domains.runtime.engine.agent"

WORKER_REQUIRED_IMPORTS = (
    "src.domains.runtime.pipeline_status",
    *HOOK_RUNTIME_MODULES,
    "src.api.event_rule",
    "src.domains.runtime.pipeline.event_pipeline",
    "src.api.deps",
    "src.api.auth_caps",
)


def _manifest_covers(path: str, manifest=None) -> bool:
    for item in (manifest if manifest is not None else MANIFEST):
        if item == path:
            return True
        if item.endswith("/") and path.startswith(item):
            return True
    return False


def assert_worker_import_coverage(manifest=None) -> None:
    missing = []
    for dotted in WORKER_REQUIRED_IMPORTS:
        rel = dotted.replace(".", "/") + ".py"
        if not _manifest_covers(rel, manifest):
            missing.append(f"{dotted} -> {rel}")
    if missing:
        raise RuntimeError(
            "worker_package: MANIFEST 未覆盖运行期必需模块：" + ", ".join(missing)
            + "（仓库有文件≠运行进程可 import；补齐 MANIFEST 后再打包）")


def _worker_module_file(dotted: str) -> str | None:
    base = os.path.join(ROOT, *dotted.split("."))
    for cand in (base + ".py", os.path.join(base, "__init__.py")):
        if os.path.isfile(cand):
            return cand
    return None


def _worker_modules_from_import(node) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name == "src" or alias.name.startswith("src."):
                out.append(alias.name)
        return out
    if not isinstance(node, ast.ImportFrom) or node.level != 0 or not node.module:
        return out
    module = node.module
    if module == "src":
        for alias in node.names:
            cand = "src." + alias.name
            if _worker_module_file(cand):
                out.append(cand)
        return out
    if not module.startswith("src."):
        return out
    resolved = False
    for alias in node.names:
        cand = module + "." + alias.name
        if _worker_module_file(cand):
            out.append(cand)
            resolved = True
    if not resolved:
        out.append(module)
    return out


def _worker_api_import_edges(path: str) -> tuple[list[str], list[str]]:
    strict: list[str] = []
    lazy: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        tree = ast.parse(fh.read())

    def _collect(stmts, bucket: list[str]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    _collect(handler.body, lazy)
                _collect(stmt.orelse, lazy)
                _collect(stmt.finalbody, lazy)
                _collect(stmt.body, lazy)
                continue
            if isinstance(stmt, ast.If):
                if "TYPE_CHECKING" in ast.unparse(stmt.test):
                    continue
                _collect(stmt.body, bucket)
                _collect(stmt.orelse, bucket)
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for node in ast.walk(stmt):
                    lazy.extend(_worker_modules_from_import(node))
                continue
            for node in ast.walk(stmt):
                bucket.extend(_worker_modules_from_import(node))

    _collect(tree.body, strict)
    lazy_api = [m for m in lazy if m == "src.api" or m.startswith("src.api.")]
    return sorted(set(strict)), sorted(set(lazy_api))


def _worker_api_import_graph() -> tuple[list[str], list[str]]:
    seen: set[str] = set()
    queue: list[str] = [WORKER_ENTRY_MODULE, *WORKER_REQUIRED_IMPORTS]
    api_mods: list[str] = []
    lazy_mods: set[str] = set()
    while queue:
        dotted = queue.pop(0)
        if dotted in seen:
            continue
        seen.add(dotted)
        fp = _worker_module_file(dotted)
        if not fp:
            continue
        strict, lazy = _worker_api_import_edges(fp)
        lazy_mods.update(lazy)
        if dotted == "src" or dotted.startswith("src."):
            api_mods.append(dotted)
        for child in strict:
            if child not in seen:
                queue.append(child)
    return sorted(api_mods), sorted(lazy_mods)


def worker_api_import_closure(manifest=None) -> list[tuple[str, str]]:
    api_mods, _lazy = _worker_api_import_graph()
    missing: list[tuple[str, str]] = []
    for dotted in api_mods:
        fp = _worker_module_file(dotted)
        if not fp:
            continue
        rel = os.path.relpath(fp, ROOT).replace(os.sep, "/")
        if not _manifest_covers(rel, manifest):
            missing.append((dotted, rel))
    return sorted(missing)


def worker_api_lazy_imports() -> list[str]:
    _api_mods, lazy = _worker_api_import_graph()
    return lazy


def assert_worker_api_import_closure(manifest=None) -> None:
    missing = worker_api_import_closure(manifest)
    if missing:
        raise RuntimeError(
            "worker_package: MANIFEST 未覆盖运行期必需模块："
            + ", ".join(f"{dotted} -> {rel}" for dotted, rel in missing)
            + "（仓库有文件≠运行进程可 import；补齐 MANIFEST 后再打包）")
    lazy = worker_api_lazy_imports()
    if lazy:
        log.info(f"worker_package: src.api lazy imports (not fail-fast): {lazy}")


WORKER_MANIFEST_IMPORT_PREFIXES = ("src.api", "src.kernel")


def _worker_manifest_py_files(manifest=None) -> list[str]:
    items = manifest if manifest is not None else MANIFEST
    files: set[str] = set()
    for item in items:
        path = os.path.join(ROOT, item)
        if os.path.isdir(path):
            for root, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs if d not in _EXCLUDE_DIR_NAMES)
                for name in sorted(names):
                    if name.endswith(".py"):
                        files.add(os.path.join(root, name))
        elif item.endswith(".py") and os.path.isfile(path):
            files.add(path)
    return sorted(files)


def _worker_manifest_top_level_imports(path: str) -> list[str]:
    with open(path, encoding="utf-8", errors="replace") as fh:
        tree = ast.parse(fh.read())
    found: set[str] = set()

    def _matches(name: str) -> bool:
        return any(name == p or name.startswith(p + ".")
                   for p in WORKER_MANIFEST_IMPORT_PREFIXES)

    def _collect(stmts) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Try):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.If):
                if "TYPE_CHECKING" in ast.unparse(stmt.test):
                    continue
                _collect(stmt.body)
                _collect(stmt.orelse)
                continue
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if _matches(alias.name):
                        found.add(alias.name)
                continue
            if isinstance(stmt, ast.ImportFrom):
                if stmt.level != 0 or not stmt.module:
                    continue
                module = stmt.module
                if module in WORKER_MANIFEST_IMPORT_PREFIXES:
                    for alias in stmt.names:
                        cand = module + "." + alias.name
                        if _worker_module_file(cand):
                            found.add(cand)
                elif _matches(module):
                    found.add(module)

    _collect(tree.body)
    return sorted(found)


def worker_manifest_import_closure(manifest=None) -> list[tuple[str, str, str]]:
    missing: list[tuple[str, str, str]] = []
    for fp in _worker_manifest_py_files(manifest):
        rel = os.path.relpath(fp, ROOT).replace(os.sep, "/")
        for dotted in _worker_manifest_top_level_imports(fp):
            target = _worker_module_file(dotted)
            if not target:
                continue
            target_rel = os.path.relpath(target, ROOT).replace(os.sep, "/")
            if not _manifest_covers(target_rel, manifest):
                missing.append((rel, dotted, target_rel))
    return sorted(missing)


def assert_worker_manifest_import_closure(manifest=None) -> None:
    missing = worker_manifest_import_closure(manifest)
    if missing:
        raise RuntimeError(
            "worker_package: MANIFEST 未覆盖顶层依赖模块："
            + ", ".join(f"{src} -> {dotted} -> {rel}"
                        for src, dotted, rel in missing)
            + "（仓库有文件≠运行进程可 import；补齐 MANIFEST 后再打包）")


def _verify_hook_dep_closure(pkg_path: str) -> None:
    import tempfile
    with tempfile.TemporaryDirectory(prefix="worker-pkg-verify-") as tmp:
        try:
            with tarfile.open(pkg_path, "r:gz") as tar:
                members = [m for m in tar.getmembers()
                           if m.name.startswith("grape-worker/src/")]
                if not members:
                    raise RuntimeError(
                        "worker package closure check failed: package ships no src/ tree")
                try:
                    tar.extractall(tmp, members=members, filter="data")
                except TypeError:
                    tar.extractall(tmp, members=members)
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(
                f"worker package closure check failed: cannot open/extract {pkg_path}: "
                f"{e.__class__.__name__}: {e}") from e
        code = (
            "import importlib, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "for _m in sys.argv[2:]:\n"
            "    importlib.import_module(_m)\n"
        )
        try:
            r = subprocess.run(
                [sys.executable, "-I", "-c", code, os.path.join(tmp, "grape-worker"),
                 *HOOK_RUNTIME_MODULES],
                check=False, capture_output=True, text=True, timeout=180,
            )
        except Exception as e:
            raise RuntimeError(
                f"worker package closure check failed: verify interpreter error "
                f"({e.__class__.__name__}: {e})") from e
        if r.returncode != 0:
            raise RuntimeError(
                "worker package closure check failed: hook deps "
                f"{HOOK_RUNTIME_MODULES} not importable from built package "
                f"(rc={r.returncode}): {(r.stderr or r.stdout or '').strip()[-500:]}")


def _cache_is_current(variant: str = _VARIANT_DEFAULT) -> bool:
    # 缓存戳由构建成功路径写入，值里已包含 worker 代码版本。
    # 这里不能再解包扫描 140MB tar.gz（之前每次下载都解压校验，拖死主控）。
    pkg_path, _ = _variant_artifact(variant)
    if not os.path.isfile(pkg_path):
        return False
    try:
        with open(_stamp_marker_path(variant), encoding="utf-8") as f:
            cur = f.read().strip()
    except Exception:
        cur = ""
    return bool(cur) and cur == _fresh_stamp_value()


def _pkg_file_token(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _cache_usable_cheap(ver: str, code_ver: str, pkg_stamp: str, pkg_token=None) -> bool:
    try:
        with open(VERSION_PATH, encoding="utf-8") as f:
            cur = f.read().strip()
    except Exception:
        cur = ""
    if not (os.path.isfile(PKG_PATH) and cur == ver):
        return False
    if not pkg_stamp or pkg_stamp != code_ver:
        return False
    if pkg_token is None or _pkg_file_token(PKG_PATH) != pkg_token:
        return False
    return True


def _snapshot_dep_gaps(whl_snap: str, whl_dir: str,
                       py_version: str) -> tuple[list[str], list[str]]:
    snap_names = _list_wheel_names(whl_snap)
    shared_names = _list_wheel_names(whl_dir)
    snap_missing = set(_missing_dep_wheels_from_names(snap_names, py_version))
    shared_missing = set(_missing_dep_wheels_from_names(shared_names, py_version))
    return sorted(snap_missing - shared_missing), sorted(snap_missing & shared_missing)


def build_package(*, validate_manifest: bool = True, platform: str | None = None) -> str:
    variant = normalize_variant(platform)
    pkg_path, _ = _variant_artifact(variant)
    os.makedirs(CACHE_DIR, exist_ok=True)
    if variant == _VARIANT_DEFAULT and _cache_is_current():
        return pkg_path
    # 进程内单飞：重活不持 _build_lock，等待者醒来后先复核缓存，命中就复用结果。
    while True:
        with _build_sf_cond:
            if variant not in _build_sf_active:
                _build_sf_active.add(variant)
                claimed = True
            else:
                claimed = False
                _build_sf_cond.wait(timeout=1.0)
        if claimed:
            break
        if variant == _VARIANT_DEFAULT and _cache_is_current():
            return pkg_path
    try:
        if variant == _VARIANT_DEFAULT and _cache_is_current():
            return pkg_path
        return _build_package_locked(
            validate_manifest=validate_manifest, platform=platform)
    finally:
        with _build_sf_cond:
            _build_sf_active.discard(variant)
            _build_sf_cond.notify_all()


def _build_package_locked(*, validate_manifest: bool = True, platform: str | None = None) -> str:
    variant = normalize_variant(platform)
    bundles_py = _bundles_pythons(variant)
    pkg_path, version_path = _variant_artifact(variant)
    if validate_manifest and MANIFEST is _DEFAULT_MANIFEST:
        assert_worker_import_coverage()
        assert_worker_api_import_closure()
        assert_worker_manifest_import_closure()
    os.makedirs(CACHE_DIR, exist_ok=True)
    if variant == _VARIANT_DEFAULT and _cache_is_current():
        return pkg_path
    import time as _time
    _t0 = _time.monotonic()

    # 构建开始时固定本次戳值：包内 VERSION 与 marker 必须写同一个 code_ver，
    # 不能在构建结束后重新采样当前文件系统（升级窗口期会写出旧包+新戳）。
    built_trigger = _rebuild_trigger_stamp()
    pythons = _find_pythons() if bundles_py else {}
    jq_bins = _find_jq_binaries()
    ver = _package_version_for(variant, force=True)
    code_ver = _compute_worker_code_version()
    built_stamp = f"{built_trigger}:{code_ver}"

    tmp = f"{pkg_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    members: list = []
    py_ver = ""
    if pythons:
        import re as _re
        _vers = []
        for py_root in pythons.values():
            _m = _re.search(r"(\d+\.\d+)", os.path.basename(os.path.normpath(py_root)) or "")
            if _m:
                _vers.append(tuple(int(x) for x in _m.group(1).split(".")))
        if _vers:
            py_ver = ".".join(str(x) for x in max(_vers))
    whl_dir = _ensure_wheels(py_ver)
    _ensure_grape_cli_wheel(whl_dir)
    whl_snap, _whl_missing = _snapshot_wheels(whl_dir, py_ver)
    _whl_lost_deps, _whl_unavailable_deps = _snapshot_dep_gaps(whl_snap, whl_dir, py_ver)
    if _whl_missing or _whl_lost_deps:
        shutil.rmtree(whl_snap, ignore_errors=True)
        _missing_all = sorted(set(_whl_missing) | set(_whl_lost_deps))
        raise RuntimeError(
            f"worker_package: wheel snapshot incomplete, missing "
            f"{len(_missing_all)}: {', '.join(_missing_all[:10])}")
    if _whl_unavailable_deps:
        log.error(
            f"worker_package: wheels cache incomplete, missing deps: "
            f"{_whl_unavailable_deps} (offline installs of these will fall back online)")
    if pythons:
        log.info(f"worker_package: bundling python per-arch: {sorted(pythons)}")
    elif bundles_py:
        log.warning("worker_package: no python to bundle (system python required on worker)")
    else:
        log.info(f"worker_package: {variant} variant bundles no python (host python + wheels)")
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            _seen: set[str] = set()

            def _add(arc: str, fp: str) -> None:
                if arc in _seen:
                    return
                _seen.add(arc)
                tar.add(fp, arcname=f"grape-worker/{arc}", filter=_tar_filter)
                with open(fp, "rb") as fh:
                    members.append((f"grape-worker/{arc}", fh.read()))

            for item in MANIFEST:
                path = os.path.join(ROOT, item)
                if not os.path.exists(path):
                    continue
                if os.path.isdir(path):
                    for root, dirs, files in os.walk(path):
                        dirs[:] = [d for d in dirs if d not in _EXCLUDE_DIR_NAMES]
                        for f in sorted(files):
                            fp = os.path.join(root, f)
                            if f.endswith(".pyc") or _is_runtime_state_file(root, f):
                                continue
                            arc = os.path.relpath(fp, ROOT).replace(os.sep, "/")
                            _add(arc, fp)
                else:
                    arc = item.replace(os.sep, "/")
                    _add(arc, path)
            for _arc, _fp in require_legacy_entry_members():
                _add(_arc, _fp)
            vdata = code_ver.encode("utf-8")
            info = tarfile.TarInfo("grape-worker/VERSION")
            info.size = len(vdata)
            tar.addfile(info, io.BytesIO(vdata))
            if os.path.isdir(whl_snap):
                for f in sorted(os.listdir(whl_snap)):
                    if not f.endswith(".whl"):
                        continue
                    fp = os.path.join(whl_snap, f)
                    try:
                        tar.add(fp, arcname=f"grape-worker/wheels/{f}", filter=_tar_filter)
                        with open(fp, "rb") as fh:
                            members.append((f"grape-worker/wheels/{f}", fh.read()))
                    except Exception as e:
                        log.warning(f"worker_package: add wheel {f} failed: {e}")
            for arch in sorted(pythons):
                py_root = pythons[arch]
                for r in _python_subset_entries(py_root):
                    fp = os.path.join(py_root, r)
                    arc = f"grape-worker/python-{arch}/{r}"
                    try:
                        tar.add(fp, arcname=arc, filter=_tar_filter)
                        if os.path.isfile(fp) and not os.path.islink(fp):
                            with open(fp, "rb") as fh:
                                members.append((arc, fh.read()))
                    except Exception as e:
                        log.warning(f"worker_package: add python {arch}/{r} failed: {e}")
            # 静态 jq（按架构分目录 jq-<arch>/jq）：包管理器镜像不可达时的兜底，
            # install-worker.sh 的 _install_bundled_jq 按 TARGET_ARCH 取。
            for arch in sorted(jq_bins):
                fp = jq_bins[arch]
                arc = f"grape-worker/jq-{arch}/jq"
                try:
                    tar.add(fp, arcname=arc, filter=_tar_filter)
                    with open(fp, "rb") as fh:
                        members.append((arc, fh.read()))
                except Exception as e:
                    log.warning(f"worker_package: add jq {arch} failed: {e}")
            _write_sha256sums(tar, members)
        if validate_manifest and MANIFEST is _DEFAULT_MANIFEST:
            _verify_hook_dep_closure(tmp)
        # 读旧包 VERSION 是重 IO，放在提交锁之外；锁内只做核对 + 原子替换。
        pre_token = _pkg_file_token(pkg_path)
        pre_stamp = _cached_pkg_code_version(pkg_path) if os.path.isfile(pkg_path) else ""
        with _build_lock, _crossproc_lock():
            _cleanup_stale_tmp(pkg_path)
            if (variant == _VARIANT_DEFAULT
                    and _pkg_file_token(pkg_path) == pre_token
                    and _cache_usable_cheap(ver, code_ver, pre_stamp, pre_token)):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                _write_stamp_marker(
                    marker_path=_stamp_marker_path(variant), value=built_stamp)
                return pkg_path
            os.replace(tmp, pkg_path)
            with open(version_path, "w", encoding="utf-8") as f:
                f.write(ver)
            _write_stamp_marker(
                marker_path=_stamp_marker_path(variant), value=built_stamp)
        return pkg_path
    except BaseException as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        log.error(
            f"worker_package: build failed after {_time.monotonic() - _t0:.1f}s: "
            f"pkg={_cached_pkg_code_version() or 'none'} "
            f"code={_compute_worker_code_version()} err={e}")
        raise
    finally:
        shutil.rmtree(whl_snap, ignore_errors=True)
