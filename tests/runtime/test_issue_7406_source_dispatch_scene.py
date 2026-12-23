"""Issue #7406：同源派发去重键纳入目标场景。

同一 source_seq 扇往不同目标场景的交棒各自成键、各自派发；同源同场景重复仍去重，
且去重留痕回传 ``dedup_reason`` 与 ``dedup_of_seq``。
"""
import uuid

from src.kernel.session_manager import db, db_lock


def _repo(tag="issue7406"):
    return f"gitcode:issue7406/{tag}-{uuid.uuid4().hex[:8]}"


def _seed_event(repo_key, *, issue_id="#7406", agent="qa", payload=None,
                status="running"):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=repo_key, event_type="a2a_event", title="Issue #7406 同源扇出",
        issue_id=issue_id, source="a2a", agent_type=agent, actor="tester",
        summary="A2A: → qa", payload=payload if payload is not None else {},
        status=status)


def _event_status(repo_key, seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM events WHERE seq=? AND repo_key=?",
            (seq, repo_key)).fetchone()
    return row[0] if row else ""


def _skips(repo_key, reason="duplicate_same_source"):
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=? AND reason=? "
            "ORDER BY id", (repo_key, reason)).fetchall()


def _patch_dispatch(monkeypatch):
    """把 run_a2a_dispatch 的引擎/入队重活替换为可控假派发。"""
    import src.domains.runtime.a2a_dispatch as ad
    monkeypatch.setattr(ad, "apply_a2a_sha_authority", lambda *a, **k: None)
    monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.find_terminal_event_replay",
                        lambda *a, **k: {})
    monkeypatch.setattr("src.domains.runtime.event_store.is_event_reissue",
                        lambda *a, **k: False)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.resolve_directive_engine",
        lambda *a, **k: {"hit": False})
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "",
                                  "pool_explicit": 0}, None))
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: 1)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.engine_name",
        lambda *a, **k: "opencode")
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.runtime_execution_kind",
        lambda *a, **k: "queue_remote")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
        lambda *a, **k: "t_fake_7406")


class TestRunA2ADispatchSceneFanout:
    def test_same_source_two_scenes_both_dispatched(self, monkeypatch):
        _patch_dispatch(monkeypatch)
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
        repo = _repo("fanout")
        p1 = {"issue_number": "7406", "source_seq": 278931,
              "target_scene_id": "scene-a", "target_node": "vod"}
        p2 = {"issue_number": "7406", "source_seq": 278931,
              "target_scene_id": "scene-b", "target_node": "vod"}
        s1 = _seed_event(repo, payload=p1)
        s2 = _seed_event(repo, payload=p2)

        first = run_a2a_dispatch(repo, s1, "vod", {"payload": p1},
                                 issue_number="7406")
        second = run_a2a_dispatch(repo, s2, "vod", {"payload": p2},
                                  issue_number="7406")

        assert first.get("status") == "ok", first
        assert second.get("status") == "ok", second
        assert second.get("skipped") != "duplicate_same_source", second
        assert _event_status(repo, s1) == "running"
        assert _event_status(repo, s2) == "running"
        assert _skips(repo) == []

    def test_same_source_same_scene_second_skipped_with_dedup_fields(self, monkeypatch):
        _patch_dispatch(monkeypatch)
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
        repo = _repo("same-scene")
        payload = {"issue_number": "7406", "source_seq": 278941,
                   "target_scene_id": "scene-a", "target_node": "vod"}
        s1 = _seed_event(repo, payload=payload)
        s2 = _seed_event(repo, payload=payload)

        first = run_a2a_dispatch(repo, s1, "vod", {"payload": payload},
                                 issue_number="7406")
        second = run_a2a_dispatch(repo, s2, "vod", {"payload": payload},
                                  issue_number="7406")

        assert first.get("status") == "ok", first
        assert second.get("status") == "skipped", second
        assert second.get("skipped") == "duplicate_same_source", second
        assert second.get("dup_of") == s1, second
        detail = _skips(repo)[-1][1]
        assert f"dedup_of_seq={s1}" in detail, detail
        assert "dedup_reason=" in detail, detail
        assert _event_status(repo, s2) == "skipped"

    def test_missing_payload_scene_falls_back_to_issue_scene(self, monkeypatch):
        _patch_dispatch(monkeypatch)
        monkeypatch.setattr("src.api.session_store.get_issue_scene",
                            lambda *a, **k: ("scene-a", 0))
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
        repo = _repo("scene-fallback")
        p1 = {"issue_number": "7406", "source_seq": 278951, "target_node": "vod"}
        p2 = {"issue_number": "7406", "source_seq": 278951,
              "target_scene_id": "scene-a", "target_node": "vod"}
        s1 = _seed_event(repo, payload=p1)
        s2 = _seed_event(repo, payload=p2)

        first = run_a2a_dispatch(repo, s1, "vod", {"payload": p1},
                                 issue_number="7406")
        second = run_a2a_dispatch(repo, s2, "vod", {"payload": p2},
                                  issue_number="7406")

        assert first.get("status") == "ok", first
        assert second.get("status") == "skipped", second
        assert second.get("skipped") == "duplicate_same_source", second
        assert second.get("dup_of") == s1, second
