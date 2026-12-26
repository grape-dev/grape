import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import src.api.feedback_issue_converter as conv
from src.kernel.session_manager import db, db_lock

REDACTION_ROW = {
    "id": 77,
    "repo_key": "gitcode:o/r",
    "task_id": "",
    "agent_type": "coding",
    "skill_name": "",
    "skill_scope": "official",
    "title": "摘要 alice@example.com ghp_AbCdEf1234567890",
    "description": "原话 tel 13800138000 /root/deploy/.env Bearer abcdef1234567890",
    "app_id": "grape-kit",
    "origin": "manual_form",
    "source": "user",
    "username": "u",
    "fail_summary": "FAIL_SUMMARY_SHOULD_NOT_APPEAR",
    "event_seq": None,
    "issue_id": None,
    "issue_number": "",
    "feedback_kind": "cli",
}


def _insert(app_id="grape-kit", origin="manual_form", source="agent",
            title="声音标题", description="用户原话", repo_key="gitcode:o/r",
            skill_name="grape-cli", skill_scope="official", feedback_kind="cli",
            created_at=None, issue_url="", issue_number="", is_deleted=0,
            task_id=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "task_id, skill_id, skill_name, skill_scope, issue_url, issue_number, "
            "converted_at, is_deleted, agent_type, fail_summary, event_seq, feedback_kind, "
            "app_id, origin, created_at) "
            "VALUES (?,?,?,?,?,?,'open',?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,?)",
            (0, "", "bug", title, description, repo_key, source,
             task_id or f"t-{uuid.uuid4().hex[:8]}", 0, skill_name, skill_scope,
             issue_url, issue_number, is_deleted, "coding", "", None, feedback_kind,
             app_id, origin,
             created_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
        db.commit()
        return c.lastrowid


def _cleanup(*fids):
    with db_lock:
        for f in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (f,))
        db.execute("DELETE FROM grape_t_feedback_issue_quota WHERE quota_key LIKE 'gitcode:o/r%'")
        db.commit()


class TestVoiceConverterRouting:
    def test_voice_agent_official_cli_routes_to_repo_key_not_skills(self):
        fid = _insert(source="agent", app_id="grape-cli", origin="conversation",
                      skill_scope="official", feedback_kind="cli",
                      skill_name="grape-cli", repo_key="gitcode:o/r",
                      title="CLI 声音", description="原话内容")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 9, "url": "https://gitcode.com/o/r/issues/9"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="REPO_BOT") as t, \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")) as rt, \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_official_skills_target",
                                   return_value=("gitcode", "grape-dev", "grape-skills", "GB")) as off:
                conv.convert_pending_feedback(limit=100)
            assert m.call_count == 1
            assert m.call_args[0][:4] == ("gitcode", "o", "r", "REPO_BOT")
            assert m.call_args.kwargs == {}
            assert not off.called
            body = m.call_args[0][5]
            assert "grape-cli" in body
            assert "conversation" in body
            assert "CLI 声音" in body
            assert "原话内容" in body
            assert "scene_id" not in body
            assert "FAIL_SUMMARY_SHOULD_NOT_APPEAR" not in body
            with db_lock:
                row = db.execute(
                    "SELECT issue_url, issue_number FROM user_feedback WHERE id=?",
                    (fid,)).fetchone()
            assert row[0] == "https://gitcode.com/o/r/issues/9"
            assert str(row[1]) == "9"
        finally:
            _cleanup(fid)

    def test_voice_platform_kind_agent_routes_to_repo_key(self):
        fid = _insert(source="agent", app_id="grape-dsh", origin="conversation",
                      skill_scope="repo", feedback_kind="platform",
                      skill_name="repo-sk", repo_key="gitcode:o/r",
                      title="DSH 声音", description="原话")
        try:
            with mock.patch.object(conv, "_create_provider_issue",
                                   return_value={"number": 10, "url": "u10"}) as m, \
                 mock.patch.object(conv, "_repo_bot_token", return_value="REPO_BOT"), \
                 mock.patch.object(conv, "_repo_target",
                                   return_value=("gitcode", "o", "r")), \
                 mock.patch.object(conv, "_find_existing_open_issue", return_value=None), \
                 mock.patch.object(conv, "_official_skills_target") as off:
                conv.convert_pending_feedback(limit=100)
            assert m.call_count == 1
            assert not off.called
            assert m.call_args[0][:3] == ("gitcode", "o", "r")
        finally:
            _cleanup(fid)

    def test_voice_body_redacts_title_and_description(self):
        body = conv._build_issue_body(REDACTION_ROW)
        for secret in ("alice@example.com", "ghp_AbCdEf1234567890",
                       "13800138000", "/root/deploy", "abcdef1234567890"):
            assert secret not in body, secret
        assert "app_id" in body and "grape-kit" in body
        assert "origin" in body and "manual_form" in body
        assert "摘要" in body and "原话" in body
        assert "FAIL_SUMMARY_SHOULD_NOT_APPEAR" not in body
        assert "scene_id" not in body

    def test_deleted_row_cannot_be_claimed(self):
        fid = _insert(source="user", app_id="grape-kit", origin="manual_form",
                      is_deleted=1)
        try:
            assert conv._claim(fid) is False
        finally:
            _cleanup(fid)

    def test_convert_pending_runs_voice_ttl_cleanup(self):
        with mock.patch.object(conv, "cleanup_expired_voice_data") as cleanup, \
             mock.patch.object(conv, "_fetch_pending", return_value=[]):
            conv.convert_pending_feedback(limit=1)
        assert cleanup.call_count == 1


