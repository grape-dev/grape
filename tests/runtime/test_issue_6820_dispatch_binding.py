import json
import os
from unittest.mock import MagicMock

import pytest

os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from src.domains.mgmt.user import db as user_db
from src.domains.runtime.routes import events as ev
from src.kernel.session_manager import db, db_lock


def _skill_row(skill_id, name, *, agent_type="vod", skill_path=None, key=None):
    return {"id": skill_id, "skill_name": name, "display_name": name,
            "agent_type": agent_type, "skill_path": skill_path or name,
            "file_path": key or f"grape/skills/official/{name}/{name}.zip",
            "scope": "official", "owner_id": "", "content_hash": ""}



def test_resolve_skill_dispatch_rejects_name_id_mismatch(monkeypatch):
    row = _skill_row(2585, "vod",
                     key="grape/skills/official/vod/vod.zip")
    monkeypatch.setattr(user_db, "get_skill_by_id", lambda sid, **k: row)
    try:
        user_db.resolve_skill_dispatch("vod-cli", 2585, repo_key="gitcode:org/repo")
    except user_db.SkillDispatchBindingError as e:
        assert e.retryable is True
        assert e.binding_name == "vod-cli"
        assert e.skill_id == 2585
        assert e.row_skill_name == "vod"
        assert "vod-cli" in str(e)
        assert "2585" in str(e)
        assert "grape/skills/official/vod/vod.zip" in str(e)
    else:
        raise AssertionError("错档必须拒绝，不能返回错包行")


def test_resolve_skill_dispatch_accepts_consistent_triple(monkeypatch):
    row = _skill_row(2753, "vod-cli")
    monkeypatch.setattr(user_db, "get_skill_by_id", lambda sid, **k: row)
    res = user_db.resolve_skill_dispatch("vod-cli", 2753, repo_key="gitcode:org/repo")
    assert res["skill_id"] == 2753
    assert res["skill_source"] == "skill_id"
    assert res["skill_name"] == "vod-cli"


def test_resolve_skill_dispatch_accepts_path_basename_not_matching_name(monkeypatch):
    row = _skill_row(4100, "huawei-cloud-skill-creator",
                     skill_path="coding/scaffolding/huawei-cloud-skill-creator")
    monkeypatch.setattr(user_db, "get_skill_by_id", lambda sid, **k: row)
    res = user_db.resolve_skill_dispatch(
        "huawei-cloud-skill-creator", 4100, repo_key="gitcode:org/repo")
    assert res["skill_id"] == 4100
    assert res["skill_name"] == "huawei-cloud-skill-creator"


def test_resolve_skill_dispatch_degrades_when_skill_id_invalid(monkeypatch):
    row = _skill_row(301, "vod-cli")
    monkeypatch.setattr(
        user_db, "get_skill_by_id",
        lambda sid, **k: None if int(sid) == 999999 else dict(row))
    monkeypatch.setattr(user_db, "resolve_skill_id", lambda *a, **k: 301)
    res = user_db.resolve_skill_dispatch(
        "vod-cli", 999999, repo_key="gitcode:org/repo")
    assert res["skill_id"] == 301
    assert res["skill_source"] == "name_degraded"
    assert res["degraded"] is True


def test_apply_target_skill_reraises_binding_mismatch(monkeypatch):
    import src.domains.mgmt.public as mp
    from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill

    def _raise(*a, **k):
        raise user_db.SkillDispatchBindingError(
            binding_name="vod-cli", skill_id=2585, row_skill_name="vod",
            package_root="vod", obs_key="grape/skills/official/vod/vod.zip")

    monkeypatch.setattr(mp, "resolve_skill_dispatch", _raise)
    with pytest.raises(user_db.SkillDispatchBindingError):
        apply_target_skill({"skill": "vod-cli", "skill_id": 2585},
                           "", "gitcode:org/repo")



