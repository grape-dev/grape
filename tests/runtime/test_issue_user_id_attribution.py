import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

REPO = "gitcode:owner/uid-attribution-test"
MAPPED = "mapped_creator"
UNMAPPED = "unmapped_user_xyz"


def _db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _cleanup():
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM unified_user_mapping WHERE gitcode_user IN (?, ?)", (MAPPED, UNMAPPED))
        db.commit()


def setup_function():
    _cleanup()
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO unified_user_mapping (user_id, gitcode_user, gitcode_nickname, updated_at) "
            "VALUES (771, ?, 'Mapped Creator', datetime('now'))", (MAPPED,))
        db.commit()


def teardown_function():
    _cleanup()


def _issue_user_id(repo_key, num):
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT user_id FROM issue WHERE repo_key=? AND issue_number=?",
                        (repo_key, num)).fetchone()
    return row[0] if row else None


class TestEnsureRowMinimalCard:
    @pytest.mark.skip(reason="DB session_manager 双实例写读分库（test infra，见 issues_center 拆分记录）")
    def test_mapped_assignee_gets_real_user_id(self):
        from src.api.session_store import _sync_issue_fields
        _sync_issue_fields(REPO, "#51", {"stage": "vod"}, ensure_row=True, assignee=MAPPED)
        assert _issue_user_id(REPO, 51) == 771

    def test_unmapped_assignee_keeps_zero(self):
        from src.api.session_store import _sync_issue_fields
        _sync_issue_fields(REPO, "#52", {"stage": "vod"}, ensure_row=True, assignee=UNMAPPED)
        assert _issue_user_id(REPO, 52) == 0


class TestEnsureIssueTaskBackfill:
    @pytest.mark.skip(reason="DB session_manager 双实例写读分库（test infra）")
    def test_reuse_backfills_user_id_when_zero_and_mappable(self):
        db, db_lock = _db()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (0, ?, ?, 53, 'legacy zero row', 'active')", (MAPPED, REPO))
            db.commit()
        from src.domains.runtime.issues_center import ensure_issue_task
        tid = ensure_issue_task(REPO, 53, title="legacy zero row", assignee=MAPPED)
        assert tid is not None
        assert _issue_user_id(REPO, 53) == 771

    def test_reuse_does_not_touch_correct_user_id(self):
        db, db_lock = _db()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (771, ?, ?, 54, 'ok row', 'active')", (MAPPED, REPO))
            db.commit()
        from src.domains.runtime.issues_center import ensure_issue_task
        ensure_issue_task(REPO, 54, title="ok row", assignee=MAPPED)
        assert _issue_user_id(REPO, 54) == 771


class TestBackfillScript:
    @pytest.mark.skip(reason="DB session_manager 双实例写读分库（test infra）")
    def test_script_candidates_lists_zero_rows(self):
        from scripts.backfill_issue_user_id import candidates
        db, db_lock = _db()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (0, ?, ?, 61, 'backfill me', 'active')", (MAPPED, REPO))
            db.commit()
        rows = candidates()
        hit = [r for r in rows if r["repo_key"] == REPO and r["issue_number"] == 61]
        assert len(hit) == 1 and hit[0]["mapped_user_id"] == 771
        with db_lock:
            c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                      "VALUES (0, ?, ?, 62, 'no mapping', 'active')", (UNMAPPED, REPO))
            db.commit()
        rows2 = candidates()
        assert not [r for r in rows2 if r["repo_key"] == REPO and r["issue_number"] == 62]
