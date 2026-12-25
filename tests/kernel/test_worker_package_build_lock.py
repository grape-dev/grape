"""worker 包构建的跨进程互斥回归。

2026-11-19 事故：/opt/grape/data/cache/worker-package/grape-worker.tar.gz 变成 79MB 的坏包
（`gzip: invalid compressed data--length error`，tar 解不开）。四个进程（mgmt/event/
worker/insight）都会调 build_package()，进程内 threading.Lock 挡不住跨进程：
多个进程同时往同一个 `PKG_PATH + ".tmp"` 写 gzip 流 → 包被交叉覆盖成截断文件。
"""
import io
import os
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src/kernel/worker_package.py"


def test_cross_process_lock_serializes(tmp_path):
    """两个独立进程同时进 _crossproc_lock，进入时刻必须串行（不重叠）。"""
    code = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "import src.kernel.worker_package as wp\n"
        f"wp.CACHE_DIR = {str(tmp_path)!r}\n"
        f"wp.PKG_PATH = {str(tmp_path / 'grape-worker.tar.gz')!r}\n"
        "with wp._crossproc_lock():\n"
        "    print('enter', time.time(), flush=True)\n"
        "    time.sleep(0.6)\n"
        "print('leave', time.time(), flush=True)\n"
    )

    env = {**os.environ, "PYTHONPATH": str(REPO)}
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=str(REPO), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
             for _ in range(2)]
    outs = [p.communicate(timeout=120)[0] for p in procs]
    for p, out in zip(procs, outs):
        assert p.returncode == 0, f"rc={p.returncode}\n{out[-1500:]}"

    enters = sorted(float(line.split()[1]) for out in outs for line in out.splitlines()
                    if line.startswith("enter "))
    assert len(enters) == 2, outs
    # 串行时第二个进程要等第一个释放（0.6s）——间隔必然 > 0.5s
    assert enters[1] - enters[0] > 0.5, f"两次进入未串行: {enters}"


def test_same_process_threads_use_distinct_tmp(monkeypatch, tmp_path):
    """同进程双线程并发构建各写各自的临时包，不得共用同一 tmp 互相截断。

    routes/runtime.py 允许并发（最多 5）调用 build_package；只按 pid 命名临时包会让
    两个线程写同一文件、互相 os.replace 半包。这里用两个线程真实构建，记录每次
    `tarfile.open(..., "w:gz")` 用到的临时包路径，断言二者不同且最终产物可解。
    """
    import src.kernel.worker_package as wp

    cache = tmp_path
    monkeypatch.setattr(wp, "CACHE_DIR", str(cache))
    monkeypatch.setattr(wp, "PKG_PATH", str(cache / "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", str(cache / "VERSION"))
    monkeypatch.setattr(wp, "WHEELS_DIR", str(cache / "wheels"))
    (cache / "wheels").mkdir()
    monkeypatch.setattr(wp, "MANIFEST", ["pyproject.toml"])
    monkeypatch.setattr(wp, "_find_pythons", lambda: {})
    monkeypatch.setattr(wp, "_ensure_wheels", lambda py_version="": str(cache / "wheels"))
    monkeypatch.setattr(wp, "_ensure_grape_cli_wheel", lambda d: d)
    monkeypatch.setattr(wp, "package_version", lambda force=False: "h-fixed")
    monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "h-fixed")
    # 强制两个线程都走真实整包写 + 提交替换（绕过缓存命中短路）
    monkeypatch.setattr(wp, "_cache_is_current", lambda: False)
    monkeypatch.setattr(wp, "_cache_usable_cheap", lambda *a, **k: False)

    tmp_names: list[str] = []
    lock = threading.Lock()
    orig_open = wp.tarfile.open

    def _open(name, mode="r", *a, **k):
        if mode == "w:gz":
            with lock:
                tmp_names.append(str(name))
        return orig_open(name, mode, *a, **k)

    monkeypatch.setattr(wp.tarfile, "open", _open)

    results: list[str] = []
    errors: list[BaseException] = []

    def _build():
        try:
            results.append(wp.build_package())
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=_build) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert not errors, errors
    assert len(results) == 2, results
    assert len(set(tmp_names)) == 2, f"两个线程共用了同一临时包路径: {tmp_names}"
    with tarfile.open(cache / "grape-worker.tar.gz", "r:gz") as tar:
        names = set(tar.getnames())
    assert "grape-worker/VERSION" in names, names
    assert "grape-worker/SHA256SUMS" in names, names


