"""Issue #7613：跨场景移交接管旧场景同阶段在途 issue 事件。

端到端覆盖（真实 ``POST /api/a2a`` 路由 + 真实 ``run_a2a_dispatch``，仅替换引擎选择/
入队这类外设）：
- 源节点发起移交：旧场景在途 issue 事件在 cross_scene_handoff / 目标事件事务内
  收口为 superseded，带 superseded_by_seq / superseded_reason / target_scene_id 留痕；
- 第三方发起移交（Issue 绑定场景无法作为源场景判据）：同样收口旧场景在途事件；
- a2a 派发命中 cross_channel_active 时，若本单存在目标场景等于当前派发场景的
  cross_scene_handoff，则收口旧域事件并接管，新事件落库后同单在途 issue 事件恒为 1；
- 非移交冲突仍返回 409 cross_channel_active，并带 existing_seq / existing_state /
  queue_allowed 结构化字段；
- 并发接管只有一路落库，其余结构化 event_skipped 留痕，在途数不出现 2。
"""
import json
import threading

from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

REPO_FULL = "owner/repo"
SOURCE_SCENE = "issue7613-source"
TARGET_SCENE = "issue7613-target"


def _clean_7613():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "devops_pipeline_scene", "events", "event_skipped",
                   "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _seed_issue(number: str, scene_id: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)",
            (REPO_KEY, number, scene_id))
        db.commit()


def _seed_scene(scene_id: str, nodes):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, REPO_KEY, json.dumps(nodes)))
        db.commit()


def _seed_issue_node(issue_number: str, scene_id: str, status: str = "running",
                     context: str = "issue-node") -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"issue node {issue_number}",
        issue_id=f"#{issue_number}", source="a2a", agent_type="issue",
        summary="A2A: → issue",
        payload={"repository": REPO_FULL, "issue_number": issue_number,
                 "context": context},
        status=status, scene_id=scene_id)


def _seed_handoff_record(issue_number: str, target_scene: str, target_node: str = "vod") -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="cross_scene_handoff",
        title=f"Cross-pipeline handoff → {target_scene}",
        issue_id=f"#{issue_number}", source="a2a", agent_type=target_node,
        actor="tester", summary=f"Handoff to scene={target_scene} node={target_node}",
        payload={"repository": REPO_FULL, "issue_number": issue_number,
                 "target_scene_id": target_scene, "target_node": target_node},
        status="completed", scene_id=target_scene)


def _event_row(seq: int):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, payload FROM events WHERE seq=?", (seq,)).fetchone()


def _inflight_issue_nodes(issue_number: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, status, scene_id FROM events WHERE repo_key=? AND issue_id=? "
            "AND agent_type='issue' AND status IN ('running','dispatched','queued') "
            "ORDER BY seq", (REPO_KEY, f"#{issue_number}")).fetchall()


def _skip_reasons(issue_number: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=? AND issue_id=? "
            "ORDER BY id", (REPO_KEY, f"#{issue_number}")).fetchall()


def _patch_engine_ok(monkeypatch):
    """真实 run_a2a_dispatch，仅替换引擎选择/入队这类外设，返回 ok。"""
    import src.domains.runtime.a2a_dispatch as ad
    monkeypatch.setattr(ad, "apply_a2a_sha_authority", lambda *a, **k: None)
    monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.find_terminal_event_replay", lambda *a, **k: {})
    monkeypatch.setattr("src.domains.runtime.event_store.is_event_reissue", lambda *a, **k: False)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.resolve_directive_engine",
        lambda *a, **k: {"hit": False})
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "",
                                  "pool_explicit": 0}, None))
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda *a, **k: "opencode")
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_execution_kind",
                        lambda *a, **k: "queue_remote")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
        lambda *a, **k: "t_fake_7613")


