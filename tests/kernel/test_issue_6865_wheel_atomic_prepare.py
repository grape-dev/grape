"""Issue #6865 R2/R5：wheels 准备的非破坏性原子写入回归。

整改前 ``_ensure_wheels_impl`` 会先删掉 ``WHEELS_DIR`` 下全部 ``.whl``（含
``grape-*.whl``）再重下；并发构建在「准备 grape wheel」与「快照」之间可能被另一
进程删掉 grape-cli 轮子，于是快照/包缺失该 wheel（离线安装静默回退或失败）。
整改后准备走私有 staging → 逐文件 ``os.replace``，只回收同标签组内被更高版本取代
的旧 wheel，且不再新增锁对象（R5）。这里固化三条行为：
- 同 Python/ABI/平台标签组内只保留最高版本，旧版本被回收（包体积不再只增不减）；
- 不同 Python/ABI/平台标签的 wheel 永不互删（并发构建的目标版本各不同，删对方的
  兼容 wheel 会让其快照静默缺 wheel）；
- 快照硬链接固定替换前 inode，读到的是完整旧内容而非半替换内容。
"""
import errno
import os

import src.kernel.worker_package as wp


def _fake_pip_writer(name: str):
    def _fake(dest, platform_args, py_version):
        with open(os.path.join(dest, name), "wb") as f:
            f.write(b"downloaded")
        return 0
    return _fake


def test_ensure_wheels_impl_keeps_existing_wheels(monkeypatch, tmp_path):
    """重建（无 marker）不得删除共享目录既有 .whl：grape-cli 与依赖都在。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "grape_cli-1.0-py3-none-any.whl").write_bytes(b"grape")
    (wheels / "aiohttp-3.9.0-py3-none-any.whl").write_bytes(b"aiohttp")
    monkeypatch.setattr(wp, "WHEELS_DIR", str(wheels))
    monkeypatch.setattr(wp, "_pip_download_wheels",
                        _fake_pip_writer("fastapi-0.110.0-py3-none-any.whl"))
    monkeypatch.setattr(wp, "_build_local_wheel_git", lambda dest: True)

    wp._ensure_wheels_impl("3.12")

    names = set(os.listdir(wheels))
    assert "grape_cli-1.0-py3-none-any.whl" in names, \
        "准备阶段删掉了 grape-cli wheel（并发构建的快照会丢失该 wheel）"
    assert "aiohttp-3.9.0-py3-none-any.whl" in names, "准备阶段删掉了已有依赖 wheel"
    assert "fastapi-0.110.0-py3-none-any.whl" in names, "staging 下载的 wheel 未原子写入"
    assert not [n for n in os.listdir(tmp_path) if ".stage." in n], "staging 目录未清理"


def test_snapshot_pins_inode_across_atomic_replace(monkeypatch, tmp_path):
    """快照硬链接固定替换前 inode：并发 os.replace 后快照仍读到完整旧内容。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    target = wheels / "pkg-1.0-py3-none-any.whl"
    target.write_bytes(b"old-complete")
    snap, missing = wp._snapshot_wheels(str(wheels))
    assert not missing, "完整目录快照不应报告缺失 wheel"
    try:
        fresh = tmp_path / "fresh"
        fresh.write_bytes(b"new-complete")
        os.replace(str(fresh), str(target))  # 模拟另一构建原子替换同名 wheel
        snap_file = os.path.join(snap, "pkg-1.0-py3-none-any.whl")
        with open(snap_file, "rb") as f:
            assert f.read() == b"old-complete", \
                "快照未固定替换前 inode（可能读到半替换内容）"
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)


