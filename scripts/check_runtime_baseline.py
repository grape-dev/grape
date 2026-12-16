#!/usr/bin/env python3
"""预装工具链基线一致性与下限回归门禁（Issue #7034）。

同一条工具链基线在多个入口生效：Python 常量（`src/kernel/cli_version.py`）、
安装脚本（`scripts/install-worker.sh`）、镜像构建（`deploy/Dockerfile`）与随包轮子
（`wheels/`）。任一入口字面量漂移，都会让「预装基线」再次落后于技能 Prerequisites。
本脚本把四处钉在一起，不一致或低于下限即非 0 退出，接入 `scripts/check-all.sh`。

刻意不做的：不安装依赖、不联网、不执行安装脚本；只做静态一致性与版本比较。

退出码：0 全部一致且不低于下限；1 存在漂移。
"""
from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.kernel.cli_version import (  # noqa: E402
    GRAPE_CLI_MIN_VERSION, MIN_PYTHON, format_version, parse_version, version_below)

PREFIX = "[runtime-baseline]"

# 安装脚本里的工具链下限字面量（与 Python 常量同源，由本脚本校验一致性）。
_SH_FLOOR_RE = re.compile(r'sys\.version_info >= \((\d+),(\d+)\)')
_GRAPE_LITERAL_RE = re.compile(r'GRAPE_CLI_MIN_VERSION="(\d+(?:\.\d+)*)"')
_DOCKER_PY_RE = re.compile(r"^FROM\s+python:(\d+)\.(\d+)", re.MULTILINE)


def _fail(msg: str) -> str:
    return msg


def check_dockerfile() -> list[str]:
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    m = _DOCKER_PY_RE.search(text)
    if not m:
        return [_fail("deploy/Dockerfile: 未找到 `FROM python:X.Y` 基镜像行")]
    base = (int(m.group(1)), int(m.group(2)))
    if version_below(base, MIN_PYTHON):
        return [_fail(
            f"deploy/Dockerfile: 基镜像 python {base[0]}.{base[1]} "
            f"低于 {format_version(MIN_PYTHON)}")]
    return []


def check_install_worker() -> list[str]:
    text = (ROOT / "scripts" / "install-worker.sh").read_text(encoding="utf-8")
    errors: list[str] = []

    floors = {tuple(int(x) for x in mm) for mm in _SH_FLOOR_RE.findall(text)}
    if not floors:
        errors.append("scripts/install-worker.sh: 未找到解释器下限判定 `sys.version_info >= (x,y)`")
    for floor in floors:
        if version_below(floor, MIN_PYTHON):
            errors.append(
                f"scripts/install-worker.sh: 解释器下限 {floor[0]}.{floor[1]} "
                f"低于 {format_version(MIN_PYTHON)}")

    grape = _GRAPE_LITERAL_RE.search(text)
    if not grape:
        errors.append("scripts/install-worker.sh: 未找到 GRAPE_CLI_MIN_VERSION 字面量")
    elif tuple(parse_version(grape.group(1))) != tuple(GRAPE_CLI_MIN_VERSION):
        errors.append(
            f"scripts/install-worker.sh: GRAPE_CLI_MIN_VERSION={grape.group(1)} "
            f"与 src/kernel/cli_version.py {format_version(GRAPE_CLI_MIN_VERSION)} 不一致")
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


def check_guard_uses_constant() -> list[str]:
    path = ROOT / "src" / "domains" / "runtime" / "engine" / "cli_version_guard.py"
    text = path.read_text(encoding="utf-8")
    if "MIN_PYTHON" not in text:
        return [_fail("cli_version_guard.py: 未引用 MIN_PYTHON（python 下限核对缺失）")]
    return []


def main() -> int:
    errors: list[str] = []
    errors += check_dockerfile()
    errors += check_install_worker()
    errors += check_wheels()
    errors += check_guard_uses_constant()

    if errors:
        for e in errors:
            print(f"{PREFIX} FAIL: {e}")
        print(f"{PREFIX} baseline: grape CLI >= {format_version(GRAPE_CLI_MIN_VERSION)}, "
              f"python >= {format_version(MIN_PYTHON)}")
        return 1
    print(f"{PREFIX} PASS: grape CLI >= {format_version(GRAPE_CLI_MIN_VERSION)}, "
          f"python >= {format_version(MIN_PYTHON)}；Dockerfile / install-worker.sh / "
          f"wheels/ / 启动核对一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())