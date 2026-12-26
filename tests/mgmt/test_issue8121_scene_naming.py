import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

REPO = "8121/repo"
REPO_KEY = "gitcode:8121/repo"
USER = {"id": 1, "username": "tester", "auth_type": "session_token", "org_id": "", "org_role": ""}
READ_USER = {"id": 1, "username": "tester"}


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _seed_repo():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO_KEY, "8121", "repo", "8121/repo"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES ('1', ?, '8121', 'repo', 1, 1)", (REPO_KEY,))
        db.commit()


@pytest.fixture(autouse=True)
def _fixture_clean():
    _clean()
    _seed_repo()
    yield
    _clean()


def _create(scene_id, nodes, **extra):
    from src.domains.mgmt.routes.scenes import CreateSceneRequest, create_scene
    body = CreateSceneRequest(scene_id=scene_id, name=scene_id, nodes=nodes, **extra)
    create_scene(body, user=USER, repo=REPO)
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache(scene_id, REPO_KEY)


def _detail(scene_id):
    from src.domains.mgmt.routes.scenes import get_scene_detail
    return get_scene_detail(scene_id, repo=REPO, user=READ_USER)


def _node(role, **extra):
    node = {"id": role, "tag": role, "skill": "", "soul": "handle", "enabled": True}
    node.update(extra)
    return node


def test_create_update_round_trip_naming_and_node_fields():
    from src.domains.mgmt.routes.scenes import UpdateSceneRequest, update_scene
    naming = {
        "preset": "video",
        "nodes": {
            "vod": {"display_name": "编排", "duty": "梳理视频选题与制作目标"},
        },
    }
    _create(
        "sc-8121-rt",
        [_node("vod", display_name="编排", duty="梳理视频选题与制作目标"),
         _node("coding", display_name="制作", duty="生成素材")],
        naming=naming,
    )

    detail = _detail("sc-8121-rt")
    assert detail["naming"] == naming
    nodes = {n["id"]: n for n in detail["nodes"]}
    assert nodes["vod"]["display_name"] == "编排"
    assert nodes["vod"]["duty"] == "梳理视频选题与制作目标"
    assert nodes["coding"]["display_name"] == "制作"
    assert nodes["coding"]["duty"] == "生成素材"

    next_naming = {"preset": "custom", "nodes": {"planner": {"display_name": "写稿"}}}
    update_scene(
        "sc-8121-rt",
        UpdateSceneRequest(
            nodes=[_node("issue", display_name="写稿", duty="产出分镜脚本")],
            naming=next_naming,
        ),
        user=USER,
        repo=REPO,
    )
    detail = _detail("sc-8121-rt")
    assert detail["naming"] == next_naming
    assert detail["nodes"][0]["display_name"] == "写稿"
    assert detail["nodes"][0]["duty"] == "产出分镜脚本"


def test_rejects_empty_and_overlong_naming_fields():
    from src.domains.mgmt.routes.scenes import UpdateSceneRequest, update_scene
    _create("sc-8121-limit", [_node("vod")])

    _create("sc-8121-ok", [_node("vod", display_name="x" * 50, duty="y" * 200)])
    assert _detail("sc-8121-ok")["nodes"][0]["display_name"] == "x" * 50

    for nodes in (
        [_node("vod", display_name="x" * 51)],
        [_node("vod", duty="y" * 201)],
        [_node("vod", display_name="")],
        [_node("vod", display_name="   ")],
        [_node("vod", duty="")],
        [_node("vod", duty=None)],
    ):
        with pytest.raises(HTTPException) as ei:
            _create("sc-8121-bad", nodes)
        assert ei.value.status_code == 400

    invalid_naming = {
        "preset": "video",
        "nodes": {"vod": {"display_name": ""}},
    }
    with pytest.raises(HTTPException) as ei:
        update_scene(
            "sc-8121-limit",
            UpdateSceneRequest(naming=invalid_naming),
            user=USER,
            repo=REPO,
        )
    assert ei.value.status_code == 400

    for bad_naming in ({"nodes": []}, {"nodes": {"vod": "bad"}},
                       {"nodes": {"vod": {"duty": "y" * 201}}}):
        with pytest.raises(HTTPException) as ei:
            update_scene(
                "sc-8121-limit",
                UpdateSceneRequest(naming=bad_naming),
                user=USER,
                repo=REPO,
            )
        assert ei.value.status_code == 400

    from src.domains.mgmt.routes.scenes import _validate_scene_naming
    with pytest.raises(HTTPException) as ei:
        _validate_scene_naming("bad")
    assert ei.value.status_code == 400
    with pytest.raises(Exception):
        UpdateSceneRequest(naming="bad")

    detail = _detail("sc-8121-limit")
    assert detail["naming"] == {}
    assert "display_name" not in detail["nodes"][0]


