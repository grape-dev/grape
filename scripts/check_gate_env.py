#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁环境前置探测（Issue #5417）。

QA 审查会话复用 worker venv（`start-worker.sh` 把 `$WORKER_DIR/.venv/bin` 前置进 PATH），
而 worker venv 只装配安装脚本的 `WORKER_DEPS`。缺工具链时 `make lint` / `make test` 落在
`ModuleNotFoundError` 上，读起来与「PR 真失败」无法区分（REQ-D15 对账因此失效）。

本脚本在门禁前跑一次，把缺失项与**声明来源**一起列出：
- 工具链项按 import 名探测（pytest-asyncio / pytest-timeout 由 pytest.ini 的
  `asyncio_mode` / `timeout` 直接依赖）；
- 仓库导入链按门禁同一解释器实测 `import src.api.main`（门禁前置，lint 不再重复导入）：缺模块时取
  `No module named '<x>'` 的顶层模块名，其余导入失败单列为「导入链失败（非环境缺失）」，
  保留错误末行——那种失败归 PR 代码，不冒充环境缺失。

缺模块/工具链退出码 3（环境缺失），导入链在代码上崩溃退出码 1，依赖齐全时静默退出 0
（不改变门禁既有输出）。

用法：
    python3 scripts/check_gate_env.py
    python3 scripts/check_gate_env.py --json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 门禁直接依赖的工具链：import 名 →（发行名，用途）。用途写进清单，缺项时读者不必回查 Makefile。
GATE_TOOLCHAIN = (
    ("pytest", "pytest", "make test / make lint 的 pytest 段"),
    ("pytest_asyncio", "pytest-asyncio", "pytest.ini asyncio_mode = auto"),
    ("pytest_timeout", "pytest-timeout", "pytest.ini timeout = 120"),
    ("ruff", "ruff", "scripts/check_f811.py 的 F811 门禁"),
)

#: 门禁前置导入检查：lint / test 都复用这一探测，不再各自重复 `import src.api.main`。
APP_IMPORT = "src.api.main"

MISSING_EXIT = 3


