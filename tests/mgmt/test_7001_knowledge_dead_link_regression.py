"""Issue #7001 回归用例：knowledge_sync_loop 死链行收敛（复用 #6702 哨兵实现）。

覆盖：
- 500 条全死链单 pass 扫完退出：不重复重选、不空转（每行仅一次 WARNING）
- 落哨兵后 remaining 归零，pass 末汇总含 dead_link 计数
- 第二个 pass 无重放（ERROR=0 等价语义：无 skip 日志、无 ERROR）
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

TEST_REPO = "gitcode:test-org7001/test-repo"
ROW_COUNT = 500


class FakeStorage:
    def __init__(self):
        self.saved = {}

    def save_bytes(self, key, data):
        self.saved[key] = data


@pytest.fixture
def dead_link_batch_env(monkeypatch):
    """500 条 obs_key 为空、文件全部缺失的行，仓库根已物化。"""
    monkeypatch.setattr(kn, "_sync_baseline_files", lambda: None)
    from src.kernel.repo_key import workspace_repo_dir

    repo_dir = workspace_repo_dir(TEST_REPO)
    os.makedirs(repo_dir, exist_ok=True)

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_shared_knowledge WHERE repo_key=?", (TEST_REPO,))
        ids = []
        for i in range(ROW_COUNT):
            c.execute(
                "INSERT INTO agent_shared_knowledge "
                "(scope, repo_key, file_path, obs_key, status, source) "
                "VALUES ('project', ?, ?, '', 'accepted', 'agent')",
                (TEST_REPO, f"docs/incidents/dead-{i:04d}.md"))
            ids.append(c.lastrowid)
        db.commit()

    yield {"ids": ids}

    with db_lock:
        db.cursor().execute("DELETE FROM agent_shared_knowledge WHERE repo_key=?", (TEST_REPO,))
        db.commit()
    shutil.rmtree(repo_dir, ignore_errors=True)


def _remaining(repo_key):
    with db_lock:
        return db.cursor().execute(
            "SELECT COUNT(*) FROM agent_shared_knowledge "
            "WHERE repo_key=? AND (obs_key='' OR obs_key IS NULL)",
            (repo_key,)).fetchone()[0]


def _sentinel_count(repo_key):
    with db_lock:
        return db.cursor().execute(
            "SELECT COUNT(*) FROM agent_shared_knowledge "
            "WHERE repo_key=? AND obs_key=?",
            (repo_key, kn.OBS_KEY_NOT_FOUND)).fetchone()[0]


def test_500_dead_links_single_pass_exits(dead_link_batch_env, caplog):
    env = dead_link_batch_env
    storage = FakeStorage()
    with caplog.at_level("INFO"):
        kn._knowledge_sync_pass(storage)

    assert _sentinel_count(TEST_REPO) == ROW_COUNT
    assert _remaining(TEST_REPO) == 0
    assert storage.saved == {}

    skip_msgs = [r.getMessage() for r in caplog.records
                 if "sync skip id=" in r.getMessage() and "file not found" in r.getMessage()]
    assert len(skip_msgs) == ROW_COUNT
    warned_ids = {int(m.split("id=")[1].split(":")[0]) for m in skip_msgs}
    assert warned_ids == set(env["ids"])
    assert not any(r.levelname == "ERROR" for r in caplog.records)

    summary = [r.getMessage() for r in caplog.records if "sync pass done" in r.getMessage()]
    assert summary and f"dead_link={ROW_COUNT}" in summary[-1]


def test_500_dead_links_second_pass_no_replay(dead_link_batch_env, caplog):
    dead_link_batch_env
    storage = FakeStorage()
    kn._knowledge_sync_pass(storage)
    saved_after_first = dict(storage.saved)

    caplog.clear()
    with caplog.at_level("WARNING"):
        kn._knowledge_sync_pass(storage)

    assert not any("sync skip id=" in r.getMessage() for r in caplog.records)
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    assert storage.saved == saved_after_first
    assert _remaining(TEST_REPO) == 0
