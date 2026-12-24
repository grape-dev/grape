"""Worker 安装包 + 下发端点测试（见 worker-server-delivery-design.md）。"""
import hashlib, io, os, re, subprocess, sys, tarfile

try:
    import tomllib  # Python 3.11+
except ImportError:  # Python 3.10（pyproject requires-python 下限）无 tomllib
    tomllib = None

import pytest


def _dep_wheel_version(dep):
    """给依赖声明造一个满足其 >= 下限（且低于 <上限）的 wheel 版本号。"""
    m = re.search(r">=\s*([0-9]+(?:\.[0-9]+)*)", dep)
    ver = m.group(1) if m else "1.0"
    return ver if "." in ver else ver + ".0"

@pytest.fixture(autouse=True)
def _clean_pkg_cache(monkeypatch, tmp_path):
    """隔离包缓存到临时目录，避免污染 data/cache。"""
    import src.kernel.worker_package as wp
    monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(wp, "PKG_PATH", os.path.join(str(tmp_path), "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", os.path.join(str(tmp_path), "VERSION"))
    # Issue #499: wheels 目录同样隔离到临时目录，且多平台矩阵下载只走 fake
    # （写 dummy wheel），杜绝测试联网 / 触碰仓库 data/cache 真实 wheels。
    wheels_dir = os.path.join(str(tmp_path), "wheels")

    def _fake_download(dest, platform_args, py_version):
        os.makedirs(dest, exist_ok=True)
        n = len([f for f in os.listdir(dest) if f.endswith(".whl")])
        with open(os.path.join(dest, f"dep-{n}-py3-none-any.whl"), "w", encoding="utf-8") as f:
            f.write("dummy")
        with open(os.path.join(dest, "grape-0.0.0-py3-none-any.whl"), "w", encoding="utf-8") as f:
            f.write("dummy")
        return 0

    monkeypatch.setattr(wp, "WHEELS_DIR", wheels_dir)
    monkeypatch.setattr(wp, "_pip_download_wheels", _fake_download)
    yield

class TestWorkerPackage:
    def test_build_package_contents(self):
        from src.kernel.worker_package import build_package, MANIFEST
        p = build_package()
        assert os.path.isfile(p)
        tf = tarfile.open(p)
        names = tf.getnames()
        # 必须包含 VERSION / SHA256SUMS / 关键运行模块
        assert "grape-worker/VERSION" in names
        assert "grape-worker/SHA256SUMS" in names
        assert "grape-worker/src/kernel/config.py" in names  # Issue #2010: 顶层模块的 canonical 实现
        # Issue #2706（第 8 次同类复发终修）：pre-push branch_guard 租约路径依赖
        # src.kernel.lock（#2292 起为 canonical）。它不在 agent 顶层 import 闭包里
        # （钩子进程懒加载），MANIFEST 漏列时 worker 端所有 grape git push 即
        # ImportError 被阻断/被迫 --no-verify——包内容断言固化，漏列即红。
        assert "grape-worker/src/kernel/lock.py" in names
        # pre-push 守卫自检同源依赖（HOOK_DEP_MODULES 单源）：漏列时守卫租约/状态
        # 路径不可用，worker 端 push 被依赖缺失 fail-closed 阻断。
        assert "grape-worker/src/kernel/session_manager.py" in names
        # 守卫本体与别名入口（src.lock 由 src/__init__.py 一跳解析，老导入方仍可用）
        assert "grape-worker/src/domains/runtime/engine/branch_guard.py" in names
        assert "grape-worker/src/__init__.py" in names
        assert "grape-worker/src/domains/runtime/engine/agent.py" in names
        # Issue #5370：codearts 安装器 wrapper KERNEL_DATA_DIR 幂等改写脚本必须随包
        # 下发——install-worker.sh / start-worker.sh / systemd ExecStartPre 三个自愈
        # 入口都只 source $INSTALL_DIR/scripts/ 下这份文件；漏列时设备侧仅告警跳过
        # （E2E 2026-12-03 实测：旧部署发包无此脚本 → 无头新装 worker 静默回退，
        # 验收标准 5 不通过）。
        assert "grape-worker/scripts/codearts_cli_data_provision.sh" in names
        assert "grape-worker/src/api/merge_gate.py" in names
        # Issue #4484（承 #4218）：pre-push 守卫钩子内端口自愈依赖
        # src.api.contracts_wiring.ensure_bound() 惰性绑定 pipeline 端口；漏列即
        # worker 端守卫恒 cannot-verify、默认 fail-closed 阻断全部 grape git push。
        assert "grape-worker/src/api/contracts_wiring.py" in names
        assert "grape-worker/src/domains/runtime/engine/worktree_guard.py" in names
        assert "grape-worker/src/domains/runtime/agents/executor.py" in names
        assert "grape-worker/pyproject.toml" in names
        # 不应泄漏服务端代码 / 配置 / 静态资源（内置 Python stdlib 含 statistics.py 等，跳过）
        for n in names:
            if n.startswith("grape-worker/python"):
                continue
            assert "api/main.py" not in n
            assert "api/routes" not in n
            assert "static" not in n
            assert "configs" not in n
        tf.close()

    def test_sha256sums_match_payload(self):
        from src.kernel.worker_package import build_package
        p = build_package()
        tf = tarfile.open(p)
        sums = {}
        for line in tf.extractfile("grape-worker/SHA256SUMS").read().decode().splitlines():
            h, path = line.split("  ")
            sums[path] = h
        ok = 0
        for name in tf.getnames():
            if name in ("grape-worker/SHA256SUMS", "grape-worker/VERSION"):
                continue
            data = tf.extractfile(name).read()
            if hashlib.sha256(data).hexdigest() == sums.get(name):
                ok += 1
        tf.close()
        assert ok == len(sums)                       # 每个条目均有对应文件且哈希一致
        assert len(sums) >= 28                       # 原闭包文件数（28）
        assert any(k.endswith(".whl") for k in sums) # wheels 已随包下发（离线安装依赖）

    def test_version_cache_hit_reuse(self):
        import src.kernel.worker_package as wp
        p1 = wp.build_package()
        mtime1 = os.path.getmtime(p1)
        # 第二次调用命中缓存，不重建
        p2 = wp.build_package()
        assert os.path.getmtime(p2) == mtime1

    def test_version_changes_rebuild(self):
        import src.kernel.worker_package as wp
        # 无 git 环境时版本指纹 = manifest 内容 sha256 指纹；内容变化触发指纹变化。
        # （mtime 不参与指纹——内容不变不应重建包，原断言 utime 触发指纹变化是错的）
        m1 = wp._manifest_version()
        cf = os.path.join(wp.ROOT, "src", "kernel", "config.py")  # Issue #2010: canonical 实现
        with open(cf, "r", encoding="utf-8") as f:
            original = f.read()
        try:
            with open(cf, "a", encoding="utf-8") as f:
                f.write("\n# test_version_changes_rebuild touch\n")
            m2 = wp._manifest_version()
            assert m2 != m1, "manifest 指纹应随文件内容变化"
        finally:
            with open(cf, "w", encoding="utf-8") as f:
                f.write(original)
        # 恢复后指纹复原
        m3 = wp._manifest_version()
        assert m3 == m1, "恢复内容后指纹应复原"

    def test_manifest_files_exist(self):
        from src.kernel.worker_package import MANIFEST, ROOT
        for item in MANIFEST:
            path = os.path.join(ROOT, item)
            assert os.path.exists(path), f"manifest 项缺失: {item}"

    def test_worker_package_import_closure(self, tmp_path):
        """import 闭包守卫：包解压后必须在干净子进程里可 import（防 MANIFEST 漏文件）。

        背景（2026-10-14 五台 worker 心跳全断事故）：8908cadb1 给 src/config.py（Issue #2010
        后为 src/kernel/config.py）加了
        顶层 ``from src.domains.mgmt.auth.security_config import ...``，config.py 在 worker 包里但
        src/auth/ 不在 → runtime-agent 启动即 ModuleNotFoundError，systemd 无限重启。
        当时的 test_build_package_contents 只防"多打文件"（服务端泄露），不防"漏打
        文件"（import 失败）——本测试补上后半边。

        实现要点：必须用 subprocess 干净隔离。曾实测：主进程 sys.path 带着仓库路径时，
        src.kernel.auth_sdk 会从仓库（而非包内）解析成功，产生假阳性（import OK 但 worker 实崩）。
        """
        import subprocess
        from src.kernel.worker_package import build_package
        p = build_package()
        with tarfile.open(p) as tf:
            tf.extractall(tmp_path, filter="data")
        pkg_root = os.path.join(str(tmp_path), "grape-worker")
        assert os.path.isfile(os.path.join(pkg_root, "src", "kernel", "config.py"))

        code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import src.kernel.config\n"           # 启动链第一环（事故死因）
            "import src.kernel.mysql_compat\n"     # Issue #2092: 模块级 import pymysql，必须随包可用
            "import src.kernel.session_manager\n"  # Issue #2092: worker 会话层，MySQL 后端的导入入口
            # 依赖可用性由 TestWorkerDependencyConsistency 兜底，此处只验证 MANIFEST 文件闭包。
            "import src.domains.runtime.engine.agent\n"    # worker 主模块全量闭包
            "import src.domains.insight.observability.otel\n"  # PR #1077：worker 侧 span/中继依赖（漏打=静默失效）
            # 架构守护 F1（2026-11-10）：prompt_builder 在包内且新增顶层
            # src.service_diagnostics 导入；此前的闭包只导 config/agent/otel，
            # 漏列 service_diagnostics 不会被任何用例拦住（worker 侧静默降级）。
            "import src.kernel.prompt_builder\n"
            # Issue #3414：engine_model 随包下发且符号须齐套——自部署陈旧部署曾
            # 「模块在、缺 detect_engine_model」，agent-runtimes 500 派单链路断裂。
            "from src.domains.runtime.engine.engine_model import detect_engine_model\n"
            "print('IMPORT_CLOSURE_OK')\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", code, pkg_root],
            capture_output=True, text=True, timeout=300,
        )
        assert r.returncode == 0, (
            f"worker 包 import 闭包失败（stdout={r.stdout.strip()[:500]} "
            f"stderr={r.stderr.strip()[-800:]}）——MANIFEST 缺文件或新增了顶层服务端 import"
        )
        assert "IMPORT_CLOSURE_OK" in r.stdout

