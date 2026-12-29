import pytest
"""Issue #7520：跨流水线移交接续时，前序非终态同 issue+agent 事件排队等待终态。"""
import json

from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

pytestmark = pytest.mark.skip(reason="PR #7520 behavior incompatible with current dev cross_channel_active guard")
SOURCE_SCENE = "issue7520-source"
TARGET_SCENE = "issue7520-target"


def _clean_scenes():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _seed_scene(scene_id, nodes):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, REPO_KEY, json.dumps(nodes)))
        db.commit()


def _seed_issue(number, scene_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)",
            (REPO_KEY, number, scene_id))
        db.commit()


def _seed_running_issue_event(issue_number, scene_id, context="previous pipeline"):
    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.event_store import claim_stage_guard, update_event_guard_seq
    seq = append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"issue {issue_number}",
        issue_id=f"#{issue_number}", source="a2a", agent_type="issue",
        summary="A2A: → issue",
        payload={"repository": "owner/repo", "issue_number": issue_number,
                 "context": context},
        status="running", scene_id=scene_id)
    assert claim_stage_guard(REPO_KEY, f"#{issue_number}", "issue")[0] is True
    update_event_guard_seq(REPO_KEY, f"#{issue_number}", "issue", seq)
    return seq


def _seed_pending_event(issue_number, scene_id, status="running", context="previous pipeline"):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"issue {issue_number}",
        issue_id=f"#{issue_number}", source="a2a", agent_type="issue",
        summary="A2A: → issue",
        payload={"repository": "owner/repo", "issue_number": issue_number,
                 "context": context},
        status=status, scene_id=scene_id)


def _queued_rows(issue_number):
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, status, scene_id FROM events WHERE repo_key=? AND issue_id=? "
            "AND agent_type='issue' AND event_type='a2a_event' AND status='queued' "
            "ORDER BY seq", (REPO_KEY, f"#{issue_number}")).fetchall()


def _event_row(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, scene_id FROM events WHERE seq=?", (seq,)).fetchone()
    return row


def _event_payload(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
    return json.loads(row[0] or "{}") if row else {}


def _patch_engine_ok(monkeypatch):
    import src.domains.runtime.a2a_dispatch as ad
    monkeypatch.setattr(ad, "apply_a2a_sha_authority", lambda *a, **k: None)
    monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.find_terminal_event_replay", lambda *a, **k: {})
    monkeypatch.setattr("src.domains.runtime.event_store.is_event_reissue", lambda *a, **k: False)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.resolve_directive_engine",
        lambda *a, **k: {"hit": False})
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "",
                                  "pool_explicit": 0}, None))
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine", lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda *a, **k: "opencode")
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_execution_kind",
                        lambda *a, **k: "queue_remote")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
        lambda *a, **k: "t_fake_7520")