_B_OLD = {
    "id": "t_old", "status": "failed", "runtime_id": 0,
    "repo_key": "gitcode:org/repo", "issue_id": "#6820", "agent_type": "vod",
    "skill": "vod-cli", "skill_id": 2585, "skill_allow_user": 0,
    "prompt": "old prompt vod-cli", "event_seq": 95207,
    "agent_session_id": "s1", "issue_session_id": "", "event_type": "a2a_event",
    "account": "tester", "user_id": 0, "repo_gitcode_token": "",
    "server_url": "", "pool_engine_ids": "", "pool_selector": "",
    "pool_engine_source": "", "env_extra": "{}",
}
_B_EVT = {"seq": 95207, "repo_key": "gitcode:org/repo", "issue_id": "#6820",
          "agent_type": "vod", "event_type": "a2a_event", "payload": "{}",
          "source": "gitcode", "actor": "tester", "scene_id": "sc-vod"}


def _install_redispatch_harness(monkeypatch, *, binding=("vod-cli", 2753, "sc-vod", 0)):
    import src.domains.runtime.event_store as est
    import src.domains.mgmt.user.db as udb
    import src.domains.runtime.engine.engine_select as esel
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as epl
    from src.api import deps

    class _Cursor:
        def execute(self, sql, params=()):
            if "FROM agent_tasks WHERE event_seq" in sql:
                self._row = ("t_old", "failed", 0)
            else:
                self._row = None

        def fetchone(self):
            return self._row

    class _DB:
        def cursor(self):
            return _Cursor()

        def commit(self):
            return None

    monkeypatch.setattr(ev, "_rt_db", _DB())
    monkeypatch.setattr(ev, "_load_event", lambda s: dict(_B_EVT))
    monkeypatch.setattr(ev, "_redispatch_pool_columns",
                        lambda old: ("", "", "", "sc-vod", 0, False))
    monkeypatch.setattr(ev, "_resolve_scene_skill_binding",
                        lambda *a, **k: binding)
    monkeypatch.setattr(ev, "_rebuild_refreshed_prompt",
                        lambda *a, **k: "prompt vod-cli")
    monkeypatch.setattr(svc, "reissue_task_session_token",
                        lambda tid, **kw: {"ok": True, "token": "tk",
                                     "snapshot": "reissued", "reason": ""})
    monkeypatch.setattr(ev, "_mark_reissue_success", lambda seq: None)
    captured = {}

    def _capture(seq, **kw):
        captured.update(kw)
        return "t_new_6820"

    monkeypatch.setattr(ev, "_enqueue_task_verified", _capture)
    monkeypatch.setattr(svc, "get_task", lambda tid: dict(_B_OLD))
    monkeypatch.setattr(svc, "runtime_credential_id", lambda rid: 63)
    monkeypatch.setattr(esel, "pick_engine", lambda *a, **k: 7)
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: False)
    from src.domains.runtime.engine import repo_dispatch_policy as rdp
    monkeypatch.setattr(rdp, "repo_is_private", lambda rk: False)
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
    return captured


def test_default_redispatch_self_heals_to_node_binding(monkeypatch):
    captured = _install_redispatch_harness(monkeypatch)

    res = ev.redispatch_event(95207, user={"username": "admin"})

    assert res["binding_source"] == "refreshed"
    assert res["effective_skill_id"] == 2753
    assert captured["skill_id"] == 2753, "默认重派必须用节点当前绑定重建，而非旧错档快照"


def test_route_refresh_binding_false_keeps_original_payload(monkeypatch):
    captured = _install_redispatch_harness(monkeypatch)

    res = ev.redispatch_event(95207, refresh_binding=False, user={"username": "admin"})

    assert res["binding_source"] == "original_payload"
    assert captured["skill_id"] == 2585, "显式 false 不得被缺省 True 覆盖"


def test_refresh_binding_degrades_when_scene_binding_missing(monkeypatch):
    monkeypatch.setattr(ev, "_resolve_scene_skill_binding",
                        lambda *a, **k: ("", 0, "sc-vod", 0))
    old = dict(_B_OLD)
    updated, info = ev._refresh_task_binding(old, _B_EVT, True)
    assert info["binding_degraded"] is True
    assert info["binding_source"] == "original_payload"
    assert updated is old
    assert updated["skill_id"] == 2585


