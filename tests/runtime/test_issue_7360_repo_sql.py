"""Issue #7360 R2：裸 SQL 收编后仓储函数保持 SQL 原文与显式参数。"""

from src.domains.runtime import issues_center_repo as ic_repo
from src.domains.runtime.im import feishu_async_repo as fs_repo


class _Cursor:
    def __init__(self, rows=None, description=None, rowcount=0):
        self.calls = []
        self.description = description
        self._rows = rows or []
        self.rowcount = rowcount
        self.closed = False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        self.closed = True


def test_issues_center_readers_keep_sql_and_params():
    c = _Cursor(rows=[("rk", 7, "conv")])
    assert ic_repo.select_task_issue_info(c, 7) == ("rk", 7, "conv")
    assert "FROM issue WHERE id=?" in c.calls[-1][0]
    assert c.calls[-1][1] == (7,)

    c = _Cursor(rows=[("a",), ("b",)])
    assert ic_repo.select_agent_task_ids(c, "rk", "#8") == ["a", "b"]
    assert "FROM agent_tasks" in c.calls[-1][0]
    assert c.calls[-1][1] == ("rk", "#8")

    c = _Cursor(rows=[("active",)])
    assert ic_repo.select_issue_status(c, "rk", 9) == ("active",)
    assert c.calls[-1][1] == ("rk", 9)

    c = _Cursor(rows=[("stage", "status")])
    assert ic_repo.select_issue_stage_status_by_id(c, 11) == ("stage", "status")
    assert "SELECT stage, status FROM issue WHERE id=?" in c.calls[-1][0]

    c = _Cursor(rows=[("title",)])
    assert ic_repo.select_latest_event_title(c, "rk", "#3") == ("title",)
    assert "event_type" not in c.calls[-1][0].split("title!=''")[0]

    c = _Cursor(rows=[("{}",)])
    assert ic_repo.select_issue_opened_payload(c, "rk", "#3") == ("{}",)
    assert "event_type='issue_opened'" in c.calls[-1][0]


def test_issues_center_external_sync_sql_shape():
    c = _Cursor()
    ic_repo.insert_external_sync_row(
        c, "sync_tbl", row_id="id1", repo_key="rk", owner="o", repo="r",
        provider="p", preassigned_number=5, issue_number="", title="t", body="b",
        assignee="a", creator="c", scene_id="s", scene_name="sn",
        trigger_pipeline=True, created_at="c1", updated_at="u1")
    sql, params = c.calls[-1]
    assert "INSERT INTO sync_tbl" in sql
    assert "status, attempts, next_retry_at, last_error, created_at, updated_at" in sql
    assert params[:7] == ("id1", "rk", "o", "r", "p", 5, "")
    assert params[-2:] == ("c1", "u1")

    c = _Cursor(rows=[("id", 1)], description=[("id",), ("n",)], rowcount=1)
    cols, rows = ic_repo.select_claimable_external_sync_rows(c, "sync_tbl", 100.0, 10)
    assert cols == ["id", "n"] and rows == [("id", 1)]
    assert "WHERE status IN ('pending','failed') AND next_retry_at<=?" in c.calls[-1][0]
    assert c.calls[-1][1] == (100.0, 10)

    c = _Cursor(rowcount=1)
    assert ic_repo.mark_external_sync_syncing(c, "sync_tbl", "u", "id1") == 1
    assert "status='syncing'" in c.calls[-1][0]

    ic_repo.mark_external_sync_failed(c, "sync_tbl", 2, 9.0, "err", "u", "id1")
    assert "next_retry_at=?, last_error=?" in c.calls[-1][0]
    assert c.calls[-1][1] == (2, 9.0, "err", "u", "id1")

    ic_repo.mark_external_sync_synced(c, "sync_tbl", "12", "u", "id1")
    assert "attempts=attempts+1, last_error=''" in c.calls[-1][0]

    c = _Cursor(rowcount=3)
    assert ic_repo.reset_failed_external_sync(c, "sync_tbl", "u") == 3
    assert "SET status='pending', next_retry_at=0" in c.calls[-1][0]

    c = _Cursor(rows=[("synced", 5, 6, 1, 0, "", "c", "u")])
    assert ic_repo.select_external_sync_status(c, "sync_tbl", "rk", "6")[0] == "synced"
    assert "(preassigned_number=? OR issue_number=?)" in c.calls[-1][0]
    assert c.calls[-1][1] == ("rk", "6", "6")


def test_feishu_async_sql_shape():
    c = _Cursor(rowcount=1)
    assert fs_repo.disable_bot(c, "app1") == 1
    assert "SET is_active=0, lease_token=NULL" in c.calls[-1][0]
    assert c.calls[-1][1] == ("app1",)

    c = _Cursor(rows=[("lease",)])
    assert fs_repo.select_lease_token(c, "app1") == ("lease",)
    assert "FROM global_im_bot_config WHERE bot_app_id=?" in c.calls[-1][0]

    c = _Cursor(rows=[("app1", "chat_bot")])
    assert fs_repo.select_active_bot_configs(c) == [("app1", "chat_bot")]
    assert "WHERE is_active=1" in c.calls[-1][0]

    c = _Cursor()
    fs_repo.insert_bot_config(c, "app1", "vod")
    assert "INSERT OR IGNORE INTO global_im_bot_config" in c.calls[-1][0]
    assert c.calls[-1][1] == ("app1", "vod")

    c = _Cursor(rows=[("secret",)])
    assert fs_repo.select_chat_bot_secret(c, "app1") == ("secret",)
    assert "(repo_key='' OR repo_key IS NULL)" in c.calls[-1][0]

    c = _Cursor(rows=[("secret",)])
    assert fs_repo.select_devops_bot_secret(c, "app1") == ("secret",)
    assert "FROM devops_agent_session" in c.calls[-1][0]

    c = _Cursor(rows=[("app1",)])
    assert fs_repo.select_bot_config(c, "app1") == ("app1",)
    assert "SELECT bot_app_id FROM global_im_bot_config" in c.calls[-1][0]


def test_call_sites_delegate_to_repo():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "src/domains/runtime"
    fs_source = (root / "im/feishu_async.py").read_text(encoding="utf-8")
    assert ".execute(" not in fs_source.replace("_fs_repo.", "")
    ic_source = (root / "issues_center.py").read_text(encoding="utf-8")
    assert "_issue_repo." in ic_source
    assert "INSERT INTO {_ISSUE_EXTERNAL_SYNC_TABLE}" not in ic_source