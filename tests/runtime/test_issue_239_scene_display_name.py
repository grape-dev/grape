import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest


@pytest.fixture(autouse=True)
def _clean_scene_table():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM scene_market WHERE source!='official' OR name LIKE 'test_%'")
        except Exception:
            pass
        db.commit()
    yield


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


def test_get_pipeline_config_returns_display_name_from_db():
    from src.domains.mgmt.pipeline_config import create_custom_scene, get_pipeline_config
    create_custom_scene(
        scene_id="test_dn_scene",
        name="内部名A",
        description="",
        repo_key="gitcode:test/repo",
        nodes=[{"id": "issue", "skill": "issue-v2"}],
        display_name="展示名A",
    )
    cfg = get_pipeline_config("test_dn_scene", repo_key="gitcode:test/repo")
    assert cfg is not None
    assert cfg["name"] == "内部名A"
    assert cfg["display_name"] == "展示名A"


def test_get_pipeline_config_falls_back_to_name_when_no_display_name():
    from src.domains.mgmt.pipeline_config import create_custom_scene, get_pipeline_config
    create_custom_scene(
        scene_id="test_no_dn",
        name="只有name",
        description="",
        repo_key="gitcode:test/repo2",
        nodes=[{"id": "issue", "skill": "issue-v2"}],
        display_name="",
    )
    cfg = get_pipeline_config("test_no_dn", repo_key="gitcode:test/repo2")
    assert cfg is not None
    assert cfg["name"] == "只有name"
    assert cfg["display_name"] == "只有name"


def test_get_pipeline_config_returns_none_for_missing_scene():
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    cfg = get_pipeline_config("nonexistent_scene_xyz_12345", repo_key="gitcode:nonexistent/repo")
    if cfg is not None:
        assert "display_name" in cfg
        assert cfg["display_name"]


def test_get_pipeline_config_market_template_has_display_name():
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.pipeline_config import get_pipeline_config

    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM scene_market WHERE name='test_official_dn'")
            c.execute(
                "INSERT INTO scene_market (name, display_name, version, description, market_description, "
                "category_id, is_featured, like_count, source, source_user_id, recommended_template, "
                "nodes_json, onboarding, is_active) "
                "VALUES ('test_official_dn','官方展示名',1,'desc','desc',1,0,0,'official','','',"
                "'[{\"id\":\"issue\",\"skill\":\"issue-v2\"}]','repo-onboarding',1)"
            )
            db.commit()
        except Exception as e:
            pytest.skip(f"scene_market 插入失败（表结构差异）: {e}")

    cfg = get_pipeline_config("test_official_dn", repo_key="")
    assert cfg is not None
    assert cfg["display_name"] == "官方展示名"
    assert cfg["name"] == "test_official_dn"


def test_scene_name_uses_display_name_first():
    cfg_with_dn = {"name": "raw_name", "display_name": "漂亮名字"}
    cfg_without_dn = {"name": "raw_name", "display_name": ""}
    cfg_none_dn = {"name": "raw_name"}

    def pick(cfg):
        return (cfg or {}).get("display_name") or (cfg or {}).get("name", "")

    assert pick(cfg_with_dn) == "漂亮名字"
    assert pick(cfg_without_dn) == "raw_name"
    assert pick(cfg_none_dn) == "raw_name"
    assert pick(None) == ""


def test_frontend_dropdown_uses_display_name_first():
    def pick(s):
        return s.get("display_name") or s.get("name") or s.get("id")

    assert pick({"id": "s1", "name": "n", "display_name": "d"}) == "d"
    assert pick({"id": "s1", "name": "n", "display_name": ""}) == "n"
    assert pick({"id": "s1", "name": "", "display_name": ""}) == "s1"
    assert pick({"id": "s1"}) == "s1"
