"""Issue #4443：场景保存期节点角色能力校验（新建 400 / 存量 WARN）。

背景：声明了 sre 节点但池内无任何具备 sre 能力的引擎时，`claim_by_tag` 候选为空
静默 `return None`，任务入队后永久 `queued`（生产实测 2h53m、日志零告警）。
这里在**保存期**把缺口暴露出来：新建场景 400 硬阻断，存量场景更新只 WARN。

用脚本化 cursor 注入能力数据面，避免共享测试库中其他用例的引擎/能力行造成串扰。
"""
import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import scenes as scenes_mod


class _FakeCursor:
    """最小 fake cursor：按 SQL 分支返回脚本化能力/引擎数据。"""

    def __init__(self, *, runtimes: int = 1, caps=("sre",)):
        self.runtimes = runtimes
        self.caps = set(caps)
        self._one = None

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        if "COUNT(*) FROM agent_runtimes" in s:
            self._one = (self.runtimes,)
        elif "SELECT 1 FROM engine_capabilities" in s:
            role = (params or [""])[0]
            self._one = (1,) if (role in self.caps or "all" in self.caps) else None
        else:
            self._one = None
        return self

    def fetchone(self):
        return self._one

    def fetchall(self):
        return []


class _FakeDb:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, *a, **kw):
        return self._cursor

    def commit(self):
        pass


@pytest.fixture
def fake_db(monkeypatch):
    def _install(*, runtimes: int = 1, caps=("sre",)):
        cursor = _FakeCursor(runtimes=runtimes, caps=caps)
        monkeypatch.setattr("src.kernel.session_manager.db", _FakeDb(cursor))
        return cursor
    return _install


def _node(role: str, **kw):
    node = {"id": role, "tag": role, "enabled": True, "skill": f"{role}-skill"}
    node.update(kw)
    return node


def test_new_scene_without_capability_is_rejected(fake_db):
    fake_db(caps=("sre",))
    with pytest.raises(HTTPException) as ei:
        scenes_mod._validate_scene_pool_capability([_node("qa")], is_new=True)
    assert ei.value.status_code == 400
    assert "qa" in ei.value.detail["message"]
    assert "Issue #4443" in ei.value.detail["message"]


def test_existing_scene_only_warns(fake_db, caplog):
    fake_db(caps=("sre",))
    with caplog.at_level("WARNING"):
        scenes_mod._validate_scene_pool_capability([_node("qa")], is_new=False)
    assert any("Issue #4443" in (r.message % r.args if r.args else r.message)
               for r in caplog.records) or any("qa" in r.getMessage() for r in caplog.records)


def test_scene_with_capability_passes(fake_db):
    fake_db(caps=("sre",))
    scenes_mod._validate_scene_pool_capability([_node("sre")], is_new=True)


def test_all_wildcard_engine_passes(fake_db):
    fake_db(caps=("all",))
    scenes_mod._validate_scene_pool_capability([_node("qa")], is_new=True)


def test_cold_registry_skips_check(fake_db):
    """引擎注册表为空（冷启动/测试环境）→ 不阻断场景保存。"""
    fake_db(runtimes=0, caps=())
    scenes_mod._validate_scene_pool_capability([_node("qa")], is_new=True)


def test_explicit_binding_node_is_skipped(fake_db):
    """显式绑定 / selector 模式由 _validate_scene_engine_ids 负责，这里不重复判定。"""
    fake_db(caps=())
    scenes_mod._validate_scene_pool_capability(
        [_node("qa", engine_runtime_ids=[123])], is_new=True)
    scenes_mod._validate_scene_pool_capability(
        [_node("qa", engine_runtime_uids=["uid-x"])], is_new=True)
    scenes_mod._validate_scene_pool_capability(
        [_node("qa", engine_selector={"tags": ["scope:global"]})], is_new=True)


def test_disabled_node_is_skipped(fake_db):
    fake_db(caps=())
    scenes_mod._validate_scene_pool_capability(
        [{"id": "qa", "enabled": False}], is_new=True)