from __future__ import annotations

import ast
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[2] / "src" / "api"
ENTRY = "d109_platform_object_startup"


def _lifespan(module_file: str) -> ast.AsyncFunctionDef:
    tree = ast.parse((API_DIR / module_file).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan":
            return node
    raise AssertionError(f"{module_file}: 找不到 async def lifespan")


def _calls(node: ast.AsyncFunctionDef) -> set[str]:
    return {n.func.id for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def _decorators(node: ast.AsyncFunctionDef) -> str:
    return " ".join(ast.unparse(d) for d in node.decorator_list)


def test_grape_server_lifespan_runs_d109_startup():
    assert ENTRY in _calls(_lifespan("grape_server.py"))


def test_main_lifespan_runs_d109_startup():
    assert ENTRY in _calls(_lifespan("main.py"))


def test_main_lifespan_keeps_asynccontextmanager_decorator():
    decos = _decorators(_lifespan("main.py"))
    assert "asynccontextmanager" in decos, (
        f"main.lifespan 丢了装饰器（实际装饰器={decos!r}）—— "
        "启动装配函数插在装饰器与 def 之间会把装饰器抢走"
    )


def test_grape_server_lifespan_keeps_asynccontextmanager_decorator():
    decos = _decorators(_lifespan("grape_server.py"))
    assert "asynccontextmanager" in decos, f"grape_server.lifespan 装饰器异常：{decos!r}"
