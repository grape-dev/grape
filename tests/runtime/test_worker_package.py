import hashlib, io, os, re, subprocess, sys, tarfile

try:
    import tomllib
except ImportError:
    tomllib = None

import pytest


def _dep_wheel_version(dep):
    m = re.search(r">=\s*([0-9]+(?:\.[0-9]+)*)", dep)
    ver = m.group(1) if m else "1.0"
    return ver if "." in ver else ver + ".0"

@pytest.fixture(autouse=True)
def _clean_pkg_cache(monkeypatch, tmp_path):
    import src.kernel.worker_package as wp
    monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(wp, "PKG_PATH", os.path.join(str(tmp_path), "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", os.path.join(str(tmp_path), "VERSION"))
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
    # 静态 jq 同样不联网：目录隔离到临时目录并关闭补下载（包内无 jq 时安装端回退在线包管理器）
    monkeypatch.setattr(wp, "JQ_BIN_DIR", os.path.join(str(tmp_path), "jq"))
    monkeypatch.setenv("GRAPE_JQ_BUNDLE", "0")
    yield

class TestWorkerPackage:
    def test_build_package_contents(self):
        from src.kernel.worker_package import build_package, MANIFEST
        p = build_package()
        assert os.path.isfile(p)
        tf = tarfile.open(p)
        names = tf.getnames()
        assert "grape-worker/VERSION" in names
        assert "grape-worker/SHA256SUMS" in names
        assert "grape-worker/src/kernel/config.py" in names
        assert "grape-worker/src/kernel/lock.py" in names
        assert "grape-worker/src/kernel/session_manager.py" in names
        assert "grape-worker/src/domains/runtime/engine/branch_guard.py" in names
        assert "grape-worker/src/__init__.py" in names
        assert "grape-worker/src/domains/runtime/engine/agent.py" in names
        assert "grape-worker/scripts/codearts_cli_data_provision.sh" in names
        assert "grape-worker/src/api/merge_gate.py" in names
        assert "grape-worker/src/api/contracts_wiring.py" in names
        assert "grape-worker/src/domains/runtime/engine/worktree_guard.py" in names
        assert "grape-worker/src/domains/runtime/agents/executor.py" in names
        assert "grape-worker/pyproject.toml" in names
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
        assert ok == len(sums)
        assert len(sums) >= 28
        assert any(k.endswith(".whl") for k in sums)

    def test_version_cache_hit_reuse(self):
        import src.kernel.worker_package as wp
        p1 = wp.build_package()
        mtime1 = os.path.getmtime(p1)
        p2 = wp.build_package()
        assert os.path.getmtime(p2) == mtime1

    def test_version_changes_rebuild(self):
        import src.kernel.worker_package as wp
        m1 = wp._manifest_version()
        cf = os.path.join(wp.ROOT, "src", "kernel", "config.py")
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
        m3 = wp._manifest_version()
        assert m3 == m1, "恢复内容后指纹应复原"

    def test_manifest_files_exist(self):
        from src.kernel.worker_package import MANIFEST, ROOT
        for item in MANIFEST:
            path = os.path.join(ROOT, item)
            assert os.path.exists(path), f"manifest 项缺失: {item}"

    def test_worker_package_import_closure(self, tmp_path):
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
            "import src.kernel.config\n"
            "import src.kernel.mysql_compat\n"
            "import src.kernel.session_manager\n"
            "import src.domains.runtime.engine.agent\n"
            "import src.domains.insight.observability.otel\n"
            "import src.kernel.prompt_builder\n"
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

    def _fake_downloader(self, tmp_path, calls):
        import src.kernel.worker_package as wp

        def _fake(dest, platform_args, py_version):
            calls.append((tuple(platform_args), py_version))
            os.makedirs(dest, exist_ok=True)
            for dep in wp.WORKER_DEPS:
                base = wp._dep_base_name(dep)
                name = f"{base}-{_dep_wheel_version(dep)}-py3-none-any.whl"
                with open(os.path.join(dest, name), "w", encoding="utf-8") as f:
                    f.write("dummy")
            return 0

        return _fake

    def test_downloads_per_platform_matrix(self, monkeypatch, tmp_path):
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
        marker = (wd / ".req-hash").read_text(encoding="utf-8").strip()
        assert marker == wp._wheels_cache_key("3.12")

    def test_single_platform_failure_nonfatal(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        monkeypatch.setattr(wp, "WHEELS_DIR", str(wd))
        calls = []

        def _fake(dest, platform_args, py_version):
            calls.append(tuple(platform_args))
            if "--platform" in platform_args and "win_amd64" in platform_args:
                return 1
            os.makedirs(dest, exist_ok=True)
            for dep in wp.WORKER_DEPS:
                name = f"{wp._dep_base_name(dep)}-{_dep_wheel_version(dep)}-py3-none-any.whl"
                with open(os.path.join(dest, name), "w", encoding="utf-8") as f:
                    f.write("dummy")
            return 0

        monkeypatch.setattr(wp, "_pip_download_wheels", _fake)
        wp._ensure_wheels("3.12")
        assert len(calls) == 3, "失败平台也应继续处理后续平台"
        assert (wd / ".req-hash").exists(), "失败后 marker 仍应写入（避免每次重试全量）"

    def test_cache_key_contains_platform_matrix(self):
        import src.kernel.worker_package as wp
        key = wp._wheels_cache_key("3.12")
        assert "manylinux2014_x86_64" in key
        assert "manylinux2014_aarch64" in key
        assert "win_amd64" in key

    def test_cache_key_contains_worker_deps(self, monkeypatch):
        import src.kernel.worker_package as wp
        old = wp._wheels_cache_key("3.12")
        monkeypatch.setattr(wp, "WORKER_DEPS",
                            [d for d in wp.WORKER_DEPS if not d.startswith("cubesandbox")])
        assert wp._wheels_cache_key("3.12") != old, \
            "WORKER_DEPS 变更必须改变缓存键，否则旧 marker 不会失效"

    def test_stale_cache_missing_dep_healed(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        monkeypatch.setattr(wp, "WHEELS_DIR", str(wd))
        (wd / "aiohttp-3.9.5-py3-none-any.whl").write_text("x", encoding="utf-8")
        (wd / ".req-hash").write_text(wp._wheels_cache_key("3.12"), encoding="utf-8")
        calls = []
        monkeypatch.setattr(wp, "_pip_download_wheels", self._fake_downloader(tmp_path, calls))
        wp._ensure_wheels("3.12")
        assert calls, "缺依赖的命中缓存不应短路，必须重新下载"
        assert not wp._missing_dep_wheels(str(wd)), "重下后依赖应齐备"
        n = len(calls)
        wp._ensure_wheels("3.12")
        assert len(calls) == n, "自愈成功后的下一次调用应命中缓存短路，不再全量重下"
        assert (wd / ".req-hash").read_text(encoding="utf-8").strip() == \
            wp._wheels_cache_key("3.12")

    def test_missing_dep_wheels_detection(self, tmp_path):
        import src.kernel.worker_package as wp
        wd = tmp_path / "wheels"
        wd.mkdir()
        assert wp._missing_dep_wheels(str(wd)) == list(wp.WORKER_DEPS), "空目录全部缺失"
        (wd / "cubesandbox-0.8.0-py3-none-any.whl").write_text("x", encoding="utf-8")
        assert "cubesandbox>=0.7" not in wp._missing_dep_wheels(str(wd))
        assert "aiohttp>=3.9" in wp._missing_dep_wheels(str(wd))

class TestWorkerDependencyConsistency:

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
        declarations = self._declarations()
        for source, specs in declarations.items():
            assert "cryptography" in self._names(specs), f"{source} 未声明 cryptography"

    def test_ruff_declared_in_all_worker_install_paths(self):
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
        import src.kernel.worker_package as wp
        monkeypatch.setattr(wp, "PYPROJECT_PATH", str(tmp_path / "missing.toml"))
        monkeypatch.setattr(wp, "_wheel_download_requirements", lambda: ["demo==1"])
        first = wp._requirements_hash()
        monkeypatch.setattr(wp, "_wheel_download_requirements", lambda: ["demo==2"])
        assert first != wp._requirements_hash()

    def test_offline_wheel_bundle_covers_pymysql_and_cryptography(self):
        import src.kernel.worker_package as wp
        names = self._names(wp._wheel_download_requirements())
        assert "pymysql" in names, "离线 wheel 下载集缺 pymysql"
        assert "cryptography" in names, "离线 wheel 下载集缺 cryptography（caching_sha2_password）"
        platforms = [p for p, _ in wp.WHEEL_PLATFORMS]
        assert platforms == ["manylinux2014_x86_64", "manylinux2014_aarch64", "win_amd64"]


class TestGrapeCliWheel:
    def test_other_wheels_untouched_during_grape_build(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        from types import SimpleNamespace

        click_whl = tmp_path / "click-8.1.7-py3-none-any.whl"
        click_whl.write_text("click-bytes", encoding="utf-8")
        (tmp_path / "grape-1.0.0-py3-none-any.whl").write_text("g", encoding="utf-8")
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
        assert called == []
        assert click_whl.read_text(encoding="utf-8") == "click-bytes"

    def test_builds_wheel_when_missing(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        from types import SimpleNamespace
        events = []

        def _fake_git(args):
            events.append("git:" + args[3])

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
        from src.kernel.worker_package import normalize_worker_version
        old_format = "h-abc123def4567890-w111-p222"
        new_format = "h-abc123def456"
        assert normalize_worker_version(old_format) == normalize_worker_version(new_format)

class TestFindPythonsByArch:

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

    def test_scan_pythons_parses_both_naming_formats(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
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
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "aarch64", "apple-darwin")
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        broken = os.path.join(str(uv_dir), "cpython-3.13.0-x86_64-unknown-linux-gnu")
        os.makedirs(os.path.join(broken, "lib", "python3.13"), exist_ok=True)
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        found = wp._scan_pythons()
        assert "x86_64" in found
        assert "aarch64" not in found, "非 linux standalone 不应进入打包候选"

    def test_find_pythons_installs_missing_arch_via_uv(self, monkeypatch, tmp_path):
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
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "empty_uv"
        uv_dir.mkdir()
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)
        assert wp._find_pythons() == {}

class TestBundlePythonByArch:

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
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        self._make_python(uv_dir, "3.11.15", "aarch64", "unknown-linux-gnu")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)
        p = wp.build_package()
        tf = tarfile.open(p)
        names = tf.getnames()
        tf.close()
        assert any(n.startswith("grape-worker/python-x86_64/") for n in names), "缺 python-x86_64/ 目录"
        assert any(n.startswith("grape-worker/python-aarch64/") for n in names), "缺 python-aarch64/ 目录"
        assert any(n.endswith("python-x86_64/bin/python3") for n in names), "x86_64 解释器可执行文件缺失"
        assert not any(n.startswith("grape-worker/python/") for n in names), "不应再有 python/ 单目录"

    def test_python_fingerprint_includes_all_arches(self, monkeypatch, tmp_path):
        import src.kernel.worker_package as wp
        uv_dir = tmp_path / "uv_python"
        uv_dir.mkdir()
        self._make_python(uv_dir, "3.12.8", "x86_64", "unknown-linux-gnu")
        self._make_python(uv_dir, "3.11.15", "aarch64", "unknown-linux-gnu")
        monkeypatch.setattr(wp, "UV_PYTHON_DIR", str(uv_dir))
        monkeypatch.setattr(wp.shutil, "which", lambda name: None)
        found1 = wp._find_pythons()
        f1 = wp._pythons_fingerprint(found1)
        aarch = found1["aarch64"]
        with open(os.path.join(aarch, "lib", "python3.11", "os.py"), "a", encoding="utf-8") as f:
            f.write("# touch\n")
        f2 = wp._pythons_fingerprint(wp._find_pythons())
        assert f1 != f2, "任一架构 python 变化应触发指纹变化"

def test_manifest_covers_worktree_guard_deps():
    import pathlib
    import re

    from src.kernel.worker_package import MANIFEST

    txt = pathlib.Path("src/domains/runtime/engine/worktree_guard.py").read_text(encoding="utf-8")
    deps = set(re.findall(r"from\s+src\.api\.([a-zA-Z0-9_]+)\s+import", txt))
    assert deps, "worktree_guard 应至少懒加载一个 src.api 依赖（否则本守卫失效）"
    missing = [d for d in sorted(deps) if f"src/api/{d}.py" not in MANIFEST]
    assert not missing, f"worker MANIFEST missing worktree_guard deps: {missing}"

class TestManifestCodegraphInstaller:

    def test_manifest_contains_install_codegraph(self):
        from src.kernel.worker_package import MANIFEST, ROOT
        assert "scripts/install-codegraph.sh" in MANIFEST
        assert os.path.isfile(os.path.join(ROOT, "scripts", "install-codegraph.sh"))

class TestRuntimeStateExclusion:

    def test_is_runtime_state_file_rules(self):
        from src.kernel.worker_package import _is_runtime_state_file as f

        import os as _os

        import src.kernel.worker_package as wp

        for name in ("x.log", "sessions.db", "a.db-wal",
                     "run.pid", "app.sock", "card_mode.json", "im_state.json",
                     "runtime_state.json", "status.json", "x.tmp", "m.pyc"):
            assert f("", name) is True, f"应排除: {name}"

        data_dir = _os.path.join(wp.ROOT, "src", "domains", "runtime", "data")
        assert f(data_dir, "im_dingtalk_card_mode") is True
        assert f(_os.path.join(wp.ROOT, "src", "domains", "runtime"), "im_dingtalk_card_mode") is False

        for name in ("models.json", "modes.json", "config.json", "engine.py",
                     "pyproject.toml", "MANIFEST", "schema.json"):
            assert f("", name) is False, f"不应排除: {name}"

    def test_manifest_version_ignores_runtime_state(self):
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

        assert wp._tar_filter(ti("grape-worker/src/domains/runtime/data/card_mode.json")) is None
        assert wp._tar_filter(ti("grape-worker/src/domains/runtime/logs/x.log")) is None
        assert wp._tar_filter(ti("grape-worker/src/domains/runtime/sessions.db")) is None
        assert wp._tar_filter(ti("grape-worker/src/domains/__pycache__/a.pyc")) is None
        for name in ("grape-worker/src/domains/runtime/engine/agent.py",
                     "grape-worker/src/domains/runtime/config/models.json",
                     "grape-worker/VERSION", "grape-worker/pyproject.toml"):
            assert wp._tar_filter(ti(name)) is not None, f"不应排除: {name}"

    def test_manifest_ignores_backup_artifacts(self):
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
        from src.kernel.worker_package import build_package
        import tarfile as _tf

        pkg = build_package()
        with _tf.open(pkg) as tf:
            names = tf.getnames()
        leaked = [n for n in names if "/data/" in n or n.endswith((".db", ".log", ".pid"))]
        assert not leaked, f"包内不应含运行期状态: {leaked[:5]}"

