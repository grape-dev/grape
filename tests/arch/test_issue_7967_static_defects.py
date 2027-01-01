import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

_TREES = [
    (path, ast.parse(path.read_text(encoding="utf-8")))
    for path in sorted(SRC_ROOT.rglob("*.py"))
    if "node_modules" not in path.parts
]


def _trees():
    yield from _TREES


def test_no_bare_except_in_src():
    offenders = []
    for path, tree in _trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                offenders.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno}")
    assert not offenders, f"bare except found: {offenders}"


def test_no_duplicate_literal_keys_or_set_elements():
    key_offenders = []
    set_offenders = []
    for path, tree in _trees():
        rel = path.relative_to(SRC_ROOT)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                seen = set()
                for key in node.keys:
                    if isinstance(key, ast.Constant):
                        token = (type(key.value), key.value)
                        if token in seen:
                            key_offenders.append(f"{rel}:{key.lineno}:{key.value!r}")
                        seen.add(token)
            elif isinstance(node, ast.Set):
                seen = set()
                for elt in node.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, (str, int)):
                        token = (type(elt.value), elt.value)
                        if token in seen:
                            set_offenders.append(f"{rel}:{elt.lineno}:{elt.value!r}")
                        seen.add(token)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"set", "frozenset"}
            ):
                for arg in node.args:
                    if not isinstance(arg, (ast.Set, ast.List, ast.Tuple)):
                        continue
                    seen = set()
                    for elt in arg.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, (str, int)):
                            token = (type(elt.value), elt.value)
                            if token in seen:
                                set_offenders.append(f"{rel}:{elt.lineno}:{elt.value!r}")
                            seen.add(token)
    assert not key_offenders, f"duplicate dict keys found: {key_offenders}"
    assert not set_offenders, f"duplicate set elements found: {set_offenders}"


def test_no_unreachable_statements_after_terminators():
    offenders = []
    for path, tree in _trees():
        rel = path.relative_to(SRC_ROOT)
        for node in ast.walk(tree):
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if not isinstance(block, list):
                    continue
                for idx, stmt in enumerate(block[:-1]):
                    if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                        offenders.append(f"{rel}:{block[idx + 1].lineno}")
    assert not offenders, f"unreachable statements found: {offenders}"