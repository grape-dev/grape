from fastapi.testclient import TestClient

OWNER, REPO = "org", "e2233"
REPO_KEY = "gitcode:org/e2233"
TERMINAL_SEQS = (22331, 22332, 22333)
LEGACY_EMPTY_SEQ = 22334
ACTIVE_SEQ = 22335

_client: TestClient | None = None
_headers = {}


def setup_module():
    global _client, _headers
    from src.api.main import app
    from src.api.db_setup import init_database
    from src.kernel.auth_sdk.auth_token import issue_session_token
    init_database()
    _client = TestClient(app)
    _headers = {"Authorization": "Bearer " + issue_session_token(
        session_key="t_2233", repo_key=REPO_KEY, agent_type="coding")}


def setup_function():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _seed(seq, status, completed_at, created_at="2026-12-01 10:00:00"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
            "actor, payload, agent_type, runtime, skill, status, exit_code, duration, "
            "agent_logs, result, structured_output, created_at, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (seq, REPO_KEY, "a2a_event", "webhook", "#1", "t", "s", "", "{}",
             "coding", "opencode", "coding-cli", status, 0, 1.0, "[]", "ok", None,
             created_at, created_at, completed_at))
        db.commit()


def _list_events():
    assert _client is not None, "setup_module 未执行"
    r = _client.get(f"/api/events/{OWNER}/{REPO}", params={"page_size": 50},
                    headers=_headers)
    assert r.status_code == 200, r.text
    return {e["seq"]: e for e in r.json()["events"]}


BACKFILL_MIGRATION_NAME = "backfill_events_terminal_completed_at_2233"
BACKFILL_MIGRATION_VERSION = "202612240003"


def _backfill():
    from src.api.db_setup import _MIGRATIONS
    from src.kernel.session_manager import db
    entries = [m for m in _MIGRATIONS if m.name == BACKFILL_MIGRATION_NAME]
    assert len(entries) == 1, f"迁移 {BACKFILL_MIGRATION_NAME} 未唯一登记"
    assert entries[0].version == BACKFILL_MIGRATION_VERSION
    entries[0].fn(db)


def test_terminal_events_listed_with_completed_at():
    _seed(TERMINAL_SEQS[0], "completed", "2026-12-01 10:05:00")
    _seed(TERMINAL_SEQS[1], "failed", "2026-12-01 10:06:00")
    _seed(TERMINAL_SEQS[2], "timeout", "2026-12-01 10:07:00")

    rows = _list_events()
    for seq in TERMINAL_SEQS:
        row = rows[seq]
        assert "completed_at" in row, "events_list 必须投影 completed_at"
        assert row["completed_at"], f"seq {seq} 终态事件的 completed_at 不得为空"
    assert rows[TERMINAL_SEQS[0]]["completed_at"] == "2026-12-01T10:05:00+00:00"


def test_active_event_listed_with_empty_completed_at():
    _seed(ACTIVE_SEQ, "running", "")
    row = _list_events()[ACTIVE_SEQ]
    assert row["completed_at"] == ""


def test_legacy_terminal_row_visible_after_backfill():
    _seed(LEGACY_EMPTY_SEQ, "completed", "")
    assert _list_events()[LEGACY_EMPTY_SEQ]["completed_at"] == "", \
        "回填前该行 completed_at 为空（复现条件）"

    _backfill()
    assert _list_events()[LEGACY_EMPTY_SEQ]["completed_at"] == "2026-12-01T10:00:00+00:00"


def test_admin_confirm_convergence_writes_completed_at_visible_in_list():
    running_seq = 22336
    _seed(running_seq, "running", "")
    from src.domains.runtime.routes.issues import _sync_issue_pipeline_terminal
    _sync_issue_pipeline_terminal(REPO_KEY, 1)

    row = _list_events()[running_seq]
    assert row["status"] == "completed"
    assert row["completed_at"], "收敛为 completed 必须同事务写 completed_at"


def test_timeout_convergence_writes_completed_at_visible_in_list():
    running_seq = 22337
    _seed(running_seq, "running", "")
    from src.domains.runtime.event_terminal import finalize_events_terminal
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        finalized = finalize_events_terminal(
            c, status="timeout", from_statuses=(s for s in ("running",)),
            repo_key=REPO_KEY, issue_id="#1")
        db.commit()

    assert finalized == 1
    row = _list_events()[running_seq]
    assert row["status"] == "timeout"
    assert row["completed_at"], "timeout 终态必须同事务写 completed_at"
