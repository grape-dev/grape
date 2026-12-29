"""Issue #7120：同 Issue 编码在途互斥 + 在途 task id/分支提示。

覆盖（真实 ``append_guarded_a2a_event`` + 真实 events / event_skipped 表）：
- 排队中的编码事件（不占阶段守卫）同样拦截新的编码派发；
- 运行中的编码事件命中互斥，holder/审计带在途 task id 与分支；
- 已终态（failed）编码事件不吞正常重派；
- 命中留痕 reason=coding_node_inflight_mutex，detail 含 task id / branch。
"""
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase

REPO_KEY = "gitcode:owner/repo"
ISSUE = "5"
SCENE_A = "issue7120-a"
SCENE_B = "issue7120-b"


def _clean():
    with db_lock:
        c = db.cursor()
        for _t in ("events", "event_skipped", "event_active_guard", "agent_tasks",
                   "grape_t_a2a_dispatch_fingerprint", "devops_pipeline_scene"):
            try:
                c.execute(f"DELETE FROM {_t} WHERE repo_key LIKE 'gitcode:owner/repo%'")
            except Exception:
                pass
        db.commit()
    # 进程级场景缓存跨文件残留清失（同 _a2a_guard_support._clean）。
    try:
        from src.domains.mgmt.pipeline_config import (
            invalidate_scene_cache as _inv_cfg)
        from src.domains.runtime.pipeline.scene_cache import (
            invalidate_scene_cache as _inv_rt)
        _inv_cfg()
        _inv_rt()
    except Exception:
        pass


def _seed_coding_event(status: str = "running", scene: str = SCENE_A,
                       pr_number: str = "") -> int:
    from src.domains.runtime.event_store import append_event
    payload = {"repository": "owner/repo", "issue_number": ISSUE,
               "context": "seed-coding"}
    if pr_number:
        payload["pr_number"] = pr_number
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event",
        title="A2A: → coding", issue_id=f"#{ISSUE}", source="a2a",
        agent_type="coding", summary="A2A: → coding",
        payload=payload, status=status, scene_id=scene)


def _seed_task(event_seq: int, task_id: str = "t_7120_running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt) "
            "VALUES (?, 'sess-guard-coding', 1, ?, ?, ?, 'coding', 'x')",
            (task_id, event_seq, f"#{ISSUE}", REPO_KEY))
        db.commit()


def _dispatch_coding(scene: str = SCENE_B, context: str = "new-coding"):
    from src.api.a2a_dispatch_guard import append_guarded_a2a_event
    return append_guarded_a2a_event(
        REPO_KEY, ISSUE, "coding", scene,
        title="A2A: → coding", summary="A2A: → coding",
        payload={"repository": "owner/repo", "issue_number": ISSUE,
                 "context": context},
        context_key=context)


def _skips():
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=? "
            "AND issue_id=? ORDER BY id", (REPO_KEY, f"#{ISSUE}")).fetchall()


def test_queued_coding_event_blocks_new_dispatch():
    """排队编码事件不占阶段守卫，新编码派发仍必须被互斥拦截。"""
    _clean()
    try:
        seq = _seed_coding_event(status="queued")
        kind, info = _dispatch_coding()
        assert kind == "cross_channel_active"
        assert info["mutex_reason"] == "coding_node_inflight_mutex"
        assert int(info["seq"]) == int(seq)
        assert info["inflight_branch"] == f"feat/issue-{ISSUE}"
        assert info["inflight_task_id"] == ""
    finally:
        _clean()


def test_running_coding_event_holder_carries_task_and_branch():
    """运行中编码事件命中互斥，holder 带在途 task id 与分支。"""
    _clean()
    try:
        seq = _seed_coding_event(status="running")
        _seed_task(seq, task_id="t_7120_running")
        kind, info = _dispatch_coding()
        assert kind == "cross_channel_active"
        assert info["mutex_reason"] == "coding_node_inflight_mutex"
        assert info["inflight_task_id"] == "t_7120_running"
        assert info["inflight_branch"] == f"feat/issue-{ISSUE}"
    finally:
        _clean()


def test_pr_dimension_coding_event_hints_pr_branch():
    """在途编码事件带 pr_number 时，分支提示取 PR 维度 feat/issue-N-pr-P。"""
    _clean()
    try:
        _seed_coding_event(status="running", pr_number="3996")
        kind, info = _dispatch_coding()
        assert kind == "cross_channel_active"
        assert info["mutex_reason"] == "coding_node_inflight_mutex"
        assert info["inflight_branch"] == f"feat/issue-{ISSUE}-pr-3996"
    finally:
        _clean()


def test_terminal_coding_event_allows_redispatch():
    """已终态（failed）编码事件不应吞掉正常重派。"""
    _clean()
    try:
        _seed_coding_event(status="failed")
        kind, value = _dispatch_coding(context="retry-after-fail")
        assert kind == "ok"
        assert int(value) > 0
    finally:
        _clean()


def test_skip_audit_records_mutex_with_task_and_branch():
    """命中互斥写 event_skipped，reason 与 detail 携带在途 task/branch。"""
    _clean()
    try:
        seq = _seed_coding_event(status="running")
        _seed_task(seq, task_id="t_7120_audit")
        _dispatch_coding()
        reasons = {r for r, _d in _skips()}
        assert "coding_node_inflight_mutex" in reasons
        detail = [d for r, d in _skips() if r == "coding_node_inflight_mutex"][0]
        assert "task_id=t_7120_audit" in detail
        assert f"branch=feat/issue-{ISSUE}" in detail
    finally:
        _clean()

class TestWebhookCodingMutexResponse(A2AGuardTestBase):
    """webhook 响应层：编码在途互斥命中时顶层 action 不得仍指引排队。"""

    def _body(self, context="new-coding"):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "pr_number": "",
                "context": context,
            },
        }

    def test_mutex_skip_clears_retry_with_queue_action(self):
        client = self._setup()
        seq = self._seed_event(agent="coding", status="running",
                               scene_id="issue7120-other")
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 409, resp.text
        data = resp.json()
        assert data["existing_seq"] == seq, data
        assert data.get("mutex_reason") == "coding_node_inflight_mutex", data
        assert data["queueable"] is False, data
        assert data["retry_with_queue"] is False, data
        assert data.get("action") != "retry_with_queue_true", data