class TestVoiceTtlCleanup:
    def test_cleanup_only_purges_expired_voice_feedback_and_voice_table(self):
        old = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
        fresh = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        old_voice = _insert(app_id="grape-kit", origin="manual_form",
                            source="user", title="旧声音", created_at=old,
                            issue_url="u-old", issue_number="1")
        fresh_voice = _insert(app_id="grape-kit", origin="client_telemetry",
                              source="user", title="新声音", created_at=fresh)
        old_agent = _insert(app_id="", origin="", source="agent",
                            title="旧 Agent", created_at=old,
                            feedback_kind="")
        old_normal = _insert(app_id="", origin="", source="user",
                             title="旧普通", created_at=old)
        from src.domains.insight.track import store as track_store
        from src.domains.insight.migrations import track_obs_tables as tm
        tm.ensure_track_voice_tables()
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=31)).timestamp() * 1000)
        fresh_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        vid_old = f"voice-ttl-old-{uuid.uuid4().hex[:6]}"
        vid_new = f"voice-ttl-new-{uuid.uuid4().hex[:6]}"
        with db_lock:
            c = db.cursor()
            for vid, ts in ((vid_old, old_ms), (vid_new, fresh_ms)):
                c.execute(
                    f"INSERT OR REPLACE INTO {track_store.ddl.TABLE_VOICE} "
                    "(id, app_id, kind, text, install_id, repo_ref, folded, client_ts, received_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (vid, "grape-kit", "wish", "voice", "", "", 0, ts, ts))
            db.commit()
        try:
            with mock.patch.object(conv, "_create_provider_issue") as m:
                conv.cleanup_expired_voice_data()
            assert not m.called
            with db_lock:
                ids = {r[0] for r in db.execute(
                    "SELECT id FROM user_feedback WHERE id IN (?,?,?,?)",
                    (old_voice, fresh_voice, old_agent, old_normal)).fetchall()}
                voices = {r[0] for r in db.execute(
                    f"SELECT id FROM {track_store.ddl.TABLE_VOICE} WHERE id IN (?,?)",
                    (vid_old, vid_new)).fetchall()}
            assert old_voice not in ids
            assert {fresh_voice, old_agent, old_normal} <= ids
            assert vid_old not in voices and vid_new in voices
        finally:
            _cleanup(old_voice, fresh_voice, old_agent, old_normal)
            with db_lock:
                db.execute(
                    f"DELETE FROM {track_store.ddl.TABLE_VOICE} WHERE id IN (?,?)",
                    (vid_old, vid_new))
                db.commit()

    def test_store_cleanup_uses_30_day_voice_ttl_independently(self):
        from src.domains.insight.track import store as track_store
        from src.domains.insight.migrations import track_obs_tables as tm
        tm.ensure_track_voice_tables()
        old_ms = int((datetime.now(timezone.utc) - timedelta(days=31)).timestamp() * 1000)
        vid = f"voice-store-ttl-{uuid.uuid4().hex[:6]}"
        event_id = f"evt-store-ttl-{uuid.uuid4().hex[:6]}"
        day = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%d")
        with db_lock:
            c = db.cursor()
            c.execute(
                f"INSERT OR REPLACE INTO {track_store.ddl.TABLE_VOICE} "
                "(id, app_id, kind, text, install_id, repo_ref, folded, client_ts, received_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (vid, "grape-kit", "wish", "voice", "", "", 0, old_ms, old_ms))
            c.execute(
                f"INSERT OR REPLACE INTO {track_store.ddl.TABLE_EVENT} "
                "(id, event_id, day, name, type, app_id, client_ts, server_ts) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (event_id, event_id, day, "grape.panel.live", "pageview",
                 "grape-kit", old_ms, day))
            db.commit()
        try:
            track_store.cleanup()
            with db_lock:
                v = db.execute(
                    f"SELECT COUNT(*) FROM {track_store.ddl.TABLE_VOICE} WHERE id=?",
                    (vid,)).fetchone()[0]
                e = db.execute(
                    f"SELECT COUNT(*) FROM {track_store.ddl.TABLE_EVENT} WHERE id=?",
                    (event_id,)).fetchone()[0]
            assert v == 0
            assert e == 1
        finally:
            with db_lock:
                db.execute(f"DELETE FROM {track_store.ddl.TABLE_VOICE} WHERE id=?", (vid,))
                db.execute(f"DELETE FROM {track_store.ddl.TABLE_EVENT} WHERE id=?", (event_id,))
                db.commit()