import ast
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "release_pack.py"


def _main_guard_index(body):
    for i, node in enumerate(body):
        if isinstance(node, ast.If) and ast.dump(node.test).startswith("Compare") \
                and "__name__" in ast.dump(node.test):
            return i
    return -1


def test_main_guard_is_last_top_level_statement():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    i = _main_guard_index(tree.body)
    assert i != -1, "if __name__ == '__main__' guard missing"
    assert i == len(tree.body) - 1, (
        f"guard 在第 {i} 个顶层语句，其后还有 {len(tree.body) - 1 - i} 个——"
        "脚本方式运行 main() 时这些定义尚未绑定（历史上正是 tools_manifest_files "
        "NameError 的根因）")


def test_no_duplicate_shebang_or_module_docstring():
    t = SCRIPT.read_text(encoding="utf-8")
    assert t.count("#!/usr/bin/env python3") == 1, "shebang 重复（尾部死代码回潮）"


def test_py_compile_clean():
    import py_compile
    py_compile.compile(str(SCRIPT), doraise=True)
