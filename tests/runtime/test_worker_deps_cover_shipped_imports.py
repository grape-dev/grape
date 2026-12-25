"""Issue #2092 护栏：worker 随包模块的第三方依赖必须被 requirements-worker.txt 声明。

背景（上游 #11 / GitCode #2092）：`src/kernel/worker_package.py` 的 MANIFEST 包含
`src/kernel/mysql_compat.py`，它模块级 `import pymysql`；而 requirements-worker.txt 只声明了
aiohttp/bcrypt/click/httpx → 按文档装 worker，一 import 就 ModuleNotFoundError。

钉两层：
1. worker 启动/执行链上模块的**模块级**第三方 import 必须在依赖清单里；
2. mysql_compat 的两处具体依赖：惰性导入 pymysql（不得模块级 import）、懒加载 DBUtils（MySQL 连接池）。

注：MANIFEST 里 `src/agent/`、`src/domains/` 等还有若干模块级第三方 import（PIL / rapidocr /
prometheus-client / fastapi 等），不在 worker 启动链上，属独立依赖面，不在本 issue 范围。
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQ = ROOT / "requirements-worker.txt"

# worker 启动 → 执行链（MANIFEST 里 import 期会求值的那批）
HOT_PATH = [
    "src/__init__.py",
    "src/kernel/config.py",
    "src/kernel/prompt_builder.py",
    "src/kernel/session_manager.py",
    "src/kernel/mysql_compat.py",
    "src/kernel/time_utils.py",
    "src/api/session_store.py",
]

DIST_MAP = {
    "pymysql": "pymysql",
    "dbutils": "dbutils",
    "aiohttp": "aiohttp",
    "bcrypt": "bcrypt",
    "click": "click",
    "httpx": "httpx",
    "yaml": "PyYAML",
    "jwt": "PyJWT",
    # opentelemetry 的 import 根名由 opentelemetry-sdk/api 提供，清单按发行包声明
    "opentelemetry": "opentelemetry-sdk",
}


def _declared_dists() -> set[str]:
    out = set()
    for line in REQ.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[<>=!\[;]", line, 1)[0].strip().lower()
        if name:
            out.add(name)
    return out


def _module_level_roots(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    nodes: list[ast.AST] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Try):
            continue
        nodes.extend(ast.walk(stmt))
    roots = []
    for node in nodes:
        if isinstance(node, ast.Import):
            roots += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.append(node.module.split(".")[0])
    return roots


def test_worker_hot_path_imports_are_declared():
    declared = _declared_dists()
    stdlib = set(sys.stdlib_module_names)
    missing: dict[str, list[str]] = {}
    for rel in HOT_PATH:
        p = ROOT / rel
        if not p.is_file():
            continue
        for root in _module_level_roots(p):
            if root in stdlib or root == "src":
                continue
            dist = DIST_MAP.get(root, root).lower()
            if dist not in declared:
                missing.setdefault(dist, []).append(rel)
    assert not missing, (
        "worker 启动链模块 import 的第三方包未在 requirements-worker.txt 声明：\n"
        + "\n".join(f"  - {d}: {sorted(set(f))}" for d, f in sorted(missing.items()))
    )


def _top_level_imports(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            names.update(a.name.split(".")[0] for a in stmt.names)
        elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module:
            names.add(stmt.module.split(".")[0])
    return names


def test_pymysql_declared_for_mysql_compat():
    path = ROOT / "src/kernel/mysql_compat.py"
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    assert "pymysql" not in _top_level_imports(tree), "mysql_compat 不得在模块级 import pymysql（惰性导入契约）"
    require_fn = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_require_pymysql"),
        None,
    )
    assert require_fn is not None, "mysql_compat 需保留 _require_pymysql 惰性导入入口"
    lazy_names = {
        a.name.split(".")[0]
        for node in ast.walk(require_fn)
        if isinstance(node, ast.Import)
        for a in node.names
    }
    assert "pymysql" in lazy_names, "_require_pymysql 需在函数内按需 import pymysql"
    assert "pymysql" in _declared_dists(), "requirements-worker.txt 必须声明 pymysql"


def test_dbutils_declared_for_mysql_pool():
    text = (ROOT / "src/kernel/mysql_compat.py").read_text(encoding="utf-8", errors="replace")
    assert "from dbutils.pooled_db import PooledDB" in text
    assert "dbutils" in _declared_dists(), "requirements-worker.txt 必须声明 DBUtils（提供 dbutils）"
