import os
import subprocess
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_i5370_write_denied.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest

SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

REPO = "gitcode:i5370/dev-repo"
TASK = "t_i5370_direct"
SEQ = 95370
PLAIN_SKILL = "plain-coding"


def _seed_direct_task():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "issue_id, agent_type, event_type, status, prompt, cwd, skill, event_seq) "
            "VALUES (?, 'sess-5370', 0, ?, ?, 'coding', 'a2a_event', 'running', "
            "'p', '/tmp', ?, ?)",
            (TASK, REPO, "#5370", PLAIN_SKILL, SEQ))
        db.commit()


def _clean_git_ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    for args in (["git", "init", "-q", "-b", "main", str(ws)],
                 ["git", "-C", str(ws), "config", "user.email", "t@example.com"],
                 ["git", "-C", str(ws), "config", "user.name", "tester"]):
        subprocess.run(args, check=True, timeout=30)
    (ws / ".gitignore").write_text(
        ".grape-workspace-lease.json\n.skills/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "add", ".gitignore"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "init"],
                   check=True, timeout=30,
                   env={**os.environ, "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
                        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00"})
    subprocess.run(["git", "-C", str(ws), "update-ref", "refs/remotes/origin/main", "HEAD"],
                   check=True, timeout=30)
    return ws


@pytest.fixture()
def _direct_env(monkeypatch, tmp_path):
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.engine.executor as executor_mod
    import src.domains.runtime.event_store as event_store
    import src.api.session_store as session_store
    import src.domains.runtime.engine.instances as instances
    import src.kernel.prompt_builder as pb
    import src.domains.runtime.engine.repogit as repogit
    import src.domains.runtime.engine.transient_retry as transient_retry
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.insight.public as insight_public

    ws = _clean_git_ws(tmp_path)
    statuses = []
    events_done = []
    advances = []
    recorded_errors = []

    monkeypatch.setattr(repogit, "ensure_issue_worktree", lambda *a, **k: str(ws))
    monkeypatch.setattr(repogit, "ensure_agents_md_present",
                        lambda ws, source_dirs=(), token="": {})
    monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(ws))
    monkeypatch.setattr(ep, "resolve_actor_account", lambda evt, rk: "tester")
    monkeypatch.setattr(ep, "get_agent_display_name", lambda at: at)
    monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_read_scene_linked_repos", lambda *a, **k: "")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_result_to_pr", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")
    monkeypatch.setattr(session_store, "get_or_create_issue_session",
                        lambda rk, at, iid, pr="": {"id": "sess-5370"})
    monkeypatch.setattr(session_store, "guard_issue_session_pointer", lambda s, backend: "")
    monkeypatch.setattr(session_store, "is_subtask_mode_enabled", lambda rk, iid: False)
    monkeypatch.setattr(event_store, "evaluate_agent_output",
                        lambda at, tools, text: (True, text or "done"))
    monkeypatch.setattr(event_store, "update_event_config", lambda *a, **k: None)

    def _evt_complete(seq, status, exit_code=0, result="", **kw):
        events_done.append({"seq": seq, "status": status, "exit_code": exit_code,
                            "result": result})
    monkeypatch.setattr(event_store, "update_event_complete", _evt_complete)

    def _upd_status(tid, status, **kw):
        statuses.append((tid, status, kw))
    monkeypatch.setattr(svc, "update_task_status", _upd_status)
    monkeypatch.setattr(svc, "set_task_signal", lambda *a, **k: None)
    monkeypatch.setattr(svc, "get_task", lambda tid: {})
    monkeypatch.setattr(svc, "run_auto_advance_hook",
                        lambda *a, **k: (advances.append(a) or {"action": ""}))
    monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "p")
    monkeypatch.setattr(pb, "resolve_task_server_env", lambda rid: {})
    monkeypatch.setattr(instances, "runtime_instance_name", lambda rid: "oc-test")

    def _append_err(tid, entry):
        recorded_errors.append((tid, entry))
    monkeypatch.setattr(transient_retry, "_append_task_error", _append_err)

    class _StubUsage:
        def start(self):
            pass

        def feed(self, *a, **k):
            pass

        def finish(self, *a, **k):
            pass

    monkeypatch.setattr(insight_public, "master_usage_for_task", lambda *a, **k: _StubUsage())

    def _fake_stream(*a, **k):
        yield ("done", {"exit_code": 0, "oc_session_id": "",
                        "text": "All Write/Edit denied: permission requested: "
                                "external_directory_write (src/app.py)",
                        "errors": [], "stderr": ""})

    monkeypatch.setattr(executor_mod, "stream_devops_agent", _fake_stream)
    _seed_direct_task()
    return {"statuses": statuses, "events": events_done, "errors": recorded_errors,
            "advances": advances, "ws": ws}


def _run_direct(pr_sub=None):
    import src.domains.runtime.engine.direct_executor as de
    evt = {"repo_key": REPO, "repository": "i5370/dev-repo", "issue_id": "#5370",
           "type": "a2a_event", "payload": {}}
    if pr_sub:
        evt["_pr_sub_pr_number"] = pr_sub
    de._execute_agent_inner(REPO, SEQ, "coding", "codearts", PLAIN_SKILL, evt, 0, TASK)


class TestDirectWriteDeniedGate:
    def test_marker_and_clean_ws_demote_to_failed(self, _direct_env):
        _run_direct()
        tid, status, kw = _direct_env["statuses"][-1]
        assert status == "failed", "拒绝写 + 零产出不得记为纯成功"
        assert kw.get("exit_code") == 1
        assert any(e[0] == TASK and e[1].get("error_code") == "CODEARTS_WRITE_DENIED"
                   for e in _direct_env["errors"]), "结构化错误码必须落档"
        assert not _direct_env["advances"], "改判 failed 后不得触发自动推进"

    def test_pr_subscription_exempt_same_as_4440(self, _direct_env):
        _run_direct(pr_sub=2025)
        tid, status, kw = _direct_env["statuses"][-1]
        assert status == "completed", "PR 订阅任务不得被零产出门禁误判 failed"
        assert kw.get("exit_code", 0) == 0
        assert not any(e[0] == TASK for e in _direct_env["errors"]), \
            "豁免路径不得落 CODEARTS_WRITE_DENIED 错误码"
        assert _direct_env["advances"], "豁免后成功钩子照常触发"
