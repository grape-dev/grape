import ast
from pathlib import Path

AGENT_PATH = Path(__file__).resolve().parents[2] / "src" / "domains" / "runtime" / "engine" / "agent.py"


def _events(fn):
    events = []
    params = {
        a.arg
        for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs
        + ([fn.args.vararg] if fn.args.vararg else [])
        + ([fn.args.kwarg] if fn.args.kwarg else [])
    }
    nonlocals = {name for node in ast.walk(fn) if isinstance(node, ast.Nonlocal) for name in node.names}
    globals_ = {name for node in ast.walk(fn) if isinstance(node, ast.Global) for name in node.names}

    def walk(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(child, ast.Name):
                kind = "store" if isinstance(child.ctx, ast.Store) else "read"
                events.append((child.lineno, kind, child.id))
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    events.append((child.lineno, "store", (alias.asname or alias.name).split(".")[0]))
            elif isinstance(child, ast.ExceptHandler) and child.name:
                events.append((child.lineno, "store", child.name))
            walk(child)

    for statement in fn.body:
        walk(statement)
    return events, params, nonlocals, globals_


def _bound_names(fn):
    events, params, _, _ = _events(fn)
    return {name for _, kind, name in events if kind == "store"} | params


def test_nested_functions_do_not_implicitly_shadow_enclosing_bindings():
    tree = ast.parse(AGENT_PATH.read_text(encoding="utf-8"))
    offenders = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.stack = []

        def visit_FunctionDef(self, node):
            self._enter(node)

        def visit_AsyncFunctionDef(self, node):
            self._enter(node)

        def _enter(self, node):
            if self.stack:
                outer = _bound_names(self.stack[-1])
                events, params, nonlocals, globals_ = _events(node)
                stores = {name for _, kind, name in events if kind == "store"} - params - nonlocals - globals_
                for name in sorted(stores & outer):
                    reads = [line for line, kind, nm in events if nm == name and kind == "read"]
                    if not reads:
                        continue
                    first_store = min(line for line, kind, nm in events if nm == name and kind == "store")
                    if min(reads) < first_store:
                        offenders.append((node.name, name, min(reads), first_store))
            self.stack.append(node)
            self.generic_visit(node)
            self.stack.pop()

    Visitor().visit(tree)
    assert offenders == []
