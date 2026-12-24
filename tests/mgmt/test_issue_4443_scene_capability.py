import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import scenes as scenes_mod


@pytest.fixture
def fake_db(monkeypatch):
    def _install(*, runtimes: int = 1, caps=("sre",), caps_enabled: int | None = None):
        _caps = set(caps)
        _enabled = caps_enabled if caps_enabled is not None else (len(_caps) if _caps else 0)
        def _snapshot(tag: str):
            hit = bool(_caps) and (tag in _caps or "all" in _caps)
            return runtimes, _enabled, hit
        monkeypatch.setattr(scenes_mod._rt_scenes, "pool_capability_snapshot", _snapshot)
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
    fake_db(runtimes=0, caps=())
    scenes_mod._validate_scene_pool_capability([_node("qa")], is_new=True)


def test_empty_capability_table_is_transient(fake_db):
    fake_db(runtimes=3, caps=(), caps_enabled=0)
    scenes_mod._validate_scene_pool_capability([_node("qa")], is_new=True)


def test_explicit_binding_node_is_skipped(fake_db):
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