def test_snapshot_reports_wheel_that_cannot_be_linked_or_copied(monkeypatch, tmp_path):
    """硬链接与复制都失败的 wheel 必须进缺失清单：缺依赖的包不得静默写进缓存。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "good-1.0-py3-none-any.whl").write_bytes(b"ok")
    bad = wheels / "dep-1.0-py3-none-any.whl"
    bad.write_bytes(b"missing")

    real_link = os.link
    monkeypatch.setattr(
        wp.os, "link",
        lambda s, d: (_ for _ in ()).throw(OSError("link fail"))
        if os.path.basename(s) == "dep-1.0-py3-none-any.whl" else real_link(s, d))
    monkeypatch.setattr(
        wp.shutil, "copy2",
        lambda s, d: (_ for _ in ()).throw(OSError("copy fail")))
    snap, missing = wp._snapshot_wheels(str(wheels))
    try:
        assert missing == ["dep-1.0-py3-none-any.whl"], \
            "无法快照的 wheel 未进入缺失清单（会静默产出缺依赖的包）"
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)

def test_snapshot_raises_when_wheels_dir_unreadable(monkeypatch, tmp_path):
    """目录读取失败必须中止快照，而不是当作空目录产出零 wheel 的完整包。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "dep-1.0-py3-none-any.whl").write_bytes(b"missing")
    real_listdir = os.listdir
    monkeypatch.setattr(
        wp.os, "listdir",
        lambda p: (_ for _ in ()).throw(OSError("permission denied"))
        if str(p) == str(wheels) else real_listdir(p))

    import pytest
    with pytest.raises(RuntimeError):
        wp._snapshot_wheels(str(wheels))
    assert not [n for n in os.listdir(tmp_path) if ".snap." in n], \
        "快照目录不应在失败后残留"


def test_missing_dep_wheels_rejects_cross_version_wheel(tmp_path):
    """目标 3.12 只剩 cp311 同名 wheel：基名/平台都像覆盖，仍必须报缺失。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "pyyaml-6.0.2-cp311-cp311-manylinux2014_x86_64.whl").write_bytes(b"old")
    (wheels / "pyyaml-6.0.2-cp311-cp311-manylinux2014_aarch64.whl").write_bytes(b"old")
    assert "pyyaml>=6.0" in wp._missing_dep_wheels(str(wheels), "3.12")
    (wheels / "pyyaml-6.0.2-cp312-cp312-manylinux2014_x86_64.whl").write_bytes(b"new")
    assert "pyyaml>=6.0" not in wp._missing_dep_wheels(str(wheels), "3.12")


def test_missing_dep_wheels_rejects_old_version_wheel(tmp_path):
    """依赖版本上调后只剩旧版本同名 wheel：基名/平台/python 都像覆盖，仍须报缺失。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "pyyaml-5.4.1-cp312-cp312-manylinux2014_x86_64.whl").write_bytes(b"old")
    assert "pyyaml>=6.0" in wp._missing_dep_wheels(str(wheels), "3.12"), \
        "旧版本 wheel 冒充覆盖，依赖上调的缺口告警消失"
    assert "pymysql>=1.1" in wp._missing_dep_wheels(str(wheels), "3.12")
    (wheels / "pyyaml-6.0.2-cp312-cp312-manylinux2014_x86_64.whl").write_bytes(b"new")
    assert "pyyaml>=6.0" not in wp._missing_dep_wheels(str(wheels), "3.12")


def test_wheel_version_respects_upper_bound():
    """``ruff`` 的 ``<0.18`` 上限同样参与判定（只比下限会把超上限误判为覆盖）。"""
    assert wp._wheel_satisfies_dep("ruff-0.6.9-py3-none-any.whl", "ruff>=0.6,<0.18")
    assert not wp._wheel_satisfies_dep("ruff-0.18.0-py3-none-any.whl", "ruff>=0.6,<0.18")


