"""Issue #6892：跨流水线移交收口原场景 issue 节点 + 同单在途 issue 节点互斥。

端到端覆盖（真实 ``POST /api/a2a`` 路由 + 真实 ``run_a2a_dispatch``，仅替换引擎选择/
入队这类外设）：
- 移交由源在途 issue 节点自身发起时，该节点在目标事件落库的同一事务内被收口，
  派发前不再有双节点窗口；收口后同单在途 issue 节点数为 1；
- 旧的 failed issue 节点同样被收口（异常路径不遗留悬挂终态节点）；
- queued（目标引擎不可达）同样收口源节点；
- 派发失败时还原源节点（移交失败不收口）；
- 并发发起同单 issue 节点派发，只有一路落库，其余结构化留痕，在途节点恒为 1；
- 跨流水线移交接续排队时，前序 running 节点仍为唯一执行位，目标 queued 节点等待终态。
"""
import json
import threading

from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

REPO_FULL = "owner/repo"
SOURCE_SCENE = "issue6892-source"
TARGET_SCENE = "issue6892-target"


def _clean_6892():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "devops_pipeline_scene"):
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


def _seed_issue_node(issue_number: str, scene_id: str, status: str = "running") -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title=f"issue node {issue_number}",
        issue_id=f"#{issue_number}", source="a2a", agent_type="issue",
        summary="A2A: → issue",
        payload={"repository": REPO_FULL, "issue_number": issue_number,
                 "context": "issue-node"},
        status=status, scene_id=scene_id)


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
        lambda *a, **k: "t_fake_6892")


def _patch_engine_fail(monkeypatch):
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
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_execution_kind",
                        lambda *a, **k: "direct")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._create_direct_task",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("direct task boom")))
    monkeypatch.setenv("GRAPE_A2A_HANDOFF_RETRY_LIMIT", "1")