def _norm(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _toml_string_arrays(text: str) -> list[tuple[str, str, list[str]]]:
    """逐段收集 TOML 里的字符串数组赋值 → [(section, key, [值...]), ...]。

    只认 `key = [` 起头、到首次 `]` 收口的块：pyproject 的依赖段都是这种形态
    （`[project] dependencies` 段与 `[project.optional-dependencies]` 下的各 extra）。
    """
    arrays: list[tuple[str, str, list[str]]] = []
    section = ""
    key = ""
    buf: list[str] | None = None

    def _close(body: str) -> list[str]:
        return [a or b for a, b in re.findall(r'"([^"]+)"|\'([^\']+)\'', body)]

    for raw in text.splitlines():
        line = raw.strip()
        if buf is not None:
            buf.append(line)
            if re.search(r"\]\s*,?\s*$", line):
                arrays.append((section, key, _close(" ".join(buf))))
                buf = None
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.strip("[]").strip()
            continue
        m = re.match(r"([A-Za-z0-9_-]+)\s*=\s*\[(.*)$", line)
        if not m:
            continue
        key, rest = m.group(1), m.group(2)
        if re.search(r"\]\s*,?\s*$", rest):
            arrays.append((section, key, _close(rest)))
        else:
            buf = [rest]
    return arrays


def _declaring_sources(root: Path = ROOT) -> dict[str, list[str]]:
    """模块/发行名 → 声明点列表（pyproject 各依赖段 + worker 安装清单 + requirements-worker）。

    只读文本，不 import 目标仓库代码：探测本身必须在依赖缺失的机器上也能跑。
    """
    sources: dict[str, list[str]] = {}

    def _add(spec: str, source: str) -> None:
        m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", spec.strip())
        if not m:
            return
        bucket = sources.setdefault(_norm(m.group(1)), [])
        if source not in bucket:
            bucket.append(source)

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8")
        for section, key, specs in _toml_string_arrays(text):
            if section == "project" and key == "dependencies":
                source = "pyproject.toml dependencies"
            elif section == "project.optional-dependencies":
                source = f"pyproject.toml [{key}]"
            else:
                continue
            for spec in specs:
                _add(spec, source)

    requirements = root / "requirements-worker.txt"
    if requirements.is_file():
        for line in requirements.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                _add(line, "requirements-worker.txt")

    for script, label, pattern in (
        ("scripts/install-worker.sh", "install-worker.sh WORKER_DEPS", r'^WORKER_DEPS="([^"]*)"'),
        ("scripts/install-pull.sh", "install-pull.sh WORKER_DEPS", r'^WORKER_DEPS="([^"]*)"'),
        ("scripts/install-worker.ps1", "install-worker.ps1 workerDeps", r'^\$workerDeps\s*=\s*@\(([^)]*)\)'),
    ):
        path = root / script
        if not path.is_file():
            continue
        m = re.search(pattern, path.read_text(encoding="utf-8"), re.M)
        if not m:
            continue
        if script.endswith(".ps1"):
            specs = re.findall(r'"([^"]+)"', m.group(1))
        else:
            specs = m.group(1).split()
        for spec in specs:
            _add(spec, label)

    return sources


def _missing_toolchain(find_spec=importlib.util.find_spec) -> list[dict]:
    missing = []
    for module, dist, used_by in GATE_TOOLCHAIN:
        try:
            found = find_spec(module) is not None
        except (ImportError, ValueError):
            found = False
        if not found:
            missing.append({"module": module, "requirement": dist, "used_by": used_by})
    return missing


def _app_import_failure(run=subprocess.run, python: str = sys.executable,
                        root: Path = ROOT) -> dict | None:
    """实测仓库导入链。

    返回 None（成功）、`{"missing": {...}}`（缺模块，归环境缺失）或
    `{"error": "..."}`（其余导入失败——导入链在 PR 代码上崩，不是环境缺包）。
    """
    proc = run([python, "-c", f"import {APP_IMPORT}"], cwd=str(root),
               capture_output=True, text=True)
    if proc.returncode == 0:
        return None
    stderr = proc.stderr or ""
    m = re.search(r"No module named '([^']+)'", stderr)
    if m:
        return {"missing": {"module": m.group(1).split(".")[0], "requirement": "",
                            "used_by": f"make lint / make test: import {APP_IMPORT}"}}
    tail = [ln for ln in stderr.strip().splitlines() if ln.strip()]
    return {"error": tail[-1] if tail else f"import {APP_IMPORT} failed (rc={proc.returncode})"}


def collect_report(root: Path = ROOT, find_spec=importlib.util.find_spec,
                   run=subprocess.run, python: str = sys.executable) -> dict:
    missing = _missing_toolchain(find_spec)
    import_error = None
    app = _app_import_failure(run=run, python=python, root=root)
    if app:
        if "missing" in app:
            missing.append(app["missing"])
        else:
            import_error = app["error"]
    sources = _declaring_sources(root)
    for item in missing:
        declared = sources.get(_norm(item["module"])) if item["module"] else []
        item["declared_by"] = ", ".join(declared) if declared else "undeclared"
    return {"ok": not missing, "python": python, "root": str(root),
            "missing": missing, "import_error": import_error}


def _print_human(report: dict) -> None:
    if report["missing"]:
        print(f"环境缺失（gate env missing）：{len(report['missing'])} 项——本机跑不了门禁，"
              "失败原因不是 PR 代码")
        for item in report["missing"]:
            name = item["module"] or "(import error)"
            print(f"  - {name:20s} 声明来源={item['declared_by']:38s} 用途={item['used_by']}")
            if item.get("requirement"):
                print(f"    {'':20s} 需求={item['requirement']}")
        print("处理：`make install-dev`（或 `pip install -e .[dev]`）补工具链；"
              "worker 侧由 install-worker 的 WORKER_DEPS 预置（含 pytest / pytest-asyncio / "
              "pytest-timeout / ruff / SQLAlchemy）。")
    elif report.get("import_error"):
        print(f"导入链失败（非环境缺失）：import {APP_IMPORT} 在本机崩了，归 PR 代码，"
              "不是环境缺包")
        print(f"  错误={report['import_error']}")
    # 依赖齐全时静默：不向门禁输出添噪声


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="门禁环境前置探测（Issue #5417）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    report = collect_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        _print_human(report)
    if report["missing"]:
        return MISSING_EXIT
    return 1 if report.get("import_error") else 0


if __name__ == "__main__":
    sys.exit(main())