def test_snapshot_skips_wheel_reclaimed_by_concurrent_promote(monkeypatch, tmp_path):
    """列到后被并发 promote 回收的跨版本 wheel：跳过不计缺失，不阻断本次构建。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "keep-1.0-cp312-cp312-manylinux2014_x86_64.whl").write_bytes(b"keep")
    (wheels / "old-1.0-cp311-cp311-win_amd64.whl").write_bytes(b"old")

    real_link = os.link

    def _gone(src, dst):
        if os.path.basename(src) == "old-1.0-cp311-cp311-win_amd64.whl":
            raise OSError(errno.ENOENT, "reclaimed")
        return real_link(src, dst)

    monkeypatch.setattr(wp.os, "link", _gone)
    monkeypatch.setattr(
        wp.shutil, "copy2",
        lambda s, d: (_ for _ in ()).throw(OSError(errno.ENOENT, "reclaimed")))
    snap, missing = wp._snapshot_wheels(str(wheels), "3.12")
    try:
        assert missing == [], f"跨版本 wheel 被回收但计入了缺失: {missing}"
        assert os.path.isfile(os.path.join(snap, "keep-1.0-cp312-cp312-manylinux2014_x86_64.whl"))
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)


def test_snapshot_reports_needed_wheel_that_disappeared(monkeypatch, tmp_path):
    """本构建目标版本需要的 wheel 在快照期间消失：仍记缺失并 fail-closed。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "need-1.0-cp312-cp312-win_amd64.whl").write_bytes(b"need")
    monkeypatch.setattr(
        wp.os, "link",
        lambda s, d: (_ for _ in ()).throw(OSError(errno.ENOENT, "gone")))
    monkeypatch.setattr(
        wp.shutil, "copy2",
        lambda s, d: (_ for _ in ()).throw(OSError(errno.ENOENT, "gone")))
    snap, missing = wp._snapshot_wheels(str(wheels), "3.12")
    try:
        assert missing == ["need-1.0-cp312-cp312-win_amd64.whl"], \
            "目标版本需要的 wheel 消失却未报缺失（会产出缺依赖的包）"
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)


def test_wheel_supports_python_abi3_and_pure(tmp_path):
    """abi3 稳定 ABI 向后兼容，纯 py3 wheel 全版本可用，cp311-cp311 不适用于 3.12。"""
    assert wp._wheel_supports_python("pkg-1.0-cp37-abi3-manylinux2014_x86_64.whl", "3.12")
    assert wp._wheel_supports_python("pkg-1.0-py3-none-any.whl", "3.12")
    assert not wp._wheel_supports_python(
        "pkg-1.0-cp311-cp311-manylinux2014_x86_64.whl", "3.12")


def test_promote_wheels_recycles_older_same_series_only(tmp_path):
    """promote 只回收同标签组内被更高版本取代的旧 wheel，不跨 Python 版本删除。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "pyyaml-5.4.1-cp312-cp312-win_amd64.whl").write_bytes(b"old")
    (wheels / "other-1.0-cp311-cp311-win_amd64.whl").write_bytes(b"other")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "pyyaml-6.0.2-cp312-cp312-win_amd64.whl").write_bytes(b"new")
    wp._promote_wheels(str(stage), str(wheels), "3.12")
    names = set(os.listdir(wheels))
    assert "pyyaml-5.4.1-cp312-cp312-win_amd64.whl" not in names, \
        "同系列旧版本未回收（包体积只增不减）"
    assert "pyyaml-6.0.2-cp312-cp312-win_amd64.whl" in names, "目标版本 wheel 未落地"
    assert "other-1.0-cp311-cp311-win_amd64.whl" in names, \
        "跨 Python 版本 wheel 被误删（并发构建会丢 wheel）"


def test_cache_hit_redownloads_when_only_cross_version_wheel(monkeypatch, tmp_path):
    """marker 命中但目标版本只覆盖旧 wheel：不得固化缺口，应重下；跨版本旧 wheel 保留。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / ".req-hash").write_text(wp._wheels_cache_key("3.12"), encoding="utf-8")
    for dep in wp.WORKER_DEPS:
        base = wp._dep_base_name(dep)
        if dep == "pyyaml>=6.0":
            name = f"{base}-6.0.2-cp311-cp311-win_amd64.whl"
        else:
            name = f"{base}-1.0-py3-none-any.whl"
        (wheels / name).write_bytes(b"old")
    monkeypatch.setattr(wp, "WHEELS_DIR", str(wheels))
    calls = []

    def _fake(dest, platform_args, py_version):
        calls.append(py_version)
        for dep in wp.WORKER_DEPS:
            ver = "6.0.2" if dep == "pyyaml>=6.0" else "1.0"
            name = f"{wp._dep_base_name(dep)}-{ver}-py3-none-any.whl"
            with open(os.path.join(dest, name), "wb") as f:
                f.write(b"fresh")
        return 0

    monkeypatch.setattr(wp, "_pip_download_wheels", _fake)
    monkeypatch.setattr(wp, "_build_local_wheel_git", lambda dest: True)

    wp._ensure_wheels_impl("3.12")

    assert calls, "跨版本缺口未触发重下（被 marker 命中固化）"
    names = set(os.listdir(wheels))
    assert "pyyaml-6.0.2-py3-none-any.whl" in names, "重下的 wheel 未落地"
    assert "pyyaml-6.0.2-cp311-cp311-win_amd64.whl" in names, \
        "跨 Python 版本旧 wheel 被删除（并发构建会丢 wheel）"


