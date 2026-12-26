import ast
import os
import re

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
_ROOT = os.path.dirname(_SRC)

_CHAIN_IMPORTS = [
    ("src/api/deps.py", "get_user_token_for_repo"),
    ("src/domains/mgmt/auth/grape_account_db.py", "get_grape_account_by_id"),
    ("src/domains/mgmt/auth/grape_account_db.py", "resolve_user_id_by_platform_login"),
]


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestWorkerTokenChain:
    def test_manifest_contains_deps_and_persistence(self):
        from src.kernel.worker_package import MANIFEST
        assert "src/api/deps.py" in MANIFEST, (
            "MANIFEST 缺 src/api/deps.py —— agent.py:2371 chat 链 import 即炸，"
            "token 注入静默降级（D85 回潮）"
        )
        assert "src/persistence/" in MANIFEST, (
            "MANIFEST 缺 src/persistence/ —— grape_account_db 模块级 ORM import 炸，"
            "身份解析降级（D85 回潮）"
        )

    def test_worker_requirements_contain_sqlalchemy_fastapi(self):
        rw = _read("requirements-worker.txt")
        assert re.search(r"^SQLAlchemy\s*>=\s*2\.0", rw, re.M), (
            "requirements-worker.txt 缺 SQLAlchemy>=2.0 —— persistence ORM 依赖缺失，"
            "grape_account_db import 炸（D85 回潮）"
        )
        assert re.search(r"^fastapi\s*>=", rw, re.M), (
            "requirements-worker.txt 缺 fastapi —— deps.py 顶层 from fastapi import 炸"
        )

    def test_chain_entry_symbols_importable_in_closure(self):
        for rel, symbol in _CHAIN_IMPORTS:
            src = _read(rel)
            tree = ast.parse(src)
            names = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(node.name)
            assert symbol in names, (
                f"{rel} 不含入口符号 {symbol} —— 名单过期，更新 "
                f"test_s113 _CHAIN_IMPORTS（agent.py/engine_select.py 调用面可能已迁移）"
            )

    def test_callers_reference_chain(self):
        agent = _read(os.path.join("src", "domains", "runtime", "engine", "agent.py"))
        assert "from src.api.deps import get_user_token_for_repo" in agent, (
            "agent.py 不再 import get_user_token_for_repo —— 调用面迁移，更新名单"
        )
        es = _read(os.path.join("src", "domains", "runtime", "engine", "engine_select.py"))
        assert "resolve_user_id_by_platform_login" in es, (
            "engine_select.py 不再引用 resolve_user_id_by_platform_login —— 名单过期"
        )

    def test_grape_account_db_persistence_import_face(self):
        from src.kernel.worker_package import MANIFEST
        ga = _read(os.path.join("src", "auth", "grape_account_db.py"))
        tree = ast.parse(ga)
        toplevel_orm = False
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src.kernel.persistence"):
                toplevel_orm = True
                break
        if toplevel_orm:
            assert "src/persistence/" in MANIFEST, (
                "grape_account_db 顶层 import src.kernel.persistence 但 MANIFEST 无该目录"
                "（D85 回潮：模块级 ORM import 与包闭包脱同步）"
            )

    def test_sqlite_semantics_probe(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DEVOPS_DB_PATH", str(tmp_path / "probe_sessions.db"))
        import src.kernel.session_manager as sm
        _probe_conn = sm.sqlite3.connect(str(tmp_path / "probe_sessions.db"), check_same_thread=False)
        monkeypatch.setattr(sm, "db", _probe_conn)
        import src.domains.mgmt.auth.grape_account_db as _gad
        monkeypatch.setattr(_gad, "db", _probe_conn)
        monkeypatch.setattr(_gad, "db_lock", sm.db_lock)
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id, resolve_user_id_by_platform_login
        uid = resolve_user_id_by_platform_login("gitcode", "nobody")
        assert uid == 0 or uid is None, f"空库身份解析应返回空，实得 {uid!r}"
        acc = get_grape_account_by_id(1)
        assert acc is None or acc == {}, f"空库账号查询应返回空，实得 {acc!r}"
