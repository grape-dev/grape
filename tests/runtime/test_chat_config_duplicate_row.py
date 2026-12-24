import pytest
import os
import sys

from src.kernel.session_manager import db, db_lock
from src.kernel.session_manager import get_chat_config, set_chat_config, _write_chat_config_row

GA_KEY = "gitcode:shopowner/shop"

@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_agent_session WHERE user_id IN (9001, 9002, 9003)")
        c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id IN ('oc_test_grp','oc_test_grp2') OR im_app_id LIKE 'app_9%'")
        c.execute("DELETE FROM bot_seen_messages WHERE app_id LIKE 'app_9%' OR app_id='other_app'")
        c.execute("DELETE FROM feishu_onboard_task WHERE app_id LIKE 'app_9%' OR app_id='other_app'")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM chat_agent_session WHERE user_id IN (9001, 9002, 9003)")
        c.execute("DELETE FROM repo_im_group_binding WHERE im_chat_id IN ('oc_test_grp','oc_test_grp2') OR im_app_id LIKE 'app_9%'")
        c.execute("DELETE FROM bot_seen_messages WHERE app_id LIKE 'app_9%' OR app_id='other_app'")
        c.execute("DELETE FROM feishu_onboard_task WHERE app_id LIKE 'app_9%' OR app_id='other_app'")
        db.commit()


def _seed_rows(user_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO chat_agent_session (id, user_id, repo_key, skill) "
            "VALUES ('sess-cfg-%d-a', %d, '', '')" % (user_id, user_id))
        c.execute(
            "INSERT INTO chat_agent_session (id, user_id, repo_key, skill) "
            "VALUES ('sess-cfg-%d-b', %d, '', 'cfg_skill_%d')" % (user_id, user_id, user_id))
        db.commit()


def _seed_group_binding(im_app_id, repo_key="gitcode:owner/repo", im_chat_id="oc_test_grp"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO repo_im_group_binding (im_chat_id, repo_key, source, bind_by, im_app_id, im_provider) "
            "VALUES (?, ?, 'gitcode', '100', ?, 'feishu')",
            (im_chat_id, repo_key, im_app_id))
        db.commit()


class TestGetChatConfigDuplicateRow:
    def test_ut01_picks_configured_row(self):
        _seed_rows(9001)
        cfg = get_chat_config(9001)
        assert cfg["skill"] == "cfg_skill_9001", f"应命中已配置行, got {cfg['skill']!r}"

    def test_ut02_empty_only(self):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO chat_agent_session (id, user_id, repo_key, skill) "
                "VALUES ('sess-cfg-9002-a', 9002, '', '')")
            db.commit()
        cfg = get_chat_config(9002)
        assert cfg["skill"] == ""

    def test_ut03_set_clears_configured_row(self):
        _seed_rows(9003)
        set_chat_config(9003, skill="")
        with db_lock:
            rows = db.cursor().execute(
                "SELECT id, skill FROM chat_agent_session "
                "WHERE user_id=9003 AND repo_key='' ORDER BY id").fetchall()
        assert len(rows) == 1, f"应只剩写路径一行, got {rows}"
        assert rows[0][1] == "", f"skill 应被清空, got {rows[0][1]!r}"


class TestWriteRowDedup:
    def test_ut05_write_cleans_duplicates(self):
        _seed_rows(9001)
        _write_chat_config_row(9001, skill="cfg_x")
        with db_lock:
            rows = db.cursor().execute(
                "SELECT id, skill FROM chat_agent_session WHERE user_id=9001 AND repo_key=''").fetchall()
        assert len(rows) == 1, f"应只剩一条, got {rows}"
        assert rows[0][1] == "cfg_x"


