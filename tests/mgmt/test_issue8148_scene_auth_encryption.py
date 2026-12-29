import json
import uuid

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/scene8148"
REPO_PARAM = "org/scene8148"
SCENE = "scene-8148"
EMPTY_SCENE = "scene-8148-empty"
OWNER_ID = "8148001"
OTHER_ID = "8148002"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (EMPTY_SCENE,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE '8148%'")
        c.execute("DELETE FROM scene_market WHERE id >= ?", (8148000,))
        c.execute("DELETE FROM audit_logs WHERE user_id IN (?,?)", (OWNER_ID, OTHER_ID))
        c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id IN (?,?)",
                  (OWNER_ID, OTHER_ID))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (EMPTY_SCENE,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE '8148%'")
        c.execute("DELETE FROM scene_market WHERE id >= ?", (8148000,))
        c.execute("DELETE FROM audit_logs WHERE user_id IN (?,?)", (OWNER_ID, OTHER_ID))
        c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id IN (?,?)",
                  (OWNER_ID, OTHER_ID))
        db.commit()


def _seed_repo(owner_id=OWNER_ID):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (RK, "org", "scene8148", "scene8148"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)", (owner_id, RK, "org", "scene8148"))
        db.commit()


def _seed_scene(advanced_options="{}"):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=SCENE, name="Scene 8148", description="", repo_key=RK, nodes=[])
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE devops_pipeline_scene SET advanced_options=? WHERE scene_id=? AND repo_key=?",
            (advanced_options, SCENE, RK))
        db.commit()


def _body(work_branch="main", custom_fields=None):
    class _B:
        pass
    b = _B()
    b.work_branch = work_branch
    b.custom_fields = custom_fields or []
    b.linked_repos = []
    b.a2a_tail_template = None
    b.evaluation_type = None
    return b


def _user(uid, **extra):
    u = {"id": uid, "username": f"u{uid}", "auth_type": "jwt"}
    u.update(extra)
    return u


def _raw_ao():
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT advanced_options FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
            (SCENE, RK))
        row = c.fetchone()
    return json.loads(row[0]) if (row and row[0]) else {}


def _seed_market(owner_id=OWNER_ID, repo_key=RK):
    from src.domains.mgmt.user.db import create_scene_market
    mid = create_scene_market(
        name=f"m8148-{owner_id}-{id(repo_key)}", display_name="m", description="d",
        scope="repo", repo_key=repo_key, source_user_id=owner_id,
        nodes_json=json.dumps([{"id": "issue", "tag": "issue", "skill": "issue-cli",
                                "enabled": True}]))
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE scene_market SET id=? WHERE id=?", (8148001, mid))
        db.commit()
    return 8148001


def test_scene_update_delete_and_advanced_options_reject_non_member():
    from src.domains.mgmt.routes.scenes import (
        UpdateSceneRequest,
        delete_scene,
        get_advanced_options,
        save_advanced_options,
        update_scene,
    )
    _seed_repo()
    _seed_scene()
    other = _user(OTHER_ID)

    with pytest.raises(HTTPException) as ei:
        update_scene(SCENE, UpdateSceneRequest(nodes=[]), user=other, repo=REPO_PARAM)
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        delete_scene(SCENE, user=other, repo=REPO_PARAM)
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        get_advanced_options(SCENE, user=other, repo=REPO_PARAM)
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        save_advanced_options(SCENE, _body(), user=other, repo=REPO_PARAM)
    assert ei.value.status_code == 403

    assert _raw_ao() == {}


def test_empty_repo_key_update_and_delete_rejected():
    from src.domains.mgmt.routes.scenes import (
        UpdateSceneRequest,
        delete_scene,
        update_scene,
    )
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
            "VALUES (?,?,?,?,?,?)",
            (EMPTY_SCENE, "Empty", "", "[]", 1, "{}"))
        db.commit()
    other = _user(OTHER_ID)
    with pytest.raises(HTTPException) as ei:
        update_scene(EMPTY_SCENE, UpdateSceneRequest(nodes=[], name="HACKED"),
                     user=other, repo="")
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei:
        delete_scene(EMPTY_SCENE, user=other, repo="")
    assert ei.value.status_code == 400
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT name, is_active FROM devops_pipeline_scene WHERE scene_id=?",
            (EMPTY_SCENE,))
        row = c.fetchone()
    assert row == ("Empty", 1)


def test_non_member_gets_403_before_input_validation():
    from src.domains.mgmt.routes.scenes import (
        SceneNodeInput,
        UpdateMarketSceneRequest,
        UpdateSceneRequest,
        save_advanced_options,
        update_market_scene,
        update_scene,
    )
    _seed_repo()
    _seed_scene()
    mid = _seed_market(owner_id=OWNER_ID, repo_key=RK)
    other = _user(OTHER_ID)

    with pytest.raises(HTTPException) as ei:
        update_scene(SCENE, UpdateSceneRequest(
            nodes=[SceneNodeInput(id="bad_role", tag="阶段", skill="vod")]),
            user=other, repo=REPO_PARAM)
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        save_advanced_options(SCENE, _body(work_branch="", custom_fields=[
            {"name": "bad_key", "value": "1"}]), user=other, repo=REPO_PARAM)
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        update_market_scene(mid, UpdateMarketSceneRequest(
            nodes=[{"id": "bad_role", "tag": "阶段", "skill": "vod"}]),
            user=other)
    assert ei.value.status_code == 403


