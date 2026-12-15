"""[devbox 上架 · worker 包 SDK 完备性回归] 12-02 事故：WORKER_DEPS 缺 devbox-sdk。

worker 装机日志 "platform 'devbox' SDK not installed, skip template scan" ——
src 已含 devbox 后端但离线 wheels 没有 devbox-sdk，模板扫描静默跳过，沙箱引擎
永远注册不上（cubesandbox 2026-11-18 事故的同型复刻）。本套件锁三件事：
- WORKER_DEPS 必须含 devbox-sdk（完备性校验 _missing_dep_wheels 才会报缺口）
- 非 PyPI 依赖必须登记 _GIT_WHEEL_SOURCES（pip download 拿不到，git 源构建兜底）
- _pip_download_wheels 必须排除 git 源依赖（否则 --only-binary=:all: 必失败）
"""
import inspect

from src.kernel import worker_package as wp


class TestDevboxSdkInWorkerPackage:

    def test_worker_deps_includes_devbox_sdk(self):
        names = [wp._dep_base_name(d) for d in wp.WORKER_DEPS]
        assert "devbox_sdk" in names, \
            "WORKER_DEPS 缺 devbox-sdk：worker 侧模板扫描会静默跳过（12-02 事故形态）"

    def test_git_wheel_fallback_registered(self):
        """PyPI 不可达（Client Challenge 等）时的兜底：git 源已登记"""
        assert "devbox-sdk" in wp._GIT_WHEEL_SOURCES, \
            "必须登记 _GIT_WHEEL_SOURCES 作 PyPI 不可达时的兜底构建源"
        assert "devspace-devbox" in wp._GIT_WHEEL_SOURCES["devbox-sdk"]
        assert "subdirectory=python-sdk" in wp._GIT_WHEEL_SOURCES["devbox-sdk"]

    def test_pip_download_includes_devbox(self):
        """PyPI 是主通道（devbox-sdk 已在 PyPI）：下载命令不得排除任何清单依赖"""
        src = inspect.getsource(wp._pip_download_wheels)
        assert "_GIT_WHEEL_SOURCES" not in src, \
            "_pip_download_wheels 不应排除依赖（git 源仅作 PyPI 不可达时的兜底，按缺失补位）"

    def test_build_loop_calls_git_wheel_builder(self):
        src = inspect.getsource(wp)
        assert "_build_local_wheel_git(WHEELS_DIR)" in src, \
            "wheels 全量重下路径必须调用 _build_local_wheel_git（否则 marker 失效重下后 devbox-sdk 仍缺）"

    def test_missing_dep_check_covers_devbox(self):
        """_missing_dep_wheels 对空目录必须报出 devbox-sdk（基名 devbox_sdk）"""
        import os, tempfile
        with tempfile.TemporaryDirectory() as td:
            missing = wp._missing_dep_wheels(td)
            assert "devbox-sdk>=0.1" in missing, \
                f"空 wheels 目录的完备性校验必须报 devbox-sdk 缺口，实际: {missing}"
