"""Issue #7103：A2A 事件建行时即落 events.skill，与派发快照同源。

events.skill 在排队/派发阶段等于 _a2a_queue.dispatch.skill_name；退避重排队与
重投保持顶层列与快照一致。本文件经排队、派发及补充建行入口驱动，锁定该不变量。
"""
import json

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/i7103"
RK_PATHS = "gitcode:org/i7103paths"
SKILL = "implementation"
AUTO_SKILL = "auto-advance-skill"
REPLAY_SKILL = "terminal-replay-skill"
HANDOFF_SKILL = "cross-pipeline-skill"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (RK,))
        db.commit()


def _clean_paths():
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_active_guard", "event_skipped"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (RK_PATHS,))
        db.commit()


def _skill_of(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT skill, status, payload FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    return (row[0] or "", row[1] or "", json.loads(row[2] or "{}"))


class TestIssue7103EventSkillPersistence:
    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def _dispatch(self, agent="coding", skill=SKILL):
        """经门禁派发的原子落库入口建 running 事件。"""
        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        kind, seq = append_guarded_a2a_event(
            RK, "7103", agent, "",
            title="t", summary=f"A2A: → {agent}",
            payload={"issue_number": "7103", "skill_name": skill},
            actor="org/i7103", status="running", skill=skill)
        assert kind == "ok", (kind, seq)
        return seq

    def _enqueue(self, skill=SKILL):
        """经 a2a_endpoint 排队分支所用的统一入队入口建 queued 事件。"""
        from src.domains.runtime.routes.webhook import _enqueue_a2a_queued
        return _enqueue_a2a_queued(
            RK, "7103", "coding", repository="org/i7103", account="org/i7103",
            pr_number="", context="ctx", carried_context=None,
            target_scene_id="", engine_config=None, ref_seq=0, idem_key="",
            fingerprint="fp7103", context_key="ctx-7103", existing_seq=0,
            reason="test", runtime_id=0, backend="", skill_name=skill,
            skill_id=0, skill_path=skill, evt={"type": "a2a_event"},
            summary="A2A: → coding (queued: test)")

    def test_queued_event_skill_matches_dispatch_snapshot(self):
        seq = self._enqueue()
        assert seq > 0
        skill, status, payload = _skill_of(seq)
        assert status == "queued"
        assert skill == payload["_a2a_queue"]["dispatch"]["skill_name"] == SKILL

    def test_dispatched_event_skill_matches_dispatch_snapshot(self):
        seq = self._dispatch()
        assert seq > 0
        skill, status, payload = _skill_of(seq)
        assert status == "running"
        assert skill == payload["skill_name"] == SKILL

    def test_requeue_engine_unreachable_keeps_skill(self):
        from src.domains.runtime.event_store import requeue_a2a_event_engine_unreachable
        seq = self._dispatch()
        assert requeue_a2a_event_engine_unreachable(seq)
        skill, status, payload = _skill_of(seq)
        assert status == "queued"
        assert skill == payload["_a2a_queue"]["dispatch"]["skill_name"] == SKILL

    def test_requeue_syncs_empty_skill_column_from_snapshot(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.event_store import requeue_a2a_event_engine_unreachable
        seq = append_event(
            repo_key=RK, event_type="a2a_event", title="t",
            issue_id="#7103", agent_type="coding", source="a2a",
            payload={"_a2a_queue": {"dispatch": {"skill_name": SKILL}}},
            status="running")
        assert requeue_a2a_event_engine_unreachable(seq)
        skill, status, payload = _skill_of(seq)
        assert status == "queued"
        assert skill == payload["_a2a_queue"]["dispatch"]["skill_name"] == SKILL

    def test_requeue_binding_change_syncs_top_level_and_snapshot(self):
        from src.domains.runtime.event_store import requeue_a2a_event_engine_unreachable
        seq = self._dispatch()
        changed = "dispatch-time-skill"
        assert requeue_a2a_event_engine_unreachable(seq, skill_name=changed)
        skill, status, payload = _skill_of(seq)
        assert status == "queued"
        assert skill == payload["_a2a_queue"]["dispatch"]["skill_name"] == changed

    def test_retry_backoff_keeps_skill(self):
        from src.domains.runtime.event_store import mark_a2a_queue_retry
        seq = self._dispatch()
        assert mark_a2a_queue_retry(seq, reason="engine_unreachable")
        skill, status, _ = _skill_of(seq)
        assert status == "queued"
        assert skill == SKILL

    def test_expired_keeps_skill(self):
        from src.domains.runtime.event_store import mark_a2a_queue_expired
        seq = self._dispatch()
        assert mark_a2a_queue_expired(seq, reason="ttl")
        skill, _, _ = _skill_of(seq)
        assert skill == SKILL


class TestIssue7103EndpointWiring:
    """生产接线回归：经 a2a_endpoint 真实入口驱动，锁定派发/入队接线的 skill 透传。

    派发经门禁落库、排队经 _enqueue_a2a_queued、force 直派经 append_event；
    任一接线漏传 skill，事件顶层 skill 落空串即失败。
    """

    REPO = "gitcode:example-org/i7103e2e"
    REPOSITORY = "example-org/i7103e2e"
    ISSUE = "7103"
    E2E_SKILL = "i7103-e2e-skill"

    def setup_method(self):
        self._clean()
        self._seed()

    def teardown_method(self):
        self._clean()

    def _clean(self):
        with db_lock:
            c = db.cursor()
            for table in ("events", "event_active_guard", "event_skipped",
                          "agent_tasks", "managed_repos"):
                try:
                    c.execute(f"DELETE FROM {table} WHERE repo_key=?", (self.REPO,))
                except Exception:
                    pass
            try:
                c.execute("DELETE FROM skill WHERE skill_name=? AND scope='repo'",
                          (self.E2E_SKILL,))
            except Exception:
                pass
            db.commit()

    def _seed(self):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)",
                (self.REPO, "example-org", "i7103e2e", self.REPOSITORY))
            c.execute(
                "INSERT INTO skill (skill_name, display_name, description, agent_type, "
                "skill_path, scope, owner_id, is_active) "
                "VALUES (?,?,?,?,?, 'repo', ?, 1)",
                (self.E2E_SKILL, self.E2E_SKILL, "t", "coding",
                 self.E2E_SKILL, self.REPO))
            db.commit()

    def _post(self, monkeypatch, body):
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.runtime.routes import webhook
        monkeypatch.setattr(
            webhook, "run_a2a_dispatch",
            lambda *a, **k: {"status": "ok", "seq": int(a[1] or 0), "agent": "coding"})
        with patch.object(webhook, "_authorize_a2a",
                          return_value={"user_id": 1, "username": "u"}), \
                patch.object(webhook, "_a2a_repo_fallback_check", return_value="ok"), \
                patch.object(webhook, "_a2a_register_repo"):
            return TestClient(app).post("/api/a2a", json=body)

    def _rows(self):
        with db_lock:
            c = db.cursor()
            return c.execute(
                "SELECT seq, status, skill FROM events WHERE repo_key=? ORDER BY seq",
                (self.REPO,)).fetchall()

    def test_endpoint_persists_skill_on_dispatch_queue_and_force(self, monkeypatch):
        base = {"repository": self.REPOSITORY, "account": "u",
                "issue_number": self.ISSUE, "skill": self.E2E_SKILL,
                "context": "same"}

        r = self._post(monkeypatch, {"agent": "coding", "payload": dict(base)})
        assert r.status_code == 200, r.text
        r = self._post(monkeypatch, {"agent": "coding", "queue": True,
                                     "payload": dict(base)})
        assert r.status_code == 200 and r.json().get("queued"), r.text
        r = self._post(monkeypatch, {"agent": "coding", "force": True,
                                     "payload": {**base, "context": "force"}})
        assert r.status_code == 200, r.text

        rows = dict((status, skill) for _seq, status, skill in self._rows())
        assert rows == {"running": self.E2E_SKILL, "queued": self.E2E_SKILL}, self._rows()


