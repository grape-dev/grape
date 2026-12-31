import uuid

import pytest

from src.domains.runtime import public as runtime_public
from src.kernel.session_manager import db, db_lock


def _seed_agent_rows(count):
    repo_key = f"gitcode:i8546-batch-{uuid.uuid4().hex[:8]}"
    pairs = [(repo_key, n) for n in range(1, count + 1)]
    with db_lock:
        c = db.cursor()
        c.executemany(
            "INSERT INTO events (repo_key, event_type, issue_id, agent_type, status) "
            "VALUES (?, 'a2a_event', ?, 'qa', 'completed')",
            [(repo_key, f"#{n}") for _, n in pairs])
        db.commit()
    return repo_key, pairs


def _cleanup(repo_key):
    with db_lock:
        db.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        db.commit()


@pytest.mark.parametrize(
    "count",
    [pytest.param(328, id="above-327"), pytest.param(520, id="above-500")],
)
def test_issue_latest_agent_nodes_batch_chunks_under_sqlite_param_limit(count):
    repo_key, pairs = _seed_agent_rows(count)
    try:
        result = runtime_public.issue_latest_agent_nodes_batch(
            [(rk, str(n)) for rk, n in pairs])
        assert len(result) == count
        assert result[(repo_key, str(count))] == "qa"
        assert set(result.values()) == {"qa"}
    finally:
        _cleanup(repo_key)