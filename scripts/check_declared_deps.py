#!/usr/bin/env python3
"""依赖清单驱动的安装预检。

期望模块集只从声明派生，不另维护一份手写清单：

  - ``pyproject.toml`` 的 ``[project].dependencies``            → core 组（服务端启动必需）
  - ``pyproject.toml`` 的 ``[project.optional-dependencies].worker``
    ∪ ``requirements-worker.txt``                              → worker 组（worker/review 环境必需）

审查环境（PR 门禁 ``make test``）按声明装包；缺一个包会让 pytest 在**收集阶段**抛
ImportError（rc=2）整轮中断，其余用例结果一并丢失。预检把「缺什么、装什么」提前到运行前，
缺失即非零退出。

用法::

  python3 scripts/check_declared_deps.py                          # core + worker
  python3 scripts/check_declared_deps.py --group core             # 只查服务端核心依赖
  python3 scripts/check_declared_deps.py --check-install-scripts  # 追加安装脚本一致性断言

退出码：0 = 齐全；1 = 有缺失或安装脚本清单漂移；2 = 清单本身读不出。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shlex
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 分发名 → import 名。未登记的包按 PEP 503 归一（`-` → `_`，小写）后直接探测，
# 因此这里只登记两者**不一致**的包；漏登记会让已装包被判成缺失。
DIST_IMPORT_NAMES = {
    "python-jose": "jose",
    "python-multipart": "multipart",
    "pyyaml": "yaml",
    "esdk-obs-python": "obs",
    "lark-oapi": "lark_oapi",
    "devbox-sdk": "devbox_sdk",
    "opentelemetry-sdk": "opentelemetry.sdk",
    "opentelemetry-exporter-otlp-proto-http": "opentelemetry.exporter.otlp.proto.http",
    "opentelemetry-exporter-otlp-proto-grpc": "opentelemetry.exporter.otlp.proto.grpc",
}

# 声明里存在、但不是运行期 import 目标的包。
# ruff 是 F811 门禁的 CLI 工具，缺席时 check-all 已按 SKIP 承接（退出码 2），
# 把它计成缺失会让合法的降级部署 venv 直接判失败。
NON_RUNTIME_TOOLS = {"ruff"}

# 数组体止于顶格 `]` 行：条目里可能含方括号（如 ``"uvicorn[standard]>=0.23"``），
# 按首个 `]` 截断会把后面整段依赖丢掉。
_PYPROJECT_ARRAY_RE = re.compile(
    r"^(?P<key>[A-Za-z0-9_-]+)\s*=\s*\[(?P<body>.*?)^\]", re.DOTALL | re.MULTILINE)


def normalized_dist(spec: str) -> str:
    """requirement 串 → PEP 503 归一的分发名（去 extras / 版本约束 / 环境标记）。"""
    name = re.split(r"[\[><=!~; ]", spec.strip(), maxsplit=1)[0]
    return name.lower().replace("_", "-")


def load_pyproject(path: str) -> dict:
    """读 pyproject.toml；Python 3.10 无 tomllib 时退回只解析依赖数组。"""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return _pyproject_from_text(text)
    return tomllib.loads(text)


def _pyproject_from_text(text: str) -> dict:
    """Python 3.10 兜底的窄解析：只取依赖清单，不做通用 TOML 解析。"""
    arrays = {m.group("key"): re.findall(r'"([^"]+)"', m.group("body"))
              for m in _PYPROJECT_ARRAY_RE.finditer(text)}
    return {
        "project": {
            "dependencies": arrays.get("dependencies", []),
            "optional-dependencies": {"worker": arrays.get("worker", [])},
        }
    }


def read_requirements(path: str) -> list[str]:
    """requirements 文件 → requirement 串列表（去空行与注释）。"""
    specs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.split("#", 1)[0].strip()
            if stripped:
                specs.append(stripped)
    return specs


def derive_manifest(root: str) -> dict[str, list[str]]:
    """从仓库声明派生期望依赖集（分组；版本约束原样保留，供 pip 建议复用）。"""
    project = load_pyproject(os.path.join(root, "pyproject.toml"))["project"]
    worker = list(project.get("optional-dependencies", {}).get("worker", []))
    worker += read_requirements(os.path.join(root, "requirements-worker.txt"))
    return {"core": list(project.get("dependencies", [])), "worker": worker}


def import_name(spec: str) -> str:
    dist = normalized_dist(spec)
    return DIST_IMPORT_NAMES.get(dist, dist.replace("-", "_"))


def expected_modules(specs: list[str]) -> list[tuple[str, str]]:
    """requirement 串列表 → [(原声明串, 待探测模块)]；工具类包不计入。"""
    return [(spec.strip(), import_name(spec))
            for spec in specs if normalized_dist(spec) not in NON_RUNTIME_TOOLS]


def probe_module(module: str) -> bool:
    """只问「装没装」：find_spec 不执行模块，避免注册类副作用。"""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def find_missing(manifest: dict[str, list[str]], probe=probe_module):
    """按分组返回缺失项 [(group, 声明串, 模块)]；同一声明在多组出现只报一次。"""
    missing = []
    seen = set()
    for group, specs in manifest.items():
        for spec, module in expected_modules(specs):
            if (spec, module) in seen:
                continue
            seen.add((spec, module))
            if not probe(module):
                missing.append((group, spec, module))
    return missing


def install_hint(missing) -> str:
    """把缺失清单翻译成一条 pip 安装建议（版本约束沿用声明原样并加引号，避免 shell 重定向）。"""
    specs = list(dict.fromkeys(spec for _, spec, _ in missing))
    return "python3 -m pip install " + " ".join(shlex.quote(spec) for spec in specs)


def check_install_scripts(root: str) -> list[str]:
    """install-worker.sh 的 WORKER_DEPS 必须覆盖 pyproject ``[worker]`` extra。

    历史形态：pyproject 补了 cubesandbox / requests / cryptography，bash 硬列表没跟上，
    离线装机缺平台 SDK，worker 侧模板扫描静默跳过（引擎永远注册不上）。
    requirements-worker.txt 不参与本断言——它是 pip 直装通道，合法携带离线 wheel 集
    不覆盖的 otel/openpyxl/SQLAlchemy。
    """
    project = load_pyproject(os.path.join(root, "pyproject.toml"))["project"]
    declared = project.get("optional-dependencies", {}).get("worker", [])
    script = os.path.join(root, "scripts", "install-worker.sh")
    with open(script, encoding="utf-8") as f:
        m = re.search(r'^WORKER_DEPS="([^"]*)"', f.read(), re.MULTILINE)
    if not m:
        return ["scripts/install-worker.sh: WORKER_DEPS 列表未找到"]
    installed = {normalized_dist(token) for token in m.group(1).split()}
    return [spec for spec in declared if normalized_dist(spec) not in installed]


def main(argv=None, probe=probe_module) -> int:
    parser = argparse.ArgumentParser(description="依赖清单驱动的安装预检")
    parser.add_argument("--root", default=_REPO_ROOT, help="仓库根目录（默认本脚本上级目录）")
    parser.add_argument("--group", choices=("all", "core", "worker"), default="all")
    parser.add_argument("--check-install-scripts", action="store_true",
                        help="断言 install-worker.sh 的 WORKER_DEPS 未落后于 pyproject [worker]")
    args = parser.parse_args(argv)

    try:
        manifest = derive_manifest(args.root)
    except (ImportError, OSError, ValueError, KeyError) as exc:  # 清单读不出 ≠ 依赖缺失，分开报
        print(f"[FATAL] 依赖清单无法解析: {exc}", file=sys.stderr)
        return 2
    if args.group != "all":
        manifest = {args.group: manifest[args.group]}

    rc = 0
    if args.check_install_scripts:
        drift = check_install_scripts(args.root)
        if drift:
            rc = 1
            print("[FAIL] install-worker.sh 的 WORKER_DEPS 落后于 pyproject [worker]: "
                  + ", ".join(drift))

    missing = find_missing(manifest, probe=probe)
    checked = sum(len(expected_modules(specs)) for specs in manifest.values())
    if missing:
        rc = 1
        print(f"[FAIL] 依赖预检：{len(missing)}/{checked} 个声明依赖无法 import")
        for group, spec, module in missing:
            print(f"  - [{group}] {spec} (import {module})")
        print(f"  安装：{install_hint(missing)}")
    else:
        print(f"[ok] 依赖预检：{checked} 个声明依赖全部可 import")
    return rc


if __name__ == "__main__":
    sys.exit(main())