def _isolated_wp(monkeypatch, cache):
    import src.kernel.worker_package as wp
    monkeypatch.setattr(wp, "CACHE_DIR", str(cache))
    monkeypatch.setattr(wp, "PKG_PATH", str(cache / "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", str(cache / "VERSION"))
    monkeypatch.setattr(wp, "WHEELS_DIR", str(cache / "wheels"))
    (cache / "wheels").mkdir()
    monkeypatch.setattr(wp, "MANIFEST", ["pyproject.toml"])
    monkeypatch.setattr(wp, "_find_pythons", lambda: {})
    monkeypatch.setattr(wp, "_ensure_wheels", lambda py_version="": str(cache / "wheels"))
    monkeypatch.setattr(wp, "_ensure_grape_cli_wheel", lambda d: d)
    monkeypatch.setattr(wp, "package_version", lambda force=False: "h-fixed")
    monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "h-fixed")
    return wp


def test_second_build_reuses_cached_package(monkeypatch, tmp_path):
    """同版本二次构建命中缓存：不重写 PKG（mtime 不变）。"""
    wp = _isolated_wp(monkeypatch, tmp_path)
    p1 = wp.build_package()
    mtime1 = os.path.getmtime(p1)
    p2 = wp.build_package()
    assert p1 == p2
    assert os.path.getmtime(p2) == mtime1, "缓存命中路径仍重写了安装包（应直接复用）"


def test_cache_usable_cheap_rejects_empty_stamp(monkeypatch, tmp_path):
    """包内 VERSION 戳读不到（空串）不得判定可复用：无法验证代码/依赖指纹。

    提交阶段若把空戳当可用，会丢弃本进程刚构建、自校验一致的包，转而复用缓存目录里
    一个无法验证的旧包（升级窗口期旧进程产出旧戳包的同一失效面）。
    """
    wp = _isolated_wp(monkeypatch, tmp_path)
    pkg = tmp_path / "grape-worker.tar.gz"
    pkg.write_bytes(b"pkg")
    (tmp_path / "VERSION").write_text("h-fixed", encoding="utf-8")
    token = wp._pkg_file_token(str(pkg))
    assert wp._cache_usable_cheap("h-fixed", "h-fixed", "", token) is False, \
        "空戳被判为可复用（会换回无法验证的缓存包）"
    assert wp._cache_usable_cheap("h-fixed", "h-fixed", "h-fixed", token) is True


def test_cache_usable_cheap_rejects_replaced_pkg_file(monkeypatch, tmp_path):
    """取戳后 PKG 被并发替换：锁内复核文件身份不一致，不得把对方包判为命中。

    取戳（``_cached_pkg_code_version``）在锁外、复核在锁内；另一进程在两步之间把
    ``PKG_PATH`` 换成包内戳不同的包并写入相同 VERSION 时，只用锁外读到的戳判定会让
    本线程返回对方的坏包、删掉自己刚构建的 tmp。这里在提交锁内注入替换，断言
    ``build_package`` 最终落盘的是本进程构建的包（内含 ``code_ver``）。
    """
    import tarfile

    wp = _isolated_wp(monkeypatch, tmp_path)
    monkeypatch.setattr(wp, "_cache_is_current", lambda: False)
    # 先构建出一个 stamp == code_ver 的可用缓存包
    wp.build_package()

    def _bad_pkg(path):
        with tarfile.open(path, "w:gz") as tar:
            data = b"bad-stamp"
            info = tarfile.TarInfo("grape-worker/VERSION")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    real_cleanup = wp._cleanup_stale_tmp

    def _cleanup_and_swap():
        real_cleanup()
        # 模拟另一进程在「取戳 → 锁内复核」之间替换 PKG_PATH（同为 ver 的新包）
        tmp_bad = str(tmp_path / "other.tar.gz")
        _bad_pkg(tmp_bad)
        os.replace(tmp_bad, wp.PKG_PATH)

    monkeypatch.setattr(wp, "_cleanup_stale_tmp", _cleanup_and_swap)

    pkg = wp.build_package()

    with tarfile.open(pkg, "r:gz") as tar:
        stamp = tar.extractfile("grape-worker/VERSION").read().decode().strip()
    assert stamp == "h-fixed", f"返回了并发替换的坏包（stamp={stamp!r}），未按身份令牌重写"