class TestCrossSceneHandoffClosure(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_7613()

    def teardown_method(self, method):
        _clean_7613()
        super().teardown_method()

    def _prepare_scenes(self):
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"},
                                   {"id": "vod", "skill": "implementation"}])

    def _cross_body(self, issue_number, source_seq=0, target_node="issue", **extra):
        payload = {
            "repository": REPO_FULL,
            "account": "tester",
            "issue_number": issue_number,
            "context": "cross-pipeline handoff",
            "target_scene_id": TARGET_SCENE,
            "target_node": target_node,
        }
        payload.update(extra)
        body = {"agent": target_node, "payload": payload}
        if source_seq:
            body["source_event_seq"] = int(source_seq)
            payload["source_seq"] = int(source_seq)
        return body

    def test_source_node_initiated_handoff_closes_old_node_with_trace(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        self._prepare_scenes()
        _seed_issue("500", SOURCE_SCENE)
        src_seq = _seed_issue_node("500", SOURCE_SCENE)

        resp = client.post("/api/a2a", json=self._cross_body("500", source_seq=src_seq))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data

        row = _event_row(src_seq)
        assert row is not None and row[0] == "superseded", row
        payload = json.loads(row[1] or "{}")
        assert payload["superseded_by_seq"] == int(data["seq"]), payload
        assert payload["target_scene_id"] == TARGET_SCENE, payload
        assert payload["superseded_reason"], payload
        assert payload["handed_off"] is True
        assert len(_inflight_issue_nodes("500")) == 1

    def test_third_party_handoff_closes_old_scene_node_without_source_seq(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        self._prepare_scenes()
        # 旧在途 issue 节点在 SOURCE_SCENE，而 Issue 绑定场景已是目标场景：
        # 第三方发起移交时不能再用 Issue 绑定场景反推源场景，否则漏收口。
        _seed_issue("501", TARGET_SCENE)
        src_seq = _seed_issue_node("501", SOURCE_SCENE)

        resp = client.post("/api/a2a", json=self._cross_body("501", target_node="vod"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data

        row = _event_row(src_seq)
        assert row is not None and row[0] == "superseded", row
        payload = json.loads(row[1] or "{}")
        assert payload["superseded_by_seq"] == int(data["seq"]), payload
        assert payload["target_scene_id"] == TARGET_SCENE, payload
        assert payload["superseded_reason"], payload
        assert _inflight_issue_nodes("501") == []


    def test_target_prep_exception_reopens_closed_source_node(self, monkeypatch):
        from src.domains.mgmt.user.db import SkillDispatchBindingError
        client = self._setup()
        self._prepare_scenes()
        _seed_issue("503", SOURCE_SCENE)
        src_seq = _seed_issue_node("503", SOURCE_SCENE)

        def _binding_mismatch(*args, **kwargs):
            raise SkillDispatchBindingError(
                binding_name="implementation", skill_id=1,
                row_skill_name="other", package_root="/tmp")

        monkeypatch.setattr(
            "src.domains.runtime.engine.a2a_skill_selection.apply_target_skill",
            _binding_mismatch)
        resp = client.post("/api/a2a", json=self._cross_body("503", source_seq=src_seq))
        assert resp.status_code == 409, resp.text

        row = _event_row(src_seq)
        assert row is not None and row[0] == "running", row
        assert not json.loads(row[1] or "{}").get("handed_off"), row
        assert len(_inflight_issue_nodes("503")) == 1


class TestCrossSceneTakeoverOnDispatch(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_7613()

    def teardown_method(self, method):
        _clean_7613()
        super().teardown_method()

    def _prepare(self, issue_number, old_scene=SOURCE_SCENE,
                 handoff_target=TARGET_SCENE, seed_handoff=True):
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue(issue_number, TARGET_SCENE)
        old_seq = _seed_issue_node(issue_number, old_scene,
                                   context="old-scene-context")
        if seed_handoff:
            _seed_handoff_record(issue_number, handoff_target)
        return old_seq

    def _body(self, issue_number, context="new-scene-context"):
        return {"agent": "issue", "payload": {
            "repository": REPO_FULL, "account": "owner/repo",
            "issue_number": issue_number, "context": context}}

    def test_takeover_closes_old_domain_node_and_dispatches(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        old_seq = self._prepare("510")

        resp = client.post("/api/a2a", json=self._body("510"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data
        assert int(data.get("seq") or 0) > old_seq, data

        row = _event_row(old_seq)
        assert row is not None and row[0] == "superseded", row
        payload = json.loads(row[1] or "{}")
        assert payload["superseded_by_seq"] == int(data["seq"]), payload
        assert payload["target_scene_id"] == TARGET_SCENE, payload
        assert payload["superseded_reason"], payload

        inflight = _inflight_issue_nodes("510")
        assert len(inflight) == 1, inflight
        assert int(inflight[0][0]) == int(data["seq"]), inflight

    def test_takeover_bypasses_active_dedup_even_when_old_event_has_no_context(
            self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("514", TARGET_SCENE)
        old_seq = _seed_issue_node("514", SOURCE_SCENE, context="")
        _seed_handoff_record("514", TARGET_SCENE)

        resp = client.post("/api/a2a", json=self._body("514"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data
        assert int(data.get("seq") or 0) > old_seq, data
        row = _event_row(old_seq)
        assert row is not None and row[0] == "superseded", row
        payload = json.loads(row[1] or "{}")
        assert payload["superseded_by_seq"] == int(data["seq"]), payload
        assert len(_inflight_issue_nodes("514")) == 1

    def test_non_handoff_conflict_keeps_409_with_structured_fields(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        old_seq = self._prepare("511", seed_handoff=False)

        resp = client.post("/api/a2a", json=self._body("511"))
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data.get("skipped") == "cross_channel_active", data
        assert data.get("existing_seq") == old_seq, data
        assert data.get("existing_state") == "running", data
        assert data.get("queue_allowed") is False, data
        assert data.get("mutex_reason") == "issue_node_inflight_mutex", data

        row = _event_row(old_seq)
        assert row is not None and row[0] == "running", "非移交冲突不得收口旧事件"
        assert len(_inflight_issue_nodes("511")) == 1

    def test_handoff_to_other_scene_does_not_allow_takeover(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        old_seq = self._prepare("512", handoff_target="issue7613-other")

        resp = client.post("/api/a2a", json=self._body("512"))
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data.get("skipped") == "cross_channel_active", data
        assert data.get("existing_seq") == old_seq, data
        assert data.get("existing_state") == "running", data
        assert data.get("queue_allowed") is False, data
        assert _event_row(old_seq)[0] == "running"

    def test_issue_mutex_conflict_with_queue_true_reports_not_queueable(
            self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        old_seq = self._prepare("515", seed_handoff=False)
        body = self._body("515")
        body["queue"] = True

        resp = client.post("/api/a2a", json=body)
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data.get("skipped") == "cross_channel_active", data
        assert data.get("queue_allowed") is False, data
        assert data.get("queueable") is False, data
        assert data.get("retry_with_queue") is False, data
        assert data.get("queue") is False, data
        assert data.get("mutex_reason") == "issue_node_inflight_mutex", data
        assert _event_row(old_seq)[0] == "running"
        assert len(_inflight_issue_nodes("515")) == 1

    def test_takeover_scope_limited_to_issue_stage(self, monkeypatch):
        self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"},
                                   {"id": "qa", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"},
                                   {"id": "qa", "skill": "implementation"}])
        _seed_issue("520", SOURCE_SCENE)
        from src.domains.runtime.event_store import (
            append_event, claim_stage_guard, update_event_guard_seq)
        qa_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event",
            title="qa node 520", issue_id="#520", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload={"repository": REPO_FULL, "issue_number": "520",
                     "context": "old-qa-context"},
            status="running", scene_id=SOURCE_SCENE)
        _ok, _holder = claim_stage_guard(REPO_KEY, "#520", "qa")
        assert _ok is True, _holder
        update_event_guard_seq(REPO_KEY, "#520", "qa", qa_seq)
        _seed_handoff_record("520", TARGET_SCENE, target_node="qa")

        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        kind, info = append_guarded_a2a_event(
            REPO_KEY, "520", "qa", TARGET_SCENE,
            title="qa takeover 520", summary="A2A: → qa",
            payload={"repository": REPO_FULL, "issue_number": "520",
                     "context": "new-qa-context"},
            status="running", context_key="new-qa-context")
        assert kind == "cross_channel_active", (kind, info)
        assert _event_row(qa_seq)[0] == "running", "非 issue 阶段不得被移交接管收口"

    def test_stale_older_handoff_does_not_authorize_takeover(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        _seed_issue("521", TARGET_SCENE)
        _seed_handoff_record("521", TARGET_SCENE)
        old_seq = _seed_issue_node("521", SOURCE_SCENE,
                                   context="holder-after-handoff")

        resp = client.post("/api/a2a", json=self._body("521"))
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data.get("skipped") == "cross_channel_active", data
        assert data.get("existing_seq") == old_seq, data
        assert data.get("queue_allowed") is False, data
        assert _event_row(old_seq)[0] == "running"

    def test_concurrent_takeover_keeps_single_inflight_and_audits_losers(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        old_seq = self._prepare("513")
        results = []
        barrier = threading.Barrier(4)
        lock = threading.Lock()

        def _worker(idx):
            barrier.wait()
            try:
                resp = client.post("/api/a2a", json=self._body(
                    "513", context=f"takeover-ctx-{idx}"))
                outcome = (resp.status_code, resp.json())
            except Exception as exc:
                outcome = (500, {"error": str(exc)})
            with lock:
                results.append(outcome)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        inflight = _inflight_issue_nodes("513")
        assert len(inflight) == 1, results
        assert _inflight_issue_nodes("513")[0][0] == inflight[0][0]
        assert _event_row(old_seq)[0] == "superseded"
        # 只有一路新建事件；其余返回幂等成功/失败信封（结构化 skipped 或
        # already_dispatched），且落 event_skipped 留痕。
        winners = [d for _c, d in results
                   if int(d.get("seq") or 0) == int(inflight[0][0])
                   and not d.get("already_dispatched")
                   and not d.get("duplicated")]
        assert len(winners) == 1, results
        assert all((_c == 200) for _c, _ in results), results
        reasons = [r for r, _ in _skip_reasons("513")]
        assert reasons, "并发接管失败路必须写结构化 event_skipped"
        assert any(r.startswith(("issue_node_inflight_mutex",
                                 "cross_channel_active",
                                 "active_dispatch",
                                 "duplicate_key")) for r in reasons), reasons
