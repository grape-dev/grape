"""Worker 安装包构建（见 worker-server-delivery-design.md）。

服务端按 manifest 将 worker 运行闭包代码打包为 tar.gz，首次请求动态打包、
写入临时文件缓存，代码变更后失效重建。产物由 GET /api/runtime/install/package
（rta_ 鉴权）下发。
"""
import contextlib, errno, hashlib, io, os, re, shutil, subprocess, sys, tarfile, threading

try:
    import fcntl  # 跨进程构建锁（Windows 无 fcntl → 退化为进程内锁）
except Exception:  # noqa: BLE001
    fcntl = None

from src.kernel.config import log
# Issue #2695（#2695 移植）：部署门常量复用 kernel.cli_version 单一事实源
#（worker_package/安装脚本/启动核对三方共用同一对象，禁止各自硬编码）。
from src.kernel.cli_version import GRAPE_CLI_MIN_VERSION, parse_version, version_below  # noqa: F401  re-export for packager/tests
# pre-push 分支守卫依赖清单单源（branch_guard 同源 re-export）；构建期覆盖校验与
# import 冒烟取同一常量，避免打包清单与守卫自检漂移。
from src.kernel.hook_deps import HOOK_DEP_MODULES

ROOT = os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
CACHE_DIR = os.path.join(ROOT, "data", "cache", "worker-package")
PKG_PATH = os.path.join(CACHE_DIR, "grape-worker.tar.gz")
VERSION_PATH = os.path.join(CACHE_DIR, "VERSION")
WHEELS_DIR = os.path.join(CACHE_DIR, "wheels")
PYPROJECT_PATH = os.path.join(ROOT, "pyproject.toml")
PIP_INDEX = os.environ.get("PIP_INDEX_URL", "https://pypi.tuna.tsinghua.edu.cn/simple")
# grape CLI 独立项目：打包成 wheel 随 workers 离线安装（issue-45-worker-offline-grape-cli-design.md）
GRAPE_CLI_REPO = os.environ.get("GRAPE_CLI_REPO", "https://gitcode.com/grape-dev/grape-cli.git")
# 打包进安装包的 Python 解释器来源：uv 的 standalone 构建（python-build-standalone，
# 免编译、自包含）。worker 端 install-worker.sh 在系统无 Python>=3.10 时用包内解释器建 venv。
UV_PYTHON_DIR = os.path.expanduser(os.environ.get("UV_PYTHON_DIR", "~/.local/share/uv/python"))

# legacy 入口 shim：随包下发，源码不进仓库 src/ 树。
# 存量设备的 start-worker.sh / systemd unit / 第三方 wrapper 是旧版 install-worker.sh
# 生成的，命令行里仍固化 `-m src.runtime.agent`（沙箱为 `-m src.runtime.cloud_worker`）。
# #699 删掉 src/runtime/ 之后，这类设备「换了代码但没重跑安装脚本」一启动就
# ModuleNotFoundError，现象是设备接入不上（AI devspace 一直等设备）。
# 仓库树里不能恢复 src/runtime：tests/arch/test_domain_boundaries.py 要求它 import 失败，
# test_issue_2010_src_top_level_layout.py 禁止 MANIFEST 出现 legacy 顶层路径。
# 因此 shim 源码放 packaging/legacy-entry-src/，打包时映射成包内 src/runtime/*，
# 只在设备侧生效；文件变化也进版本指纹，改 shim 会让设备重新拉包。
LEGACY_ENTRY_SRC = os.path.join(ROOT, "packaging", "legacy-entry-src")
LEGACY_ENTRY_FILES = (
    "runtime/__init__.py",
    "runtime/agent.py",
    "runtime/cloud_worker.py",
)


def legacy_entry_members() -> list[tuple[str, str]]:
    """(包内相对路径, 磁盘绝对路径)：legacy 入口 shim 的注入清单。"""
    out: list[tuple[str, str]] = []
    for rel in LEGACY_ENTRY_FILES:
        fp = os.path.join(LEGACY_ENTRY_SRC, rel)
        if os.path.isfile(fp):
            out.append((f"src/{rel}", fp))
    return out


def require_legacy_entry_members() -> list[tuple[str, str]]:
    """取注入清单，缺文件直接抛错（fail-closed）。

    静默打出一个不含 src/runtime/* 的包，等于把「没重跑安装脚本的老设备」判死，
    而且现象要等到设备换代码时才出现。部署目录漏拷 packaging/ 是真实风险
    （本仓 clone 曾用 sparse-checkout 只勾 configs/deploy/docs/scripts/src/tests，
    packaging/ 不在里面），所以宁可打包失败。
    """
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

# worker 运行闭包清单（整目录粒度，含运行时懒加载模块）。
# 依据：src.domains.runtime.engine.agent 的 import 闭包（含 repogit/cleanup 等运行时 import）。
# src/api/ 只列 worker 实际引用的模块：time_utils/event_store/event_archive/
# session_store/knowledge/routing（顶层或懒加载）。曾因漏列 time_utils 导致
# worker 包缺文件启动即崩（ModuleNotFoundError，2026-08-17）；勿整目录引入
# main.py/run.py 等服务端专用文件（test_build_package_contents 守卫）。
MANIFEST = [
    "src/__init__.py",
    # Issue #699: canonical layers only. Legacy top-level shim dirs
    # (src/runtime, src/agent, ...) were removed once every importer migrated;
    # worker entrypoint is python -m src.domains.runtime.engine.agent.
    # Issue #2292（同 #2147）: pre-push branch guard imports lock from the canonical
    # ``src.kernel.lock`` (covered by this entry). 顶层 ``src/lock.py`` 是
    # ``src/__init__.py`` 一跳别名，不是文件；MANIFEST 不要再加 "src/lock.py"
    # （加了会在全新 checkout 上打空/报错），旧导入方由别名解析满足。
    "src/kernel/",
    # 历史导入路径 src.domains.runtime.routes.runtime 已彻底移除（所有导入已迁到 src.domains.runtime.engine.*），
    # 兼容包若再出现会违反 tests/arch 的 legacy-shim 规则，勿再加入 MANIFEST。
    "src/domains/",
    # Issue #2010: 原顶层模块的 canonical 实现都在 src/kernel/（旧路径
    # src.config 等由 src/__init__.py 的别名一跳解析到该目录），故 "src/kernel/"
    # 这一条即覆盖全部 19 个历史路径；首轮引入的中间子包目录条目已移除。
    "src/domains/mgmt/user/__init__.py",
    "src/domains/mgmt/user/db.py",
    "src/domains/mgmt/auth/",
    "src/api/__init__.py",
    "src/api/routing.py",
    "src/kernel/time_utils.py",
    "src/domains/runtime/event_store.py",
    # Issue #2050：流水线常量单源；随包下发的 domains/runtime/routes/webhook.py 顶层导入。
    "src/api/pipeline_constants.py",
    # Issue #4887：webhook._duplicate_a2a_original_refs 运行期 import
    # src.domains.runtime.pipeline_status（A2A 去重回查 original refs）；漏列时 worker/事件进程
    # 报 No module named 'src.domains.runtime.pipeline_status'，A2A 直接失败且无归因。
    "src/domains/runtime/pipeline_status.py",
    # event_archive 已于 weekly-05 停写 event.json（数据由 events 表承载）；worker 端无需该模块。
    # 服务端 read 兼容（历史存档回退）保留在服务端代码库，不进 worker 包。
    "src/api/session_store.py",
    "src/domains/mgmt/knowledge.py",
    "src/api/merge_gate.py",  # Issue #752: worktree_guard 依赖（冲突标记扫描）
    # Issue #4484（承 #4218）：pre-push branch_guard 在钩子进程内的端口自愈
    # ``_ensure_guard_ports_bound()`` 惰性 ``from src.api import contracts_wiring``
    # 并调 ``ensure_bound()`` 绑定 pipeline 端口。漏列时 worker 端守卫恒
    # cannot-verify → 默认 fail-closed 阻断所有 ``grape git push``。
    # 单文件随包（其域实现目标均由 "src/domains/" 条目覆盖），勿改整目录引入。
    "src/api/contracts_wiring.py",
    # worker 侧 otel 实现在 src/domains/insight/observability/，已由 "src/domains/" 覆盖
    "src/domains/runtime/agents/",
    "src/domains/runtime/engine/",
    # S112/D84：engine/service.py 与 api/session_store.py 顶层 import
    # src.domains.runtime.vcs；缺该目录存量 worker 升级后启动即 ModuleNotFoundError。
    "src/domains/runtime/vcs/",
    # Issue #4526（A③）：安装期失败文案引用的部署规范必须在设备侧可读。此前只存在于
    # 仓库里（MANIFEST 不含 docs/），设备 ls 不到 → 文案指向一份不存在的文档。
    # 单文件随包携带（绝不整目录引入，防配置/凭据扩散）。
    "docs/deployment/model-gateway-alignment.md",
    # Issue #7690：Windows 无人值守自启的权限/限制/修复文档随包下发，安装提示的设备侧路径可读。
    "docs/deployment/windows-worker-autostart.md",

    # grape CLI 已拆为独立项目 grape-cli（gitcode.com/grape-dev/grape-cli），
    # 由 install-worker.sh 以 pip git 方式安装（2026-09-08 起不再随包内置）
    # Issue #699 Phase 0: requirements-worker.txt merged into pyproject.toml [worker] extra
    "pyproject.toml",
    # Issue #3632：**不把 configs/ 打进 worker 包**。曾评估"文件卡随包下发"作为
    # 第三条来源（文件卡是新平台纯配置接入的载体），但包内容门禁明确禁止
    # configs 出现在包里（防服务端配置/凭据随包扩散到每台机器），而
    # `GET /api/runtime/platform-cards` 契约通道已覆盖同一需求（worker 取卡
    # 不依赖文件系统），故不推翻该安全决定。文件卡仍由运维按需铺到部署目录。
    # Issue #666 (M4): 随包下发 codegraph 离线安装脚本（降级/离线环境的预装入口）
    "scripts/install-codegraph.sh",
    # Issue #5370：codearts 安装器 wrapper 的 KERNEL_DATA_DIR 幂等改写脚本。安装期由
    # install-worker.sh 调用、每次启动由 start-worker.sh / systemd ExecStartPre 调用
    # （单一实现）；漏列时设备侧只能告警跳过，codearts 重装后无自愈能力。
    "scripts/codearts_cli_data_provision.sh",
    "scripts/go_toolchain_probe.py",
]

