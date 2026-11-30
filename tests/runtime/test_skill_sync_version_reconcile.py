"""官方技能版本对账（_sync_official_skill_versions）三分支单测。

覆盖 PR #2654 架构守护 B4 要求的 tests/runtime 覆盖：
- 版本历史为空 → 按 SKILL.md 补录（append）；
- 版本未变 + 内容未更新 → 不写（幂等）；
- 版本未变 + 本轮内容更新（synced_names 命中）→ 原地刷新最新行 uploaded_at，
  不追加同版本行；
- 版本变更且新版本未出现过 → 追加一行，历史旧行原样保留（不覆盖/不删除）。

DB 走 monkeypatch 的 owner 域连接（tmp sqlite，真实 grape_t_skill_version DDL），
SKILLS_DIR 指向 tmp_path 的假技能目录，不依赖真实官方技能包。
"""
import sqlite3

import pytest

from src.domains.runtime import schema_ddl as _ddl
from src.domains.runtime.storage import skill_sync as _sync


@pytest.fixture()
def rt_db(tmp_path, monkeypatch):
    """独立 runtime 库：skill + grape_t_skill_version 真实 DDL。"""
    db = sqlite3.connect(str(tmp_path / "rt.db"))
    db.executescript(_ddl._SKILL_DDL)
    db.executescript(_ddl._SKILL_VERSION_DDL)
    db.execute(
        "INSERT INTO skill (id, skill_name, display_name, description, agent_type, "
        "skill_path, scope) VALUES (1, 'demo', 'demo', 'd', 'qa', 'qa/demo', 'official')")
    db.commit()

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "src.kernel.owner_db.db_pair", lambda domain: (db, _Lock()))
    skills_dir = tmp_path / "skills"
    (skills_dir / "qa" / "demo").mkdir(parents=True)
    (skills_dir / "qa" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\nversion: 2.5.0\n---\n# t\n", encoding="utf-8")
    monkeypatch.setattr(_sync, "SKILLS_DIR", str(skills_dir))
    return db


def _data():
    return {"demo": {"name": "demo", "agent_type": "qa", "path": "qa/demo",
                     "description": "d"}}


def _rows(db):
    return db.execute(
        "SELECT version, uploaded_at FROM grape_t_skill_version "
        "WHERE skill_id=1 ORDER BY uploaded_at, id").fetchall()


def test_append_when_history_empty(rt_db):
    assert _sync._sync_official_skill_versions(_data(), set()) == 1
    assert [v for v, _ in _rows(rt_db)] == ["2.5.0"]


def test_no_write_when_version_and_content_unchanged(rt_db):
    _sync._sync_official_skill_versions(_data(), set())
    before = _rows(rt_db)
    assert _sync._sync_official_skill_versions(_data(), set()) == 0
    assert _rows(rt_db) == before


def test_refresh_latest_row_when_content_changed_same_version(rt_db):
    _sync._sync_official_skill_versions(_data(), set())
    before = _rows(rt_db)
    import time as _t
    _t.sleep(1.2)  # uploaded_at 秒级粒度，间隔确保可比较
    assert _sync._sync_official_skill_versions(_data(), {"demo"}) == 1
    rows = _rows(rt_db)
    # 不追加行（UNIQUE(skill_id, version)），仅原地刷新最新行时间戳
    assert len(rows) == len(before) == 1
    assert rows[0][1] > before[0][1]


def test_append_new_version_keeps_history(rt_db):
    _sync._sync_official_skill_versions(_data(), set())
    (rt_db.execute("SELECT 1"))
    # SKILL.md 版本推进到 3.0.0
    md = _sync.SKILLS_DIR + "/qa/demo/SKILL.md"
    with open(md, "w", encoding="utf-8") as f:
        f.write("---\nname: demo\nversion: 3.0.0\n---\n# t\n")
    assert _sync._sync_official_skill_versions(_data(), set()) == 1
    versions = [v for v, _ in _rows(rt_db)]
    # 历史旧行原样保留，新版本追加在后
    # 同秒写入时 uuid7 次序不保证，按集合断言（历史两行都在即通过）
    assert sorted(versions) == ["2.5.0", "3.0.0"]