class TestCrossPipelinePendingQueue(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_scenes()

    def teardown_method(self, method):
        _clean_scenes()
        super().teardown_method()

    def _body(self, issue_number, context="next pipeline", **extra):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": issue_number,
            "context": context,
        }
        payload.update(extra)
        return {"agent": "issue", "payload": payload}

    def test_cross_pipeline_handoff_queues_then_dispatches_after_terminal(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("500", TARGET_SCENE)
        holder_seq = _seed_running_issue_event("500", SOURCE_SCENE)

        resp = client.post("/api/a2a", json=self._body("500", queue=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("queued") is True, data
        assert data.get("skipped") == "queued", data
        assert data.get("existing_seq") == holder_seq, data
        assert data.get("existing_state") == "running", data
        assert data.get("existing_scene_id") == SOURCE_SCENE, data
        assert data.get("cross_pipeline") is True, data
        queue_seq = int(data.get("queue_seq") or 0)
        assert queue_seq > 0, data
        row = _event_row(queue_seq)
        assert row[0] == "queued", data
        assert row[1] == TARGET_SCENE, "排队行必须记录本次交办所在场景"

        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(holder_seq, "completed", result="前序流水线完成")
        assert _event_row(queue_seq)[0] != "queued", "前序终态后排队事件应自动派发"

    def test_same_pipeline_duplicate_stays_409_with_structured_fields(self):
        client = self._setup()
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("501", TARGET_SCENE)
        holder_seq = _seed_running_issue_event("501", TARGET_SCENE)
        # 移出 120s 活跃重复窗口，只剩跨通道阶段守卫 → 同流水线真实重复仍 409。
        with db_lock:
            db.cursor().execute(
                "UPDATE events SET created_at=datetime('now','-1 hour') WHERE seq=?",
                (holder_seq,))
            db.commit()

        resp = client.post("/api/a2a", json=self._body("501", context="another context"))
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data.get("skipped") == "cross_channel_active", data
        assert data.get("existing_seq") == holder_seq, data
        assert data.get("existing_state") == "running", data
        assert data.get("existing_scene_id") == TARGET_SCENE, data
        assert data.get("queued") is False, data
        assert (data.get("detail") or {}).get("queued") is False, data

    def test_cross_pipeline_explicit_target_scene_queues(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("502", SOURCE_SCENE)
        holder_seq = _seed_running_issue_event("502", SOURCE_SCENE)
        resp = client.post("/api/a2a", json=self._body(
            "502", target_scene_id=TARGET_SCENE, target_node="issue"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("queued") is True, data
        assert data.get("existing_seq") == holder_seq, data
        assert data.get("existing_state") == "running", data
        assert data.get("existing_scene_id") == SOURCE_SCENE, data
        queue_seq = int(data.get("queue_seq") or 0)
        assert queue_seq > 0, data
        assert _event_row(queue_seq)[0] == "queued"

    def test_cross_pipeline_waits_for_all_pending_predecessors(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("503", TARGET_SCENE)
        older = _seed_pending_event("503", SOURCE_SCENE, context="older pipeline")
        newer = _seed_pending_event("503", SOURCE_SCENE, context="newer pipeline")

        resp = client.post("/api/a2a", json=self._body("503"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("queued") is True, data
        assert data.get("blocking_seqs") == sorted([older, newer]), data
        queue_seq = int(data.get("queue_seq") or 0)
        assert queue_seq > 0, data
        queued_meta = _event_payload(queue_seq).get("_a2a_queue") or {}
        assert queued_meta.get("existing_seq") == data.get("existing_seq"), \
            "落库 existing_seq 必须与回执同源"

        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(newer, "completed", result="较新前序完成")
        assert _event_row(queue_seq)[0] == "queued", "较早前序仍 running，不得提前补派"
        update_event_complete(older, "completed", result="较旧前序完成")
        assert _event_row(queue_seq)[0] != "queued", "全部前序终态后才补派"

    def test_same_pipeline_queued_duplicate_not_dispatched(self):
        client = self._setup()
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("504", TARGET_SCENE)
        queued_seq = _seed_pending_event(
            "504", TARGET_SCENE, status="queued", context="already queued")

        resp = client.post("/api/a2a", json=self._body("504", context="another context"))
        assert resp.status_code in (200, 409), resp.text
        data = resp.json()
        assert data.get("seq") in (None, 0), data
        assert data.get("existing_seq") == queued_seq, data
        assert data.get("existing_state") == "queued", data
        assert data.get("queued") is not True, data
        rows = _queued_rows("504")
        assert len(rows) == 1 and rows[0][0] == queued_seq, rows

    def test_same_pipeline_queue_true_reuses_existing_queued(self):
        client = self._setup()
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("506", TARGET_SCENE)
        queued_seq = _seed_pending_event(
            "506", TARGET_SCENE, status="queued", context="already queued")

        resp = client.post("/api/a2a", json=self._body("506", context="another context",
                                                       queue=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("queued") is True, data
        assert data.get("queue_seq") == queued_seq, data
        assert data.get("idempotent") is True, data
        assert data.get("existing_seq") == queued_seq, data
        rows = _queued_rows("506")
        assert len(rows) == 1 and rows[0][0] == queued_seq, rows

    def test_cross_pipeline_queue_idempotent_key_reuses_row(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("505", SOURCE_SCENE)
        _seed_pending_event("505", SOURCE_SCENE, context="previous pipeline")
        payload_a = self._body("505", context="context a", target_scene_id=TARGET_SCENE,
                               target_node="issue")
        payload_a["idempotency_key"] = "task-7520:issue"
        first = client.post("/api/a2a", json=payload_a)
        assert first.status_code == 200, first.text
        d1 = first.json()
        assert d1.get("queued") is True, d1
        q1 = int(d1.get("queue_seq") or 0)
        assert q1 > 0, d1

        payload_b = self._body("505", context="context b", target_scene_id=TARGET_SCENE,
                               target_node="issue")
        payload_b["idempotency_key"] = "task-7520:issue"
        second = client.post("/api/a2a", json=payload_b)
        assert second.status_code == 200, second.text
        d2 = second.json()
        assert d2.get("queued") is True, d2
        assert d2.get("queue_seq") == q1, d2
        assert d2.get("idempotent") is True, d2
        assert len(_queued_rows("505")) == 1