#: 默认清单快照（Issue #4887）：``build_package`` 只在仍是这份默认清单时校验
#: 运行期导入覆盖；调用方/测试临时替换 ``MANIFEST`` 为最小清单时不误伤。
_DEFAULT_MANIFEST = MANIFEST

_build_lock = threading.Lock()


@contextlib.contextmanager
def _crossproc_lock():
    """跨进程构建互斥。

    mgmt/event/worker/insight 四个进程都会调 build_package()，进程内 threading.Lock
    挡不住跨进程：多个进程同时写同一个 `PKG_PATH + ".tmp"`，tar 的 gzip 流被交叉
    写入 → 生成的包截断（实测 `gzip: invalid compressed data--length error`，
    79MB 的包解不开），worker 下载后安装必失败。
    这里用 `PKG_PATH + ".lock"` 上的 flock 串行化；Windows 无 fcntl 时退化为无锁
    （平台主控只跑 Linux，Windows 端只做安装，不会构建包）。
    """
    if fcntl is None:
        yield
        return
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        _fd = os.open(PKG_PATH + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    except Exception as e:  # noqa: BLE001
        log.warning(f"worker_package: cross-process lock unavailable: {e}")
        yield
        return
    try:
        fcntl.flock(_fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(_fd, fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        os.close(_fd)


def _snapshot_wheels(whl_dir: str, py_version: str = "") -> tuple[str, list[str]]:
    """把当前 ``whl_dir`` 的 wheel 文件链接到本次构建私有快照目录。

    返回 ``(快照路径, 未能快照的 wheel 清单)``。调用方必须在清单非空时**放弃本次
    构建**：快照缺 wheel 后再把包原子替换进缓存，会让离线安装端 ``pip --no-index``
    才暴露缺依赖，而缺的正是本次要装的包（SHA256SUMS 只覆盖已写入成员，拦不住）。
    目录读取失败同样抛错（与 link/copy 失败同一 fail-closed 语义）：读不到不等于
    目录为空，否则会产出零 wheel 的快照并被当作完整包缓存。

    构建端整包 gzip 写在锁外，若直接读共享 ``WHEELS_DIR``，另一进程准备 wheels 时
    的替换会让 tar 读到半截 wheel。快照用硬链接固定此刻的 inode（``os.replace``
    只换目录项、不动旧 inode），tar 只读快照。

    准备阶段是**非破坏性原子写入**（staging 目录 → 逐文件 ``os.replace``；只回收同
    标签组内被更高版本取代的旧 wheel），故无需与准备互斥：快照任一时刻看到的文件
    都完整。但并发回收会让本次列到的旧目录项在 link 前 ENOENT——此时把同组当前最高
    版本补链进快照（``_snapshot_superseding_wheel``），依赖 wheel 与 grape-cli 一律
    如此；补不到才记缺失。硬链接跨盘失败时退化为复制。

    ``py_version`` 非空时，列到却在 link/copy 前消失、且本构建目标版本用不上的
    wheel（``py_version`` 不兼容）视为并发回收，跳过不计缺失；目标版本需要却消失
    且无法补链替代版本的 wheel 仍记缺失并 fail-closed。
    """
    snap = f"{whl_dir}.snap.{os.getpid()}.{threading.get_ident()}"
    os.makedirs(snap, exist_ok=True)
    try:
        names = os.listdir(whl_dir)
    except OSError as e:
        # 读不到目录与「目录里没有 wheel」不是一回事：把它当空集合会让快照静默产出
        # 零 wheel，缺成员的包仍被原子替换进缓存（离线端 pip --no-index 才暴露）。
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
            # 目录项在 listdir 后被并发 promote 回收（ENOENT）：跨版本旧 wheel 或已
            # 被同标签更高版本取代，属预期回收，跳过；否则是本构建目标版本需要的真
            # 缺口，记为缺失并 fail-closed。
            if link_err.errno == errno.ENOENT and copy_err.errno == errno.ENOENT:
                if not _wheel_supports_python(f, py_version):
                    continue
                # 已被同标签更高版本取代：把当前最高版本补链进快照，而不是跳过。
                # 跳过后快照没有该 wheel，而完备性只按「目录里已无同名文件」判不缺失，
                # 缺依赖或 grape-cli 的包仍会原子替换进缓存。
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
    """wheel 文件名 → ``(dist 基名, python 标签, abi 标签, 平台标签)``；结构不符返回 None。"""
    parts = whl_name[:-4].split("-")
    if len(parts) < 5:
        return None
    return (parts[0].lower(), parts[-3].lower(), parts[-2].lower(), parts[-1].lower())


def _tag_group_wheels(whl_dir: str, key) -> list[str] | None:
    """同 (dist, python, abi, 平台) 标签组的 wheel 目录项；列目录失败返回 None。"""
    try:
        names = os.listdir(whl_dir)
    except OSError:
        return None
    return [f for f in names if f.endswith(".whl") and _wheel_tag_key(f) == key]


def _highest_versioned(names: list[str], start_name: str,
                       start_ver) -> tuple[str, tuple[int, ...] | None]:
    """从 ``start_name``/``start_ver`` 起，取 ``names`` 中同组最高版本的目录项。"""
    name, ver = start_name, start_ver
    for other in names:
        over = _wheel_version(other)
        if over is not None and (ver is None or over > ver):
            name, ver = other, over
    return name, ver


def _wheel_superseded(whl_dir: str, whl_name: str) -> bool:
    """``whl_name`` 是否已被同 (py, abi, 平台) 标签下更高版本的 wheel 取代。

    并发 promote 回收旧版本后，快照列到再 ``link`` 的目录项会 ENOENT；只有存在更高
    版本替代时才视为预期回收，否则仍是本构建目标版本需要的真缺口。
    """
    key = _wheel_tag_key(whl_name)
    ver = _wheel_version(whl_name)
    if key is None or ver is None:
        return False
    names = _tag_group_wheels(whl_dir, key)
    if not names:
        return False
    _, highest = _highest_versioned(names, whl_name, ver)
    return highest is not None and highest > ver


#: ``_snapshot_superseding_wheel`` 的「重新列目录补链同标签最高版本」重试上限。
# 五源（数值登记）：
#   Spec=并发 promote 后旧目录项可能已被回收，补链需吸收「目标又被更高版本取代」的
#        二次窗口，且必须封顶避免活锁把构建挂死；
#   推导=该二次窗口短暂，留 3 次「重列目录 → 补链」循环收敛；
#   默认=3（纯常量，无 env 覆盖）；
#   覆盖=无（改此值需同步本注释与上一条推导）；
#   实测=<undecided: 并发回收窗口实测冲突率>。
_SNAPSHOT_BACKFILL_MAX_ATTEMPTS = 3


def _snapshot_superseding_wheel(whl_dir: str, snap_dir: str, whl_name: str,
                                attempts: int = _SNAPSHOT_BACKFILL_MAX_ATTEMPTS) -> bool:
    """把同标签组当前最高版本的 wheel 补链进快照，替代被并发回收的 ``whl_name``。

    并发 promote 先 ``os.replace`` 新版本再删旧版本，故旧目录项 ENOENT 时同组更高
    版本已在目录里；补链它，快照才保留一个本可用的 wheel（依赖或 grape-cli）。重列
    目录可吸收「补链目标又被更新版本取代」的二次窗口，次数封顶避免活锁。返回是否
    补链成功；找不到同组 wheel 或写不进快照时返回 False，交由调用方记缺失。
    """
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
    """回收同一 ``(dist, py, abi, 平台)`` 组内被更高版本取代的旧 wheel。

    同组只保留最高版本（同版本不同 build tag 的并存）：依赖每升级一次不再永久多留
    一份同名旧版本（×平台），包体积只增不减的问题由此收敛。只删严格低版本的目录项，
    并发构建的快照已用硬链接固定 inode 不受影响；快照若在 link 前看到被回收的旧目录
    项，会补链同组当前最高版本（``_snapshot_superseding_wheel``）。

    不同 Python/ABI/平台标签属不同组，永不互相删除：另一目标版本的构建可能正在用
    它们（跨版本并发窗口）。目标版本的完备性由 ``_missing_dep_wheels`` 按版本/标签
    校验，旧系列 wheel 不会冒充覆盖。
    """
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
    """把 staging 目录里已下好的 wheel 逐文件原子写入 ``dest_dir``。

    只做 ``os.replace``（同盘原子重命名），同名覆盖即可自愈陈旧内容；随后
    ``_recycle_superseded_wheels`` 回收同组被更高版本取代的旧 wheel。``py_version``
    仅为签名兼容保留，不再按它跨版本删除：并发构建的目标版本各不相同，删除对方
    兼容的 wheel 会让其快照静默缺 wheel（C-2）；完备性由快照的版本校验把关。
    """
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
    """进程是否仍存活（用于避免误删并发构建中的临时包）。"""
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
    """删除**已退出进程**遗留的临时包、wheels 快照与下载 staging 目录。

    构建异常（wheels 下载失败/磁盘满/进程被杀）可能在缓存目录留下临时文件。进程被
    强杀时 staging 目录（``.stage.`` / ``.grape-stage.``）同样会残留，故一并回收。
    构建重活已移到跨进程锁之外，同一进程的多个线程会并行写各自的
    `tmp.<pid>.<thread>`；因此这里按文件名里的**首段 pid** 判存活，存活进程（含
    本进程其它线程）正在写的临时包一律不删——否则会截断并发构建（与 79MB 坏包
    事故同一失效面）。
    """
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
    """归档路径是否属于运行期状态（与指纹侧同一口径，M2：避免"指纹排除但仍下发"）。"""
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
    """执行 git（强制 Jason7602 身份替代：grape-cli 为私有仓库，该身份可读）"""
    subprocess.run(
        ["git", "-c", "url.https://Jason7602@gitcode.com/.insteadOf=https://gitcode.com/"] + args,
        check=True, capture_output=True, text=True, timeout=300,
    )


# Issue #455: 拉取网络抖动——git clone/pull 偶发 HTTP/2 / 连接超时，
# 网络类错误有限次退避重试（4xx 快速失败，不放大上游压力）。
_GIT_NETWORK_ERR_RE = re.compile(
    r"(could not resolve|connection (timed out|refused|reset by peer)|failed to connect|"
    r"http/2|rpc failed|the remote end hung up|early eof|operation timed out|"
    r"unable to access|network is unreachable|ssl connect|timed out|could not read from remote repository)", re.IGNORECASE)
_GIT_AUTH_ERR_RE = re.compile(r"returned error: (401|403|404)")


def _git_retry(args: list[str], retries: int = 3, base_delay: float = 1.0) -> None:
    """git 网络类错误有限次退避重试（默认 3 次：1s/2s/4s）。"""
    import time as _time
    delay = base_delay
    for attempt in range(retries):
        try:
            _git(args)
            return
        except subprocess.CalledProcessError as e:
            err = ((e.stderr or "") + "\n" + (e.stdout or ""))
            if _GIT_AUTH_ERR_RE.search(err) or not _GIT_NETWORK_ERR_RE.search(err):
                raise  # 4xx 权限/资源类或非网络类：快速失败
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


def _wheel_version(filename: str) -> tuple:
    """从 `grape-0.1.5-py3-none-any.whl` / `grape_cli-0.3.4-...` 取版本元组；解析失败返回 ()。"""
    parts = filename.split("-")
    return parse_version(parts[1]) if len(parts) >= 2 else ()


def _below_floor_grape_wheels(whl_dir: str) -> list[str]:
    return [f for f in _grape_wheel_files(whl_dir)
            if version_below(_wheel_version(f), GRAPE_CLI_MIN_VERSION)]


def _ensure_grape_cli_wheel(whl_dir: str) -> str:
    """准备 grape-cli wheel（见 ``_ensure_grape_cli_wheel_impl``；非破坏性原子写入）。"""
    return _ensure_grape_cli_wheel_impl(whl_dir)


def _ensure_grape_cli_wheel_impl(whl_dir: str) -> str:
    """把 grape-cli 构建成 wheel 放入 wheels/（离线随包安装）。

    - wheels/ 已含 grape 轮子**全部 >= 部署门** **且** `.grape-cli-built` 标记存在 → 跳过
      （标记证明该 wheel 是本进程构建的当前快照）；
    - 否则懒拉 grape-cli 源码（浅克隆到 CACHE_DIR），`pip wheel` 产出到本次调用
      私有的 staging 目录，再逐文件 ``os.replace`` 到 wheels/。**不删除**其它构建
      正在读/快照的旧 grape wheel：同名覆盖即可自愈（#896 的同名陈旧 wheel 被新
      内容替换；旧版本由 ``_recycle_superseded_wheels`` 同标签回收，快照侧对回收
      后的 ENOENT 补链同组当前最高版本，不会丢 grape-cli wheel）；重建前另删低于
      部署门的轮子（Issue #7034：旧轮子不得随包下发）；
    - 失败仅告警：安装侧回退在线（现状兜底，不影响包构建）。
    """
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
                pass  # 更新失败用已有缓存
        # 先构建到私有 staging，再原子写入 wheels/（见函数 docstring）。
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
        # Issue #7034：低于部署门的轮子不得随包下发（懒构建结果同样要过门）。
        # 删除失败仅告警不中断；非破坏性写入下的兜底清理只针对低于门的旧轮子，
        # 同名新内容已由 ``_promote_wheels`` 原子覆盖，其余版本由回收链处理。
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


# 运行期状态（不参与指纹）：数据目录、日志/数据库/进程文件、运行时 json 状态。
# 事故背景（2026-11-12，Windows worker 每隔一小时自动升级并失联）：
#   指纹覆盖 src/domains/ 全树，主控运行期在 src/domains/runtime/data/ 下生成状态文件
#   （如 im_dingtalk_card_mode），各主控生成时机不同 → 双主 worker_code_version() 不同
#   → 心跳 latest_version 与 tar 包 VERSION 永久不一致 → worker 无限升级/重试。
_EXCLUDE_DIR_NAMES = {"__pycache__", "data", "logs", "log", "cache", "tmp", "run"}
_EXCLUDE_FILE_SUFFIXES = (
    ".pyc", ".pyo", ".pyd", ".log", ".db", ".db-wal", ".db-shm",
    ".sqlite", ".sqlite3", ".pid", ".sock", ".lock", ".tmp",
)
# 运行时状态类 json（如 *_state.json / state-*.json / card_mode.json），配置模板不受影响
_EXCLUDE_JSON_RE = re.compile(r"(^|[._-])(state|runtime_state|mode|status)([._-]|$)", re.IGNORECASE)

# 原位改树留下的备份/补丁残留（如 service.py.bak-20261201163139 / x.orig / y.py.rej / z~）。
# 它们不是 git 跟踪内容，却落在 MANIFEST 目录里：双主各自留不同备份 → 清单指纹分叉 →
# /install/latest 回一份版本、下载的包里 VERSION 是另一份，安装/升级必报
# "expected VERSION=... but got ..."（2026-12-01 Windows 安装事故）。故指纹与打包统一排除。
_BACKUP_ARTIFACT_RE = re.compile(r"(\.bak|\.orig|\.rej)([.-]|$)", re.IGNORECASE)


def _is_backup_artifact(name: str) -> bool:
    """是否为编辑器/补丁工具的备份残留（不进代码指纹、不进 worker 包）。"""
    n = (name or "").strip()
    if not n:
        return False
    if n.endswith("~"):
        return True
    return bool(_BACKUP_ARTIFACT_RE.search(n))


def _is_runtime_state_file(path: str, name: str) -> bool:
    """判断是否为运行期状态文件（不进代码指纹、不进 worker 包）。

    目录判定只看**仓库内相对路径**：状态文件（如 im_dingtalk_card_mode）往往没有后缀，
    只能靠父目录 data/ 识别（QA #1323 I2 指出的前瞻风险）。
    """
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
    """指纹侧 legacy 入口 shim 清单，取「包内实际落盘」的文件。

    Issue #4925：构建态 shim 源在 ``packaging/legacy-entry-src``（MANIFEST 不含
    packaging/，包内 src/runtime/* 仅构建期注入），安装态则只有解压出的
    ``src/runtime/*``；两者若各按自己的树取源，会算出不同指纹（安装态计 0 条），
    导致全新安装恒报 VERSION 不一致。判据以「构建态 shim 源是否存在」优先：
      - 构建态（有 packaging/legacy-entry-src，``legacy_entry_members()`` 非空）：
        一律取该源文件，其归档路径为 ``src/runtime/*``；即使构建树残留旧
        ``src/runtime``（内容可能与源不同）也不采信，避免指纹源与构建期注入源分叉。
      - 安装态（无 packaging/，``legacy_entry_members()`` 为空）：枚举包内解压出的
        ``src/runtime/*``，与构建态同归档路径、同内容，故同源同值。
    """
    build_members = legacy_entry_members()
    if build_members:
        return sorted(build_members)
    installed = os.path.join(ROOT, "src", "runtime")
    out: list[tuple[str, str]] = []
    if os.path.isdir(installed):
        for root, dirs, files in os.walk(installed):
            dirs[:] = sorted(d for d in dirs if d not in _EXCLUDE_DIR_NAMES)
            for f in sorted(files):
                if _is_runtime_state_file(root, f):
                    continue
                fp = os.path.join(root, f)
                arc = os.path.relpath(fp, ROOT).replace(os.sep, "/")
                out.append((arc, fp))
    return sorted(out)


def _manifest_version() -> str:
    """按 manifest 各文件内容 sha256 计算指纹（代码变更即变化，git 无关，多 master 一致）。

    只对**代码/模板**取指纹：运行期生成的数据目录（data/）、日志/数据库/进程文件、
    运行时状态 json 一律排除——它们随运行时行为漂移，会让双主版本口径不一致
    （见 _EXCLUDE_DIR_NAMES 上方事故背景）。
    """
    h = hashlib.sha256()
    for item in MANIFEST:
        path = os.path.join(ROOT, item)
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                # Issue #4925：固定遍历序，否则目录物理创建序进入 hash 输入，
                # 同内容跨机/重建 checkout 指纹不可复现。
                dirs[:] = sorted(d for d in dirs if d not in _EXCLUDE_DIR_NAMES)
                for f in sorted(files):
                    if _is_runtime_state_file(root, f):
                        continue
                    fp = os.path.join(root, f)
                    # Issue #2923：指纹只取**相对归档路径**，不含安装绝对路径——
                    # 构建期 ROOT 与安装期 $INSTALL_DIR 不同，绝对路径会让同内容
                    # 指纹不同，导致每次安装都误报 "package may be stale"。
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
    # legacy 入口 shim 也在包内，改了它必须让版本号变（否则设备不会重新拉包）。
    # Issue #4925：哈希源取包内实际落盘的 src/runtime/*（构建态回退源目录，同归档路径）。
    for arc, fp in _legacy_fingerprint_members():
        h.update(arc.encode("utf-8"))
        try:
            with open(fp, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).hexdigest().encode("utf-8"))
        except Exception:
            h.update(b"unreadable")
    return h.hexdigest()[:16]


def _requirements_hash() -> str:
    """pyproject.toml + wheel 下载需求文本指纹（任一变更即重新下载 wheels）。"""
    h = hashlib.sha256()
    try:
        if os.path.isfile(PYPROJECT_PATH):
            h.update(open(PYPROJECT_PATH, "rb").read())
    except Exception:
        pass
    h.update("\n".join(_wheel_download_requirements()).encode("utf-8"))
    return h.hexdigest()[:16]


# 打包进包的 Python 精简子集：bin/python3.12 + lib/python3.12(stdlib) + libpython*.so。
# 剔除 include(编译扩展用)/share(文档)/tcl/tk/itcl/thread(GUI 与调试，worker 不需要)，
# 每项约省 10MB+。
def _python_subset_entries(py_root: str) -> list[str]:
    """返回要打包的 python 目录内相对路径清单（保留 symlink）。"""
    out: list[str] = []
    for base, dirs, files in os.walk(py_root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = os.path.relpath(base, py_root)
        if rel == ".":
            # 只保留 bin/ 与 lib/（lib 下再收 libpython*.so* + python3.X stdlib）
            dirs[:] = [d for d in dirs if d in ("bin", "lib")]
            files[:] = []
            continue
        parts = rel.split(os.sep)
        if parts[0] == "bin":
            # bin 只留 python 可执行（含 python/python3/python3.X 软链）
            files = [f for f in files if f.startswith("python")]
        elif parts[0] == "lib":
            if len(parts) == 1:
                # lib 根：只留 libpython*.so*，去掉 tcl/tk/pkgconfig
                files = [f for f in files if f.startswith("libpython")]
                # 保留实际存在的 python3.X stdlib 目录（3.10/3.11/3.12…，不写死版本）
                dirs[:] = [d for d in dirs
                           if d.startswith("python3.") and d[len("python3."):].isdigit()]
            else:
                # lib/python3.X 整目录保留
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
            # 只收文件或软链（跳过其他特殊文件）
            if os.path.isfile(fp) or os.path.islink(fp):
                out.append(r)
    return sorted(out)


# Issue #515: 支持打包的 Linux 架构（与 install-worker.sh uname -m 归一化一致）。
# 构建机为 aarch64 时，旧实现只会捆绑单架构解释器 → x86_64 目标机选中后
# `Exec format error` 提前退出、无法到达在线兜底。现按架构双目录捆绑：
# python-x86_64/ 与 python-aarch64/，install-worker.sh 按 uname -m 选对应目录。
PY_ARCH_ALIASES = {
    "x86_64": "x86_64", "amd64": "x86_64",
    "aarch64": "aarch64", "arm64": "aarch64",
}
_UV_INSTALL_REQUEST = "3.12"


def _py_ver_key(py_root: str) -> tuple:
    """从 standalone 目录名解析版本 key（cpython-<ver>-...），失败返回 0 元组。"""
    try:
        return tuple(int(x) for x in os.path.basename(py_root).split("-")[1].split("."))
    except Exception:
        return (0, 0, 0)


def _arch_label(parts: list[str]) -> str | None:
    """从 uv standalone 目录名分段识别架构标签（兼容两种命名），非支持架构返回 None。

    - 新式：cpython-3.12.8-x86_64-unknown-linux-gnu
    - 旧式：cpython-3.11.15-linux-aarch64-gnu
    """
    for p in parts:
        if p in PY_ARCH_ALIASES:
            return PY_ARCH_ALIASES[p]
    return None


def _scan_pythons() -> dict[str, str]:
    """扫描 UV_PYTHON_DIR 下可打包的 Linux standalone Python，返回 {arch_label: py_root}。

    每个架构取版本最高者；仅收 linux standalone（worker 安装目标是 linux），
    mac/win 平台由 wheels 矩阵与 ps1 覆盖，不入包。
    """
    found: dict[str, str] = {}
    # 版本钉定：wheels 按 _UV_INSTALL_REQUEST 的版本下载，捆绑解释器必须同版本，
    # 否则二进制轮子 ABI 对不上（生产 aarch64 曾因机器上多装了个 3.14 而串成 cp314）。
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
    # 钉定版本优先；某架构没有该版本时才保留「最高版本」的结果
    for _arch, _root in exact.items():
        if found.get(_arch) != _root:
            log.info(
                "worker_package: bundling %s python %s (pinned to %s, was %s)",
                _arch, _py_ver_key(_root), _UV_INSTALL_REQUEST, _py_ver_key(found[_arch]))
        found[_arch] = _root
    return found


def _uv_request_version() -> tuple[int, int] | None:
    """`_UV_INSTALL_REQUEST`（如 "3.12"）→ (3, 12)；解析失败返回 None。"""
    try:
        parts = str(_UV_INSTALL_REQUEST).split(".")
        return (int(parts[0]), int(parts[1]))
    except Exception:
        return None


def _find_pythons() -> dict[str, str]:
    """定位可打包的 Python 3.10+ standalone 构建（按架构），缺失架构现场用 uv 补齐。

    返回 {arch_label: py_root}；找不到任何 python 返回空 dict（包将依赖系统 Python）。
    uv 安装失败（请求串不被支持 / 网络不可达）仅告警（含 stderr 尾部）：保持单架构
    打包 + 安装端 --version 校验兜底，不阻断主流程。

    交叉架构安装用完整请求串 `cpython-3.12-linux-<arch>-gnu`（uv 官方 Python 请求
    格式 <impl>-<ver>-<os>-<arch>-<libc>）。`uv python install` 没有 --arch 参数
    （本机 uv 0.12.3 实测 `unexpected argument '--arch'` rc=2），完整请求串随
    uv 任意版本可用；实测 3.12 → 落盘 cpython-3.12.13-linux-x86_64-gnu。
    """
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
                # QA R2：非零退出不触发 except，必须显式检查并告警（附 stderr 尾部），
                # 否则补装静默失败、双架构悄悄退化为单架构无人知晓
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
    """python 目录内容指纹（相对路径+size+mtime），变更即触发包重建。"""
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
            h.update(str(int(st.st_mtime)).encode())  # 整秒——跨机器文件系统精度差异不影响指纹
    except Exception:
        pass
    return h.hexdigest()[:8]


def _pythons_fingerprint(pythons: dict[str, str]) -> str:
    """多架构 python 目录联合指纹（架构标签 + 单目录指纹），任一变化触发包重建。"""
    h = hashlib.sha256()
    for arch in sorted(pythons):
        h.update(arch.encode("utf-8"))
        h.update(_python_fingerprint(pythons[arch]).encode("utf-8"))
    return h.hexdigest()[:8]


# Issue #499: 随包预置多平台 wheels 矩阵——安装端 pip 按 wheel 平台标签自动精确匹配
# 本机平台（不匹配的 wheel 自动跳过），矩阵外平台（macOS 等）离线失败回退在线安装。
# 保留 aarch64（构建机原生平台，现有 arm worker 离线安装能力不回退）。
WHEEL_PLATFORMS = [
    ("manylinux2014_x86_64", "linux x86_64"),
    ("manylinux2014_aarch64", "linux aarch64"),
    ("win_amd64", "windows amd64"),
]


# Issue #699 Phase 0: requirements-worker.txt merged into pyproject.toml [worker] extra.
# pip download cannot parse extras from pyproject.toml directly, so we list the worker
# deps explicitly here. Keep in sync with pyproject.toml [project.optional-dependencies] worker.
# [沙箱迁移生效性修复 2026-11-10] 与 pyproject.toml [project.optional-dependencies] worker 同源
# （离线 wheels 打包范围）——补 cubesandbox/requests/cryptography，与 install-worker.sh 对齐。
# [2026-11-18 worker 离线安装事故] 缓存键曾只含 pyproject 内容指纹：升级窗口期旧进程用内存里的
# 旧 WORKER_DEPS 下载 wheels，却把磁盘上新 pyproject 的指纹写进 .req-hash marker →
# 重启后 marker 命中，缺 cubesandbox 的 wheels 被永久固化（线上 worker 实证：
# src 代码已含 cubesandbox 后端，wheels 仍是无 cubesandbox 的 30 个旧包）。
# 缓存键必须同时纳入 WORKER_DEPS 自身指纹 + 命中路径做依赖完备性校验，缺一个都重下。
# 2026-11-19：fastapi 进清单——worker 任务路径历史上会经 mgmt.user.db →
# runtime.public 触发 API 层导入，缺包时任务 `stream failed`。根因已改成
# TYPE_CHECKING（运行期不再需要），此处仍随包下发：多一层保险，且与
# pyproject [worker] extra 保持一致（parity 由测试守护）。
# Issue #2092：pymysql 进清单——src/kernel/mysql_compat.py 模块级 import 且随包下发；
# worker 任务路径另经 mgmt public 面连主控域库（platform_card/git write context/
# skill scope resolve），装包 worker 缺它 → 任务流 `stream failed: No module named
# 'pymysql'`（.17 沙箱 worker 实测 2026-12-01）。cryptography 亦为 MySQL 8
# caching_sha2_password 运行时所需（pymysql 未硬声明），已在清单内。
WORKER_DEPS = ["aiohttp>=3.9", "bcrypt>=4.0", "click>=8.0", "httpx>=0.24",
               "cubesandbox>=0.7", "requests>=2.31", "cryptography>=42",
               "fastapi>=0.110",
               # Issue #3874：worker 侧 engine_model 优先解析 pyyaml；声明后随
               # 平台矩阵（含 win_amd64）下载 wheels，Windows onboard 不缺依赖。
               "pyyaml>=6.0",
               # Issue #2092：见上方注释——mysql_compat 模块级 import + mgmt public 面任务路径。
               "pymysql>=1.1",
               # [devbox 上架 2026-12-02] src 已含 devbox 后端，wheels 缺 SDK 时
               # worker 侧模板扫描静默跳过（"platform 'devbox' SDK not installed,
               # skip template scan"），沙箱引擎永远注册不上——cubesandbox 进清单
               # 的同一理由（2026-11-18 事故的 devbox 复刻）。SDK 已在 PyPI；
               # pip 出口被 pypi.org Client Challenge 挡住的环境由
               # _GIT_WHEEL_SOURCES 的 git 源构建兜底。
               "devbox-sdk>=0.1",
               "DBUtils>=3.0",
               "prometheus_client>=0.20",
               # Issue #5329：QA 工位 make lint（F811 门禁）需要 ruff，随 worker venv 预置；
               # 版本带与 pyproject [dev]/[worker] 一致，基线受 ruff 规则版本影响。
               "ruff>=0.6,<0.18",
               # Issue #5417：QA 会话复用 worker venv 跑门禁（make lint 尾段 / make test），
               # pytest 及其 pytest.ini 直接依赖的两个插件（asyncio_mode / timeout）
               # 缺一即 ModuleNotFoundError，读数上与「PR 真失败」不可区分。
               "pytest>=7.4",
               "pytest-asyncio>=0.23",
               "pytest-timeout>=2.2",
               # Issue #5417：D85 把 SQLAlchemy 列为 worker 必需（ORM 导入链）。本清单与
               # requirements-worker.txt、pyproject [worker] 同步声明；缺它 QA 复跑
               # tests/runtime 即 ModuleNotFoundError。
               "sqlalchemy>=2.0"]

# git 源 wheel 的构建来源（部分出口 pip download 不可达；pip wheel 从 git 源构建）。
# 纯 Python 包（py3-none-any）全平台通用，不需要进 WHEEL_PLATFORMS 矩阵。
_GIT_WHEEL_SOURCES: dict[str, str] = {
    "devbox-sdk":
        "git+https://github.com/huaweicloud/devspace-devbox@dev#subdirectory=python-sdk",
}


def _dep_base_name(dep: str) -> str:
    """依赖声明 → wheel 文件名里的 dist 基名（去版本约束；PEP 503 归一 - 和 . → _）。"""
    base = re.split(r"[><=!~;\[ ]", dep, maxsplit=1)[0].strip().lower()
    return base.replace("-", "_").replace(".", "_")


_SPEC_RE = re.compile(r"(>=|<=|==|!=|~=|<|>)\s*([0-9][0-9A-Za-z.*+-]*)")


def _version_tuple(text: str) -> tuple[int, ...]:
    """把版本串解析成可比较的整数元组（逐段取前导数字，遇非数字段即止）。

    只服务于 ``WORKER_DEPS`` 的数值约束比对（如 ``>=42``、``<0.18``），不追求完整
    PEP 440 预发布/本地版本语义——依赖清单本身只用这些简单比较符。
    """
    out: list[int] = []
    for seg in re.split(r"[.\-+]", text):
        m = re.match(r"\d+", seg)
        if not m:
            break
        out.append(int(m.group()))
    return tuple(out)


def _wheel_version(whl_name: str) -> tuple[int, ...] | None:
    """wheel 文件名（``{dist}-{ver}-...whl``）解析出发布版本元组；解析不出返回 None。"""
    parts = whl_name[:-4].split("-")
    if len(parts) < 2:
        return None
    ver = _version_tuple(parts[1])
    return ver or None


def _wheel_satisfies_dep(whl_name: str, dep: str) -> bool:
    """wheel 的发布版本是否满足依赖声明 ``dep`` 的版本约束。

    ``_missing_dep_wheels`` 曾只比 dist 基名，依赖版本上调且新版本下载失败时，上一代
    同名 wheel 让缺口告警消失，包内留下旧依赖。这里按无版本约束（无比较符）/全部
    比较符逐一比对；解析不出版本或未知比较符时不误判缺口放大。
    """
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
    """wheel 的 python/abi 标签是否适配目标 CPython 版本。

    wheel 文件名形如 `{dist}-{ver}-{py}-{abi}-{plat}.whl`。目标版本为空（未知）时
    不校验，保持旧口径。``py3``/``py312`` 纯 Python 标签按「<= 目标版本」判定（声明的
    是运行所需的最低 Python）；``abi3`` 稳定 ABI 同理，故 ``cp37-abi3`` 能被
    ``cp312`` 使用，而 ``cp311-cp311`` 不能——只按 dist 基名或平台标签校验会把后者
    当成缺口已覆盖，旧版本 wheel 让缺口被下一次缓存命中固化。
    """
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
    """目录内 wheel 文件名（小写）；列目录失败返回 None（区别于空目录）。"""
    try:
        return [f.lower() for f in os.listdir(whl_dir) if f.endswith(".whl")]
    except Exception:
        return None


def _missing_dep_wheels_from_names(names: list[str] | None,
                                   py_version: str = "") -> list[str]:
    """按已列举的 wheel 文件名计算依赖缺口；``names is None`` 表示目录不可读。"""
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
    """校验 wheels 目录覆盖 WORKER_DEPS 每个顶层依赖在目标 Python 版本下有 wheel。

    覆盖三类静默缺口：
    - 升级窗口期旧进程污染的缓存（marker 键与下载集合失配）；
    - pip download 单次失败只告警不阻断（_pip_download_wheels 设计如此），
      依赖缺失无任何硬信号，离线安装端才发现（那时已晚）；
    - 同名依赖只留了**目标 Python 版本不兼容**的旧 wheel（cp311 之于 cp312），
      基名/平台标签都像覆盖了，离线端才会发现装不上；
    - 同名依赖只留了**不满足声明版本约束**的旧 wheel（如 ``pyyaml>=6.0`` 只剩
      5.x），依赖上调后下载失败时缺口告警消失，包内固化旧依赖。
    """
    return _missing_dep_wheels_from_names(_list_wheel_names(whl_dir), py_version)


def _wheel_supports_platform(whl_name: str, platform: str) -> bool:
    """wheel 文件名是否兼容指定平台标签（纯 Python wheel 视作全平台覆盖）。

    wheel 文件名形如 `{dist}-{ver}-{py}-{abi}-{plat}.whl`；plat 可能是多点压缩
    标签（`manylinux_2_17_x86_64.manylinux2014_x86_64`），逐段比对平台标签。
    """
    parts = whl_name[:-4].split("-")
    if len(parts) < 5:
        return False
    tags = parts[-1].split(".")
    return "any" in tags or platform in tags


def _missing_platform_wheels(whl_dir: str, py_version: str = "") -> list[str]:
    """按 WHEEL_PLATFORMS 矩阵校验每个依赖在目标 Python 版本下有该平台 wheel。

    基名存在 ≠ 平台可用：pyyaml 这类带 C 扩展的包，若目标 Python 版本没有
    win_amd64 wheel，`_missing_dep_wheels` 的基名校验会通过，Windows 离线装机却在
    `pip install --no-index` 时找不到可用 wheel（Issue #3874 审查建议）。
    纯 Python wheel（`*-none-any.whl`）视为覆盖全部平台。平台之外还要求 python/abi
    标签适配目标版本、版本满足依赖声明，避免旧版本同名 wheel 冒充覆盖。
    """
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
    """告警形式记录平台 wheel 缺口（缺失平台离线安装会回退在线）。"""
    gaps = _missing_platform_wheels(WHEELS_DIR, py_version)
    if gaps:
        log.warning(
            f"worker_package: bundled wheels lack platform coverage for {gaps}; "
            f"offline installs on those platforms will fall back online "
            f"(check PIP_INDEX={PIP_INDEX} has a compatible wheel for this Python version)")


def _wheel_download_requirements() -> list[str]:
    """Requirements for the offline wheel bundle (same set the installers consume)."""
    return list(WORKER_DEPS)


def _pip_download_wheels(dest: str, platform_args: list[str], py_version: str) -> int:
    """pip download 依赖 wheels 到 dest（可带跨平台 --platform 参数），返回退出码。

    失败仅告警不抛异常：单平台失败由安装端在线兜底（见 install-worker.sh/ps1）。
    """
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
    """出口撞反爬墙时不可达的依赖（_GIT_WHEEL_SOURCES）的 git 源 wheel 兜底构建。

    devbox-sdk 已在 PyPI（0.1.0，官方文档 python -m pip install devbox-sdk），
    但部分部署出口会撞 pypi.org 的 Client Challenge 反爬墙（12-02 本机实测：
    pip download 报 "no versions" 而 simple index 直连可拿 wheel 链接）——
    该依赖缺失时从 git 源构建兜底（py3-none-any 纯 Python，全平台通用，无需进
    WHEEL_PLATFORMS 矩阵）。已存在同名 wheel 则跳过（幂等）；git 也不可达时仅告警，
    缺口由 _missing_dep_wheels 完备性校验报出，不会静默。
    """
    for base, src in _GIT_WHEEL_SOURCES.items():
        names = [f.lower() for f in os.listdir(dest) if f.endswith(".whl")]
        if any(n.startswith(base.replace("-", "_") + "-") for n in names):
            continue  # 已有（缓存命中/上次成功），幂等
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
    """wheels 缓存键：py_version + 平台矩阵 + requirements 指纹 + WORKER_DEPS 指纹。

    WORKER_DEPS 指纹入键：键此前只含 pyproject 内容指纹，升级窗口期旧进程
    （内存里还是旧依赖清单）下载的 wheels 会带着新 pyproject 指纹的 marker
    骗过重启后的新进程，缺包缓存永久固化（2026-11-18 worker 离线事故，见
    WORKER_DEPS 上方注释）。依赖清单自身入键后，旧 marker 自然失效触发重下。
    """
    h = hashlib.sha256("|".join(sorted(WORKER_DEPS)).encode("utf-8")).hexdigest()[:16]
    # [:16] = 64bit 指纹宽度：沿用本模块指纹宽度约定（_python_fingerprint 等 [:8]）
    # 的一族，依赖清单属低频变更面取更宽值，非配置/限额数值。
    return f"{py_version}:{'|'.join(p for p, _ in WHEEL_PLATFORMS)}:{_requirements_hash()}:{h}"


def _ensure_wheels(py_version: str = "") -> str:
    """准备依赖 wheels（见 ``_ensure_wheels_impl``；非破坏性原子写入）。"""
    return _ensure_wheels_impl(py_version)


def _ensure_wheels_impl(py_version: str = "") -> str:
    """按平台矩阵下载 worker 依赖 wheels 到缓存目录（多平台预置），返回目录。

    - 按 WHEEL_PLATFORMS 矩阵为每个平台各下载一份 wheels（linux x86_64 /
      linux aarch64 / win_amd64），统一平铺混装于 WHEELS_DIR——纯 Python wheel
      天然去重，二进制 wheel 文件名带平台标签互不冲突；
    - 安装端 `pip install --no-index --find-links <wheels>` 按 wheel 平台标签
      自动精确匹配本机平台（不兼容 wheel 被跳过），实现常见平台首装离线；
    - py_version 指定目标 Python 版本（与包内 bundle python 匹配）；为空则按
      当前解释器（构建机）版本；
    - 矩阵外平台（macOS/其他架构）或 Python 版本不匹配时安装端回退在线。

    下载走本次调用私有的 staging 目录，再逐文件 ``os.replace`` 到 WHEELS_DIR
    （``_promote_wheels``），只回收同标签组内被更高版本取代的旧 ``.whl``。这样并发
    的准备/打包不会互相删掉对方刚拿到的 wheel：构建端任一时刻抓到的快照都是完整
    集合，不再可能随包下发缺 grape-cli 或依赖 wheel 的包。跨 Python 版本/ABI/平台
    的 wheel 保留给对应构建，目标版本的完备性由 ``_missing_dep_wheels`` 判定。
    """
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
        # 完备性校验（第二道防线）：marker 命中但依赖 wheel 缺失（旧进程污染 /
        # 下载静默失败 / 只剩跨版本旧 wheel）→ 缓存视为失效，走下方重下路径自愈
        _missing = _missing_dep_wheels(WHEELS_DIR, dl_py)
        if not _missing:
            # 平台覆盖第三道防线：基名齐全但目标平台无可用 wheel（如 pyyaml 缺
            # win_amd64）只告警不重下——重下拿不到同样结果，会每次全量重试。
            _log_platform_wheel_gaps(dl_py)
            return WHEELS_DIR
        log.warning(
            f"worker_package: wheels cache hit but missing dep wheels "
            f"{_missing}, redownloading (stale cache would break offline install)")
        cur = ""  # 使 marker 比对失效，落进重下逻辑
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
        # 非 PyPI 依赖（devbox-sdk）：git 源构建 wheel（py3-none-any，一次覆盖全平台）
        _build_local_wheel_git(stage)
        _promote_wheels(stage, WHEELS_DIR, dl_py)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    # 下载后完备性校验：缺失项硬告警（此前 pip download 失败完全静默，只在
    # 离线安装端爆雷）。缺失仍写 marker 防每次全量重试，但告警留痕可发现；
    # 跨版本旧 wheel 不再由 promote 删除（避免打断并发构建），目标版本缺 wheel 由
    # _missing_dep_wheels 的版本/标签校验判定，下次命中据此重下。
    _missing = _missing_dep_wheels(WHEELS_DIR, dl_py)
    if _missing:
        log.error(
            f"worker_package: wheels incomplete after download, missing deps: "
            f"{_missing} (offline installs of these will fall back online; "
            f"check PIP_INDEX={PIP_INDEX} reachability)")
    else:
        # 基名齐全后补一层平台/版本标签校验：pyyaml 等 C 扩展包缺 win_amd64 wheel 时
        # 基名校验通过、Windows 离线装机才暴露（Issue #3874 审查建议）。
        _log_platform_wheel_gaps(dl_py)
    with open(marker, "w", encoding="utf-8") as f:
        # heal 路径 cur 被置空仅为绕过短路；写 marker 一律写当前完整键——
        # 自愈成功后的下一次调用应命中短路，不再多一次全量重下（架构守护观察1）
        f.write(cur or _wheels_cache_key(py_version))
    return WHEELS_DIR


def _wheels_fingerprint() -> str:
    """wheels 目录内容指纹（文件名+size），纳入包版本使 wheels 变更触发重建。"""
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


#: 安装包按目标平台裁剪的变体（Issue #4428）。Linux 默认变体保持双架构 Python
#: 捆绑；Windows 变体剥离 python-<arch>/ 与由此产生的 symlink 成员（Windows 走
#: 宿主 Python + wheels，Linux ELF 解释器不可用）。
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
    """当前包版本：git commit/manifest 指纹 + wheels 指纹 + 内置 python 指纹。

    带 TTL 缓存：心跳高频调用（默认 15s 间隔），但版本变更频率远低于此，
    缓存 60s 可避免 95%+ 的重复 git 子进程 + manifest 扫描开销。
    仅默认 Linux 变体使用 TTL 缓存；变体按各自内容独立成串（Windows 无 python
    指纹，改由变体名区分，避免与 Linux 包互相命中缓存）。

    force=True 绕过 TTL 缓存强制重算：打包重建路径专用（QA R1）——
    _find_pythons() 可能刚补装了缺失架构，TTL 缓存窗口内会返回补装前的
    单架构指纹，导致包内容（双架构）与 VERSION 戳（单架构指纹）不一致。
    """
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
    # 只用无副作用的扫描（心跳热路径不触发 uv 安装；安装补齐仅在 build_package 重建路径）
    if _bundles_pythons(variant):
        py = _pythons_fingerprint(_scan_pythons())
        ver = f"{base}-w{_wheels_fingerprint()}-p{py}"
    else:
        ver = f"{base}-w{_wheels_fingerprint()}-{variant}"
    if variant == _VARIANT_DEFAULT:
        _cached_package_version = ver
        _cached_package_version_ts = _now
    return ver


# 缓存：worker 代码版本（仅 git commit，不含 wheels/python 指纹）
_cached_code_version = ""
_cached_code_version_ts = 0.0

def worker_code_version() -> str:
    """Worker 代码版本：仅 git commit hash（不含 wheels/python 指纹）。

    用于自动升级版本对比——只在代码变更时触发升级，
    wheels/python 变化不触发（避免无限升级循环）。

    带 TTL 缓存（60s），与 package_version 共享缓存周期。
    """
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
    """无 TTL 缓存、强制重算的代码版本（打包专用）。

    事故复盘（2026-10-15 / 2026-10-18 两次 worker 循环下载打满 master 出口带宽）：
    双主升级时，旧进程若在 TTL 缓存窗口内触发 build_package()，tar 打入的是
    磁盘上的新代码，但包内 VERSION 戳的是缓存里的旧版本号 → 产出"新代码+旧戳"
    的坏包；新进程的 heartbeat 广播新版本号，worker 装多少遍都对不上 → 每 2 分钟
    重下 28MB 死循环。打包是低频重操作，这里强制重算 manifest 指纹（毫秒级），
    不走 TTL 缓存，杜绝版本戳与包内代码不一致。
    """
    # 不依赖 git HEAD：多 master 的 git 状态可能不一致（不同分支/dirty/commit），
    # 用 manifest 文件内容指纹计算版本，只要文件内容一致 → 版本一致。
    return "h-" + _manifest_version()[:12]


def normalize_worker_version(ver: str) -> str:
    """归一化 worker 版本串，兼容老格式（Issue #257 B5）。

    老格式版本串形如：
      h-{manifest16}-w{wheels_fingerprint}-p{python_fingerprint}
      git-{commit12}-w{...}-p{...}
    新格式：
      h-{manifest12}

    本函数剥离 -w/-p 后缀，截取代码指纹主体到 12 位，使老格式版本能与新格式
    正确比对——避免「代码相同但版本串格式不同」导致的无限升级循环。

    无法识别的格式原样返回（空串原样返回）。
    """
    if not ver:
        return ""
    ver = ver.strip()
    # 剥离 -w... -p... 后缀（老格式 package_version 附加的 wheels/python 指纹）
    import re as _re
    ver = _re.split(r'-w[a-f0-9]+-p[a-f0-9]+', ver, maxsplit=1)[0]
    # h- 前缀：截取指纹主体到 12 位（新格式标准长度）
    if ver.startswith("h-") and len(ver) > 14:
        ver = "h-" + ver[2:14]
    return ver


def _write_sha256sums(tar: tarfile.TarFile, members: list[tuple[str, bytes]]):
    """将各文件 sha256 写入包内 SHA256SUMS（排除自身）。"""
    lines = []
    for arcname, data in members:
        if arcname.endswith("/SHA256SUMS"):
            continue
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {arcname}")
    content = ("\n".join(lines) + "\n").encode("utf-8")
    info = tarfile.TarInfo("grape-worker/SHA256SUMS")
    info.size = len(content)
    tar.addfile(info, io.BytesIO(content))


#: 构建耗时超过该阈值打 WARNING（Issue #6923 可观测要求），失败打 ERROR 带 pkg/code 戳。
_BUILD_SLOW_SECONDS = float(os.environ.get("WORKER_PACKAGE_BUILD_SLOW_SECONDS", "10"))


def _rebuild_trigger_stamp() -> str:
    """重建触发戳（窄口径，Issue #6923）：只对真正决定包重内容的输入做哈希。

    输入 = 双架构 python 运行时目录 + 固化 wheels 内容 + worker_package.py 自身。
    全量 ``package_version()``（含 git commit 等）不再作缓存戳——与包内容无关的
    源码变更（tests/docs/无关提交）不再触发 79MB 全量重建。代码（manifest）变更
    由 ``.rebuild-stamp`` 里的 code 组分 + 包内 VERSION 第二道防线继续覆盖，
    worker 自更新比对语义不变。
    """
    h = hashlib.sha256()
    try:
        with open(__file__, "rb") as fh:
            h.update(hashlib.sha256(fh.read()).hexdigest().encode("utf-8"))
    except Exception:
        h.update(b"unreadable")
    h.update(_pythons_fingerprint(_scan_pythons()).encode("utf-8"))
    h.update(_wheels_fingerprint().encode("utf-8"))
    return h.hexdigest()[:16]


def _stamp_marker_path() -> str:
    """缓存戳 marker 路径（按当前 CACHE_DIR 动态求值，测试隔离替换 CACHE_DIR 后仍指向隔离目录）。"""
    return os.path.join(CACHE_DIR, ".rebuild-stamp")


def _current_stamp_value() -> str:
    """缓存戳当前值：``<窄口径戳>:<代码版本>``。"""
    return f"{_rebuild_trigger_stamp()}:{worker_code_version()}"


def cache_stamp_stale() -> bool:
    """缓存包是否失配（无包 / marker 与当前戳不一致）。供下载端点判定「发上一版 + 后台重建」。"""
    if not os.path.isfile(PKG_PATH):
        return True
    try:
        with open(_stamp_marker_path(), encoding="utf-8") as f:
            cur = f.read().strip()
    except Exception:
        return True
    return cur != _current_stamp_value()


# 后台构建单飞（Issue #6923）：同一时刻至多一个构建，并发下载合并到同一结果。
# 锁内只登记（状态翻转 + 起线程），构建 IO 全部在后台线程内。
_bg_build_lock = threading.Lock()
_bg_build_state = {"state": "idle", "since": 0.0, "gen": 0, "error": ""}

#: 闩锁存活期（Issue #6923 复审）：`state=building` 超过该时长视为构建卡死，允许接管重登记。
#: 构建内部（pip 下载 wheels / uv python install）没有总超时，线程也可能被 BaseException 打断；
#: 没有存活期时一次卡死会永久闭锁单飞——有包时无限发上一版、无包时永久 503，直到进程重启。
_BG_BUILD_STALE_SECONDS = float(os.environ.get("WORKER_PACKAGE_BG_BUILD_STALE_SECONDS", "900"))


def background_build_status() -> dict:
    """后台构建状态快照（state=idle|building|ok|failed，含起始时刻与失败原因）。"""
    with _bg_build_lock:
        return dict(_bg_build_state)


def _finish_bg_build(gen: int, state: str, error: str) -> None:
    """复位后台构建状态，但只对登记自己那一代的构建生效。

    卡死被接管后 gen 已递增，旧线程迟到结束时不得覆盖新构建的闩锁（否则并发起第二个构建）。
    """
    with _bg_build_lock:
        if _bg_build_state.get("gen") == gen:
            _bg_build_state.update(state=state, error=error)


def _bg_build_worker(gen: int) -> None:
    """后台构建线程体：构建成功置 ok；失败置 failed 并保留错误摘要。"""
    try:
        build_package()
    except Exception as e:  # noqa: BLE001
        log.error(
            f"worker_package: background build failed: {e}"
            f" (code={_compute_worker_code_version()})")
        _finish_bg_build(gen, "failed", str(e)[:200])
    except BaseException as e:  # noqa: BLE001
        # build_package 对 BaseException 明确 re-raise：同样要复位闩锁，否则线程退出即永久卡死
        log.error(f"worker_package: background build aborted: {type(e).__name__}: {e}")
        _finish_bg_build(gen, "failed", f"{type(e).__name__}: {e}"[:200])
        raise
    else:
        _finish_bg_build(gen, "ok", "")


def start_background_build() -> dict:
    """登记一次后台单飞构建（幂等：在飞即合并等待同一结果，不重复起构建）。"""
    import time as _time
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
    """确保安装包缓存就绪：缺失或失配时登记后台单飞构建，不阻塞调用方。

    凭据生成/安装包下载等入口调用：用户生成凭据后立即有一键安装包可用，
    避免首次下载时才同步打包（耗时数秒至数分钟，含 wheels 下载）。
    幂等：缓存有效（窄口径戳与代码版本一致）时直接返回。
    """
    if os.path.isfile(PKG_PATH) and not cache_stamp_stale():
        return
    start_background_build()


def _cached_pkg_code_version(pkg_path: str = PKG_PATH) -> str:
    """读取缓存包内实际戳的 VERSION（读失败返回空串）。

    事故复盘（2026-10-15 / 2026-10-18）：升级窗口期旧进程在 TTL 缓存窗口内打包，
    产出"新代码+旧版本戳"的坏包后，缓存目录 VERSION 记录（package_version 全量指纹）
    却与磁盘代码一致 → 新进程 build_package() 判定缓存有效永不重建，worker 陷入
    循环下载。这里把"包内 VERSION 戳"作为第二道防线：与强制重算的代码版本不一致
    即废弃缓存包重建。
    """
    try:
        import gzip
        with tarfile.open(pkg_path, "r:gz") as tar:
            member = tar.extractfile("grape-worker/VERSION")
            if member is None:
                return ""
            return member.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


#: Issue #4887：worker 运行期会 import、但 MANIFEST 容易漏列的模块。
#: 「仓库有文件」不等于「包里有文件」；缺一项即 worker/事件进程运行期
#: ModuleNotFoundError（A2A 去重回查 pipeline_status 是实锤路径）。
WORKER_REQUIRED_IMPORTS = (
    "src.domains.runtime.pipeline_status",
    # Issue #4484（承 #4218）：pre-push 守卫钩子内端口自愈的入口模块。守卫进程
    # 懒加载它，不在 agent 顶层 import 闭包里；漏列 = 钩子恒 cannot-verify，
    # 全量 push 被 fail-closed 阻断，故列入打包期 fail-fast。
    "src.api.contracts_wiring",
    # pre-push 守卫运行期自检依赖（HOOK_DEP_MODULES 单源）：钩子在独立进程懒加载，
    # 不在 agent 顶层 import 闭包内；漏列即 worker 端所有 push 被依赖缺失阻断。
    *HOOK_DEP_MODULES,
)


def _manifest_covers(path: str, manifest=None) -> bool:
    for item in (manifest if manifest is not None else MANIFEST):
        if item == path:
            return True
        if item.endswith("/") and path.startswith(item):
            return True
    return False


def assert_worker_import_coverage(manifest=None) -> None:
    """打包前 fail-fast：运行期必需模块必须被 manifest 覆盖。"""
    missing = []
    for dotted in WORKER_REQUIRED_IMPORTS:
        rel = dotted.replace(".", "/") + ".py"
        if not _manifest_covers(rel, manifest):
            missing.append(f"{dotted} -> {rel}")
    if missing:
        raise RuntimeError(
            "worker_package: MANIFEST 未覆盖运行期必需模块：" + ", ".join(missing)
            + "（仓库有文件≠运行进程可 import；补齐 MANIFEST 后再打包）")


def _verify_hook_dep_closure(pkg_path: str) -> None:
    """构建期 import 冒烟：打出的包里分支守卫依赖必须可导入，缺失即中止构建。

    MANIFEST 覆盖校验只看清单文本；本函数把包内 ``src/`` 解到临时目录，用隔离
    解释器（``-I``，不继承本进程 sys.path/PYTHONPATH/用户 site）逐项 import
    ``HOOK_DEP_MODULES``。失败会把缺模块的坏包止于出厂前，避免 worker 端钩子
    运行时报依赖缺失而阻断全部推送。
    """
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
                except TypeError:  # Python <3.10.12 无 filter 参数（自产包，安全）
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
                 *HOOK_DEP_MODULES],
                check=False, capture_output=True, text=True, timeout=180,
            )
        except Exception as e:
            raise RuntimeError(
                f"worker package closure check failed: verify interpreter error "
                f"({e.__class__.__name__}: {e})") from e
        if r.returncode != 0:
            raise RuntimeError(
                "worker package closure check failed: hook deps "
                f"{HOOK_DEP_MODULES} not importable from built package "
                f"(rc={r.returncode}): {(r.stderr or r.stdout or '').strip()[-500:]}")


def _cache_is_current() -> bool:
    """缓存包与其 VERSION 戳是否可用于当前代码版本（命中即可直接复用）。

    第二道防线：缓存记录虽匹配，但包内 VERSION 戳可能是升级窗口期旧进程打出的
    旧值（见 ``_cached_pkg_code_version`` 事故复盘）——不一致即判定失效并重建。
    """
    try:
        with open(_stamp_marker_path(), encoding="utf-8") as f:
            cur = f.read().strip()
    except Exception:
        cur = ""
    if not (os.path.isfile(PKG_PATH) and cur == _current_stamp_value()):
        return False
    _stamp = _cached_pkg_code_version()
    # 空戳 = 读包失败/无包，无法证明包内容与当前代码一致，不得复用；与提交阶段
    # ``_cache_usable_cheap`` 同口径 fail-closed（``bool(stamp) and stamp == code``）。
    _code = _compute_worker_code_version()
    if not _stamp or _stamp != _code:
        log.warning(
            f"worker_package: cached package stamp mismatch "
            f"(pkg={_stamp!r}, code={_code}), rebuilding"
        )
        return False
    return True


def _pkg_file_token(path: str):
    """缓存包文件身份令牌 ``(st_dev, st_ino, st_size, st_mtime_ns)``；stat 失败返回 None。

    锁外取包内戳时一并取此令牌，锁内重新 stat 比对：只有「将返回的 ``PKG_PATH`` 仍是
    取戳时的那个文件」时，锁外读到的戳才能代表锁内现状（见 ``_cache_usable_cheap``）。
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _cache_usable_cheap(ver: str, code_ver: str, pkg_stamp: str, pkg_token=None) -> bool:
    """提交阶段（短锁内）的缓存复核：只比文件与**预先读好**的指纹，不再起 git/解包。

    ``ver`` / ``code_ver`` 在锁外算好，``pkg_stamp`` 是进锁前读到的包内 VERSION 戳，
    ``pkg_token`` 是同一时刻 ``PKG_PATH`` 的文件身份令牌。锁内只做 ``VERSION_PATH``
    文本比对、PKG 存在性检查与文件身份复核。旧实现锁内调 ``_cache_is_current`` 会
    重跑 ``package_version``（可能起 git 子进程）并解压整个 gzip 包读 VERSION——把
    并发构建重新串行化，与「锁内只复核/替换」的目标相反。

    文件身份令牌不复核会留下 TOCTOU：取戳后、抢锁前另一进程把 ``PKG_PATH`` 换成包内
    戳不同的包并写入相同 ``ver``，本线程会误判命中、返回对方的包并删掉自己刚构建的
    产物。令牌不一致即视为未命中，交给调用方原子覆盖。
    """
    try:
        with open(VERSION_PATH, encoding="utf-8") as f:
            cur = f.read().strip()
    except Exception:
        cur = ""
    if not (os.path.isfile(PKG_PATH) and cur == ver):
        return False
    # 空戳 = 读包失败/无包，无法证明包内容与本次代码一致，不得复用；此时用自己的
    # tmp 原子覆盖（包已构建完成，无需再解压复核），否则会把刚构建、自校验一致的
    # 包删掉、换回一个无法验证代码/依赖指纹的旧包。
    if not pkg_stamp or pkg_stamp != code_ver:
        return False
    if pkg_token is None or _pkg_file_token(PKG_PATH) != pkg_token:
        return False
    return True


def _snapshot_dep_gaps(whl_snap: str, whl_dir: str,
                       py_version: str) -> tuple[list[str], list[str]]:
    """把快照相对共享 wheel 目录的依赖缺口分成两类。

    返回 ``(lost, unavailable)``：``lost`` 是共享目录仍有、快照却缺的依赖——快照
    期间被并发回收，必须 fail-closed；``unavailable`` 是共享目录本身就没有的依赖
    ——沿用降级契约，由安装端在线兜底。每个目录只列举一次，两大类共用各自的那份
    列举结果，不再为两类判定重复列目录；快照与共享目录仍是先后两次列举，两侧
    之间没有原子一致视图。
    """
    snap_names = _list_wheel_names(whl_snap)
    shared_names = _list_wheel_names(whl_dir)
    snap_missing = set(_missing_dep_wheels_from_names(snap_names, py_version))
    shared_missing = set(_missing_dep_wheels_from_names(shared_names, py_version))
    return sorted(snap_missing - shared_missing), sorted(snap_missing & shared_missing)


def build_package(*, validate_manifest: bool = True, platform: str | None = None) -> str:
    """构建安装包并返回路径。缓存命中直接返回；代码变更后重建（原子替换）。

    ``validate_manifest``：Issue #4887 打包期导入冒烟是否启用。仅对默认
    ``MANIFEST`` 生效——调用方/测试临时替换为最小清单（如仅 ``pyproject.toml``）
    时不按默认清单校验，避免误伤既有最小包构建用例；需要显式关闭时传 False。

    ``platform``：目标平台（Issue #4428）。空值保持默认 Linux 双架构包；
    ``windows`` 变体剥离 python-<arch>/ 目录及其 symlink 成员（Windows 走宿主
    Python + wheels），各变体独立缓存。``arch`` 仅用于选变体，Linux 仍双架构捆绑。

    临界区边界：导入冒烟、解释器/wheel 准备、版本戳计算与整包 gzip 写都是可重入
    重活，全部在锁外完成；``_build_lock`` + ``_crossproc_lock()`` 只保护
    「缓存复核 → 原子替换 → 版本戳落盘」这一段短事务。跨进程互斥仍保证同一
    ``PKG_PATH`` 的最终替换与戳写入串行，不会出现两进程交叉写 gzip 流。
    """
    variant = normalize_variant(platform)
    bundles_py = _bundles_pythons(variant)
    pkg_path, version_path = _variant_artifact(variant)
    # Issue #4887：打包期导入冒烟（漏列模块 → No module named，运行期才暴露）。
    if validate_manifest and MANIFEST is _DEFAULT_MANIFEST:
        assert_worker_import_coverage()
    os.makedirs(CACHE_DIR, exist_ok=True)
    if variant == _VARIANT_DEFAULT and _cache_is_current():
        return PKG_PATH

    # 构建耗时纳入可观测（Issue #6923）：慢构建 WARNING / 失败 ERROR，均带 pkg/code 戳
    import time as _time
    _t0 = _time.monotonic()

    # 重建路径：先确保解释器就绪（可能现场 uv 补齐缺失架构），
    # 再强制重算版本（force=True 绕过 TTL 缓存，QA R1——_find_pythons 刚补装的
    # 架构不在缓存指纹里，必须重扫才能保证指纹与包内容一致）
    pythons = _find_pythons() if bundles_py else {}
    ver = _package_version_for(variant, force=True)
    # 包内代码戳（与包内 VERSION 同源）锁外先算好：打包写入与提交阶段复核共用，
    # 避免提交阶段在锁内重算 manifest 指纹。
    code_ver = _compute_worker_code_version()

    # 唯一临时名：即使锁失效（如 NFS 不认 flock），两个构建也不会互相截断。
    # 同进程也可能多线程并发 build（routes/runtime.py 允许并发），只带 pid 会让两个
    # 线程写同一 tmp、互相 os.replace 半包，故再带线程标识。
    tmp = f"{pkg_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    members: list = []  # ("arc", bytes) 小文件 / ("arc", path, "path") 大文件流式
    # 内置 Python>=3.10 standalone（按架构分目录，Issue #515；无则靠系统 Python）
    # 依赖 wheels：按 bundle python 版本下载（匹配离线安装）；无 bundle 时按构建机。
    # 多架构版本不一致时取最高版本（双架构通常 uv 同请求安装、版本一致）。
    # Windows 变体不捆绑解释器，但仍按构建机的 standalone 版本选 wheels（与 Linux
    # 变体共用 WHEELS_DIR，版本口径一致才不致反复全量重下）。
    py_ver = _bundle_py_version(pythons if bundles_py else _scan_pythons())
    whl_dir = _ensure_wheels(py_ver)
    _ensure_grape_cli_wheel(whl_dir)  # grape-cli 轮子随包（离线安装，issue-45）
    # 构建端读 wheels 用私有快照：准备阶段 staging → os.replace 原子写入，仅同标签回收
    # 被更高版本取代的旧 wheel。快照硬链接固定完整文件 inode；并发回收使旧目录项 ENOENT
    # 时补链同组最高版本，故快照/包不会缺 grape-cli 或依赖 wheel。
    whl_snap, _whl_missing = _snapshot_wheels(whl_dir, py_ver)
    # _whl_missing 只统计 link/copy 失败；缓存本身缺依赖时为空，仅按它会静默打包缺
    # 依赖的包（C-2）。两类缺口分开处理：并发回收丢掉的 wheel 必须 fail-closed，共享
    # 缓存原本就没有的依赖维持降级（出包，安装端在线兜底），否则会把降级态反转成硬失败。
    _whl_lost_deps, _whl_unavailable_deps = _snapshot_dep_gaps(whl_snap, whl_dir, py_ver)
    if _whl_missing or _whl_lost_deps:
        # 快照缺 wheel = 本包会缺依赖：放弃构建，绝不把缺 wheel 的包替换进缓存。
        shutil.rmtree(whl_snap, ignore_errors=True)
        _missing_all = sorted(set(_whl_missing) | set(_whl_lost_deps))
        raise RuntimeError(
            f"worker_package: wheel snapshot incomplete, missing "
            f"{len(_missing_all)}: {', '.join(_missing_all[:10])}")
    if _whl_unavailable_deps:
        # 共享缓存本就没有这些依赖 wheel（PIP_INDEX 不可达/部分下载失败）：照常出包，
        # 离线端缺的依赖回退在线安装，与 _ensure_wheels_impl 的降级口径一致。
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
        # 整包 gzip 写是 >1s 级重活，全程在锁外，写到本进程独有的 tmp
        with tarfile.open(tmp, "w:gz") as tar:
            # MANIFEST 存在目录/文件重叠（如 src/domains/ 与 src/domains/runtime/engine/），
            # 按归档名去重，避免同一文件在包内出现两次（SHA256SUMS 校验与安装端解压都需要唯一名）。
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
                        # 与指纹侧同一口径：运行期状态目录/文件不进包（双主 data/ 内容不同会污染包内容）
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
            # legacy 入口 shim：包内补 src/runtime/*，让旧启动脚本
            # （`-m src.runtime.agent` / `src.runtime.cloud_worker`）在只剩 canonical
            # 代码的设备上仍能起来。MANIFEST 不列它（arch 守卫禁止），只在构建期注入。
            for _arc, _fp in require_legacy_entry_members():
                _add(_arc, _fp)
            # 包内 VERSION 文件写入代码版本（仅 git commit，不含 wheels/python 指纹）
            # worker 端读此文件与主控 heartbeat 中的 latest_version 对比
            # 打包路径强制重算（不走 TTL 缓存）：确保版本戳与包内代码一致
            vdata = code_ver.encode("utf-8")
            info = tarfile.TarInfo("grape-worker/VERSION")
            info.size = len(vdata)
            tar.addfile(info, io.BytesIO(vdata))
            # wheels 目录（离线依赖）——读私有快照，不读会被并发准备的共享目录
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
            # 内置 Python 解释器（按架构分目录 python-<arch>/，standalone 免编译；
            # 含 python 可执行 + stdlib + libpython.so；install-worker.sh 按 uname -m 选目录）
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
            _write_sha256sums(tar, members)
        # 构建期 import 冒烟：默认清单产物必须可导入分支守卫依赖，坏包不得出厂
        # （异常由下方 except 清理 tmp 后上抛）。
        if validate_manifest and MANIFEST is _DEFAULT_MANIFEST:
            _verify_hook_dep_closure(tmp)
        # 包内 VERSION 戳在锁外读好（解压整包的读，属重活）：锁内只做文件比对。
        # 一并取 PKG 文件身份令牌，且取戳前后各取一次——取戳期间被并发替换则无法
        # 证明戳描述的是当前文件，置为未命中（交给锁内原子覆盖）。
        pkg_token = _pkg_file_token(PKG_PATH)
        pkg_stamp = _cached_pkg_code_version()
        if _pkg_file_token(PKG_PATH) != pkg_token:
            pkg_token, pkg_stamp = None, ""
        # 提交阶段（短锁）：清理死进程残留 → 便宜复核 → 原子替换 → 版本戳落盘
        with _build_lock, _crossproc_lock():
            _cleanup_stale_tmp(pkg_path)
            if variant == _VARIANT_DEFAULT and _cache_usable_cheap(ver, code_ver, pkg_stamp, pkg_token):
                # 另一进程已产出可用同版本包：丢弃本进程 tmp，复用其产物
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return PKG_PATH
            os.replace(tmp, pkg_path)
            with open(version_path, "w", encoding="utf-8") as f:
                f.write(ver)
            if variant == _VARIANT_DEFAULT:
                # 缓存戳 marker（窄口径，Issue #6923）：重建后 python/wheels 可能被补齐/
                # 重下，取新鲜值；与提交同事务在短锁内落盘（仅默认变体参与预热/失配判定）
                with open(_stamp_marker_path(), "w", encoding="utf-8") as f:
                    f.write(f"{_rebuild_trigger_stamp()}:{code_ver}")
        # 构建耗时纳入可观测（Issue #6923）：慢构建 WARNING
        _elapsed = _time.monotonic() - _t0
        if _elapsed > _BUILD_SLOW_SECONDS:
            log.warning(
                f"worker_package: build took {_elapsed:.1f}s "
                f"code={code_ver}, slow build")
        return pkg_path
    except BaseException as e:
        # 构建失败/中断时清掉本次临时包，避免残留半截 gzip 污染缓存目录
        try:
            os.remove(tmp)
        except OSError:
            pass
        # 构建失败可观测（Issue #6923）：ERROR 带 pkg/code 戳与耗时
        log.error(
            f"worker_package: build failed after {_time.monotonic() - _t0:.1f}s: "
            f"pkg={_cached_pkg_code_version() or 'none'} "
            f"code={_compute_worker_code_version()} err={e}")
        raise
    finally:
        # 私有 wheels 快照随本次构建结束一并清理（含成功/失败/复用返回路径）
        shutil.rmtree(whl_snap, ignore_errors=True)
