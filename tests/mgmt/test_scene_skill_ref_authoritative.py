import uuid

import pytest

from src.kernel.session_manager import db, db_lock

TABLE = "scene_skill_ref"


def _mk_skill(name, scope, owner="", agent_type="coding", active=1):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, agent_type, skill_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?)",
            (name, agent_type, f"/skills/{name}", scope, str(owner), int(active)))
        db.commit()
        row = c.execute(
            "SELECT id FROM skill WHERE skill_name=? AND scope=? AND owner_id=? "
            "ORDER BY id DESC LIMIT 1", (name, scope, str(owner))).fetchone()
    assert row, f"insert skill failed {name}/{scope}"
    return int(row[0])


def _cleanup(name, scene_ids):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM skill WHERE skill_name=?", (name,))
        for sid in scene_ids:
            c.execute(f"DELETE FROM {TABLE} WHERE scene_id=?", (sid,))
        db.commit()


def _refs(scene_id):
    with db_lock:
        rows = db.cursor().execute(
            f"SELECT skill_id, skill_name FROM {TABLE} WHERE scene_id=?", (scene_id,)).fetchall()
    return [(int(r[0] or 0), r[1]) for r in rows]


@pytest.fixture()
def three_scopes():
    name = "tid-skill-" + uuid.uuid4().hex[:6]
    repo_a = "gitcode:acme/aa-" + uuid.uuid4().hex[:4]
    repo_b = "gitcode:acme/bb-" + uuid.uuid4().hex[:4]
    ids = {
        "official": _mk_skill(name, "official"),
        "repo_a": _mk_skill(name, "repo", repo_a),
        "repo_b": _mk_skill(name, "repo", repo_b),
        "user": _mk_skill(name, "user", "u-1"),
    }
    scene_ids = [900000 + i for i in (1, 2, 3, 4, 5)]
    yield {"name": name, "ids": ids, "repo_a": repo_a, "repo_b": repo_b, "scenes": scene_ids}
    _cleanup(name, scene_ids)


def _rebuild():
    from src.domains.runtime.storage.scene_sync import _rebuild_scene_skill_ref
    return _rebuild_scene_skill_ref


def test_explicit_skill_id_wins(three_scopes):
    sid = three_scopes["scenes"][0]
    _rebuild()(sid, [{"id": "coding", "tag": "coding",
                      "skill": three_scopes["name"],
                      "skill_id": three_scopes["ids"]["repo_b"]}],
               "probe", three_scopes["repo_b"])
    assert _refs(sid) == [(three_scopes["ids"]["repo_b"], three_scopes["name"])]


def test_name_fallback_prefers_scene_repo(three_scopes):
    sid = three_scopes["scenes"][1]
    _rebuild()(sid, [{"id": "coding", "tag": "coding", "skill": three_scopes["name"]}],
               "probe", three_scopes["repo_b"])
    assert _refs(sid) == [(three_scopes["ids"]["repo_b"], three_scopes["name"])]


def test_name_fallback_without_repo_keeps_official(three_scopes):
    sid = three_scopes["scenes"][2]
    _rebuild()(sid, [{"id": "coding", "tag": "coding", "skill": three_scopes["name"]}], "probe", "")
    assert _refs(sid) == [(three_scopes["ids"]["official"], three_scopes["name"])]


def test_inactive_skill_id_degrades_by_name(three_scopes):
    sid = three_scopes["scenes"][3]
    dead = _mk_skill(three_scopes["name"], "repo", three_scopes["repo_a"] + "-dead", active=0)
    _rebuild()(sid, [{"id": "coding", "tag": "coding",
                      "skill": three_scopes["name"], "skill_id": dead}],
               "probe", three_scopes["repo_b"])
    assert _refs(sid) == [(three_scopes["ids"]["repo_b"], three_scopes["name"])]


def test_unknown_name_still_zero(three_scopes):
    sid = three_scopes["scenes"][4]
    _rebuild()(sid, [{"id": "coding", "tag": "coding", "skill": "not-exist-" + uuid.uuid4().hex[:6]}],
               "probe", three_scopes["repo_b"])
    assert _refs(sid) == [(0, _refs(sid)[0][1])]


def test_detail_prefers_node_skill_id_over_ref():
    from src.domains.mgmt.routes.scenes import _pick_node_skill_id
    ref_map = {"review-skill": 101}
    assert _pick_node_skill_id({"skill": "review-skill", "skill_id": 103}, ref_map) == 103
    assert _pick_node_skill_id({"skill": "review-skill"}, ref_map) == 101
    assert _pick_node_skill_id({"skill": "unknown"}, ref_map) == 0
    assert _pick_node_skill_id({"skill": "review-skill", "skill_id": "x"}, ref_map) == 101
