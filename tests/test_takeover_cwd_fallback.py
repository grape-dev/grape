import os
from datetime import datetime, timezone

import pytest

from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
from src.domains.runtime.engine import takeover as svc
from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _bind_db():
    global db, db_lock
    from src.domains.runtime.engine import takeover as _svc
    db, db_lock = _svc.db, _svc.db_lock

REPO = "gitcode:testtakeovercwd/repo"
ISSUE = "#12"


@pytest.fixture(autouse=True)
def _clean():
    def wipe():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:testtakeovercwd/%'")
            c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:testtakeovercwd/%'")
            c.execute("DELETE FROM issue WHERE repo_key LIKE 'gitcode:testtakeovercwd/%'")
            db.commit()

    wipe()
    yield
    wipe()


def _seed(task_id="t_cwd_1", cwd="", status="running", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, skill, prompt, status, cwd, created_at) "
            "VALUES (?, ?, 1, 0, ?, ?, ?, 'issue-cli', 'p', ?, ?, ?)",
            (task_id, f"sess-{task_id}", ISSUE, REPO, agent_type, status, cwd,
             datetime.now(timezone.utc).isoformat()),
        )
        db.commit()


def _bundle(task_id="t_cwd_1"):
    task = svc.get_task(task_id)
    assert task, "seed 失败"
    bundle, _warnings, _persist = svc.build_bundle(
        task=task, session_id="tkos_cwd_test", token="tko_dummy",
        token_expires_at=0, user={"id": 1, "username": "tester"},
    )
    return bundle


class TestCwdFallback:
    def test_empty_cwd_is_derived(self):
        _seed(cwd="")
        cwd = _bundle()["workspace"]["cwd_hint"]
        assert cwd == get_agent_workdir(REPO, "issue", ISSUE)
        assert cwd.endswith("/issues/12/issue")
        assert os.path.isabs(cwd)

    def test_existing_cwd_is_preserved(self):
        _seed(cwd="/tmp/some-explicit-workdir")
        assert _bundle()["workspace"]["cwd_hint"] == "/tmp/some-explicit-workdir"

    def test_derived_cwd_matches_worker_layout(self):
        _seed(cwd="", agent_type="vod")
        cwd = _bundle()["workspace"]["cwd_hint"]
        assert cwd == get_agent_workdir(REPO, "vod", ISSUE)
        assert "/gitcode/testtakeovercwd/repo/issues/12/vod" in cwd

    def test_missing_task_still_404(self):
        with pytest.raises(svc.TakeoverError) as ei:
            svc.start_takeover(repo_key=REPO, issue_number="9999", user={"id": 1, "username": "tester"})
        assert ei.value.status == 404
        assert ei.value.code == "no_running_task"