def test_corrupt_secret_value_not_returned_as_ciphertext():
    from src.domains.mgmt.auth.password import hash_password
    from src.domains.mgmt.routes.scenes import (
        SceneAdvancedOptionsRevealBody,
        reveal_advanced_options_secret,
    )
    _seed_repo()
    corrupt = "enc:not-a-valid-ciphertext"
    _seed_scene(json.dumps({
        "work_branch": "main",
        "custom_fields": [{"name": "DEPLOY_SECRET", "value": corrupt,
                           "is_secret": True, "scope": ["all"]}],
    }))
    uid = f"8148{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
            "VALUES (?,?,?,?,?,1,0)", (uid, uid, None, hash_password("pw8148"), uid))
        c.execute("INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
                  "VALUES (?,?,?,?,?)", (OWNER_ID, "", RK, 8148, SCENE))
        db.commit()
    _seed_repo(uid)
    try:
        member = _user(uid)
        with pytest.raises(HTTPException) as ei:
            reveal_advanced_options_secret(
                SCENE, SceneAdvancedOptionsRevealBody(name="DEPLOY_SECRET", password="pw8148"),
                user=member, repo=REPO_PARAM)
        assert ei.value.status_code == 404
        from src.domains.runtime.pipeline.event_pipeline import _inject_scene_env
        env = {}
        _inject_scene_env(env, RK, "8148", "coding")
        assert env.get("DEPLOY_SECRET", "") == ""
        assert corrupt not in env.values()
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            db.commit()


def test_member_can_update_scene_and_advanced_options():
    from src.domains.mgmt.routes.scenes import (
        UpdateSceneRequest,
        get_advanced_options,
        save_advanced_options,
        update_scene,
    )
    _seed_repo()
    _seed_scene()
    member = _user(OWNER_ID)
    res = update_scene(SCENE, UpdateSceneRequest(nodes=[]), user=member, repo=REPO_PARAM)
    assert res["message"] == "场景更新成功"
    save_advanced_options(SCENE, _body(custom_fields=[
        {"name": "PLAIN_ENV", "value": "prod", "is_secret": False}]), user=member, repo=REPO_PARAM)
    d = get_advanced_options(SCENE, user=member, repo=REPO_PARAM)
    assert {f["name"] for f in d["custom_fields"]} == {"PLAIN_ENV"}


def test_new_secret_values_are_encrypted_at_rest_and_reveal_decrypts():
    from src.domains.mgmt.auth.password import hash_password
    from src.domains.mgmt.routes.scenes import (
        SceneAdvancedOptionsRevealBody,
        get_advanced_options,
        reveal_advanced_options_secret,
        save_advanced_options,
    )
    _seed_repo()
    _seed_scene()
    uid = f"8148{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
            "VALUES (?,?,?,?,?,1,0)", (uid, uid, None, hash_password("pw8148"), uid))
        db.commit()
    _seed_repo(uid)
    try:
        member = _user(uid)
        save_advanced_options(SCENE, _body(custom_fields=[
            {"name": "DEPLOY_SECRET", "value": "top-secret-8148", "is_secret": True},
            {"name": "PLAIN_ENV", "value": "prod", "is_secret": False},
        ]), user=member, repo=REPO_PARAM)

        stored = _raw_ao()["custom_fields"]
        by_name = {f["name"]: f for f in stored}
        assert by_name["DEPLOY_SECRET"]["value"].startswith("enc:")
        assert "top-secret-8148" not in by_name["DEPLOY_SECRET"]["value"]
        assert by_name["PLAIN_ENV"]["value"] == "prod"

        d = get_advanced_options(SCENE, user=member, repo=REPO_PARAM)
        sec = {f["name"]: f for f in d["custom_fields"]}["DEPLOY_SECRET"]
        assert sec["value"] == ""
        assert sec["has_value"] is True
        assert "top-secret-8148" not in json.dumps(d)

        res = reveal_advanced_options_secret(
            SCENE, SceneAdvancedOptionsRevealBody(name="DEPLOY_SECRET", password="pw8148"),
            user=member, repo=REPO_PARAM)
        assert res["value"] == "top-secret-8148"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            db.commit()