def test_legacy_scene_without_naming_fields_round_trips_unchanged():
    from src.domains.mgmt.routes.scenes import UpdateSceneRequest, update_scene
    _create("sc-8121-legacy", [_node("vod")])
    detail = _detail("sc-8121-legacy")
    assert detail["naming"] == {}
    assert "display_name" not in detail["nodes"][0]
    assert "duty" not in detail["nodes"][0]

    _create("sc-8121-preserve", [_node("vod", display_name="保留", duty="保持不变")],
            naming={"preset": "video"})
    update_scene(
        "sc-8121-preserve",
        UpdateSceneRequest(name="renamed"),
        user=USER,
        repo=REPO,
    )
    detail = _detail("sc-8121-preserve")
    assert detail["naming"] == {"preset": "video"}
    assert detail["nodes"][0]["display_name"] == "保留"
    assert detail["nodes"][0]["duty"] == "保持不变"


def test_rejects_invalid_naming_schema():
    from src.domains.mgmt.routes.scenes import UpdateSceneRequest, update_scene, _validate_scene_naming
    _create("sc-8121-schema", [_node("vod")], naming={"preset": "video"})

    bad_cases = [
        {"preset": 123},
        {"preset": ""},
        {"preset": "x" * 51},
        {"preset": "video", "extra": True},
        {"nodes": {"unknown_role": {"display_name": "x"}}},
        {"nodes": {"vod": {"display_name": "ok", "extra": "x"}}},
        {"nodes": {"vod": {"display_name": "ok"}}, "unexpected": 1},
    ]
    for bad in bad_cases:
        with pytest.raises(HTTPException) as ei:
            update_scene("sc-8121-schema", UpdateSceneRequest(naming=bad), user=USER, repo=REPO)
        assert ei.value.status_code == 400
        with pytest.raises(HTTPException) as ei2:
            _validate_scene_naming(bad)
        assert ei2.value.status_code == 400

    assert _detail("sc-8121-schema")["naming"] == {"preset": "video"}


def test_try_set_naming_narrow_catch():
    from src.domains.mgmt.pipeline_config import _try_set_naming

    class _Cursor:
        def __init__(self, exc):
            self.exc = exc

        def execute(self, *args, **kwargs):
            raise self.exc

    import sqlite3
    _try_set_naming(_Cursor(sqlite3.OperationalError("no such column: naming")), 1, "{}")
    with pytest.raises(RuntimeError):
        _try_set_naming(_Cursor(RuntimeError("disk io error")), 1, "{}")


def test_get_scenes_for_repos_minimal_skips_naming():
    from src.domains.mgmt.pipeline_config import get_scenes_for_repos
    naming = {"preset": "video", "nodes": {"vod": {"display_name": "编排"}}}
    _create("sc-8121-minimal", [_node("vod")], naming=naming)

    minimal = get_scenes_for_repos([REPO_KEY], minimal=True)
    assert minimal[REPO_KEY][0]["naming"] == {}

    full = get_scenes_for_repos([REPO_KEY])
    assert full[REPO_KEY][0]["naming"] == naming
