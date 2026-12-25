import inspect

from src.kernel import worker_package as wp


class TestDevboxSdkInWorkerPackage:

    def test_worker_deps_includes_devbox_sdk(self):
        names = [wp._dep_base_name(d) for d in wp.WORKER_DEPS]
        assert "devbox_sdk" in names, \
            "WORKER_DEPS 缺 devbox-sdk：worker 侧模板扫描会静默跳过（12-02 事故形态）"

    def test_git_wheel_fallback_registered(self):
        assert "devbox-sdk" in wp._GIT_WHEEL_SOURCES, \
            "必须登记 _GIT_WHEEL_SOURCES 作 PyPI 不可达时的兜底构建源"
        assert "devspace-devbox" in wp._GIT_WHEEL_SOURCES["devbox-sdk"]
        assert "subdirectory=python-sdk" in wp._GIT_WHEEL_SOURCES["devbox-sdk"]

    def test_pip_download_includes_devbox(self):
        src = inspect.getsource(wp._pip_download_wheels)
        assert "_GIT_WHEEL_SOURCES" not in src, \
            "_pip_download_wheels 不应排除依赖（git 源仅作 PyPI 不可达时的兜底，按缺失补位）"

    def test_build_loop_calls_git_wheel_builder(self):
        src = inspect.getsource(wp)
        assert "_build_local_wheel_git(stage)" in src, \
            "wheels 全量重下路径必须调用 _build_local_wheel_git（否则 marker 失效重下后 devbox-sdk 仍缺）"

    def test_missing_dep_check_covers_devbox(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as td:
            missing = wp._missing_dep_wheels(td)
            assert "devbox-sdk>=0.1" in missing, \
                f"空 wheels 目录的完备性校验必须报 devbox-sdk 缺口，实际: {missing}"