def test_resolve_scene_skill_binding_degrades_on_resolve_failure(monkeypatch):
    import src.domains.mgmt.public as mp
    import src.domains.runtime.pipeline.event_pipeline as epl

    monkeypatch.setattr(epl, "resolve_skill_from_pipeline",
                        lambda *a, **k: "vod-cli")
    monkeypatch.setattr(epl, "resolve_scene_node_skill_id",
                        lambda *a, **k: 2585)

    def _raise(*a, **k):
        raise user_db.SkillDispatchBindingError(
            binding_name="vod-cli", skill_id=2585, row_skill_name="vod",
            package_root="vod", obs_key="k")

    monkeypatch.setattr(mp, "resolve_skill_dispatch", _raise)

    skill, skill_id, scene_id, _uid = ev._resolve_scene_skill_binding(
        "gitcode:org/repo", "vod", "#6820", scene_id="sc-vod", scene_uid=0)
    assert (skill, skill_id) == ("", 0)
    assert scene_id == "sc-vod"


def test_vod_redispatched_event_converges_on_binding_mismatch(monkeypatch):
    import src.domains.runtime.event_store as est
    import src.domains.runtime.issues_center as ic
    import src.api.session_store as ss
    import src.domains.mgmt.public as mp
    import src.domains.runtime.pipeline.event_pipeline as epl

    monkeypatch.setattr(est, "append_event", lambda **kw: 6820001)
    monkeypatch.setattr(ss, "get_issue_scene", lambda repo, issue: ("sc-vod", 5))
    monkeypatch.setattr(ic, "_get_issue_title", lambda *a, **k: "")
    monkeypatch.setattr(epl, "_a2a_actor_for", lambda *a, **k: "tester")
    monkeypatch.setattr(epl, "resolve_scene_node_skill_id", lambda *a, **k: 2585)

    def _raise(*a, **k):
        raise user_db.SkillDispatchBindingError(
            binding_name="vod-cli", skill_id=2585, row_skill_name="vod",
            package_root="vod", obs_key="grape/skills/official/vod/vod.zip")

    monkeypatch.setattr(mp, "resolve_skill_dispatch", _raise)
    failed = {}
    monkeypatch.setattr(epl, "_fail_event",
                        lambda seq, reason, **kw: failed.update(
                            seq=seq, reason=reason, **kw))

    epl._redispatch_vod_after_recommend(
        "gitcode:org/repo", "#6820", "vod-cli",
        {"repository": "org/repo", "actor": "tester"}, 0)

    assert failed["seq"] == 6820001, "已建事件必须被失败收口，不能悬挂 pending"
    assert "vod-cli" in failed["reason"] and "2585" in failed["reason"]
    assert failed["diag"]["code"] == "SKILL_BINDING_MISMATCH"



def test_skill_files_and_column_derive_from_skill_id_row(monkeypatch):
    import src.domains.mgmt.public as mp
    from src.domains.runtime.engine import service as svc

    sname = "vod"
    key = f"grape/skills/official/{sname}/{sname}.zip"
    row = _skill_row(2585, sname, key=key)
    monkeypatch.setattr(mp, "get_skill_by_id", lambda sid, **k: dict(row))
    monkeypatch.setattr(mp, "get_skill_path", lambda sid: f"/nonexistent/{sname}/SKILL.md")
    monkeypatch.setattr(mp, "get_skill_object_key", lambda sid: key)
    monkeypatch.setattr(mp, "resolve_skill_id", lambda *a, **k: 0)

    task_id = None
    try:
        task_id = svc.enqueue_task(
            agent_session_id="sess-6820-c", runtime_id=1, prompt="p",
            event_type="a2a_event", account="org/repo",
            repo_key="gitcode:org/repo", agent_type="vod",
            skill="vod-cli", skill_id=2585, allow_user=False)
        assert task_id
        with db_lock:
            got = db.cursor().execute(
                "SELECT skill, skill_files FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        assert got is not None
        assert got[0] == sname, f"任务行 skill 列必须取行内名，got {got[0]!r}"
        skill_files = json.loads(got[1] or "{}")
        assert list(skill_files.keys()) == [sname], (
            f"包名必须来自 skill_id 行，节点名不参与拼装，got {skill_files!r}")
        assert skill_files[sname]["__obs_key__"] == key
    finally:
        if task_id:
            with db_lock:
                db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
                db.commit()
