"""Issue #5207：redispatch refresh_binding 回归。

覆盖：
- 默认 false：沿用原载荷 skill，binding_source=original_payload，不降级；
- true 且场景有绑定：替换 skill/skill_id/prompt，binding_source=refreshed；
- true 但场景绑定缺失：沿用原载荷并标 binding_degraded=true；
- 终态重建集成：入队使用刷新后的 skill，回执带 effective_skill/binding_source。
"""
from unittest.mock import MagicMock

from src.domains.runtime.routes import events as ev

OLD = {
    "id": "t_old", "status": "failed", "runtime_id": 0,
    "repo_key": "gitcode:org/repo", "issue_id": "#7", "agent_type": "qa",
    "skill": "gallery-qa", "skill_id": 11, "skill_allow_user": 0,
    "prompt": "old prompt gallery-qa", "event_seq": 95207,
    "agent_session_id": "s1", "issue_session_id": "", "event_type": "a2a_event",
    "account": "tester", "user_id": 0, "repo_gitcode_token": "",
    "server_url": "", "pool_engine_ids": "", "pool_selector": "",
    "pool_engine_source": "", "env_extra": "{}",
}

EVT = {"seq": 95207, "repo_key": "gitcode:org/repo", "issue_id": "#7",
       "agent_type": "qa", "event_type": "a2a_event", "payload": "{}",
       "source": "gitcode", "actor": "tester", "scene_id": "sc-qa"}


def test_default_keeps_original_payload():
    """refresh_binding=false → 原样重放，不改 skill/prompt。"""
    old = dict(OLD)
    updated, info = ev._refresh_task_binding(old, EVT, False)
    assert updated is old
    assert updated["skill"] == "gallery-qa"
    assert info["binding_source"] == "original_payload"
    assert info["binding_degraded"] is False
    assert info["effective_skill"] == "gallery-qa"


def test_refresh_true_replaces_skill_and_prompt(monkeypatch):
    """refresh_binding=true 且场景有绑定 → 新 skill/id + 重建 prompt。"""
    monkeypatch.setattr(ev, "_resolve_scene_skill_binding",
                        lambda *a, **k: ("gallery-fulltest", 42, "sc-qa", 0))
    monkeypatch.setattr(ev, "_rebuild_refreshed_prompt",
                        lambda *a, **k: "prompt gallery-fulltest")
    old = dict(OLD)
    updated, info = ev._refresh_task_binding(old, EVT, True)
    assert updated is not old, "必须返回副本，不能就地改动旧快照"
    assert updated["skill"] == "gallery-fulltest"
    assert updated["skill_id"] == 42
    assert updated["skill_allow_user"] == 0
    assert updated["prompt"] == "prompt gallery-fulltest"
    assert old["skill"] == "gallery-qa", "旧快照不得被污染"
    assert info["binding_source"] == "refreshed"
    assert info["binding_degraded"] is False
    assert info["effective_skill"] == "gallery-fulltest"
    assert info["effective_skill_id"] == 42
    assert info["binding_scene_id"] == "sc-qa"


def test_refresh_true_missing_binding_degrades(monkeypatch):
    """refresh_binding=true 但场景无绑定 → 原载荷 + 降级标注，不阻断重派。"""
    monkeypatch.setattr(ev, "_resolve_scene_skill_binding",
                        lambda *a, **k: ("", 0, "sc-qa", 0))
    old = dict(OLD)
    updated, info = ev._refresh_task_binding(old, EVT, True)
    assert updated is old
    assert updated["skill"] == "gallery-qa"
    assert info["binding_source"] == "original_payload"
    assert info["binding_degraded"] is True
    assert "missing" in info["binding_reason"]


def test_resolve_scene_skill_binding_uses_scene_node(monkeypatch):
    """真实解析粘合：场景节点 skill + 权威 skill_id 生效。"""
    import src.api.session_store as sst
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.pipeline.event_pipeline as epl

    monkeypatch.setattr(sst, "get_issue_scene", lambda *a, **k: ("sc-qa", 0))
    monkeypatch.setattr(epl, "resolve_skill_from_pipeline",
                        lambda *a, **k: "gallery-fulltest")
    monkeypatch.setattr(epl, "resolve_scene_node_skill_id", lambda *a, **k: 42)
    monkeypatch.setattr(mgmt_public, "resolve_skill_dispatch",
                        lambda *a, **k: {"skill_name": "gallery-fulltest", "skill_id": 42})
    skill, sid, scene, _uid = ev._resolve_scene_skill_binding(
        "gitcode:org/repo", "qa", "#7")
    assert (skill, sid, scene) == ("gallery-fulltest", 42, "sc-qa")


def test_terminal_rebuild_uses_refreshed_binding(monkeypatch):
    """终态重建集成：enqueue 用刷新 skill，回执带 refreshed/effective_skill。"""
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
    monkeypatch.setattr(ev, "_load_event", lambda s: dict(EVT))
    monkeypatch.setattr(ev, "_redispatch_pool_columns",
                        lambda old: ("", "", "", "sc-qa", 0, False))
    monkeypatch.setattr(ev, "_resolve_scene_skill_binding",
                        lambda *a, **k: ("gallery-fulltest", 42, "sc-qa", 0))
    monkeypatch.setattr(ev, "_rebuild_refreshed_prompt",
                        lambda *a, **k: "prompt gallery-fulltest")
    monkeypatch.setattr(svc, "reissue_task_session_token",
                        lambda tid, **kw: {"ok": True, "token": "tk",
                                     "snapshot": "reissued", "reason": ""})
    monkeypatch.setattr(ev, "_mark_reissue_success", lambda seq: None)
    captured = {}

    def _capture(seq, **kw):
        captured.update(kw)
        return "t_new_5207"

    monkeypatch.setattr(ev, "_enqueue_task_verified", _capture)
    monkeypatch.setattr(svc, "get_task", lambda tid: dict(OLD))
    monkeypatch.setattr(svc, "runtime_credential_id", lambda rid: 63)
    monkeypatch.setattr(esel, "pick_engine", lambda *a, **k: 7)
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(deps, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)

    res = ev.redispatch_event(95207, refresh_binding=True, user={"username": "admin"})

    assert res["binding_source"] == "refreshed"
    assert res["effective_skill"] == "gallery-fulltest"
    assert res["task_id"] == "t_new_5207"
    assert captured["skill"] == "gallery-fulltest", "终态重建入队必须用刷新后的 skill"
    assert captured["skill_id"] == 42
    assert captured["prompt"] == "prompt gallery-fulltest"