class TestHandoffCloseEndToEnd(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_6892()

    def teardown_method(self, method):
        _clean_6892()
        super().teardown_method()

    def _body(self, issue_number, source_seq=0, **extra):
        payload = {
            "repository": REPO_FULL,
            "account": "tester",
            "issue_number": issue_number,
            "context": "cross-pipeline handoff",
            "target_scene_id": TARGET_SCENE,
            "target_node": "issue",
        }
        payload.update(extra)
        body = {"agent": "issue", "payload": payload}
        if source_seq:
            body["source_event_seq"] = int(source_seq)
            payload["source_seq"] = int(source_seq)
        return body

    def _prepare(self, issue_number, source_status="running", source_scene=SOURCE_SCENE):
        _seed_issue(issue_number, source_scene)
        _seed_scene(source_scene, [{"id": "issue", "skill": "implementation"}])
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        return _seed_issue_node(issue_number, source_scene, status=source_status)

    def test_handoff_closes_initiating_source_node_before_dispatch(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        src_seq = self._prepare("200")

        resp = client.post("/api/a2a", json=self._body("200", source_seq=src_seq))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data

        row = _event_row(src_seq)
        assert row is not None and row[0] == "superseded", "发起移交的源 issue 节点必须收口"
        payload = json.loads(row[1] or "{}")
        assert payload["handed_off"] is True
        assert payload["handed_off_to_scene"] == TARGET_SCENE
        assert payload["handed_off_from_status"] == "running"

        inflight = _inflight_issue_nodes("200")
        assert len(inflight) == 1, inflight
        assert inflight[0][2] == TARGET_SCENE, inflight

    def test_handoff_closes_previous_failed_issue_node(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        failed_seq = self._prepare("201", source_status="failed")

        resp = client.post("/api/a2a", json=self._body("201", source_seq=failed_seq))
        assert resp.status_code == 200, resp.text
        assert resp.json().get("handoff_result") == "ok", resp.json()

        row = _event_row(failed_seq)
        assert row[0] == "superseded", "失败的旧 issue 节点同样必须收口"
        assert json.loads(row[1] or "{}")["handed_off_from_status"] == "failed"
        assert len(_inflight_issue_nodes("201")) == 1

    def test_queued_handoff_still_closes_source(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        import src.domains.runtime.a2a_dispatch as ad
        monkeypatch.setattr(ad, "_engine_unreachable_reason",
                            lambda *a, **k: "engine_unreachable(test)")
        client = self._setup()
        src_seq = self._prepare("202")

        resp = client.post("/api/a2a", json=self._body("202", source_seq=src_seq, queue=True))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("queued") is True or data.get("skipped") == "queued", data

        row = _event_row(src_seq)
        assert row[0] == "superseded", "queued 也属移交成功，源节点必须收口"
        inflight = _inflight_issue_nodes("202")
        assert len(inflight) == 1 and inflight[0][1] == "queued", inflight

    def test_dispatch_failure_reopens_source_node(self, monkeypatch):
        _patch_engine_fail(monkeypatch)
        client = self._setup()
        src_seq = self._prepare("203")

        resp = client.post("/api/a2a", json=self._body("203", source_seq=src_seq))
        assert resp.status_code == 200, resp.text
        assert resp.json().get("handoff_result") in ("failed", "rejected"), resp.json()

        row = _event_row(src_seq)
        assert row[0] == "running", "移交失败必须还原源节点，保持可重试"
        payload = json.loads(row[1] or "{}")
        assert not payload.get("handed_off"), payload

    def test_dispatch_exception_reopens_source_node(self, monkeypatch):
        client = self._setup()
        src_seq = self._prepare("204")
        monkeypatch.setattr(
            "src.domains.runtime.routes.webhook._dispatch_handoff_a2a",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dispatch boom")))

        resp = client.post("/api/a2a", json=self._body("204", source_seq=src_seq))
        assert resp.status_code == 200, resp.text

        row = _event_row(src_seq)
        assert row[0] == "running", "派发段异常必须回退收口，保持源场景可重试"
        assert not json.loads(row[1] or "{}").get("handed_off")
        inflight = _inflight_issue_nodes("204")
        assert len(inflight) == 1, inflight
        assert inflight[0][0] == src_seq, inflight


class TestIssueNodeInflightMutex(A2AGuardTestBase):

    def setup_method(self, method):
        _clean_6892()

    def teardown_method(self, method):
        _clean_6892()
        super().teardown_method()

    def _dispatch(self, issue_number, context_key):
        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        return append_guarded_a2a_event(
            REPO_KEY, issue_number, "issue", SOURCE_SCENE,
            title=f"issue node {issue_number}", summary="A2A: → issue",
            payload={"repository": REPO_FULL, "issue_number": issue_number,
                     "context": context_key},
            status="running", context_key=context_key)

    def test_terminal_issue_node_allows_redispatch(self):
        self._setup()
        _seed_issue_node("301", SOURCE_SCENE, status="completed")
        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        kind, seq = append_guarded_a2a_event(
            REPO_KEY, "301", "issue", "another-scene",
            title="issue node 301", summary="A2A: → issue",
            payload={"repository": REPO_FULL, "issue_number": "301",
                     "context": "retry-after-terminal"},
            status="running", context_key="retry-after-terminal")
        assert kind == "ok", "终态旧节点不吞正常重派"
        assert int(seq or 0) > 0

    def test_inflight_issue_node_blocks_cross_scene_dispatch(self):
        self._setup()
        _seed_issue_node("302", SOURCE_SCENE, status="running")
        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        kind, info = append_guarded_a2a_event(
            REPO_KEY, "302", "issue", "another-scene",
            title="cross-scene issue node", summary="A2A: → issue",
            payload={"repository": REPO_FULL, "issue_number": "302",
                     "context": "cross-scene"},
            status="running", context_key="cross-scene")
        assert kind == "cross_channel_active", (kind, info)
        reasons = [r for r, _ in _skip_reasons("302")]
        assert "issue_node_inflight_mutex" in reasons, reasons
        assert len(_inflight_issue_nodes("302")) == 1

    def test_queue_true_queues_cross_pipeline_issue_node(self):
        # Issue #7520：跨流水线移交接续命中另一流水线在途同 issue+agent 事件时
        # 排队等待终态；#6892 单执行位不变量保留：前序 running 为唯一执行节点，
        # 目标 queued 节点只占等待位，不与 running 并发执行。
        client = self._setup()
        _seed_issue("303", TARGET_SCENE)
        _seed_scene(TARGET_SCENE, [{"id": "issue", "skill": "implementation"}])
        holder_seq = _seed_issue_node("303", SOURCE_SCENE, status="running")

        resp = client.post("/api/a2a", json={
            "queue": True,
            "agent": "issue",
            "payload": {"repository": REPO_FULL, "account": "owner/repo",
                        "issue_number": "303",
                        "context": "queued while issue node inflight"}})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "queued", data
        assert data.get("existing_seq") == holder_seq, data
        assert data.get("existing_state") == "running", data
        assert data.get("existing_scene_id") == SOURCE_SCENE, data
        assert data.get("queued") is True, data
        queue_seq = int(data.get("queue_seq") or 0)
        assert queue_seq > 0, data
        nodes = _inflight_issue_nodes("303")
        executing = [r for r in nodes if r[1] in ("running", "dispatched")]
        queued = [r for r in nodes if r[1] == "queued"]
        assert len(executing) == 1 and executing[0][0] == holder_seq, nodes
        assert len(queued) == 1 and queued[0][0] == queue_seq, nodes

    def test_concurrent_issue_dispatch_yields_single_inflight_node(self):
        self._setup()
        results = []
        barrier = threading.Barrier(4)
        lock = threading.Lock()

        def _worker(idx):
            barrier.wait()
            try:
                kind, info = self._dispatch("310", f"ctx-{idx}")
            except Exception as exc:
                kind, info = "error", {"error": str(exc)}
            with lock:
                results.append((kind, info))

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ok = [r for r in results if r[0] == "ok"]
        blocked = [r for r in results
                   if r[0] in ("cross_channel_active", "active_dispatch", "duplicate_key")]
        assert len(ok) == 1, results
        assert len(blocked) == 3, results
        inflight = _inflight_issue_nodes("310")
        assert len(inflight) == 1, inflight


class TestGuardedOkDispatch(A2AGuardTestBase):

    def setup_method(self, method):
        _clean_6892()

    def teardown_method(self, method):
        _clean_6892()
        super().teardown_method()

    def test_guarded_ok_path_dispatches_event(self, monkeypatch):
        _patch_engine_ok(monkeypatch)
        client = self._setup()
        _seed_issue("320", SOURCE_SCENE)
        _seed_scene(SOURCE_SCENE, [{"id": "issue", "skill": "implementation"}])

        resp = client.post("/api/a2a", json={
            "agent": "issue",
            "payload": {"repository": REPO_FULL, "account": "owner/repo",
                        "issue_number": "320",
                        "context": "guarded ok path"}})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("handoff_result") == "ok", data
        assert int(data.get("seq") or 0) > 0, data
        assert _inflight_issue_nodes("320"), "门禁放行必须落事件并派发"
