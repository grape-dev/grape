
import inspect

from src.api import db_setup


def _mig():
    return next(m for m in db_setup._MIGRATIONS if m.version == "202611200001")


def test_registered_as_cleanup_semantics():
    m = _mig()
    assert m.name == "takeover-sessions-user-id-uuid-v1"
    assert m.kind == "cleanup", "含 MODIFY COLUMN 的迁移必须走 cleanup（min_code_version 门槛）"


def test_uses_destructive_gate_and_covers_runtime_domain():
    src = inspect.getsource(db_setup._fn_takeover_sessions_user_id_uuid_v1)
    assert "_destructive_ddl(" in src, "MODIFY 必须经 _destructive_ddl 收口，禁止裸 ALTER"
    assert 'kind_hint="cleanup"' in src
    assert 'uses_own_dsn("runtime")' in src, "runtime 域库要单独覆盖（进程库同名表不是权威）"
    assert "raise RuntimeError" in src, "被门槛拦下必须抛错（否则迁移盖章而 DDL 未执行）"
