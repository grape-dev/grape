import ast
import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_DB_SETUP = os.path.join(ROOT, "src", "api", "db_setup.py")
_OWNER_DDL_MODULES = tuple(
    os.path.join(ROOT, "src", "domains", _d, "schema_ddl.py")
    for _d in ("mgmt", "runtime", "insight"))

_EXPECTED = {
    "202611140001": ("create-credential-usage-log-table", "_fn_create_credential_usage_log_table"),
    "202611140002": ("create-system-credentials-table", "_fn_create_system_credentials_table"),
    "202611140003": ("repair-agent-tasks-trace-context", "_fn_repair_agent_tasks_trace_context"),
    "202611140004": ("issue-state-scene-user-id-text-normalize",
                     "_fn_issue_state_scene_user_id_text_normalize"),
}


def _tree():
    with open(_DB_SETUP, encoding="utf-8") as f:
        return ast.parse(f.read())


def _registered():
    out = {}
    for node in ast.walk(_tree()):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "register_migration"):
            continue
        kw = {}
        for k in node.keywords:
            if k.arg in ("version", "name"):
                try:
                    kw[k.arg] = ast.literal_eval(k.value)
                except (ValueError, TypeError):
                    continue
            elif k.arg == "fn" and isinstance(k.value, ast.Name):
                kw["fn"] = k.value.id
        if kw.get("version"):
            out[kw["version"]] = (kw.get("name"), kw.get("fn"))
    return out


def test_stage1_migrations_still_registered():
    reg = _registered()
    for version, (name, fn) in _EXPECTED.items():
        assert version in reg, f"阶段一迁移 {version} 丢失（{name}）"
        got_name, got_fn = reg[version]
        assert got_name == name, f"{version} 名称漂移：{got_name} != {name}"
        assert got_fn == fn, f"{version} fn 漂移：{got_fn} != {fn}"


def _const_source(const: str):
    pattern = re.compile(rf"^\s*{re.escape(const)}\s*=", re.MULTILINE)
    for path in (_DB_SETUP,) + _OWNER_DDL_MODULES:
        with open(path, encoding="utf-8") as f:
            src = f.read()
        if pattern.search(src):
            return src, path
    return None, None


def test_stage1_ddl_constants_present():
    with open(_DB_SETUP, encoding="utf-8") as f:
        db_setup_src = f.read()
    for const in ("_CUL_DDL", "_SC_DDL"):
        src, path = _const_source(const)
        assert src is not None, f"{const} 缺失——建表迁移会 NameError"
        value = re.search(rf"^\s*{re.escape(const)}\s*=\s*(.*)", src,
                          re.MULTILINE | re.DOTALL).group(1)
        assert "CREATE TABLE IF NOT EXISTS" in value[:400], \
            f"{path} 的 {const} 不含 CREATE TABLE IF NOT EXISTS（非幂等）"
        assert const in db_setup_src, f"{const} 未被 db_setup 引用（建表迁移会 NameError）"


def test_trace_context_repair_uses_allow_copy():
    for node in ast.walk(_tree()):
        if isinstance(node, ast.FunctionDef) and node.name == "_fn_repair_agent_tasks_trace_context":
            call = next(n for n in ast.walk(node)
                        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                        and n.func.id == "_ensure_column")
            kwargs = {k.arg: ast.literal_eval(k.value) for k in call.keywords
                      if k.arg in ("allow_copy", "strict")}
            assert kwargs.get("allow_copy") is True, "缺少 allow_copy=True"
            assert kwargs.get("strict") is True, "缺少 strict=True（静默失败会盖章）"
            ddl = ast.literal_eval(call.args[3])
            assert "DEFAULT" not in ddl.upper(), f"DDL 仍带默认值：{ddl}"
            return
    raise AssertionError("未找到 _fn_repair_agent_tasks_trace_context")