def _raise_enoent(monkeypatch):
    monkeypatch.setattr(
        wp.shutil, "copy2",
        lambda s, d: (_ for _ in ()).throw(OSError(errno.ENOENT, "reclaimed")))


def test_snapshot_backfills_grape_cli_reclaimed_by_concurrent_promote(monkeypatch, tmp_path):
    """列到后旧 grape-cli 被同标签更高版本取代：快照必须补链新版本，不计缺失。

    缺 grape-cli wheel 的快照会被当作完整包写进缓存，离线端 ``pip --no-index``
    才暴露；``_missing_dep_wheels`` 不覆盖 grape-cli，只有补链才能闭合该窗口（F1）。
    """
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    old = "grape_cli-0.3.3-py3-none-any.whl"
    new = "grape_cli-0.3.4-py3-none-any.whl"
    (wheels / old).write_bytes(b"old")
    real_link = os.link

    def _gone(src, dst):
        if os.path.basename(src) == old:
            (wheels / new).write_bytes(b"new")  # 并发 promote 先落新版本再删旧版本
            raise OSError(errno.ENOENT, "reclaimed")
        return real_link(src, dst)

    monkeypatch.setattr(wp.os, "link", _gone)
    _raise_enoent(monkeypatch)
    snap, missing = wp._snapshot_wheels(str(wheels), "")
    try:
        assert missing == [], f"grape-cli 旧版本被回收却未补链，计入缺失: {missing}"
        assert os.path.isfile(os.path.join(snap, new)), \
            "快照未补链替代的 grape-cli wheel（包会缺 CLI）"
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)


