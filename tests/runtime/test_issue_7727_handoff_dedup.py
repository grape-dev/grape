"""Issue #7727：A2A handoff 判重区分路由字段与真实历史事件维度。

覆盖：
- 同场景目标下，其它 agent 的活跃事件不再误报 duplicate_handoff；
- 同 issue + 目标 agent 活跃事件仍判重复，并带 existing_seq/existing_agent/checked_dimensions；
- 已完成事件仅在同 source_event_seq / idempotency_key 维度下判重复；
- force=true 越过重复门禁；端点跳过响应透出诊断字段。
"""
import json
import uuid

from src.kernel.session_manager import db, db_lock


def _repo(tag="issue7727"):
    return f"gitcode:issue7727/{tag}-{uuid.uuid4().hex[:8]}"


CURRENT_SCENE = "scene-current"


def _seed_issue(repo_key, number, scene_id=CURRENT_SCENE):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)",
            (repo_key, number, scene_id))
        db.commit()


def _seed_scene(repo_key, scene_id=CURRENT_SCENE):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, repo_key,
             json.dumps([{"id": "vod", "skill": ""},
                         {"id": "issue", "skill": "implementation"},
                         {"id": "coding", "skill": ""}])))
        db.commit()


def _seed_event(repo_key, number, agent="issue", status="running",
                scene_id=CURRENT_SCENE, payload=None, idempotency_key=""):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=repo_key, event_type="a2a_event", title=f"A2A: {agent}",
        issue_id=f"#{number}", source="a2a", agent_type=agent,
        summary=f"A2A: → {agent}",
        payload=payload if payload is not None else {"issue_number": str(number)},
        status=status, scene_id=scene_id, idempotency_key=idempotency_key)


def _handoff(repo_key, number, target_node="issue", **kwargs):
    from src.domains.runtime.routes.webhook import _cross_pipeline_handoff
    return _cross_pipeline_handoff(
        repo_key, str(number), CURRENT_SCENE, target_node,
        {}, "", None, "handoff context", "owner/repo", "tester",
        **kwargs)


def test_same_scene_other_agent_active_does_not_block():
    repo = _repo("other-agent")
    _seed_issue(repo, 2)
    _seed_scene(repo)
    _seed_event(repo, 2, agent="vod", status="running")
    res = _handoff(repo, 2, "issue")
    assert res.get("ok") is True, res
    assert res["response"]["status"] == "ok"
    assert res["response"]["agent"] == "issue"


def test_same_issue_target_agent_active_blocks_with_diagnostics():
    repo = _repo("same-agent")
    _seed_issue(repo, 3)
    _seed_scene(repo)
    seq = _seed_event(repo, 3, agent="issue", status="running")
    res = _handoff(repo, 3, "issue")
    assert res["ok"] is False, res
    assert res["error"] == "duplicate_handoff"
    assert res["existing_seq"] == seq
    assert res["existing_agent"] == "issue"
    assert "issue" in res["checked_dimensions"]
    assert "target_agent" in res["checked_dimensions"]
    assert res["original_event"]["seq"] == seq


def test_completed_event_blocks_only_on_same_idempotency_key():
    repo = _repo("idem")
    _seed_issue(repo, 4)
    _seed_scene(repo)
    seq = _seed_event(repo, 4, agent="issue", status="completed",
                      idempotency_key="idem-7727")
    hit = _handoff(repo, 4, "issue", idempotency_key="idem-7727")
    assert hit["ok"] is False and hit["error"] == "duplicate_handoff", hit
    assert hit["existing_seq"] == seq
    assert "idempotency_key" in hit["checked_dimensions"]
    fresh = _handoff(repo, 4, "issue", idempotency_key="idem-7727-next")
    assert fresh.get("ok") is True, fresh


def test_completed_event_blocks_on_same_source_event_seq():
    repo = _repo("source")
    _seed_issue(repo, 5)
    _seed_scene(repo)
    seq = _seed_event(repo, 5, agent="issue", status="completed",
                      payload={"issue_number": "5", "source_seq": 301023})
    hit = _handoff(repo, 5, "issue", source_seq=301023)
    assert hit["ok"] is False and hit["error"] == "duplicate_handoff", hit
    assert hit["existing_seq"] == seq
    assert "source_event_seq" in hit["checked_dimensions"]


def test_source_event_self_is_not_duplicate():
    repo = _repo("self")
    _seed_issue(repo, 6)
    _seed_scene(repo)
    seq = _seed_event(repo, 6, agent="issue", status="running")
    res = _handoff(repo, 6, "issue", source_seq=seq)
    assert res.get("ok") is True, res


def test_force_bypasses_active_duplicate():
    repo = _repo("force")
    _seed_issue(repo, 7)
    _seed_scene(repo)
    old_seq = _seed_event(repo, 7, agent="issue", status="running")
    res = _handoff(repo, 7, "issue", force=True)
    assert res.get("ok") is True, res
    new_seq = int(res["response"].get("seq") or 0)
    assert new_seq > 0 and new_seq != old_seq


class TestEndpointDuplicateHandoffDiagnostics:
    def test_skip_response_carries_checked_dimensions(self):
        from src.kernel.session_manager import db as _db
        from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

        class _Case(A2AGuardTestBase):
            pass

        case = _Case()
        client = case._setup()
        try:
            from src.domains.runtime.event_store import append_event
            seq = append_event(
                repo_key=REPO_KEY, event_type="a2a_event", title="A2A: issue",
                issue_id="#7727", source="a2a", agent_type="issue",
                summary="A2A: → issue", payload={"issue_number": "7727"},
                status="running", scene_id="scene-7727")
            with db_lock:
                c = _db.cursor()
                c.execute(
                    "INSERT INTO devops_pipeline_scene "
                    "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
                    ("scene-7727", "scene-7727", REPO_KEY,
                     json.dumps([{"id": "issue", "skill": ""}])))
                c.execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
                    "status, scene_id) VALUES (0, '', ?, ?, 'processing', ?)",
                    (REPO_KEY, "7727", "scene-7727"))
                _db.commit()
            try:
                from src.domains.mgmt.pipeline_config import invalidate_scene_cache
                invalidate_scene_cache()
            except Exception:
                pass
            resp = client.post("/api/a2a", json={
                "agent": "issue",
                "payload": {
                    "repository": "owner/repo",
                    "account": "tester",
                    "issue_number": "7727",
                    "context": "handoff",
                    "target_scene_id": "scene-7727",
                    "target_node": "issue",
                },
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data.get("skipped") == "duplicate_handoff", data
            assert data.get("existing_seq") == seq, data
            assert data.get("existing_agent") == "issue", data
            assert "issue" in data.get("checked_dimensions", []), data
            assert data["detail"]["existing_seq"] == seq, data
            assert data["detail"]["existing_agent"] == "issue", data
            assert "target_agent" in data["detail"]["checked_dimensions"], data
        finally:
            case._clean()