def test_failed_build_removes_its_tmp(monkeypatch, tmp_path):
    """整包写途中断失败后，本次临时包必须被清理，不在缓存目录留半截文件。"""
    wp = _isolated_wp(monkeypatch, tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("write sha256sums boom")

    monkeypatch.setattr(wp, "_write_sha256sums", _boom)
    try:
        wp.build_package()
    except RuntimeError:
        pass
    else:  # pragma: no cover - 期望抛错
        raise AssertionError("构建失败未抛出")
    leftovers = [n for n in os.listdir(tmp_path) if ".tmp." in n]
    assert leftovers == [], f"失败后残留临时包: {leftovers}"


def test_build_tmp_path_is_pid_unique():
    """锁之外的第二道防线：临时文件名带 pid（并发构建互不截断）。

    dev 演进（同进程多线程并发）：tmp 名在 pid 之外再带 threading.get_ident()，
    断言放宽为「含 pid 段」并保留原子替换/入口清理两道防线断言。
    """
    src = SRC.read_text(encoding="utf-8")
    assert 'tmp = f"{pkg_path}.tmp.{os.getpid()}.' in src, "临时文件名未按 pid 唯一化"
    assert 'os.replace(tmp, pkg_path)' in src, "构建结果未做原子替换"
    assert "_cleanup_stale_tmp(pkg_path)" in src, "构建入口未清理其它进程遗留的临时包"


def test_parallel_build_package_produces_readable_archive(tmp_path):
    """Spec AC#4：真实并发 build_package() 不得产出截断包（gzip/tar 可解且清单齐全）。

    两个子进程在同一 CACHE_DIR/PKG_PATH 上真实构建（禁用网络类依赖：
    `_find_pythons`/`_ensure_wheels`/grape-cli wheel 全部打桩），构建完各自
    用 tarfile 打开产物；过程经历跨进程 flock，最终文件必须含 VERSION/SHA256SUMS。
    """
    code = f'''
import os, sys, tarfile
sys.path.insert(0, {str(REPO)!r})
import src.kernel.worker_package as wp
cache = {str(tmp_path)!r}
wp.CACHE_DIR = cache
wp.PKG_PATH = os.path.join(cache, 'grape-worker.tar.gz')
wp.VERSION_PATH = os.path.join(cache, 'VERSION')
wp.WHEELS_DIR = os.path.join(cache, 'wheels')
os.makedirs(wp.WHEELS_DIR, exist_ok=True)
wp.MANIFEST = ['pyproject.toml']
wp._find_pythons = lambda: {{}}
wp._ensure_wheels = lambda py_version='': wp.WHEELS_DIR
wp._ensure_grape_cli_wheel = lambda whl_dir: whl_dir
# 每个进程版本号不同，强制两者都走重建路径（避免缓存命中短路）
wp.package_version = lambda force=False: 'h-' + str(os.getpid())
wp._compute_worker_code_version = lambda: 'h-' + str(os.getpid())
pkg = wp.build_package()
with tarfile.open(pkg, 'r:gz') as tar:
    names = set(tar.getnames())
assert 'grape-worker/VERSION' in names, names
assert 'grape-worker/SHA256SUMS' in names, names
print('archive-ok', flush=True)
'''
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code], cwd=str(REPO), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for _ in range(2)
    ]
    outs = [p.communicate(timeout=180)[0] for p in procs]
    for p, out in zip(procs, outs):
        assert p.returncode == 0, f"rc={p.returncode}\n{out[-2000:]}"
        assert "archive-ok" in out, out[-2000:]

    final_pkg = tmp_path / "grape-worker.tar.gz"
    with tarfile.open(final_pkg, "r:gz") as tar:
        names = set(tar.getnames())
    assert "grape-worker/VERSION" in names, names
    assert "grape-worker/SHA256SUMS" in names, names


