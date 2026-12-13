"""Issue #6702 单元测试：knowledge_sync_loop 死链行持久标记与收敛。

覆盖：
- 文件缺失 → obs_key 置哨兵 → 下一轮扫描排除 → remaining 归零
- 第二轮 pass（等价重启：无进程内状态）不重放日志、不重复处理
- 哨兵 obs_key 在 _query_knowledge_obs / read_entry_content 回退本地文件语义
"""
import os
import shutil
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.config import WORKSPACE_DIR
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt import knowledge as kn

TEST_REPO = "gitcode:test-org6702/test-repo"


class FakeStorage:
    def __init__(self):
        self.saved = {}

    def save_bytes(self, key, data):
        self.saved[key] = data


@pytest.fixture
def dead_link_env(monkeypatch):
    """两条 obs_key 为空的行：一条文件存在、一条文件缺失（死链）。"""
    monkeypatch.setattr(kn, "_sync_baseline_files", lambda: None)
    from src.kernel.repo_key import workspace_repo_dir

    repo_dir = workspace_repo_dir(TEST_REPO)
    live_rel = os.path.relpath(os.path.join(repo_dir, "project-info", "knowledge.md"),
                               WORKSPACE_DIR).replace(os.sep, "/")
    os.makedirs(os.path.dirname(os.path.join(WORKSPACE_DIR, live_rel)), exist_ok=True)
    with open(os.path.join(WORKSPACE_DIR, live_rel), "w", encoding="utf-8") as f:
        f.write("# live knowledge")

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_shared_knowledge WHERE repo_key=?", (TEST_REPO,))
        c.execute(
            "INSERT INTO agent_shared_knowledge "
            "(scope, repo_key, file_path, obs_key, status, source) "
            "VALUES ('project', ?, ?, '', 'accepted', 'agent')",
            (TEST_REPO, live_rel))
        live_id = c.lastrowid
        c.execute(
            "INSERT INTO agent_shared_knowledge "
            "(scope, repo_key, file_path, obs_key, status, source) "
            "VALUES ('project', ?, 'does/not/exist.md', '', 'accepted', 'agent')",
            (TEST_REPO,))
        dead_id = c.lastrowid
        db.commit()

    yield {"live_id": live_id, "dead_id": dead_id, "live_rel": live_rel}

    with db_lock:
        db.cursor().execute("DELETE FROM agent_shared_knowledge WHERE repo_key=?", (TEST_REPO,))
        db.commit()
    shutil.rmtree(repo_dir, ignore_errors=True)


def _obs_key(rid):
    with db_lock:
        return db.cursor().execute(
            "SELECT obs_key FROM agent_shared_knowledge WHERE id=?", (rid,)).fetchone()[0]


def _remaining(repo_key):
    with db_lock:
        return db.cursor().execute(
            "SELECT COUNT(*) FROM agent_shared_knowledge "
            "WHERE repo_key=? AND (obs_key='' OR obs_key IS NULL)",
            (repo_key,)).fetchone()[0]


def test_missing_row_marked_and_excluded(dead_link_env, caplog):
    ids = dead_link_env
    storage = FakeStorage()
    with caplog.at_level("WARNING"):
        kn._knowledge_sync_pass(storage)

    assert _obs_key(ids["dead_id"]) == kn.OBS_KEY_NOT_FOUND
    assert _obs_key(ids["live_id"]).startswith("knowledge/")
    assert _remaining(TEST_REPO) == 0

    msgs = [r.getMessage() for r in caplog.records]
    assert any(f"sync skip id={ids['dead_id']}" in m and "file not found" in m for m in msgs)
    assert not any(r.levelname == "ERROR" for r in caplog.records)


def test_second_pass_no_replay(dead_link_env, caplog):
    ids = dead_link_env
    storage = FakeStorage()
    kn._knowledge_sync_pass(storage)
    saved_after_first = dict(storage.saved)
    dead_key_after_first = _obs_key(ids["dead_id"])

    caplog.clear()
    with caplog.at_level("WARNING"):
        kn._knowledge_sync_pass(storage)

    assert not any(f"sync skip id={ids['dead_id']}" in r.getMessage() for r in caplog.records)
    assert storage.saved == saved_after_first
    assert _obs_key(ids["dead_id"]) == dead_key_after_first
    assert _remaining(TEST_REPO) == 0


def test_not_found_key_reads_fall_back_to_local(dead_link_env):
    ids = dead_link_env
    kn._knowledge_sync_pass(FakeStorage())

    assert kn._query_knowledge_obs(TEST_REPO, "project", "", 0) == ("", "")

    content = kn.read_entry_content(TEST_REPO, kn.OBS_KEY_NOT_FOUND,
                                    dead_link_env["live_rel"], "")
    assert content == "# live knowledge"


def test_read_entry_content_with_not_found_key_and_missing_file():
    assert kn.read_entry_content(TEST_REPO, kn.OBS_KEY_NOT_FOUND, "no/such/file.md", "") == ""
