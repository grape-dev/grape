"""Issue #6865 R2/R5：wheels 准备的非破坏性原子写入回归。

整改前 ``_ensure_wheels_impl`` 会先删掉 ``WHEELS_DIR`` 下全部 ``.whl``（含
``grape-*.whl``）再重下；并发构建在「准备 grape wheel」与「快照」之间可能被另一
进程删掉 grape-cli 轮子，于是快照/包缺失该 wheel（离线安装静默回退或失败）。
整改后准备走私有 staging → 逐文件 ``os.replace``，**从不删除**共享目录已有
``.whl``，且不再新增锁对象（R5）。这里固化两条行为：
- 重建不删除任何已有 wheel（grape-cli / 依赖都在）；
- 快照硬链接固定替换前 inode，读到的是完整旧内容而非半替换内容。
"""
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
