from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

from src.api.feedback_status import (
    derive_feedback_status,
    sync_feedback_statuses,
    sync_external_feedback_statuses,
    FEEDBACK_STATUS_OPEN,
    FEEDBACK_STATUS_IN_PROGRESS,
    FEEDBACK_STATUS_RESOLVED,
    FEEDBACK_STATUS_CLOSED,
)
from unittest import mock
import src.api.feedback_status as fstat


def _insert_feedback(status="open", issue_url="", issue_id=None, source="user",
                     handler_name=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "issue_id, issue_url, issue_number, handler_name, is_deleted) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)",
            (0, "u", "bug", "t", "d", "gitcode:o/r", status, source, issue_id,
             issue_url, "1" if issue_url else "", handler_name))
        db.commit()
        return c.lastrowid


def _insert_issue(stage="coding", status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, stage) "
            "VALUES (0, '', 'gitcode:o/r', 100, 't', ?, ?)",
            (status, stage))
        db.commit()
        return c.lastrowid


def _cleanup_feedback(*fids):
    with db_lock:
        for f in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (f,))
        db.commit()


def _cleanup_issue(iid):
    with db_lock:
        db.execute("DELETE FROM issue WHERE id=?", (iid,))
        db.commit()


class TestDeriveFeedbackStatus:
    def test_stage_map(self):
        assert derive_feedback_status("vod") == FEEDBACK_STATUS_OPEN
        assert derive_feedback_status("issue") == FEEDBACK_STATUS_OPEN
        assert derive_feedback_status("coding") == FEEDBACK_STATUS_IN_PROGRESS
        assert derive_feedback_status("qa") == FEEDBACK_STATUS_IN_PROGRESS
        assert derive_feedback_status("sre") == FEEDBACK_STATUS_IN_PROGRESS
        assert derive_feedback_status("done") == FEEDBACK_STATUS_RESOLVED
        assert derive_feedback_status("") == FEEDBACK_STATUS_OPEN
        assert derive_feedback_status(None) == FEEDBACK_STATUS_OPEN

    def test_task_status_overrides(self):
        assert derive_feedback_status("coding", "completed") == FEEDBACK_STATUS_RESOLVED
        assert derive_feedback_status("coding", "closed") == FEEDBACK_STATUS_CLOSED
        assert derive_feedback_status("done", "active") == FEEDBACK_STATUS_RESOLVED
        assert derive_feedback_status("done", "") == FEEDBACK_STATUS_RESOLVED


class TestSyncFeedbackStatuses:
    def test_sync_upgrades_status(self):
        iid = _insert_issue(stage="coding", status="active")
        fid = _insert_feedback(status="open", issue_url="u", issue_id=iid)
        try:
            updated = sync_feedback_statuses()
            assert updated >= 1
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_IN_PROGRESS
        finally:
            _cleanup_feedback(fid)
            _cleanup_issue(iid)

    def test_sync_no_downgrade_manual_resolved(self):
        iid = _insert_issue(stage="vod", status="active")
        fid = _insert_feedback(status="resolved", issue_url="u", issue_id=iid,
                               handler_name="admin")
        try:
            sync_feedback_statuses()
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == "resolved"
        finally:
            _cleanup_feedback(fid)
            _cleanup_issue(iid)

    def test_sync_rolls_back_auto_resolved_to_non_terminal(self):
        iid = _insert_issue(stage="coding", status="processing")
        fid = _insert_feedback(status="resolved", issue_url="u", issue_id=iid)
        try:
            assert sync_feedback_statuses() >= 1
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_IN_PROGRESS
        finally:
            _cleanup_feedback(fid)
            _cleanup_issue(iid)

    def test_sync_failed_issue_does_not_keep_resolved(self):
        iid = _insert_issue(stage="sre", status="failed")
        fid = _insert_feedback(status="resolved", issue_url="u", issue_id=iid)
        try:
            sync_feedback_statuses()
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st != FEEDBACK_STATUS_RESOLVED
        finally:
            _cleanup_feedback(fid)
            _cleanup_issue(iid)

    def test_sync_covers_rows_with_empty_issue_url(self):
        iid = _insert_issue(stage="done", status="completed")
        f1 = _insert_feedback(status="open", issue_url="", issue_id=iid)
        f2 = _insert_feedback(status="open", issue_url="u", issue_id=None)
        try:
            sync_feedback_statuses()
            with db_lock:
                after = {r[0]: r[1] for r in db.execute(
                    "SELECT id, status FROM user_feedback WHERE id IN (?,?)",
                    (f1, f2)).fetchall()}
            assert after[f1] == FEEDBACK_STATUS_RESOLVED
            assert after[f2] == FEEDBACK_STATUS_OPEN
        finally:
            _cleanup_feedback(f1, f2)
            _cleanup_issue(iid)