def _isolated_wp(monkeypatch, tmp_path):
    """把 worker_package 缓存面隔离到 tmp（不动真实 data/cache），并停掉网络类副作用。"""
    import src.kernel.worker_package as wp
    monkeypatch.setattr(wp, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(wp, "PKG_PATH", os.path.join(str(tmp_path), "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", os.path.join(str(tmp_path), "VERSION"))
    monkeypatch.setattr(wp, "WHEELS_DIR", os.path.join(str(tmp_path), "wheels"))
    os.makedirs(wp.WHEELS_DIR, exist_ok=True)
    monkeypatch.setattr(wp, "_find_pythons", lambda: {})
    monkeypatch.setattr(wp, "_ensure_wheels", lambda py_version="": wp.WHEELS_DIR)
    monkeypatch.setattr(wp, "_ensure_grape_cli_wheel", lambda whl_dir: whl_dir)
    return wp


class TestBackgroundSingleFlight:
    """Issue #6923：后台构建单飞 + 在途合并（同一时刻至多一个构建）。

    并发调用 start_background_build 时只登记一次构建；等待方共享同一结果
    （state 收敛为 ok / failed），不会各自再起构建。
    """

    def test_concurrent_start_builds_merge_into_one(self, monkeypatch, tmp_path):
        wp = _isolated_wp(monkeypatch, tmp_path)
        monkeypatch.setattr(wp, "MANIFEST", ["pyproject.toml"])
        calls = []
        lock = threading.Lock()

        def _fake_build():
            with lock:
                calls.append(time.monotonic())
            time.sleep(0.3)
            return wp.PKG_PATH

        monkeypatch.setattr(wp, "build_package", _fake_build)
        results = []
        threads = [threading.Thread(target=lambda: results.append(wp.start_background_build()))
                   for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert len(calls) == 1, f"并发应合并为一次构建，实际 {len(calls)} 次"
        assert results, "start_background_build 未返回状态"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and wp.background_build_status()["state"] != "ok":
            time.sleep(0.05)
        assert wp.background_build_status()["state"] == "ok", wp.background_build_status()

    def test_failed_build_reports_failed_state(self, monkeypatch, tmp_path):
        wp = _isolated_wp(monkeypatch, tmp_path)

        def _boom():
            raise RuntimeError("wheel download exploded")

        monkeypatch.setattr(wp, "build_package", _boom)
        wp.start_background_build()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and wp.background_build_status()["state"] == "building":
            time.sleep(0.05)
        st = wp.background_build_status()
        assert st["state"] == "failed", st
        assert "wheel download exploded" in st["error"], st

    def test_start_build_is_idempotent_while_in_flight(self, monkeypatch, tmp_path):
        """构建在飞时重复登记是 no-op（等待方合并到同一结果），不再起线程。"""
        wp = _isolated_wp(monkeypatch, tmp_path)
        started = threading.Event()
        release = threading.Event()

        def _slow_build():
            started.set()
            release.wait(timeout=30)
            return wp.PKG_PATH

        monkeypatch.setattr(wp, "build_package", _slow_build)
        first = wp.start_background_build()
        assert started.wait(timeout=30)
        again = wp.start_background_build()
        assert again["state"] == "building", again
        release.set()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and wp.background_build_status()["state"] != "ok":
            time.sleep(0.05)
        assert wp.background_build_status()["state"] == "ok"


class TestBackgroundSingleFlightLiveness:
    """Issue #6923 复审：单飞闩锁必须有存活期与异常复位。

    闩锁只由构建线程走到成功/失败时清除；构建挂住（pip 下载 / uv python install 无总超时）
    或线程以 BaseException 退出时闩锁永久闭合——后续每次下载都合并到永不结束的构建，
    有包时无限发上一版、无包时永久 503，直至进程重启。以下用例正对这两条失效路径。
    """

    def test_stuck_latch_is_taken_over(self, monkeypatch, tmp_path):
        wp = _isolated_wp(monkeypatch, tmp_path)
        monkeypatch.setattr(wp, "_BG_BUILD_STALE_SECONDS", 0.0)
        monkeypatch.setattr(wp, "_bg_build_state",
                            {"state": "building", "since": time.monotonic() - 3600,
                             "gen": 1, "error": ""})
        started = threading.Event()
        release = threading.Event()
        calls = []

        def _slow_build():
            calls.append(1)
            started.set()
            release.wait(timeout=30)
            return wp.PKG_PATH

        monkeypatch.setattr(wp, "build_package", _slow_build)
        st = wp.start_background_build()
        assert started.wait(timeout=30), "卡死闩锁未被接管：新构建没有起来"
        assert len(calls) == 1
        assert st["state"] == "building" and st["gen"] == 2, st
        release.set()

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_base_exception_releases_latch(self, monkeypatch, tmp_path):
        wp = _isolated_wp(monkeypatch, tmp_path)
        monkeypatch.setattr(wp, "_bg_build_state",
                            {"state": "idle", "since": 0.0, "gen": 0, "error": ""})

        def _abort():
            raise SystemExit("collector stopped")

        monkeypatch.setattr(wp, "build_package", _abort)
        assert wp.start_background_build()["state"] == "building"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and wp.background_build_status()["state"] == "building":
            time.sleep(0.05)
        st = wp.background_build_status()
        assert st["state"] == "failed", st
        assert "SystemExit" in st["error"], st

    def test_superseded_build_cannot_clear_latch(self, monkeypatch, tmp_path):
        wp = _isolated_wp(monkeypatch, tmp_path)
        monkeypatch.setattr(wp, "_bg_build_state",
                            {"state": "building", "since": time.monotonic(), "gen": 5, "error": ""})
        wp._finish_bg_build(4, "ok", "")
        assert wp.background_build_status()["state"] == "building", "被接管代的迟到完成清掉了新闩锁"
        wp._finish_bg_build(5, "failed", "boom")
        st = wp.background_build_status()
        assert st["state"] == "failed" and st["error"] == "boom", st


class TestRebuildTriggerStamp:
    """Issue #6923：缓存戳口径拆分——重建触发戳只对包内容真实输入做哈希。

    无关输入（全量 package_version 的 git commit 等组分）不再进入缓存戳比对；
    wheels / python / 打包器自身 / 代码版本变化仍触发重建。
    """

    def _prime_cache(self, monkeypatch, tmp_path):
        wp = _isolated_wp(monkeypatch, tmp_path)
        monkeypatch.setattr(wp, "MANIFEST", ["pyproject.toml"])
        monkeypatch.setattr(wp, "package_version", lambda force=False: "git-irrelevant")
        monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "h-code1")
        monkeypatch.setattr(wp, "_scan_pythons", lambda: {})
        monkeypatch.setattr(wp, "_wheels_fingerprint", lambda: "wheels1")
        pkg = wp.build_package()
        assert os.path.isfile(pkg)
        return wp

    def _rebuild_counter(self, monkeypatch, wp):
        """以 _cleanup_stale_tmp（仅重建路径调用）为重建哨兵。"""
        calls = []
        real = wp._cleanup_stale_tmp

        def _spy():
            calls.append(1)
            real()

        monkeypatch.setattr(wp, "_cleanup_stale_tmp", _spy)
        return calls

    def test_unrelated_full_version_change_keeps_cache(self, monkeypatch, tmp_path):
        """全量 package_version（含 git commit 等无关组分）变化不再触发重建。"""
        wp = self._prime_cache(monkeypatch, tmp_path)
        rebuilds = self._rebuild_counter(monkeypatch, wp)
        # 模拟「与包内容无关的源码变更」：全量版本号（git commit 组分）变化
        monkeypatch.setattr(wp, "package_version", lambda force=False: "git-othercommit")
        p2 = wp.build_package()
        assert p2 == wp.PKG_PATH
        assert not rebuilds, "无关版本变更不应重建缓存包"

    def test_wheel_change_triggers_rebuild(self, monkeypatch, tmp_path):
        wp = self._prime_cache(monkeypatch, tmp_path)
        rebuilds = self._rebuild_counter(monkeypatch, wp)
        monkeypatch.setattr(wp, "_wheels_fingerprint", lambda: "wheels2")
        wp.build_package()
        assert rebuilds, "wheels 变化应触发重建"

    def test_code_change_triggers_rebuild(self, monkeypatch, tmp_path):
        """代码版本（manifest）变化仍触发重建——worker 自更新语义不变。"""
        wp = self._prime_cache(monkeypatch, tmp_path)
        rebuilds = self._rebuild_counter(monkeypatch, wp)
        monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "h-code2")
        wp.build_package()
        assert rebuilds, "代码变化应触发重建"

    def test_cache_stamp_stale_detection(self, monkeypatch, tmp_path):
        wp = self._prime_cache(monkeypatch, tmp_path)
        assert not wp.cache_stamp_stale(), "缓存就绪时不应报 stale"
        monkeypatch.setattr(wp, "_wheels_fingerprint", lambda: "wheels2")
        assert wp.cache_stamp_stale(), "输入失配后应报 stale"
