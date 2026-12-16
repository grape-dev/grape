#!/usr/bin/env python3
"""预装工具链基线一致性与下限回归门禁（Issue #7034）。

同一条工具链基线在多个入口生效：Python 常量（`src/kernel/cli_version.py`）、安装/升级脚本
（`scripts/install-*.sh`）、镜像构建（`deploy/Dockerfile`）、随包轮子（`wheels/`）与启动核对
（`src/domains/runtime/engine/cli_version_guard.py`）。任一入口的字面量漂移，「预装基线」就会
再次落后于技能 Prerequisites。本脚本把这些入口钉在一起：不一致、低于下限、或有一处没被覆盖，
即非 0 退出，接入 `scripts/check-all.sh`。

覆盖是自动发现而非手写清单：`scripts/*.sh` 里凡带解释器下限字面量的脚本都必须登记在
`INSTALL_SCRIPTS`。新增安装/升级入口（如 `/api/runtime/install-pull` 用的 pull 引导）不会
因为「没人记得补录」而漏在闸外。

刻意不做的：不安装依赖、不联网、不执行安装脚本。检查分两种——静态比对（字面量与版本），以及
不写盘的行为探测（调用启动核对的提示函数，确认它真的**比较**下限，而不只是 import 了常量：
import 与注释都能让子串出现，却都不告警）。

`pyproject.toml` 的 `requires-python` 不在闸内，也不与 `MIN_PYTHON` 同值：前者是**仓库源码**
自身的兼容下限（CI 在更低版本上跑测试），后者是**预装运行时**的版本基线（随包解释器、随包依赖
轮子与部署镜像都构建在 3.12 上）。两个轴的正常取值本来就不同，钉在一起会让任一侧把另一侧判红。

退出码：0 全部一致且不低于下限；1 存在漂移。
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.kernel.cli_version import (  # noqa: E402
    GRAPE_CLI_MIN_VERSION, MIN_PYTHON, format_version, parse_version, version_below)

PREFIX = "[runtime-baseline]"
WARN_KEYWORD = "WARN toolchain:"

# 带解释器下限字面量的安装/升级脚本（脚本是单文件 HTTP 下发，无法 import Python 常量，
# 其字面量由本脚本与 `src/kernel/cli_version.py` 双向对齐）。
INSTALL_SCRIPTS = ("install-worker.sh", "install-pull.sh")
# grape CLI 只由 worker 安装脚本装入；pull 引导路径不装 CLI，故只在该脚本上校验字面量。
GRAPE_WHEEL_INSTALLER = "install-worker.sh"

_SH_FLOOR_RE = re.compile(r'sys\.version_info >= \((\d+),(\d+)\)')
_GRAPE_LITERAL_RE = re.compile(r'GRAPE_CLI_MIN_VERSION="(\d+(?:\.\d+)*)"')
_DOCKER_PY_RE = re.compile(r"^FROM\s+python:(\d+)\.(\d+)", re.MULTILINE)


def script_floors(text: str) -> set[tuple[int, int]]:
    """脚本里声明的解释器下限（`sys.version_info >= (x,y)` 的每一处）。"""
    return {tuple(int(x) for x in m) for m in _SH_FLOOR_RE.findall(text)}


def check_dockerfile() -> list[str]:
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    m = _DOCKER_PY_RE.search(text)
    if not m:
        return ["deploy/Dockerfile: 未找到 `FROM python:X.Y` 基镜像行"]
    base = (int(m.group(1)), int(m.group(2)))
    if version_below(base, MIN_PYTHON):
        return [
            f"deploy/Dockerfile: 基镜像 python {base[0]}.{base[1]} "
            f"低于 {format_version(MIN_PYTHON)}"]
    return []


def check_install_script(name: str, text: str | None = None) -> list[str]:
    """一个安装脚本的全部下限字面量必须等于基线（多档门禁 = 低版本可从别处漏过）。

    `text` 可显式给出，供门禁自身的行为用例喂入漂移样本。
    """
    if text is None:
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
    errors: list[str] = []

    floors = script_floors(text)
    if not floors:
        errors.append(f"scripts/{name}: 未找到解释器下限判定 `sys.version_info >= (x,y)`")
    for floor in sorted(floors):
        if tuple(floor) == tuple(MIN_PYTHON):
            continue
        rel = "低于" if version_below(floor, MIN_PYTHON) else "高于"
        errors.append(
            f"scripts/{name}: 解释器下限 {floor[0]}.{floor[1]} {rel}基线 "
            f"{format_version(MIN_PYTHON)}（同一基线不得在入口处另设档位）")

    if name == GRAPE_WHEEL_INSTALLER:
        grape = _GRAPE_LITERAL_RE.search(text)
        if not grape:
            errors.append(f"scripts/{name}: 未找到 GRAPE_CLI_MIN_VERSION 字面量")
        elif tuple(parse_version(grape.group(1))) != tuple(GRAPE_CLI_MIN_VERSION):
            errors.append(
                f"scripts/{name}: GRAPE_CLI_MIN_VERSION={grape.group(1)} "
                f"与 src/kernel/cli_version.py {format_version(GRAPE_CLI_MIN_VERSION)} 不一致")
    return errors


def check_install_script_coverage(script_dir=None) -> list[str]:
    """`scripts/*.sh` 里带宽下限字面量的脚本必须都在 `INSTALL_SCRIPTS` 内。"""
    directory = pathlib.Path(script_dir) if script_dir else ROOT / "scripts"
    errors: list[str] = []
    for path in sorted(directory.glob("*.sh")):
        if path.name in INSTALL_SCRIPTS:
            continue
        if script_floors(path.read_text(encoding="utf-8")):
            errors.append(
                f"scripts/{path.name}: 声明了解释器下限但未纳入本门禁（INSTALL_SCRIPTS）——"
                f"该入口的基线漂移不会被发现")
    return errors


def check_wheels() -> list[str]:
    whl_dir = ROOT / "wheels"
    if not whl_dir.is_dir():
        return []
    errors: list[str] = []
    for f in sorted(whl_dir.iterdir()):
        if not f.name.endswith(".whl"):
            continue
        base = f.name.split("-", 1)[0].lower()
        if base not in ("grape", "grape_cli"):
            continue
        parts = f.name.split("-")
        ver = parse_version(parts[1]) if len(parts) >= 2 else ()
        if not ver:
            errors.append(f"wheels/: 无法解析 grape 轮子版本 {f.name}")
        elif version_below(ver, GRAPE_CLI_MIN_VERSION):
            errors.append(
                f"wheels/: 随包 grape 轮子 {f.name} 低于部署门 "
                f"{format_version(GRAPE_CLI_MIN_VERSION)}（应删除或刷新）")
    return errors


def below_floor_probe() -> str:
    """一个明确低于 `MIN_PYTHON` 的版本串（行为探测用；随基线取值推导，不写死）。"""
    major, minor = MIN_PYTHON
    if minor > 0:
        return f"{major}.{minor - 1}.0"
    return f"{major - 1}.99.0"


def _load_guard_hint():
    """按文件加载启动核对的 `python_floor_hint`（不走包 import，避免拉起运行期依赖）。"""
    rel = "src/domains/runtime/engine/cli_version_guard.py"
    path = ROOT / rel
    if not path.is_file():
        return None, f"{rel}: 文件不存在（启动核对缺失）"
    try:
        spec = importlib.util.spec_from_file_location("_runtime_baseline_guard_probe", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001 导入失败即闸门失败，错误原文更有用
        return None, f"{rel}: 加载失败 {e}"
    hint = getattr(mod, "python_floor_hint", None)
    if not callable(hint):
        return None, f"{rel}: 未提供 python_floor_hint()（启动核对无下限判定入口）"
    return hint, ""


def check_guard_compares_floor(python_floor_hint=None) -> list[str]:
    """启动核对必须**比较**下限；判据是行为，不是源码子串。

    `python_floor_hint` 可显式注入，供门禁自身的行为用例验证「只 import 不比较」会被判红。
    """
    hint = python_floor_hint
    if hint is None:
        hint, why = _load_guard_hint()
        if hint is None:
            return [why]

    floor = format_version(MIN_PYTHON)
    probe = below_floor_probe()
    errors: list[str] = []
    below = hint(probe)
    if not below:
        errors.append(
            f"cli_version_guard.py: python {probe} 低于基线 {floor} 却不告警"
            f"（核对没有比较下限）")
    else:
        if floor not in below:
            errors.append(f"cli_version_guard.py: 低于下限的告警未写明基线 {floor}")
        if WARN_KEYWORD not in below:
            errors.append(f"cli_version_guard.py: 低于下限的告警缺少固定关键字 `{WARN_KEYWORD}`")
    if hint(floor):
        errors.append(f"cli_version_guard.py: python 等于基线 {floor} 被误判为低于下限")
    return errors


def main() -> int:
    errors: list[str] = []
    errors += check_dockerfile()
    for name in INSTALL_SCRIPTS:
        errors += check_install_script(name)
    errors += check_install_script_coverage()
    errors += check_wheels()
    errors += check_guard_compares_floor()

    if errors:
        for e in errors:
            print(f"{PREFIX} FAIL: {e}")
        print(f"{PREFIX} baseline: grape CLI >= {format_version(GRAPE_CLI_MIN_VERSION)}, "
              f"python >= {format_version(MIN_PYTHON)}")
        return 1
    covered = " / ".join(("deploy/Dockerfile", *INSTALL_SCRIPTS, "wheels/", "启动核对"))
    print(f"{PREFIX} PASS: grape CLI >= {format_version(GRAPE_CLI_MIN_VERSION)}, "
          f"python >= {format_version(MIN_PYTHON)}；{covered} 一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())