class TestSyncExternalFeedbackStatuses:

    def test_closed_external_upgrades(self):
        fid = _insert_feedback(status="open", issue_url="https://gitcode.com/o/r/issues/9")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="closed"), \
                 mock.patch.object(fstat, "_repo_bot_token",
                            return_value="B"):
                updated = sync_external_feedback_statuses()
            assert updated >= 1
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_CLOSED
        finally:
            _cleanup_feedback(fid)

    def test_open_external_rolls_back_auto_resolved(self):
        fid = _insert_feedback(status="resolved", issue_url="https://gitcode.com/o/r/issues/10")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="open"), \
                 mock.patch.object(fstat, "_repo_bot_token",
                            return_value="B"):
                sync_external_feedback_statuses()
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_OPEN
        finally:
            _cleanup_feedback(fid)

    def test_open_external_keeps_manual_resolved(self):
        fid = _insert_feedback(status="resolved",
                               issue_url="https://gitcode.com/o/r/issues/12",
                               handler_name="admin")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="open"), \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                sync_external_feedback_statuses()
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_RESOLVED
        finally:
            _cleanup_feedback(fid)

    def test_external_fetch_failure_keeps_state(self):
        fid = _insert_feedback(status="resolved",
                               issue_url="https://gitcode.com/o/r/issues/13")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value=""), \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                sync_external_feedback_statuses()
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_RESOLVED
        finally:
            _cleanup_feedback(fid)

    def test_skips_unconverted_and_mapped(self):
        unconverted = _insert_feedback(status="open", issue_url="")
        mapped = _insert_feedback(status="open", issue_url="u", issue_id=12345)
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="closed") as m, \
                 mock.patch.object(fstat, "_repo_bot_token",
                            return_value="B"):
                sync_external_feedback_statuses()
            ids_fetched = [c[0][1] for c in m.call_args_list]
            assert unconverted not in ids_fetched
            assert mapped not in ids_fetched
        finally:
            _cleanup_feedback(unconverted, mapped)

    def test_closed_row_not_refetched(self):
        fid = _insert_feedback(status="closed", issue_url="https://gitcode.com/o/r/issues/11")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="closed") as m:
                sync_external_feedback_statuses()
            assert not m.called
        finally:
            _cleanup_feedback(fid)


class TestSyncExternalRotationAndFallback:

    def setup_method(self):
        fstat._external_sync_cursor = 0

    def teardown_method(self):
        fstat._external_sync_cursor = 0

    def test_default_limit_matches_internal_sync(self):
        import inspect
        sig = inspect.signature(sync_external_feedback_statuses)
        assert sig.parameters["limit"].default == 200
        assert inspect.signature(fstat.sync_feedback_statuses).parameters["limit"].default == 200

    def test_empty_repo_key_falls_back_to_issue_url(self):
        fid = None
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO user_feedback "
                    "(user_id, username, category, title, description, repo_key, status, source, "
                    "issue_id, issue_url, issue_number, is_deleted) "
                    "VALUES (0,'u','bug','t','d','','open','user',NULL,"
                    "'https://gitcode.com/o/r/issues/42','','0')")
                fid = c.lastrowid
                db.commit()
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="closed") as m, \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                assert sync_external_feedback_statuses() >= 1
            repo_key = m.call_args[0][0]
            number = m.call_args[0][1]
            assert repo_key == "gitcode:o/r"
            assert number == "42"
            with db_lock:
                st = db.execute("SELECT status FROM user_feedback WHERE id=?",
                                (fid,)).fetchone()[0]
            assert st == FEEDBACK_STATUS_CLOSED
        finally:
            _cleanup_feedback(fid)

    def test_cursor_rotation_covers_all_rows(self):
        fids = [_insert_feedback(status="open", issue_url=f"https://gitcode.com/o/r/issues/{n}")
                for n in (61, 62, 63)]
        try:
            states = {fid: "open" for fid in fids}

            def fake_state(repo_key, number, token):
                return "closed"

            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   side_effect=fake_state), \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                total = 0
                for _ in range(len(fids) + 2):
                    total += sync_external_feedback_statuses(limit=1)
                assert total == len(fids)
            with db_lock:
                st = {r[0]: r[1] for r in db.execute(
                    "SELECT id, status FROM user_feedback WHERE id IN (?,?,?)",
                    fids).fetchall()}
            assert all(v == FEEDBACK_STATUS_CLOSED for v in st.values())
        finally:
            _cleanup_feedback(*fids)

    def test_cursor_advances_across_pages(self):
        fid_a = _insert_feedback(status="open", issue_url="https://gitcode.com/o/r/issues/71")
        fid_b = _insert_feedback(status="open", issue_url="https://gitcode.com/o/r/issues/72")
        try:
            with mock.patch.object(fstat, "_fetch_external_issue_state",
                                   return_value="open"), \
                 mock.patch.object(fstat, "_repo_bot_token", return_value="B"):
                sync_external_feedback_statuses(limit=1)
                first_page_cursor = fstat._external_sync_cursor
                sync_external_feedback_statuses(limit=1)
            assert first_page_cursor == fid_a
            assert fstat._external_sync_cursor == fid_b
        finally:
            _cleanup_feedback(fid_a, fid_b)
