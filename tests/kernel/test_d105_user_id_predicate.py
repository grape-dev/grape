
import ast
import pathlib
import re

import pytest

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"

USER_ID_NAMES = {
    "user_id", "task_user_id", "_task_user_id", "_user_id", "owner_user_id",
    "host_user_id", "_host_uid", "uid", "_uid", "user_uid", "_user_uid",
}

SQL_BAD = re.compile(r"\b(user_id)\s*>\s*0\b", re.I)
SQL_BAD_ACCOUNT_PK = re.compile(r"\b(ga\.id|grape_accounts\.id|a\.id|id)\s*>\s*0\b", re.I)


def _py_files():
    for p in sorted(SRC.rglob("*.py")):
        if "__pycache__" in str(p):
            continue
        yield p


def _compare_violations(path: pathlib.Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left] + list(node.comparators)
        for i, op in enumerate(node.ops):
            if not isinstance(op, (ast.Gt, ast.GtE, ast.Lt, ast.LtE)):
                continue
            left, right = operands[i], operands[i + 1]
            name = getattr(left, "id", None) or getattr(left, "attr", None)
            const = right.value if isinstance(right, ast.Constant) else None
            if name in USER_ID_NAMES and const == 0:
                out.append((node.lineno, f"{name} {type(op).__name__} 0"))
            name_r = getattr(right, "id", None) or getattr(right, "attr", None)
            const_l = left.value if isinstance(left, ast.Constant) else None
            if name_r in USER_ID_NAMES and const_l == 0:
                out.append((node.lineno, f"0 {type(op).__name__} {name_r}"))
    return out


def test_no_numeric_user_id_comparison():
    offenders = []
    for path in _py_files():
        for lineno, expr in _compare_violations(path):
            offenders.append(f"{path.relative_to(SRC.parent)}:{lineno}: {expr}")
    assert not offenders, (
        "user_id 是 UUID 字符串（D105），数值比较会 TypeError。"
        "请改用 src.kernel.user_ids.has_user_id()：" + "; ".join(offenders)
    )


def _docstring_nodes(tree):
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                out.add(id(body[0].value))
    return out


def test_no_numeric_user_id_predicate_in_sql():
    offenders = []
    for path in _py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in skip:
                    continue
                text = node.value
                if SQL_BAD.search(text):
                    offenders.append(f"{path.relative_to(SRC.parent)}: SQL user_id>0")
                elif SQL_BAD_ACCOUNT_PK.search(text) and "grape_accounts" in text:
                    offenders.append(f"{path.relative_to(SRC.parent)}: SQL 账号主键 id>0")
    assert not offenders, (
        "SQL 里不要用 user_id>0（SQLite 恒真 / MySQL 恒假），"
        "请用 \"user_id IS NOT NULL AND user_id NOT IN ('', '0')\"：" + "; ".join(offenders)
    )


def test_has_user_id_semantics():
    from src.kernel.user_ids import has_user_id

    assert has_user_id("0190f3a1-1b2c-7d3e-8f40-1234567890ab") is True
    assert has_user_id("12") is True
    assert has_user_id(12) is True
    for unset in (None, "", "0", 0, "none", "null", "  "):
        assert has_user_id(unset) is False, unset
    assert has_user_id(True) is False
