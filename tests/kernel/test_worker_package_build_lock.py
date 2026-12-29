import io
import os
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src/kernel/worker_package.py"


def test_cross_process_lock_serializes(tmp_path):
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
    assert enters[1] - enters[0] > 0.5, f"两次进入未串行: {enters}"


def test_same_process_threads_use_distinct_tmp(monkeypatch, tmp_path):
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
    monkeypatch.setattr(wp, "package_version", lambda force=False, **kw: "h-fixed")
    monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "h-fixed")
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
        except BaseException as e:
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
    monkeypatch.setattr(wp, "package_version", lambda force=False, **kw: "h-fixed")
    monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "h-fixed")
    return wp


def test_second_build_reuses_cached_package(monkeypatch, tmp_path):
    wp = _isolated_wp(monkeypatch, tmp_path)
    p1 = wp.build_package()
    mtime1 = os.path.getmtime(p1)
    p2 = wp.build_package()
    assert p1 == p2
    assert os.path.getmtime(p2) == mtime1, "缓存命中路径仍重写了安装包（应直接复用）"


def test_cache_usable_cheap_rejects_empty_stamp(monkeypatch, tmp_path):
    wp = _isolated_wp(monkeypatch, tmp_path)
    pkg = tmp_path / "grape-worker.tar.gz"
    pkg.write_bytes(b"pkg")
    (tmp_path / "VERSION").write_text("h-fixed", encoding="utf-8")
    token = wp._pkg_file_token(str(pkg))
    assert wp._cache_usable_cheap("h-fixed", "h-fixed", "", token) is False, \
        "空戳被判为可复用（会换回无法验证的缓存包）"
    assert wp._cache_usable_cheap("h-fixed", "h-fixed", "h-fixed", token) is True


def test_cache_usable_cheap_rejects_replaced_pkg_file(monkeypatch, tmp_path):
    import tarfile

    wp = _isolated_wp(monkeypatch, tmp_path)
    monkeypatch.setattr(wp, "_cache_is_current", lambda: False)
    wp.build_package()

    def _bad_pkg(path):
        with tarfile.open(path, "w:gz") as tar:
            data = b"bad-stamp"
            info = tarfile.TarInfo("grape-worker/VERSION")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    real_cleanup = wp._cleanup_stale_tmp

    def _cleanup_and_swap(*a, **k):
        real_cleanup()
        tmp_bad = str(tmp_path / "other.tar.gz")
        _bad_pkg(tmp_bad)
        os.replace(tmp_bad, wp.PKG_PATH)

    monkeypatch.setattr(wp, "_cleanup_stale_tmp", _cleanup_and_swap)

    pkg = wp.build_package()

    with tarfile.open(pkg, "r:gz") as tar:
        stamp = tar.extractfile("grape-worker/VERSION").read().decode().strip()
    assert stamp == "h-fixed", f"返回了并发替换的坏包（stamp={stamp!r}），未按身份令牌重写"


def test_failed_build_removes_its_tmp(monkeypatch, tmp_path):
    wp = _isolated_wp(monkeypatch, tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("write sha256sums boom")

    monkeypatch.setattr(wp, "_write_sha256sums", _boom)
    try:
        wp.build_package()
    except RuntimeError:
        pass
    else:
        raise AssertionError("构建失败未抛出")
    leftovers = [n for n in os.listdir(tmp_path) if ".tmp." in n]
    assert leftovers == [], f"失败后残留临时包: {leftovers}"


def test_parallel_build_package_produces_readable_archive(tmp_path):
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


def test_build_writes_stamp_marker_and_fast_hit_skips_tar_scan(monkeypatch, tmp_path):
    wp = _isolated_wp(monkeypatch, tmp_path)
    monkeypatch.setattr(wp, "_cached_code_version", "")
    monkeypatch.setattr(wp, "_cached_code_version_ts", 0.0)
    calls: list[str] = []
    orig_open = wp.tarfile.open

    def _open(name, mode="r", *a, **k):
        calls.append(mode)
        return orig_open(name, mode, *a, **k)

    monkeypatch.setattr(wp.tarfile, "open", _open)
    p1 = wp.build_package()
    marker = wp._stamp_marker_path()
    assert os.path.isfile(marker) and os.path.getsize(marker) > 0, "构建后未写缓存戳"
    mtime1 = os.path.getmtime(p1)
    n_before = len(calls)
    p2 = wp.build_package()
    assert p2 == p1 and os.path.getmtime(p2) == mtime1
    assert len(calls) == n_before, f"缓存命中路径仍打开 tar: {calls[n_before:]}"


def test_concurrent_cache_miss_builds_package_once(monkeypatch, tmp_path):
    """单飞行为：两个线程同时缓存未命中，只构建一次，双方复用同一结果。"""
    wp = _isolated_wp(monkeypatch, tmp_path)
    builds = []
    lock = threading.Lock()
    orig_open = wp.tarfile.open

    def _open(name, mode="r", *a, **k):
        if mode == "w:gz":
            with lock:
                builds.append(str(name))
        return orig_open(name, mode, *a, **k)

    monkeypatch.setattr(wp.tarfile, "open", _open)

    barrier = threading.Barrier(2)
    results, errors = [], []

    def _run():
        try:
            barrier.wait(timeout=10)
            results.append(wp.build_package())
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert len(results) == 2 and len(set(results)) == 1, results
    assert len(builds) == 1, f"缓存未命中并发触发了多次构建: {builds}"


def test_variant_marker_does_not_overwrite_default_marker(monkeypatch, tmp_path):
    """windows 变体只写自己的 marker，不能刷新默认 Linux 缓存戳。"""
    wp = _isolated_wp(monkeypatch, tmp_path)
    default_pkg = wp.build_package()
    default_marker = tmp_path / ".rebuild-stamp"
    marker_before = default_marker.read_text(encoding="utf-8")
    mtime_before = os.path.getmtime(default_pkg)

    win_pkg = wp.build_package(platform="windows")
    assert win_pkg.endswith("grape-worker-windows.tar.gz")
    assert Path(win_pkg).is_file()
    assert (tmp_path / ".rebuild-stamp-windows").read_text(encoding="utf-8")
    assert default_marker.read_text(encoding="utf-8") == marker_before
    assert os.path.getmtime(default_pkg) == mtime_before


def test_marker_and_package_version_use_same_built_code_version(monkeypatch, tmp_path):
    wp = _isolated_wp(monkeypatch, tmp_path)
    pkg = wp.build_package()
    marker = (tmp_path / ".rebuild-stamp").read_text(encoding="utf-8").strip()
    with tarfile.open(pkg, "r:gz") as tar:
        version = tar.extractfile("grape-worker/VERSION").read().decode("utf-8").strip()
    assert marker.endswith(":" + version), (marker, version)
