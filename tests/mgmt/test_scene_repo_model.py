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
            c.execute("DELETE FROM user_repos WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        except Exception:
            pass
        db.commit()
    yield


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


def test_scene_table_has_no_scope_userid():
    from src.api import db_setup
    db_setup.init_database()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        cols = {r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()}
    assert "scope" not in cols, f"scope column should be removed, got {cols}"
    assert "user_id" not in cols, f"user_id column should be removed, got {cols}"
    assert "repo_key" in cols


def test_dedupe_repo_scene_across_repos():
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene("default", "通用开发", "", "gitcode:a/r", [{"id": "issue", "skill": "issue-v2"}])
    create_custom_scene("default", "通用开发", "", "gitcode:b/r", [{"id": "issue", "skill": "issue-v2"}])
    from src.domains.mgmt.pipeline_config import get_scenes
    assert len(get_scenes(repo_key="gitcode:a/r")) == 1
    assert len(get_scenes(repo_key="gitcode:b/r")) == 1


def test_apply_default_scene_from_market():
    from src.api import db_setup
    db_setup.init_database()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM scene_market WHERE name='default' AND source='official' LIMIT 1")
        if not c.fetchone():
            c.execute(
                "INSERT INTO scene_market (name, display_name, version, description, market_description, category_id, is_featured, like_count, source, source_user_id, recommended_template, nodes_json, onboarding, is_active) "
                "VALUES ('default','通用开发','1.0.0','','',1,1,0,'official',0,'hello-flask','[]','repo-onboarding',1)")
            db.commit()
    from src.domains.mgmt.pipeline_config import get_scenes, apply_default_scene_to_repo
    from src.domains.mgmt.user.db import add_managed_repo
    add_managed_repo("gitcode:new/repo", "new", "repo")
    ok = apply_default_scene_to_repo("gitcode:new/repo")
    assert ok is True
    scenes = get_scenes(repo_key="gitcode:new/repo")
    assert any(s["id"] == "default" for s in scenes), f"default scene not applied: {scenes}"
    _def = next((s for s in scenes if s["id"] == "default"), None)
    assert _def, "default scene missing in get_scenes"
    assert _def.get("display_name") == "通用开发", f"display_name should be 通用开发, got {_def.get('display_name')!r}"
    from src.domains.mgmt.user.db import get_repo_scene
    assert get_repo_scene("gitcode:new/repo") == "default"


def test_apply_default_scene_disabled():
    from src.api import db_setup
    db_setup.init_database()
    from src.domains.mgmt import pipeline_config
    orig = os.environ.get("DEFAULT_SCENE_MARKET_NAME")
    os.environ["DEFAULT_SCENE_MARKET_NAME"] = ""
    try:
        ok = pipeline_config.apply_default_scene_to_repo("gitcode:empty/repo")
        assert ok is False
        from src.domains.mgmt.pipeline_config import get_scenes
        assert get_scenes(repo_key="gitcode:empty/repo") == []
    finally:
        if orig is not None:
            os.environ["DEFAULT_SCENE_MARKET_NAME"] = orig
        else:
            os.environ.pop("DEFAULT_SCENE_MARKET_NAME", None)


def test_apply_custom_default_scene():
    from src.api import db_setup
    db_setup.init_database()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM scene_market WHERE name='iac' AND source='official' LIMIT 1")
        if not c.fetchone():
            c.execute(
                "INSERT INTO scene_market (name, display_name, version, description, market_description, category_id, is_featured, like_count, source, source_user_id, recommended_template, nodes_json, onboarding, is_active) "
                "VALUES ('iac','IaC开发','1.0.0','','',1,1,0,'official',0,'tf-infra','[]','repo-onboarding',1)")
            db.commit()
    from src.domains.mgmt import pipeline_config
    orig = os.environ.get("DEFAULT_SCENE_MARKET_NAME")
    os.environ["DEFAULT_SCENE_MARKET_NAME"] = "iac"
    try:
        ok = pipeline_config.apply_default_scene_to_repo("gitcode:iac/repo")
        assert ok is True
        from src.domains.mgmt.pipeline_config import get_scenes
        scenes = get_scenes(repo_key="gitcode:iac/repo")
        assert any(s["id"] == "iac" for s in scenes), f"iac scene not applied: {scenes}"
    finally:
        if orig is not None:
            os.environ["DEFAULT_SCENE_MARKET_NAME"] = orig
        else:
            os.environ.pop("DEFAULT_SCENE_MARKET_NAME", None)


def test_dev_scene_default_empty():
    from src.api import db_setup
    db_setup.init_database()
    from src.domains.mgmt.user.db import add_managed_repo
    add_managed_repo("gitcode:devempty/repo", "devempty", "repo")
    from src.domains.mgmt.user.db import get_repo_scene
    assert get_repo_scene("gitcode:devempty/repo") == ""


def test_set_repo_scene_empty_not_default():
    from src.api import db_setup
    db_setup.init_database()
    from src.domains.mgmt.user.db import add_managed_repo, set_repo_scene, get_repo_scene
    add_managed_repo("gitcode:setempty/repo", "setempty", "repo")
    set_repo_scene("gitcode:setempty/repo", "")
    assert get_repo_scene("gitcode:setempty/repo") == ""