class TestIssue7103AdditionalCreationPaths:
    """补充 A2A 建行入口：auto-advance、跨流水线交棒、终态追补均在建行时落 skill。"""

    def setup_method(self):
        _clean_paths()

    def teardown_method(self):
        _clean_paths()

    def test_auto_advance_queued_event_persists_skill(self):
        from src.domains.runtime.engine.service import _create_auto_advance_a2a
        task = {
            "id": "t_7103_auto",
            "repo_key": RK_PATHS,
            "issue_id": "#7103",
            "agent_type": "coding",
            "event_seq": 1,
        }
        transition = {
            "node": {"id": "coding"},
            "next_node": {"id": "qa", "skill": AUTO_SKILL},
            "next_role": "qa",
        }
        seq = _create_auto_advance_a2a(
            task, "qa", "scene-7103", transition,
            idem_suffix="auto", defer=60)
        assert seq > 0
        skill, status, payload = _skill_of(seq)
        assert status == "queued"
        assert skill == payload["_a2a_queue"]["dispatch"]["skill_name"] == AUTO_SKILL

    def test_cross_pipeline_handoff_persists_bound_skill(self, monkeypatch):
        from src.domains.runtime.routes import webhook
        from src.domains.runtime.engine import a2a_skill_selection
        from src.domains.mgmt import pipeline_config as api_pipeline_config
        from src.api import session_store
        from src.domains.mgmt import pipeline_config as mgmt_pipeline_config

        captured = {}

        def _fake_dispatch(repo_key, seq, target_node, evt, **kwargs):
            captured["skill_name"] = kwargs.get("skill_name")
            return {"status": "ok", "seq": seq, "agent": target_node}

        monkeypatch.setattr(
            a2a_skill_selection, "apply_target_skill",
            lambda ctx, context, repo_key, skill, sid, spath, origin:
            (skill, sid, spath, origin))
        monkeypatch.setattr(
            api_pipeline_config, "get_pipeline_config",
            lambda *a, **k: {
                "display_name": "Vod",
                "nodes": [{"id": "vod", "tag": "vod", "skill": HANDOFF_SKILL}],
            })
        monkeypatch.setattr(
            mgmt_pipeline_config, "scene_exists_in_repo", lambda *a, **k: True)
        monkeypatch.setattr(session_store, "get_scene_work_branch", lambda *a, **k: "")
        monkeypatch.setattr(
            session_store, "get_issue_bound_scene", lambda *a, **k: ("", None))
        monkeypatch.setattr(session_store, "get_issue_assignee", lambda *a, **k: "")
        monkeypatch.setattr(session_store, "set_issue_stage", lambda *a, **k: None)
        monkeypatch.setattr(session_store, "_sync_issue_fields", lambda *a, **k: None)
        monkeypatch.setattr(
            webhook, "_resolve_cross_repo_issue_number",
            lambda *a, **k: ("7103", ""))
        monkeypatch.setattr(webhook, "_has_active_a2a_event", lambda *a, **k: 0)
        monkeypatch.setattr(
            webhook, "_refresh_issue_scene_after_handoff",
            lambda *a, **k: "target-scene")
        monkeypatch.setattr(webhook, "_dispatch_handoff_a2a", _fake_dispatch)

        result = webhook._cross_pipeline_handoff(
            RK_PATHS, "7103", "target-scene", "vod", {}, "", None,
            "交接上下文", "org/i7103paths", "org/i7103paths")
        assert result["ok"] is True, result
        seq = result["response"]["seq"]
        skill, status, payload = _skill_of(seq)
        assert status == "running"
        assert skill == payload["skill_name"] == HANDOFF_SKILL
        assert captured["skill_name"] == HANDOFF_SKILL

    def test_terminal_replay_persists_resolved_skill(self, monkeypatch):
        from src.domains.runtime.engine import terminal_replay
        from src.domains.runtime.pipeline import event_pipeline
        from src.domains.runtime import a2a_dispatch

        captured = {}

        def _fake_dispatch(repo_key, seq, agent, evt, **kwargs):
            captured["skill_name"] = kwargs.get("skill_name")
            return {"status": "ok", "seq": seq, "agent": agent}

        monkeypatch.setattr(
            event_pipeline, "resolve_skill_from_pipeline",
            lambda *a, **k: REPLAY_SKILL)
        monkeypatch.setattr(a2a_dispatch, "run_a2a_dispatch", _fake_dispatch)

        out = terminal_replay._replay_batch(
            RK_PATHS, "7103", "coding", "scene-7103",
            [{"seq": 999, "note": "追补消息"}])
        assert out["ok"] is True, out
        skill, status, _ = _skill_of(out["replay_seq"])
        assert status == "running"
        assert skill == REPLAY_SKILL
        assert captured["skill_name"] == REPLAY_SKILL
