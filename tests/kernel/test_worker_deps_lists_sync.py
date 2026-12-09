"""[双清单同步回归 12-03] install-worker.sh 的 bash WORKER_DEPS 与
worker_package.WORKER_DEPS（Python 侧）必须同步——两侧各一份硬拷贝，
12-02 Python 侧补了 devbox-sdk 而 bash 侧漏改，导致离线包装了 wheel
但安装脚本不让 pip 装：worker venv 缺 SDK → 模板扫描静默跳过 → 引擎
永远注册不上（12-03 本机实测，从旧实例 cp site-packages 才跑起来）。

源级守卫：bash 清单的每个顶层包名必须出现在 Python 清单里（Python 侧为准）。
"""
import re

import pytest

from src.kernel import worker_package as wp


# 第三份硬拷贝（12-07 补入守卫）：install-pull.sh 也有自己的 WORKER_DEPS。它同样
# pip 装进 pull worker 的 venv，同样会因为「一边加包、另一份漏改」静默坏掉——原来
# 的守卫只比对 install-worker.sh，pull 那份一直在守卫之外，属同一疾病的盲区。
BASH_SCRIPTS = ("scripts/install-worker.sh", "scripts/install-pull.sh")


def _bash_deps(path="scripts/install-worker.sh"):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    m = re.search(r'^WORKER_DEPS="([^"]+)"', src, re.M)
    assert m, f"bash WORKER_DEPS list not found in {path}"
    # 与 Python 侧同名归一（PEP 503：- → _）——bash 清单是 pip 包名（devbox-sdk），
    # Python 侧基名归一为 devbox_sdk，不归一则恒假阳。
    return [wp._dep_base_name(d) for d in m.group(1).split() if d]


def _py_deps():
    return [wp._dep_base_name(d) for d in wp.WORKER_DEPS]


class TestWorkerDepsListsSync:
    @pytest.mark.parametrize("script", BASH_SCRIPTS)
    def test_bash_list_covers_python_deps(self, script):
        py = set(_py_deps())
        bash = set(_bash_deps(script))
        missing = py - bash
        assert not missing, (
            f"{script} bash WORKER_DEPS missing entries present in "
            f"worker_package.WORKER_DEPS: {sorted(missing)} "
            f"(bash list: {sorted(bash)}; py list: {sorted(py)})")

    @pytest.mark.parametrize("script", BASH_SCRIPTS)
    def test_no_bash_list_drops_python_deps(self, script):
        """反向也守：bash 侧多出的包同样是漂移（pip 装不上的名字会让离线安装半途失败）。"""
        py = set(_py_deps())
        bash = set(_bash_deps(script))
        extra = bash - py
        assert not extra, (
            f"{script} bash WORKER_DEPS carries entries absent from "
            f"worker_package.WORKER_DEPS: {sorted(extra)}")