def test_legacy_plaintext_secret_still_reveals_and_injects():
    from src.domains.mgmt.auth.password import hash_password
    from src.domains.mgmt.routes.scenes import (
        SceneAdvancedOptionsRevealBody,
        reveal_advanced_options_secret,
    )
    _seed_repo()
    _seed_scene(json.dumps({
        "work_branch": "main",
        "custom_fields": [{"name": "DEPLOY_SECRET", "value": "legacy-secret",
                           "is_secret": True, "scope": ["all"]}],
    }))
    uid = f"8148{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_accounts (id, username, email, password_hash, nickname, status, token_version) "
            "VALUES (?,?,?,?,?,1,0)", (uid, uid, None, hash_password("pw8148"), uid))
        c.execute("INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
                  "VALUES (?,?,?,?,?)", (OWNER_ID, "", RK, 8148, SCENE))
        db.commit()
    _seed_repo(uid)
    try:
        member = _user(uid)
        res = reveal_advanced_options_secret(
            SCENE, SceneAdvancedOptionsRevealBody(name="DEPLOY_SECRET", password="pw8148"),
            user=member, repo=REPO_PARAM)
        assert res["value"] == "legacy-secret"
        from src.domains.runtime.pipeline.event_pipeline import _inject_scene_env
        env = {}
        _inject_scene_env(env, RK, "8148", "coding")
        assert env["DEPLOY_SECRET"] == "legacy-secret"

        from src.domains.mgmt.routes.scenes import save_advanced_options
        save_advanced_options(SCENE, _body(custom_fields=[
            {"name": "DEPLOY_SECRET", "value": "legacy-secret", "is_secret": True},
        ]), user=member, repo=REPO_PARAM)
        assert _raw_ao()["custom_fields"][0]["value"].startswith("enc:")
        env2 = {}
        _inject_scene_env(env2, RK, "8148", "coding")
        assert env2["DEPLOY_SECRET"] == "legacy-secret"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            db.commit()


def test_secret_preset_default_value_not_stored_in_plaintext():
    from src.domains.mgmt.routes.scenes import (
        _merge_preset_custom_fields,
        save_advanced_options,
    )
    _seed_repo()
    _seed_scene()
    preset = json.dumps([
        {"name": "AI_API_KEY", "is_secret": True, "scope": ["all"],
         "default_value": "preset-secret-8148"},
    ])
    _merge_preset_custom_fields(SCENE, RK, preset)
    ao = _raw_ao()
    assert "preset-secret-8148" not in json.dumps(ao, ensure_ascii=False)
    assert ao["preset_custom_fields"][0]["default_value"].startswith("enc:")
    merged = {f["name"]: f for f in ao["custom_fields"]}["AI_API_KEY"]
    assert merged["value"].startswith("enc:")
    assert merged["default_value"].startswith("enc:")

    save_advanced_options(SCENE, _body(custom_fields=[
        {"name": "DEPLOY_SECRET", "value": "", "is_secret": True,
         "default_value": "default-secret-8148"},
    ]), user=_user(OWNER_ID), repo=REPO_PARAM)
    saved = _raw_ao()
    assert "default-secret-8148" not in json.dumps(saved, ensure_ascii=False)
    fields = {f["name"]: f for f in saved["custom_fields"]}
    assert fields["DEPLOY_SECRET"]["default_value"].startswith("enc:")
    assert fields["AI_API_KEY"]["default_value"].startswith("enc:")


def test_market_scene_update_and_delete_require_owner_repo_write_or_admin():
    from src.domains.mgmt.routes.scenes import (
        UpdateMarketSceneRequest,
        delete_market_scene,
        update_market_scene,
    )
    _seed_repo()
    mid = _seed_market(owner_id=OWNER_ID, repo_key=RK)
    other = _user(OTHER_ID)

    with pytest.raises(HTTPException) as ei:
        update_market_scene(mid, UpdateMarketSceneRequest(display_name="hijack"), user=other)
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        delete_market_scene(mid, user=other)
    assert ei.value.status_code == 403

    admin = _user(OTHER_ID, is_platform_admin=True)
    res = update_market_scene(mid, UpdateMarketSceneRequest(display_name="admin-ok"), user=admin)
    assert res["message"] == "场景更新成功"

    member = _user(OWNER_ID)
    res = delete_market_scene(mid, user=member)
    assert res["message"] == "场景已删除"


def test_market_scene_admin_check_uses_shared_platform_admin_account():
    """CS5-05 反例：仅 role=admin 不再视为平台管理员；admin_accounts.is_super 应被认可。"""
    from src.domains.mgmt.routes.scenes import (
        UpdateMarketSceneRequest,
        update_market_scene,
    )
    username = "8148superadmin"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM admin_accounts WHERE username=?", (username,))
        c.execute(
            "INSERT INTO admin_accounts (username, password_hash, is_super) VALUES (?,?,1)",
            (username, "x"))
        db.commit()
    try:
        _seed_repo()
        mid = _seed_market(owner_id=OWNER_ID, repo_key=RK)

        role_only = _user(OTHER_ID, role="admin")
        with pytest.raises(HTTPException) as ei:
            update_market_scene(mid, UpdateMarketSceneRequest(display_name="role-only"),
                                user=role_only)
        assert ei.value.status_code == 403

        acct_admin = {"id": OTHER_ID, "username": username, "auth_type": "jwt"}
        res = update_market_scene(mid, UpdateMarketSceneRequest(display_name="super-ok"),
                                  user=acct_admin)
        assert res["message"] == "场景更新成功"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM admin_accounts WHERE username=?", (username,))
            db.commit()