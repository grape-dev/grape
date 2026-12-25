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
        str(uuid.uuid4()),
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

    def test_no_int_cast_in_resolver_source(self):
        import ast
        import inspect
        from src.domains.mgmt import public as _pub
        src = inspect.getsource(_pub.active_account_id_by_username)
        fn = ast.parse(src.strip()).body[0]
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "int":
                pytest.fail("id 域为 UUID 字符串，resolver 禁止 int() 主键转换")

    def test_dead_int_resolver_not_reintroduced(self):
        import inspect
        from src.domains.mgmt import public as _pub
        assert not hasattr(_pub, "account_id_by_username"), \
            "account_id_by_username 已删（零调用方 + int() 旧口径崩溃点）"