class TestPlatformVariant:
    """Issue #4428：Windows 变体剥离 Linux 双架构 Python 运行时。

    Windows 走宿主 Python + wheels，捆绑的 Linux ELF 解释器完全不可用，且其
    symlink 成员在 Windows 无符号链接特权下导致 bsdtar 非零退出。变体必须在打包端
    剥离 python-<arch>/，SHA256SUMS 随之按实际成员重生成（#3893 硬校验语义不变）。
    """

    @staticmethod
    def _make_python(uv_dir, ver, arch):
        d = os.path.join(str(uv_dir), f"cpython-{ver}-{arch}-unknown-linux-gnu")
        lib = os.path.join(d, "lib", f"python3.{ver.split('.')[1]}")
        os.makedirs(os.path.join(d, "bin"), exist_ok=True)
        os.makedirs(lib, exist_ok=True)
        py = os.path.join(d, "bin", "python3")
        with open(py, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(py, 0o755)
        with open(os.path.join(lib, "os.py"), "w", encoding="utf-8") as f:
            f.write("")
        return d

    def _isolate(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        uv = tmp_path / "uv_python"
        uv.mkdir()
        self._make_python(uv, "3.12.8", "x86_64")
        self._make_python(uv, "3.12.8", "aarch64")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)
        monkeypatch.setattr(wp, "_ensure_grape_cli_wheel", lambda whl_dir: whl_dir)
        monkeypatch.setattr(wp, "_cached_package_version", "")
        monkeypatch.setattr(wp, "_cached_package_version_ts", 0.0)
        return wp

    def test_windows_variant_strips_python_and_regenerates_sha256sums(self, monkeypatch, tmp_path):
        wp = self._isolate(monkeypatch, tmp_path)
        linux_pkg = wp.build_package()
        win_pkg = wp.build_package(platform="windows")
        assert linux_pkg != win_pkg, "两个变体必须各自独立缓存，不能互相覆盖"

        with tarfile.open(linux_pkg) as tf:
            linux_names = tf.getnames()
        assert "grape-worker/python-x86_64/bin/python3" in linux_names
        assert "grape-worker/python-aarch64/bin/python3" in linux_names, \
            "默认（Linux）变体应保持双架构捆绑"

        with tarfile.open(win_pkg) as tf:
            win_names = tf.getnames()
            members = tf.getmembers()
            sums = {}
            for line in tf.extractfile("grape-worker/SHA256SUMS").read().decode().splitlines():
                h, path = line.split("  ")
                sums[path] = h
            payload = {}
            for name in win_names:
                if name in ("grape-worker/SHA256SUMS", "grape-worker/VERSION"):
                    continue
                payload[name] = hashlib.sha256(tf.extractfile(name).read()).hexdigest()
        assert not any(n.startswith("grape-worker/python-") for n in win_names), \
            "Windows 变体不得含 python-<arch>/ 目录"
        assert not any(m.issym() or m.islnk() for m in members), \
            "Windows 变体不得含 symlink 成员（bsdtar 在无符号链接特权下必失败）"
        assert not any("/python-" in p for p in sums), \
            "SHA256SUMS 不得引用已剥离的 python 运行时"
        assert "grape-worker/src/kernel/config.py" in win_names
        # 裁剪后清单仍与包内容逐条一致（#3893 硬校验语义）
        for name, digest in payload.items():
            assert digest == sums.get(name), name

    def test_install_ps1_requests_windows_variant(self):
        root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with open(os.path.join(root, "scripts", "install-worker.ps1"), encoding="utf-8") as f:
            content = f.read()
        assert "grape-worker.tar.gz?os=windows" in content, \
            "install-worker.ps1 应以 ?os=windows 请求裁剪后的 Windows 变体"


class TestEnsureWheelsMultiPlatform:
    """Issue #499: _ensure_wheels 按平台矩阵预置多平台 wheels（linux x86_64/aarch64 + win_amd64）。"""

    def _fake_downloader(self, tmp_path, calls):
        import src.kernel.worker_package as wp

        def _fake(dest, platform_args, py_version):
            calls.append((tuple(platform_args), py_version))
            os.makedirs(dest, exist_ok=True)
            # 每次下载都产出覆盖 WORKER_DEPS 全部依赖的 wheel（完备性校验口径）
            for dep in wp.WORKER_DEPS:
                base = wp._dep_base_name(dep)
                name = f"{base}-{_dep_wheel_version(dep)}-py3-none-any.whl"
                with open(os.path.join(dest, name), "w", encoding="utf-8") as f:
                    f.write("dummy")
            return 0

        return _fake

    def test_downloads_per_platform_matrix(self, monkeypatch, tmp_path):
        """按 WHEEL_PLATFORMS 矩阵逐平台各下载一份（--platform 精确指定）。"""
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        monkeypatch.setattr(wp, "WHEELS_DIR", str(wd))
        calls = []
        monkeypatch.setattr(wp, "_pip_download_wheels", self._fake_downloader(tmp_path, calls))
        wp._ensure_wheels("3.12")
        plats = [c[0] for c in calls]
        assert ("--platform", "manylinux2014_x86_64") in plats, "缺 linux x86_64 平台 wheels"
        assert ("--platform", "manylinux2014_aarch64") in plats, "缺 linux aarch64 平台 wheels"
        assert ("--platform", "win_amd64") in plats, "缺 win_amd64 平台 wheels"
        assert all(c[1] == "3.12" for c in calls), "py_version 应透传给每次下载"

    def test_cache_marker_short_circuit(self, monkeypatch, tmp_path):
        """marker 命中且有 wheel → 不重复下载。"""
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        monkeypatch.setattr(wp, "WHEELS_DIR", str(wd))
        calls = []
        monkeypatch.setattr(wp, "_pip_download_wheels", self._fake_downloader(tmp_path, calls))
        wp._ensure_wheels("3.12")
        n = len(calls)
        wp._ensure_wheels("3.12")
        assert len(calls) == n, "marker 命中不应重复下载"
        # marker 内容 = 平台矩阵键 + py_version + requirements 哈希
        marker = (wd / ".req-hash").read_text(encoding="utf-8").strip()
        assert marker == wp._wheels_cache_key("3.12")

    def test_single_platform_failure_nonfatal(self, monkeypatch, tmp_path):
        """单平台下载失败不阻断其余平台（安装端在线兜底）。"""
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        monkeypatch.setattr(wp, "WHEELS_DIR", str(wd))
        calls = []

        def _fake(dest, platform_args, py_version):
            calls.append(tuple(platform_args))
            if "--platform" in platform_args and "win_amd64" in platform_args:
                return 1  # win_amd64 失败
            os.makedirs(dest, exist_ok=True)
            for dep in wp.WORKER_DEPS:
                name = f"{wp._dep_base_name(dep)}-{_dep_wheel_version(dep)}-py3-none-any.whl"
                with open(os.path.join(dest, name), "w", encoding="utf-8") as f:
                    f.write("dummy")
            return 0

        monkeypatch.setattr(wp, "_pip_download_wheels", _fake)
        wp._ensure_wheels("3.12")  # 不抛异常
        assert len(calls) == 3, "失败平台也应继续处理后续平台"
        assert (wd / ".req-hash").exists(), "失败后 marker 仍应写入（避免每次重试全量）"

    def test_cache_key_contains_platform_matrix(self):
        """缓存键包含平台矩阵——矩阵变更（增删平台）触发重新下载。"""
        import src.kernel.worker_package as wp
        key = wp._wheels_cache_key("3.12")
        assert "manylinux2014_x86_64" in key
        assert "manylinux2014_aarch64" in key
        assert "win_amd64" in key

    def test_cache_key_contains_worker_deps(self, monkeypatch):
        """缓存键包含 WORKER_DEPS 指纹——依赖清单变更（或旧进程写的旧清单
        marker）触发重新下载（2026-11-18 worker 离线事故：升级窗口期旧进程
        用旧清单下载却写入新 pyproject 指纹 marker，缺包缓存永久固化）。"""
        import src.kernel.worker_package as wp
        old = wp._wheels_cache_key("3.12")
        monkeypatch.setattr(wp, "WORKER_DEPS",
                            [d for d in wp.WORKER_DEPS if not d.startswith("cubesandbox")])
        assert wp._wheels_cache_key("3.12") != old, \
            "WORKER_DEPS 变更必须改变缓存键，否则旧 marker 不会失效"

    def test_stale_cache_missing_dep_healed(self, monkeypatch, tmp_path):
        """marker 命中但依赖 wheel 缺失 → 视为缓存失效强制重下（自愈已污染缓存）。"""
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        monkeypatch.setattr(wp, "WHEELS_DIR", str(wd))
        # 预置旧进程留下的缓存：marker 是当前键（含新 pyproject+deps 指纹），
        # 但 wheels 缺 cubesandbox（旧清单下载的产物）
        (wd / "aiohttp-3.9.5-py3-none-any.whl").write_text("x", encoding="utf-8")
        (wd / ".req-hash").write_text(wp._wheels_cache_key("3.12"), encoding="utf-8")
        calls = []
        monkeypatch.setattr(wp, "_pip_download_wheels", self._fake_downloader(tmp_path, calls))
        wp._ensure_wheels("3.12")
        assert calls, "缺依赖的命中缓存不应短路，必须重新下载"
        assert not wp._missing_dep_wheels(str(wd)), "重下后依赖应齐备"
        # 架构守护观察1：自愈后 marker 必须写完整键（非空串）——第二次调用零下载
        n = len(calls)
        wp._ensure_wheels("3.12")
        assert len(calls) == n, "自愈成功后的下一次调用应命中缓存短路，不再全量重下"
        assert (wd / ".req-hash").read_text(encoding="utf-8").strip() == \
            wp._wheels_cache_key("3.12")

    def test_missing_dep_wheels_detection(self, tmp_path):
        """_missing_dep_wheels 基名归一：-/_ 等价、版本约束剥除。"""
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        assert wp._missing_dep_wheels(str(wd)) == list(wp.WORKER_DEPS), "空目录全部缺失"
        (wd / "cubesandbox-0.8.0-py3-none-any.whl").write_text("x", encoding="utf-8")
        assert "cubesandbox>=0.7" not in wp._missing_dep_wheels(str(wd))
        assert "aiohttp>=3.9" in wp._missing_dep_wheels(str(wd))

class TestWorkerDependencyConsistency:
    """Issue #2092: worker 依赖声明必须同源，防止「打包清单发出去、依赖清单没声明」。
    根因：src/kernel/mysql_compat.py 是无保护模块级 ``import pymysql``，但
    requirements-worker.txt / pyproject [worker] / WORKER_DEPS / 安装脚本五处都没声明；
    而 install-worker.sh/.ps1 根本不读 requirements-worker.txt，单改该文件线上仍会崩。
    """

    # Python 3.10 无 tomllib（3.11+ 标准库），解析 pyproject 的对账用例跳过——
    # CI 固定 3.12 不受影响；3.10 开发机其余用例照常收集运行。
    pytestmark = pytest.mark.skipif(tomllib is None, reason="tomllib requires Python 3.11+")

    @staticmethod
    def _names(specs: list[str]) -> set[str]:
        names = set()
        for spec in specs:
            spec = spec.strip()
            if not spec or spec.startswith("#"):
                continue
            m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", spec)
            assert m, f"invalid requirement: {spec!r}"
            names.add(m.group(1).lower().replace("_", "-"))
        return names

    @staticmethod
    def _pymysql_spec(specs: list[str]) -> str:
        for spec in specs:
            stripped = spec.strip()
            if re.match(r"pymysql\b", stripped, re.IGNORECASE):
                return stripped
        raise AssertionError("pymysql not declared")

    def _declarations(self):
        """读取五个依赖声明点，返回 {来源: 原始 requirement 列表}。"""
        from src.kernel.worker_package import WORKER_DEPS

        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, "pyproject.toml"), "rb") as f:
            pyproject = tomllib.load(f)
        pyproject_specs = list(
            pyproject["project"]["optional-dependencies"]["worker"]
        )

        with open(os.path.join(root, "scripts", "install-worker.sh"), encoding="utf-8") as f:
            shell = f.read()
        m = re.search(r'^WORKER_DEPS="([^"]*)"', shell, re.M)
        assert m, "install-worker.sh 缺少 WORKER_DEPS"
        shell_specs = m.group(1).split()

        with open(os.path.join(root, "scripts", "install-worker.ps1"), encoding="utf-8") as f:
            ps1 = f.read()
        m = re.search(r"^\$workerDeps\s*=\s*@\(([^)]*)\)", ps1, re.M)
        assert m, "install-worker.ps1 缺少 $workerDeps"
        ps1_specs = re.findall(r'"([^"]+)"', m.group(1))

        with open(os.path.join(root, "requirements-worker.txt"), encoding="utf-8") as f:
            requirements = f.read()
        requirements_specs = [
            line.strip() for line in requirements.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

        return {
            "pyproject [worker]": pyproject_specs,
            "worker_package.WORKER_DEPS": list(WORKER_DEPS),
            "scripts/install-worker.sh": shell_specs,
            "scripts/install-worker.ps1": ps1_specs,
            "requirements-worker.txt": requirements_specs,
        }

    def test_pymysql_declared_in_all_worker_install_paths(self):
        """五处声明点都必须含 pymysql；带版本约束的三处必须 >=1.1。"""
        declarations = self._declarations()
        for source, specs in declarations.items():
            assert "pymysql" in self._names(specs), f"{source} 未声明 pymysql"
        for source in (
            "pyproject [worker]",
            "worker_package.WORKER_DEPS",
            "requirements-worker.txt",
        ):
            spec = self._pymysql_spec(declarations[source])
            assert re.search(r">=\s*1\.1\b", spec), f"{source} pymysql 版本约束应为 >=1.1，实际 {spec!r}"

    def test_cryptography_declared_in_all_worker_install_paths(self):
        """五处声明点都必须含 cryptography（MySQL 8 caching_sha2_password 运行期依赖）。"""
        declarations = self._declarations()
        for source, specs in declarations.items():
            assert "cryptography" in self._names(specs), f"{source} 未声明 cryptography"

    def test_ruff_declared_in_all_worker_install_paths(self):
        """Issue #5329：QA 工位 make lint 需要 ruff，五处声明点都要随 worker 依赖预置。

        版本带只有带约束的三处校验（安装脚本按裸基名安装）：ruff 上限与 F811 基线绑定。
        """
        declarations = self._declarations()
        for source, specs in declarations.items():
            assert "ruff" in self._names(specs), f"{source} 未声明 ruff"
        for source in (
            "pyproject [worker]",
            "worker_package.WORKER_DEPS",
            "requirements-worker.txt",
        ):
            spec = next(
                s.strip() for s in declarations[source]
                if re.match(r"ruff\b", s.strip(), re.IGNORECASE)
            )
            assert re.search(r">=\s*0\.6\b", spec), f"{source} ruff 下限应为 >=0.6，实际 {spec!r}"
            assert re.search(r"<\s*0\.18\b", spec), f"{source} ruff 上限应为 <0.18，实际 {spec!r}"

    def test_install_paths_share_the_same_dependency_set(self):
        """五处「实际安装来源」集合必须完全一致；requirements-worker.txt 为其超集。"""
        declarations = self._declarations()
        install_sources = (
            "pyproject [worker]",
            "worker_package.WORKER_DEPS",
            "scripts/install-worker.sh",
            "scripts/install-worker.ps1",
        )
        sets = {source: self._names(declarations[source]) for source in install_sources}
        baseline_source = install_sources[0]
        for source in install_sources[1:]:
            assert sets[source] == sets[baseline_source], (
                f"worker 依赖声明漂移：{source}={sorted(sets[source])} != "
                f"{baseline_source}={sorted(sets[baseline_source])}"
            )
        missing = sets[baseline_source] - self._names(declarations["requirements-worker.txt"])
        assert not missing, f"requirements-worker.txt 缺少安装路径声明过的依赖：{sorted(missing)}"

    def test_requirements_hash_tracks_wheel_download_requirements(self, monkeypatch, tmp_path):
        """仅改 WHEEL 下载需求文本也必须改变 wheels 缓存指纹。"""
        import src.kernel.worker_package as wp
        monkeypatch.setattr(wp, "PYPROJECT_PATH", str(tmp_path / "missing.toml"))
        monkeypatch.setattr(wp, "_wheel_download_requirements", lambda: ["demo==1"])
        first = wp._requirements_hash()
        monkeypatch.setattr(wp, "_wheel_download_requirements", lambda: ["demo==2"])
        assert first != wp._requirements_hash()

    def test_offline_wheel_bundle_covers_pymysql_and_cryptography(self):
        """三平台离线 wheel 下载集必须覆盖 pymysql 及 MySQL 8 认证依赖 cryptography。"""
        import src.kernel.worker_package as wp
        names = self._names(wp._wheel_download_requirements())
        assert "pymysql" in names, "离线 wheel 下载集缺 pymysql"
        assert "cryptography" in names, "离线 wheel 下载集缺 cryptography（caching_sha2_password）"
        # 三平台矩阵保持不变
        platforms = [p for p, _ in wp.WHEEL_PLATFORMS]
        assert platforms == ["manylinux2014_x86_64", "manylinux2014_aarch64", "win_amd64"]


class TestGrapeCliWheel:
    def test_other_wheels_untouched_during_grape_build(self, monkeypatch, tmp_path):
        """#896 前置清理由只删 grape-*.whl——其他依赖 wheel（click 等）不动。"""
        import src.kernel.worker_package as wp
        from types import SimpleNamespace

        click_whl = tmp_path / "click-8.1.7-py3-none-any.whl"
        click_whl.write_text("click-bytes", encoding="utf-8")
        (tmp_path / "grape-1.0.0-py3-none-any.whl").write_text("g", encoding="utf-8")
        # 本进程构建标记（#896 语义：有 wheel 无标记 = 陈旧，须重建；有标记才跳过）
        (tmp_path / ".grape-cli-built").write_text("built", encoding="utf-8")
        called = []

        def _fake_run(cmd, **kw):
            called.append(cmd)
            if cmd[:3] == [sys.executable, "-m", "pip"] and "wheel" in cmd:
                (tmp_path / "grape-1.0.0-py3-none-any.whl").write_text("g", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(wp, "_git", lambda *a, **k: called.append("git"))
        monkeypatch.setattr(wp.subprocess, "run", _fake_run)
        wp._ensure_grape_cli_wheel(str(tmp_path))
        assert called == []  # 已有 wheel：什么都不做
        assert click_whl.read_text(encoding="utf-8") == "click-bytes"

    def test_builds_wheel_when_missing(self, monkeypatch, tmp_path):
        """wheel 缺失 → 触发 clone + pip wheel 写入同一目录。"""
        import src.kernel.worker_package as wp
        from types import SimpleNamespace
        events = []

        def _fake_git(args):
            events.append("git:" + args[3])  # src 目录

        def _fake_run(cmd, **kw):
            if cmd[:3] == [sys.executable, "-m", "pip"] and "wheel" in cmd:
                (tmp_path / "grape-1.0.0-py3-none-any.whl").write_text("x", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(wp, "_git", _fake_git)
        monkeypatch.setattr(wp.subprocess, "run", _fake_run)
        wp._ensure_grape_cli_wheel(str(tmp_path))
        assert events and (tmp_path / "grape-1.0.0-py3-none-any.whl").exists()

    def test_stale_wheel_is_replaced_by_fresh_build(self, monkeypatch, tmp_path):
        """陈旧 wheel（内容与远端不一致，如 0.3.3-48a08d1 缺 GRAPE_AUTH_FILE）必须被重建替换。

        #896：缓存的 grape wheel 一旦过期就永远过期——`pip wheel` 只在同一
        文件名已存在时报错，`pip install` 对同版本号也不重新解压。导致某次
        服务端升级包（已含令牌穿透运行时）里带的仍是缺
        GRAPE_AUTH_FILE 读文件逻辑的旧 CLI：dsh 任务拿到 auth 文件路径，
        CLI 却不读 → 穿透失效，且永不自愈。
        修法：构建前先清掉旧 grape-*.whl，保证 wheels 里永远是当前 HEAD 的
        grape-cli main 快照。
        """
        import src.kernel.worker_package as wp
        from types import SimpleNamespace

        stale = tmp_path / "grape-0.3.3-py3-none-any.whl"
        stale.write_text("stale-bytes", encoding="utf-8")

        def _fake_run(cmd, **kw):
            if cmd[:3] == [sys.executable, "-m", "pip"] and "wheel" in cmd:
                stale.write_text("fresh-bytes", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(wp, "_git", lambda *a, **k: None)
        monkeypatch.setattr(wp.subprocess, "run", _fake_run)
        wp._ensure_grape_cli_wheel(str(tmp_path))
        assert stale.read_text(encoding="utf-8") == "fresh-bytes", \
            "旧 grape wheel 应在重建前被清除，不允许陈旧产物存活"

    def test_rebuild_does_not_remove_shared_wheels(self, monkeypatch, tmp_path):
        """重建 grape-cli wheel 不得删除共享目录里的旧 wheel（并发快照会丢失该 wheel）。

        准备改为 staging → ``os.replace`` 的非破坏性原子写入后，同名旧 wheel 由新内容
        覆盖自愈，不再有「先删后建」的空窗。
        """
        import src.kernel.worker_package as wp
        from types import SimpleNamespace

        stale = tmp_path / "grape-0.3.3-py3-none-any.whl"
        stale.write_text("stale-bytes", encoding="utf-8")

        def _fake_run(cmd, **kw):
            if cmd[:3] == [sys.executable, "-m", "pip"] and "wheel" in cmd:
                stale.write_text("fresh-bytes", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(wp, "_git", lambda *a, **k: None)
        monkeypatch.setattr(wp.subprocess, "run", _fake_run)
        monkeypatch.setattr(
            wp.os, "remove",
            lambda p: (_ for _ in ()).throw(AssertionError(f"rebuild removed {p}")))
        wp._ensure_grape_cli_wheel(str(tmp_path))
        assert stale.read_text(encoding="utf-8") == "fresh-bytes"


class TestInstallEndpoints:
    def _auth_client(self):
        import hashlib as _h
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.kernel.session_manager import db, db_lock
        token = "rta_" + os.urandom(12).hex()
        h = _h.sha256(token.encode()).hexdigest()
        cred_name = "t-worker-" + os.urandom(4).hex()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (name, token_hash, status, scope, owner_name) VALUES (?, ?, 'active', 'user', 'tester')",
                (cred_name, h),
            )
            db.commit()
        client = TestClient(app)
        return client, token

    def test_install_script_public(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        c = TestClient(app)
        r = c.get("/api/runtime/install")
        assert r.status_code == 200
        assert r.text.startswith("#!/usr/bin/env bash")

    def test_latest_requires_auth(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        c = TestClient(app)
        assert c.get("/api/runtime/install/latest").status_code == 401
        assert c.get("/api/runtime/install/package").status_code == 401

    def test_latest_and_package_with_auth(self):
        client, token = self._auth_client()
        r = client.get("/api/runtime/install/latest", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["version"]
        # Issue #6923：下载端点只读缓存产物——先预热缓存，端点不再请求内构建
        import src.kernel.worker_package as wp
        wp.build_package()
        r = client.get("/api/runtime/install/package", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/gzip"
        tf = tarfile.open(fileobj=io.BytesIO(r.content))
        assert "grape-worker/src/domains/runtime/engine/agent.py" in tf.getnames()
        tf.close()

    def test_bad_token_rejected(self):
        client, _ = self._auth_client()
        r = client.get("/api/runtime/install/package", headers={"Authorization": "Bearer rta_wrong"})
        assert r.status_code == 401


class TestWorkerPackageDownloadEndpointsReadOnly:
    """Issue #6923：下载端点只读缓存产物（命中直出 / 冷启动 503+Retry-After / 失配发上一版+后台重建 / 错误体可区分构建中与失败）。"""

    def _client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        return TestClient(app)

    def _fake_pkg(self, monkeypatch, content=b"prev-good-package-bytes"):
        import src.kernel.worker_package as wp
        with open(wp.PKG_PATH, "wb") as f:
            f.write(content)

    def _no_bg_build(self, monkeypatch, status=None):
        import src.kernel.worker_package as wp
        started = []
        monkeypatch.setattr(wp, "start_background_build",
                            lambda: started.append(1) or (status or {"state": "building"}))
        if status is not None:
            monkeypatch.setattr(wp, "background_build_status", lambda: dict(status))
        return started

    def test_cold_start_no_package_returns_503_with_retry_after(self, monkeypatch):
        import src.kernel.worker_package as wp
        assert not os.path.exists(wp.PKG_PATH)
        started = self._no_bg_build(monkeypatch, {"state": "building"})
        c = self._client()
        r = c.get("/api/runtime/grape-worker.tar.gz")
        assert r.status_code == 503, r.text
        assert "Retry-After" in r.headers, r.headers
        assert started, "冷启动应登记后台构建"
        body = r.json()
        assert "构建中" in body["detail"]["message"] or "in progress" in body["detail"]["message"], body

    def test_failed_build_error_body_is_distinguishable(self, monkeypatch):
        self._no_bg_build(monkeypatch, {"state": "failed", "error": "boom"})
        c = self._client()
        r = c.get("/api/runtime/grape-worker.tar.gz")
        assert r.status_code == 503, r.text
        assert "Retry-After" in r.headers
        body = r.json()
        msg = body["detail"]["message"]
        assert "失败" in msg or "failed" in msg, body
        assert "构建中" not in msg and "in progress" not in msg, body

    def test_cache_hit_serves_package_bytes_without_build(self, monkeypatch):
        import src.kernel.worker_package as wp
        payload = b"cached-pkg-payload-6923"
        self._fake_pkg(monkeypatch, payload)
        monkeypatch.setattr(wp, "cache_stamp_stale", lambda: False)
        started = self._no_bg_build(monkeypatch)
        c = self._client()
        r = c.get("/api/runtime/grape-worker.tar.gz")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/gzip"
        assert r.content == payload
        assert not started, "缓存命中不应触发后台构建"

    def test_stale_stamp_serves_last_good_package_and_kicks_bg_build(self, monkeypatch):
        import src.kernel.worker_package as wp
        payload = b"last-good-pkg-6923"
        self._fake_pkg(monkeypatch, payload)
        monkeypatch.setattr(wp, "cache_stamp_stale", lambda: True)
        started = self._no_bg_build(monkeypatch)
        c = self._client()
        r = c.get("/api/runtime/grape-worker.tar.gz")
        assert r.status_code == 200, r.text
        assert r.content == payload, "失配时应优先下发上一版可用包"
        assert started, "失配时应触发后台单飞重建"

    def test_auth_endpoint_same_readonly_semantics(self, monkeypatch):
        import src.kernel.worker_package as wp
        payload = b"authed-last-good-pkg"
        self._fake_pkg(monkeypatch, payload)
        monkeypatch.setattr(wp, "cache_stamp_stale", lambda: True)
        started = self._no_bg_build(monkeypatch)
        client, token = TestInstallEndpoints()._auth_client()
        r = client.get("/api/runtime/install/package", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert r.content == payload
        assert started, "鉴权端点失配时同样触发后台重建"

    def test_auth_endpoint_cold_start_503(self, monkeypatch):
        import src.kernel.worker_package as wp
        assert not os.path.exists(wp.PKG_PATH)
        started = self._no_bg_build(monkeypatch, {"state": "building"})
        client, token = TestInstallEndpoints()._auth_client()
        r = client.get("/api/runtime/install/package", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 503, r.text
        assert "Retry-After" in r.headers
        assert started

class TestNormalizeWorkerVersion:
    """B5: worker_package.normalize_worker_version 老版本串兼容。"""

    def test_new_format_unchanged(self):
        from src.kernel.worker_package import normalize_worker_version
        assert normalize_worker_version("h-abc123def456") == "h-abc123def456"

    def test_old_format_strips_suffix(self):
        from src.kernel.worker_package import normalize_worker_version
        result = normalize_worker_version("h-abc123def4567890-w111abcd-p222abcd")
        assert result == "h-abc123def456"
        assert "-w" not in result
        assert "-p" not in result

    def test_empty_string(self):
        from src.kernel.worker_package import normalize_worker_version
        assert normalize_worker_version("") == ""

    def test_old_new_same_code_matches(self):
        """老格式和新格式指向同一代码版本时归一化后相等。"""
        from src.kernel.worker_package import normalize_worker_version
        old_format = "h-abc123def4567890-w111-p222"
        new_format = "h-abc123def456"
        assert normalize_worker_version(old_format) == normalize_worker_version(new_format)

class TestFindPythonsByArch:
    """Issue #515: _find_pythons/_scan_pythons 按架构扫描 standalone Python（双架构支持）。"""

    def _make_python(self, uv_dir, ver, arch, platform="unknown-linux-gnu"):
        """在假 UV_PYTHON_DIR 下构造 cpython-<ver>-<arch>-<platform> standalone 目录。"""
        d = os.path.join(str(uv_dir), f"cpython-{ver}-{arch}-{platform}")
        lib = os.path.join(d, "lib", f"python3.{ver.split('.')[1]}")
        os.makedirs(os.path.join(d, "bin"), exist_ok=True)
        os.makedirs(lib, exist_ok=True)
        py = os.path.join(d, "bin", "python3")
        with open(py, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(py, 0o755)
        with open(os.path.join(lib, "os.py"), "w", encoding="utf-8") as f:
            f.write("")
        return d

    def test_scan_pythons_parses_both_naming_formats(self, monkeypatch, tmp_path):
        """兼容 cpython-<ver>-<arch>-unknown-linux-gnu（新）与 cpython-<ver>-linux-<arch>-gnu（旧）。"""
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        # 旧式命名：cpython-<ver>-linux-<arch>-gnu（本机 3.11.15 实测格式）
        # 旧式命名手工构造：cpython-3.11.15-linux-aarch64-gnu
        old = os.path.join(str(uv_dir), "cpython-3.11.15-linux-aarch64-gnu")
        os.makedirs(os.path.join(old, "bin"), exist_ok=True)
        os.makedirs(os.path.join(old, "lib", "python3.11"), exist_ok=True)
        with open(os.path.join(old, "bin", "python3"), "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(os.path.join(old, "bin", "python3"), 0o755)
        with open(os.path.join(old, "lib", "python3.11", "os.py"), "w", encoding="utf-8") as f:
            f.write("")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        found = wp._scan_pythons()
        assert "x86_64" in found, f"应识别新式目录中的 x86_64: {found}"
        assert found["x86_64"].endswith("cpython-3.12.8-x86_64-unknown-linux-gnu")
        assert "aarch64" in found, f"应识别旧式目录中的 aarch64: {found}"
        assert found["aarch64"].endswith("cpython-3.11.15-linux-aarch64-gnu")

    def test_scan_pythons_takes_highest_version_per_arch(self, monkeypatch, tmp_path):
        """同架构多版本 → 版本最高者优先。"""
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.11.9", "aarch64", "unknown-linux-gnu")
        self._make_python(uv_dir, "3.12.8", "aarch64", "unknown-linux-gnu")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        found = wp._scan_pythons()
        assert "aarch64" in found
        assert found["aarch64"].endswith("cpython-3.12.8-aarch64-unknown-linux-gnu")

    def test_scan_pythons_ignores_non_linux_and_missing_bin(self, monkeypatch, tmp_path):
        """非 linux（mac 等）standalone 与缺 bin/python3 的目录不进打包候选。"""
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "aarch64", "apple-darwin")  # mac 不入包
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        # 缺 bin/python3 的目录
        broken = os.path.join(str(uv_dir), "cpython-3.13.0-x86_64-unknown-linux-gnu")
        os.makedirs(os.path.join(broken, "lib", "python3.13"), exist_ok=True)
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        found = wp._scan_pythons()
        assert "x86_64" in found
        assert "aarch64" not in found, "非 linux standalone 不应进入打包候选"

    def test_find_pythons_installs_missing_arch_via_uv(self, monkeypatch, tmp_path):
        """缺失架构时用 uv python install 完整请求串补齐（双架构完整返回）。

        QA S1 修正：uv python install 无 --arch 参数（本机 uv 0.12.3 实测
        `unexpected argument '--arch'` rc=2），交叉架构安装改用官方请求格式
        cpython-3.12-linux-<arch>-gnu（实测成功安装 cpython-3.12.13-linux-x86_64-gnu）。
        """
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "aarch64", "unknown-linux-gnu")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        calls = []
        fake_uv = os.path.join(str(tmp_path), "uv-fake")
        with open(fake_uv, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(fake_uv, 0o755)

        def _fake_which(name):
            return fake_uv if name == "uv" else None

        def _fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[0] == fake_uv and cmd[1:3] == ["python", "install"]:
                # 实现以完整请求串 cpython-3.12-linux-<arch>-gnu 显式指定缺失架构；
                # uv 实际落盘目录带 patch 版本（3.12 → 3.12.13）
                m = re.match(r"cpython-([\d.]+)-linux-(\w+)-gnu", cmd[3])
                if m:
                    ver = m.group(1)
                    patch = ver if ver.count(".") == 2 else ver + ".13"
                    self._make_python(uv_dir, patch, m.group(2), "unknown-linux-gnu")
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(wp.shutil, "which", _fake_which)
        monkeypatch.setattr(wp.subprocess, "run", _fake_run)
        found = wp._find_pythons()
        assert "aarch64" in found and "x86_64" in found, f"应补齐缺失架构: {found}"
        assert any(
            c[0] == fake_uv and c[1:3] == ["python", "install"]
            and re.match(r"cpython-[\d.]+-linux-x86_64-gnu$", c[3])
            for c in calls
        ), f"uv 应用完整请求串指定 x86_64 架构: {calls}"

    def test_find_pythons_none_returns_empty(self, monkeypatch, tmp_path):
        """找不到任何 python（无 uv/安装失败）→ 返回空 dict，不抛异常。"""
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "empty_uv"
        uv_dir.mkdir()
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)
        assert wp._find_pythons() == {}

class TestBundlePythonByArch:
    """Issue #515: build_package 按架构分目录捆绑 python-x86_64/ python-aarch64/。"""

    def _make_python(self, uv_dir, ver, arch, platform="unknown-linux-gnu"):
        d = os.path.join(str(uv_dir), f"cpython-{ver}-{arch}-{platform}")
        lib = os.path.join(d, "lib", f"python3.{ver.split('.')[1]}")
        os.makedirs(os.path.join(d, "bin"), exist_ok=True)
        os.makedirs(lib, exist_ok=True)
        py = os.path.join(d, "bin", "python3")
        with open(py, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(py, 0o755)
        with open(os.path.join(lib, "os.py"), "w", encoding="utf-8") as f:
            f.write("")
        return d

    def test_build_package_bundles_per_arch_dirs(self, monkeypatch, tmp_path):
        """假双架构目录 → tar 内出现 python-x86_64/ 与 python-aarch64/，且无 python/ 单目录。"""
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        self._make_python(uv_dir, "3.11.15", "aarch64", "unknown-linux-gnu")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)  # 防 uv 补齐尝试
        p = wp.build_package()
        tf = tarfile.open(p)
        names = tf.getnames()
        tf.close()
        assert any(n.startswith("grape-worker/python-x86_64/") for n in names), "缺 python-x86_64/ 目录"
        assert any(n.startswith("grape-worker/python-aarch64/") for n in names), "缺 python-aarch64/ 目录"
        assert any(n.endswith("python-x86_64/bin/python3") for n in names), "x86_64 解释器可执行文件缺失"
        assert not any(n.startswith("grape-worker/python/") for n in names), "不应再有 python/ 单目录"

    def test_python_fingerprint_includes_all_arches(self, monkeypatch, tmp_path):
        """package_version 的 -p 指纹随任一架构目录内容变化而变化。"""
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        self._make_python(uv_dir, "3.11.15", "aarch64", "unknown-linux-gnu")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)
        found1 = wp._find_pythons()
        f1 = wp._pythons_fingerprint(found1)
        # 改动 aarch64 目录里的 os.py → 指纹变化
        aarch = found1["aarch64"]
        with open(os.path.join(aarch, "lib", "python3.11", "os.py"), "a", encoding="utf-8") as f:
            f.write("# touch\n")
        f2 = wp._pythons_fingerprint(wp._find_pythons())
        assert f1 != f2, "任一架构 python 变化应触发指纹变化"

def test_manifest_covers_worktree_guard_deps():
    """Issue #752：worktree_guard 随 src/domains/runtime/engine/ 整目录进 worker 包并在 worker 内执行，
    其 `from src.api.<mod> import ...` 依赖必须一并入包。

    历史教训：MANIFEST 漏列 time_utils 导致 worker 启动即崩（2026-08-17）；漏列
    merge_gate 会让守卫的 fallback 扫描（unmerged 路径 / 旧 git）静默失效——异常被
    except 吞掉后返回空结果，守卫形同虚设。
    """
    import pathlib
    import re

    from src.kernel.worker_package import MANIFEST

    txt = pathlib.Path("src/domains/runtime/engine/worktree_guard.py").read_text(encoding="utf-8")
    deps = set(re.findall(r"from\s+src\.api\.([a-zA-Z0-9_]+)\s+import", txt))
    assert deps, "worktree_guard 应至少懒加载一个 src.api 依赖（否则本守卫失效）"
    missing = [d for d in sorted(deps) if f"src/api/{d}.py" not in MANIFEST]
    assert not missing, f"worker MANIFEST missing worktree_guard deps: {missing}"

class TestManifestCodegraphInstaller:
    """Issue #666 (M4)：worker 包随包下发 codegraph 离线安装脚本。"""

    def test_manifest_contains_install_codegraph(self):
        from src.kernel.worker_package import MANIFEST, ROOT
        assert "scripts/install-codegraph.sh" in MANIFEST
        assert os.path.isfile(os.path.join(ROOT, "scripts", "install-codegraph.sh"))

class TestRuntimeStateExclusion:
    """运行期状态不得进入代码指纹/worker 包（2026-11-12 双主指纹漂移事故的判据）。

    事故：指纹覆盖 src/domains/ 全树，主控运行期在 data/ 下生成状态文件，
    双主生成时机不同 → worker_code_version() 不一致 → worker 无限升级并失联。
    """

    def test_is_runtime_state_file_rules(self):
        from src.kernel.worker_package import _is_runtime_state_file as f

        import os as _os

        import src.kernel.worker_package as wp

        # 运行期状态 → 排除（带后缀/状态语义的，路径无关即可判定）
        for name in ("x.log", "sessions.db", "a.db-wal",
                     "run.pid", "app.sock", "card_mode.json", "im_state.json",
                     "runtime_state.json", "status.json", "x.tmp", "m.pyc"):
            assert f("", name) is True, f"应排除: {name}"

        # 无后缀状态文件（如 im_dingtalk_card_mode）只能靠父目录 data/ 识别（QA I2 加固项）
        data_dir = _os.path.join(wp.ROOT, "src", "domains", "runtime", "data")
        assert f(data_dir, "im_dingtalk_card_mode") is True
        assert f(_os.path.join(wp.ROOT, "src", "domains", "runtime"), "im_dingtalk_card_mode") is False

        # 代码/配置模板 → 不得误伤
        for name in ("models.json", "modes.json", "config.json", "engine.py",
                     "pyproject.toml", "MANIFEST", "schema.json"):
            assert f("", name) is False, f"不应排除: {name}"

    def test_manifest_version_ignores_runtime_state(self):
        """在 MANIFEST 覆盖目录下写运行期状态文件 → 指纹不变；清理后仍一致。"""
        import src.kernel.worker_package as wp

        before = wp._manifest_version()
        data_dir = os.path.join(wp.ROOT, "src", "domains", "runtime", "data")
        created = []
        try:
            os.makedirs(data_dir, exist_ok=True)
            for fname in ("card_mode.json", "sessions.db", "worker.log"):
                fp = os.path.join(data_dir, fname)
                with open(fp, "w", encoding="utf-8") as fh:
                    fh.write("runtime-state")
                created.append(fp)
            assert wp._manifest_version() == before, "运行期状态文件不应影响代码指纹"
        finally:
            for fp in created:
                try:
                    os.remove(fp)
                except OSError:
                    pass
            # 目录若为测试新建则删除（保留真实存在的 data/ 内容）
            try:
                if not os.listdir(data_dir):
                    os.rmdir(data_dir)
            except OSError:
                pass
        assert wp._manifest_version() == before

    def test_tar_filter_excludes_runtime_state_entries(self):
        import tarfile

        import src.kernel.worker_package as wp

        def ti(name):
            return tarfile.TarInfo(name)

        # 运行期状态目录/文件 → 不进包（M2：与指纹侧同口径）
        assert wp._tar_filter(ti("grape-worker/src/domains/runtime/data/card_mode.json")) is None
        assert wp._tar_filter(ti("grape-worker/src/domains/runtime/logs/x.log")) is None
        assert wp._tar_filter(ti("grape-worker/src/domains/runtime/sessions.db")) is None
        assert wp._tar_filter(ti("grape-worker/src/domains/__pycache__/a.pyc")) is None
        # 正常代码/配置 → 保留
        for name in ("grape-worker/src/domains/runtime/engine/agent.py",
                     "grape-worker/src/domains/runtime/config/models.json",
                     "grape-worker/VERSION", "grape-worker/pyproject.toml"):
            assert wp._tar_filter(ti(name)) is not None, f"不应排除: {name}"

    def test_manifest_ignores_backup_artifacts(self):
        """原位改树留下的 .bak/.orig/.rej/~ 残留不得进入清单指纹。

        2026-12-01 Windows 安装事故：一台主控的 src/domains 下留了 5 个
        `*.py.bak-<ts>` 备份（不是 git 跟踪文件），清单哈希因此与另一台分叉 →
        `/install/latest` 回一份版本、下载包里的 VERSION 是另一份，安装必报
        "expected VERSION=... but got ..."。
        """
        import src.kernel.worker_package as wp

        before = wp._manifest_version()
        eng_dir = os.path.join(wp.ROOT, "src", "domains", "runtime", "engine")
        created = []
        try:
            os.makedirs(eng_dir, exist_ok=True)
            for fname in ("service.py.bak-20261201163139", "agent.py.orig", "probe.py.rej"):
                fp = os.path.join(eng_dir, fname)
                with open(fp, "w", encoding="utf-8") as fh:
                    fh.write("# 原位改树备份残留\n")
                created.append(fp)
            assert wp._manifest_version() == before, "备份残留不应影响代码指纹"
        finally:
            for fp in created:
                try:
                    os.remove(fp)
                except OSError:
                    pass
        assert wp._manifest_version() == before

    def test_backup_artifacts_filtered_from_tar(self):
        """打包同样要排掉备份残留，否则会把 .bak 发到 worker 机器上。"""
        import tarfile

        import src.kernel.worker_package as wp

        def ti(name):
            return tarfile.TarInfo(name)

        for name in ("grape-worker/src/domains/runtime/engine/service.py.bak-20261201163139",
                     "grape-worker/src/domains/runtime/im/notify.py.orig",
                     "grape-worker/src/domains/runtime/routes/tasks.py.rej",
                     "grape-worker/src/domains/runtime/engine/agent.py~"):
            assert wp._tar_filter(ti(name)) is None, f"备份残留不应进包: {name}"
        for name in ("grape-worker/src/domains/runtime/engine/service.py",
                     "grape-worker/pyproject.toml",
                     "grape-worker/src/domains/runtime/config/models.json"):
            assert wp._tar_filter(ti(name)) is not None, f"不应误排: {name}"

    def test_built_package_contains_no_runtime_state(self):
        """真打一个包，断言包内无 data/ 等运行期状态条目（M2 验收）。"""
        from src.kernel.worker_package import build_package
        import tarfile as _tf

        pkg = build_package()
        with _tf.open(pkg) as tf:
            names = tf.getnames()
        leaked = [n for n in names if "/data/" in n or n.endswith((".db", ".log", ".pid"))]
        assert not leaked, f"包内不应含运行期状态: {leaked[:5]}"

