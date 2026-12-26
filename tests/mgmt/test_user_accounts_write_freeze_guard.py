import ast
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_SRC = _TEST_DIR.parents[1] / "src"

_TABLE = "user_accounts"

_DEPRECATED_WRITE_FUNCS = (
    "create_user",
    "verify_user",
    "delete_user",
    "update_password",
    "increment_token_version",
    "get_token_version",
    "link_gitcode_user",
    "link_github_user",
    "save_user_account",
    "delete_user_account",
)

_DEPRECATED_READ_FUNCS: tuple[str, ...] = ()


def _py_files():
    return [p for p in _SRC.rglob("*.py")]


def _table_write_ops(tree: ast.AST, filepath: Path):
    import re
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            sql = node.value
            if _TABLE not in sql:
                continue
            if re.search(rf"INSERT\s+(OR\s+\w+\s+)?INTO\s+{_TABLE}\b", sql, re.I):
                offenders.append((filepath.name, node.lineno, "INSERT"))
            elif re.search(rf"UPDATE\s+{_TABLE}\b", sql, re.I):
                offenders.append((filepath.name, node.lineno, "UPDATE"))
            elif re.search(rf"DELETE\s+FROM\s+{_TABLE}\b", sql, re.I):
                offenders.append((filepath.name, node.lineno, "DELETE"))
    return offenders


def test_gc1_gc2_gc3_user_accounts_zero_writes():
    offenders = []
    for f in _py_files():
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        offenders.extend(_table_write_ops(tree, f))
    assert not offenders, (
        "user_accounts 死表出现写入操作（铁律：废弃表零写入）: "
        f"{offenders}——账号写入必须走 grape_accounts（grape_account_db.py）"
    )


def test_gc4_deprecated_write_funcs_removed():
    db_py = (_SRC / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8")
    alive = []
    for fn in _DEPRECATED_WRITE_FUNCS:
        if ast.parse(db_py):
            import re
            if re.search(rf"^def {fn}\b", db_py, re.M):
                alive.append(fn)
    assert not alive, (
        f"废弃写函数重新出现（user_accounts 写入面冻结铁律）: {alive}——"
        "替代路径: create_grape_account/update_password(grape_account_db.py)/"
        "create_external_identity/save_credential 通道"
    )
