"""[D105 · uuid 主键回归] 账号 id 解析原语的 int() 旧口径清零。

背景（2026-12-02 实证）：grape_accounts.id 迁 UUID 后，
`active_account_id_by_username` 仍 `int((row or [0])[0] or 0)`——whoami 的
owner 解析（routes/runtime.py:755）每次 ValueError 刷
"owner id resolution failed (invalid literal for int()...)"；
sandbox_provider_report 的同名调用（原 runtime.py:5493，死代码随修删除）同理。
本套件把「uuid 值原样返回、不 int()」锁成行为契约。
"""
import uuid

import pytest


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return self._rows[0] if self._rows else None


class TestAccountIdResolutionUuidAware:

    @pytest.mark.parametrize("aid", [
        str(uuid.uuid4()),          # D105 后的 UUID 主键
        "ab6f2d01-e22d-4252-ab0e-8c5eaddf5953",
    ])
    def test_active_account_id_returns_uuid_verbatim(self, monkeypatch, aid):
        from src.domains.mgmt import public as _pub
        monkeypatch.setattr(_pub.db_registry, "cursor",
                            lambda domain: _FakeCursor([(aid,)]))
        out = _pub.active_account_id_by_username("zjj")
        assert out == aid, "uuid 主键必须原样返回，不得 int() 崩溃"

    def test_active_account_id_missing_row_returns_empty(self, monkeypatch):
        from src.domains.mgmt import public as _pub
        monkeypatch.setattr(_pub.db_registry, "cursor",
                            lambda domain: _FakeCursor([]))
        assert _pub.active_account_id_by_username("nobody") == ""
        # 空串与旧 0 哨兵同语义：调用方 `or None` / 真值判定均不受影响

    def test_no_int_cast_in_resolver_source(self):
        """源级棘轮：resolver 代码体（剥离 docstring/注释）不得出现 int( 主键转换"""
        import ast
        import inspect
        from src.domains.mgmt import public as _pub
        src = inspect.getsource(_pub.active_account_id_by_username)
        fn = ast.parse(src.strip()).body[0]
        # 代码体逐 token 检查（docstring 已是 fn.body[0] 的 Expr 常量，不在此集内）
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "int":
                pytest.fail("id 域为 UUID 字符串，resolver 禁止 int() 主键转换")

    def test_dead_int_resolver_not_reintroduced(self):
        """源级棘轮：无调用方的 account_id_by_username（int 版）不得回迁"""
        import inspect
        from src.domains.mgmt import public as _pub
        assert not hasattr(_pub, "account_id_by_username"), \
            "account_id_by_username 已删（零调用方 + int() 旧口径崩溃点）"