def test_snapshot_backfills_dependency_reclaimed_by_concurrent_promote(monkeypatch, tmp_path):
    """依赖 wheel 被同标签更高版本取代：同样补链新版本，避免静默缺依赖。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    old = "pyyaml-5.4.1-cp312-cp312-win_amd64.whl"
    new = "pyyaml-6.0.2-cp312-cp312-win_amd64.whl"
    (wheels / old).write_bytes(b"old")
    real_link = os.link

    def _gone(src, dst):
        if os.path.basename(src) == old:
            (wheels / new).write_bytes(b"new")
            raise OSError(errno.ENOENT, "reclaimed")
        return real_link(src, dst)

    monkeypatch.setattr(wp.os, "link", _gone)
    _raise_enoent(monkeypatch)
    snap, missing = wp._snapshot_wheels(str(wheels), "3.12")
    try:
        assert missing == [], f"依赖旧版本被回收却未补链，计入缺失: {missing}"
        assert os.path.isfile(os.path.join(snap, new)), \
            "快照未补链替代的依赖 wheel（包会缺依赖）"
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)


def test_snapshot_fails_closed_when_reclaimed_wheel_has_no_replacement(monkeypatch, tmp_path):
    """被回收的 wheel 找不到同组替代版本：记缺失并 fail-closed（grape-cli 也照此）。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    name = "grape_cli-0.3.3-py3-none-any.whl"
    (wheels / name).write_bytes(b"old")

    def _gone(src, dst):
        if os.path.basename(src) == name:
            os.remove(src)
            raise OSError(errno.ENOENT, "reclaimed")
        raise OSError(errno.ENOENT, "reclaimed")

    monkeypatch.setattr(wp.os, "link", _gone)
    _raise_enoent(monkeypatch)
    snap, missing = wp._snapshot_wheels(str(wheels), "")
    try:
        assert missing == [name], \
            "被回收且无替代版本的 wheel 未记缺失（缺 CLI 的包会静默入缓存）"
    finally:
        import shutil
        shutil.rmtree(snap, ignore_errors=True)


def _build_isolated(monkeypatch, tmp_path, shared_wheels, drop_from_snapshot=()):
    """在隔离缓存上跑 build_package，用最小 MANIFEST 避免整仓打包耗时。"""
    cache = tmp_path / "cache"
    cache.mkdir()
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    for name in shared_wheels:
        (wheels / name).write_bytes(b"wheel")
    monkeypatch.setattr(wp, "CACHE_DIR", str(cache))
    monkeypatch.setattr(wp, "PKG_PATH", str(cache / "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", str(cache / "VERSION"))
    monkeypatch.setattr(wp, "MANIFEST", ["pyproject.toml"])
    monkeypatch.setattr(wp, "WORKER_DEPS", ["foo>=1.0", "bar>=2.0"])
    monkeypatch.setattr(wp, "_cache_is_current", lambda: False)
    monkeypatch.setattr(wp, "_find_pythons", lambda: {})
    monkeypatch.setattr(wp, "package_version", lambda force=False: "v-test")
    monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "code-test")
    monkeypatch.setattr(wp, "_ensure_wheels", lambda py: str(wheels))
    monkeypatch.setattr(wp, "_ensure_grape_cli_wheel", lambda d: None)
    monkeypatch.setattr(wp, "require_legacy_entry_members", lambda: [])
    if drop_from_snapshot:
        real_snapshot = wp._snapshot_wheels

        def _snapshot(whl_dir, py_version=""):
            snap, missing = real_snapshot(whl_dir, py_version)
            for name in drop_from_snapshot:
                try:
                    os.remove(os.path.join(snap, name))
                except OSError:
                    pass
            return snap, missing

        monkeypatch.setattr(wp, "_snapshot_wheels", _snapshot)
    return wp.build_package(validate_manifest=False)


def test_build_package_ships_when_cache_lacks_deps(monkeypatch, tmp_path):
    """共享缓存本来就没有依赖 wheel（PIP_INDEX 不可达）：降级出包，安装端在线兜底。"""
    pkg = _build_isolated(monkeypatch, tmp_path, ["foo-1.0-py3-none-any.whl"])
    assert os.path.isfile(pkg), "缓存缺依赖不应把构建整体判失败"


def test_build_package_fails_closed_when_snapshot_loses_available_wheel(
        monkeypatch, tmp_path):
    """共享目录仍有 bar、快照期间被并发回收：必须 fail-closed，不打包缺依赖的包。"""
    import pytest

    with pytest.raises(RuntimeError):
        _build_isolated(
            monkeypatch, tmp_path,
            ["foo-1.0-py3-none-any.whl", "bar-2.0-py3-none-any.whl"],
            drop_from_snapshot=("bar-2.0-py3-none-any.whl",))