class TestDedupMigration:
    def test_ut06_migration_idempotent(self):
        from src.api.db_setup import _cleanup_dup_chat_config_rows
        _seed_rows(9001)
        _cleanup_dup_chat_config_rows()
        _cleanup_dup_chat_config_rows()
        with db_lock:
            rows = db.cursor().execute(
                "SELECT id FROM chat_agent_session WHERE user_id=9001 AND repo_key=''").fetchall()
        assert len(rows) == 1, f"迁移后应只剩一条, got {rows}"

    def test_ut06b_single_row_unchanged(self):
        from src.api.db_setup import _cleanup_dup_chat_config_rows
        _write_chat_config_row(9002, skill="cfg_9002")
        _cleanup_dup_chat_config_rows()
        with db_lock:
            rows = db.cursor().execute(
                "SELECT id, skill FROM chat_agent_session WHERE user_id=9002 AND repo_key=''").fetchall()
        assert len(rows) == 1
        assert rows[0][1] == "cfg_9002"


class TestUnbindCleansGroupBinding:
    def test_ut08_unbind_removes_group_binding(self):
        from src.domains.runtime.routes.chat import _purge_chat_im_binding
        _seed_group_binding("app_9001")
        _seed_group_binding("app_9001", repo_key="gitcode:owner/other", im_chat_id="oc_test_grp2")
        _purge_chat_im_binding(9001, "gitcode:owner", "app_9001")
        with db_lock:
            rows = db.cursor().execute(
                "SELECT im_chat_id, repo_key, im_app_id FROM repo_im_group_binding WHERE im_app_id='app_9001'").fetchall()
        assert rows == [], f"解绑后该 bot 群绑定应全清, got {rows}"

    def test_ut08b_other_bot_binding_kept(self):
        from src.domains.runtime.routes.chat import _purge_chat_im_binding
        _seed_group_binding("app_9001")
        _seed_group_binding("other_app")
        _purge_chat_im_binding(9001, "gitcode:owner", "app_9001")
        with db_lock:
            rows = db.cursor().execute(
                "SELECT im_app_id FROM repo_im_group_binding WHERE im_app_id='other_app'").fetchall()
        assert len(rows) == 1, "不应误删其他 bot 的群绑定"

    def test_ut08c_unbind_clears_seen_messages(self):
        from src.domains.runtime.routes.chat import _purge_chat_im_binding
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO bot_seen_messages (app_id, message_id, seen_at) VALUES ('app_9001','m1',100)")
            c.execute("INSERT INTO bot_seen_messages (app_id, message_id, seen_at) VALUES ('app_9001','m2',200)")
            c.execute("INSERT INTO bot_seen_messages (app_id, message_id, seen_at) VALUES ('other_app','m3',300)")
            db.commit()
        _purge_chat_im_binding(9001, "gitcode:owner", "app_9001")
        with db_lock:
            n_app = db.cursor().execute("SELECT COUNT(*) FROM bot_seen_messages WHERE app_id='app_9001'").fetchone()[0]
            n_other = db.cursor().execute("SELECT COUNT(*) FROM bot_seen_messages WHERE app_id='other_app'").fetchone()[0]
        assert n_app == 0, f"解绑应清空该 app 的 seen_messages, got {n_app}"
        assert n_other == 1, "不应误删其他 app 的 seen_messages"

    def test_ut08d_unbind_clears_onboard_task(self):
        from src.domains.runtime.routes.chat import _purge_chat_im_binding
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO feishu_onboard_task (task_id, bot_type, repo_key, user_id, status, app_id) "
                      "VALUES ('t1','chat_bot','',9001,'connected','app_9001')")
            c.execute("INSERT INTO feishu_onboard_task (task_id, bot_type, repo_key, user_id, status, app_id) "
                      "VALUES ('t2','chat_bot','',9001,'connected','other_app')")
            db.commit()
        _purge_chat_im_binding(9001, "gitcode:owner", "app_9001")
        with db_lock:
            n_app = db.cursor().execute("SELECT COUNT(*) FROM feishu_onboard_task WHERE app_id='app_9001'").fetchone()[0]
            n_other = db.cursor().execute("SELECT COUNT(*) FROM feishu_onboard_task WHERE app_id='other_app'").fetchone()[0]
        assert n_app == 0, f"解绑应清空该 app 的 onboarding task, got {n_app}"
        assert n_other == 1, "不应误删其他 app 的 onboarding task"
