"""Issue #6780：场景概览用户评论读写与建表。

覆盖验收：发表评论（登录、纯文本、≤1000 字、写审计）、列表分页默认 20 上限 50、
存量库幂等建评论表。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import scenes as scenes_mod
from src.domains.mgmt.scene_market_detail_schema import (
    COMMENT_TABLE,
    ensure_scene_comment_table,
)
from src.domains.mgmt.user import db as user_db


def _scene_id(name: str) -> int:
    with user_db.db_lock:
        c = user_db._mg_db.cursor()
        c.execute(
            "INSERT INTO scene_market (name, display_name, scope, repo_key, is_active, "
            "like_count, dislike_count) VALUES (?,?,?,?,1,0,0)",
            (name, name, "official", ""),
        )
        sid = c.lastrowid
        user_db._mg_db.commit()
    return sid


def _cleanup(sid: int) -> None:
    with user_db.db_lock:
        c = user_db._mg_db.cursor()
        c.execute("DELETE FROM grape_t_scene_comment WHERE scene_id=?", (sid,))
        c.execute("DELETE FROM scene_market WHERE id=?", (sid,))
        user_db._mg_db.commit()


def _force_same_created_at(sid: int, ts: str = "2026-01-01 00:00:00") -> None:
    """把本场景评论的 created_at 压成同一秒，复现秒级时间+随机 id 的排序失效场景。"""
    with user_db.db_lock:
        c = user_db._mg_db.cursor()
        c.execute("UPDATE grape_t_scene_comment SET created_at=? WHERE scene_id=?",
                  (ts, sid))
        user_db._mg_db.commit()


def test_scene_comment_create_and_list_newest_first():
    sid = _scene_id("issue6780-comment")
    try:
        first = user_db.create_scene_comment(sid, "u-6780", "tester", "第一条")
        second = user_db.create_scene_comment(sid, "u-6780", "tester", "第二条")
        assert first["id"] and second["id"]
        comments, total = user_db.list_scene_comments(sid)
        assert total == 2
        assert [c["content"] for c in comments] == ["第二条", "第一条"]
        assert user_db.get_scene_comment_count(sid) == 2
    finally:
        _cleanup(sid)


def test_scene_comment_pagination():
    sid = _scene_id("issue6780-comment-page")
    try:
        for i in range(3):
            user_db.create_scene_comment(sid, "u-6780", "tester", f"评论{i}")
        first, total = user_db.list_scene_comments(sid, 1, 2)
        assert total == 3 and len(first) == 2
        second, total2 = user_db.list_scene_comments(sid, 2, 2)
        assert total2 == 3 and len(second) == 1
    finally:
        _cleanup(sid)


def test_scene_comment_order_stable_within_same_second():
    """同一秒发布的多条评论仍严格按发布先后出列，分页拼接不重复不丢条。"""
    sid = _scene_id("issue6780-comment-same-second")
    try:
        contents = [f"同秒第{i}条" for i in range(5)]
        for text in contents:
            user_db.create_scene_comment(sid, "u-6780", "tester", text)
        _force_same_created_at(sid)
        expected = list(reversed(contents))
        comments, total = user_db.list_scene_comments(sid)
        assert total == 5
        assert [c["content"] for c in comments] == expected
        paged = []
        for page in (1, 2, 3):
            chunk, _ = user_db.list_scene_comments(sid, page, 2)
            paged.extend(c["content"] for c in chunk)
        assert paged == expected
    finally:
        _cleanup(sid)


def test_create_comment_requires_login_and_content(monkeypatch):
    monkeypatch.setattr(user_db, "get_scene_market_by_id", lambda mid: {"id": mid})
    with pytest.raises(HTTPException) as ei:
        scenes_mod.create_scene_comment(
            "1", scenes_mod.SceneCommentRequest(content="  "), user={"id": "u-6780"})
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "SCENE_COMMENT_EMPTY"


def test_create_comment_rejects_too_long(monkeypatch):
    monkeypatch.setattr(user_db, "get_scene_market_by_id", lambda mid: {"id": mid})
    with pytest.raises(HTTPException) as ei:
        scenes_mod.create_scene_comment(
            "1", scenes_mod.SceneCommentRequest(content="字" * 1001),
            user={"id": "u-6780"})
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "SCENE_COMMENT_TOO_LONG"


def test_create_comment_writes_audit_without_content(monkeypatch):
    audits = []
    from src.domains.mgmt.auth import audit as auth_audit
    monkeypatch.setattr(auth_audit, "log_audit",
                        lambda event, **kw: audits.append((event, kw)))
    monkeypatch.setattr(user_db, "get_scene_market_by_id", lambda mid: {"id": mid})
    monkeypatch.setattr(user_db, "create_scene_comment",
                        lambda *a, **kw: {"id": "c-1", "content": "x"})
    scenes_mod.create_scene_comment(
        "7", scenes_mod.SceneCommentRequest(content="一次体验"),
        user={"id": "u-6780", "username": "tester"})
    assert audits and audits[0][0] == "scene_comment_posted"
    detail = audits[0][1]["detail"]
    assert detail == {"scene_id": 7, "comment_id": "c-1", "chars": 4}


def test_list_route_clamps_page_size(monkeypatch):
    captured = {}
    monkeypatch.setattr(user_db, "get_scene_market_by_id", lambda mid: {"id": mid})

    def fake_list(sid, page, page_size):
        captured.update({"page": page, "page_size": page_size})
        return [], 0

    monkeypatch.setattr(user_db, "list_scene_comments", fake_list)
    result = scenes_mod.list_scene_comments(
        "1", page=2, page_size=999, user={"id": "u-6780"})
    assert captured == {"page": 2, "page_size": 50}
    assert result["total"] == 0 and result["page_size"] == 50


def test_comment_table_ddl_is_idempotent():
    conn = sqlite3.connect(":memory:")
    ensure_scene_comment_table(conn.cursor())
    ensure_scene_comment_table(conn.cursor())
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert COMMENT_TABLE in tables


def test_scene_comment_migration_uses_fresh_version():
    """202612140003 早已盖章，修复必须换新号，否则存量库按 version 跳过、seq 永不补。"""
    from src.api import db_setup as ds

    versions = {m.version: m.name for m in ds._MIGRATIONS}
    assert versions.get("202612140004") == "scene-comment-seq-index"
    assert "202612140003" not in versions


def test_migration_backfills_duplicate_legacy_seq():
    """同场景多条无 seq 旧行在唯一索引前按 (created_at, id) 消重编号。"""
    from src.domains.mgmt.migrations import scene_comment_table as mig
    from src.domains.mgmt.scene_market_detail_schema import COMMENT_INDEXES

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_scene_comment ("
        "id TEXT PRIMARY KEY, scene_id INTEGER NOT NULL DEFAULT 0, "
        "user_id TEXT DEFAULT '', user_name TEXT DEFAULT '', "
        "content TEXT NOT NULL DEFAULT '', created_at TEXT DEFAULT '')")
    rows = [("legacy-b", "2", "2026-01-01 00:00:02"),
            ("legacy-a", "1", "2026-01-01 00:00:01"),
            ("legacy-c", "3", "2026-01-01 00:00:03")]
    for cid, content, created_at in rows:
        conn.execute(
            "INSERT INTO grape_t_scene_comment (id, scene_id, content, created_at) "
            "VALUES (?, 1, ?, ?)", (cid, content, created_at))
    mig.create_scene_comment_table(conn)
    mig.create_scene_comment_table(conn)
    seqs = [r[0] for r in conn.execute(
        "SELECT seq FROM grape_t_scene_comment ORDER BY created_at, id")]
    assert seqs == [1, 2, 3]
    mig.verify_scene_comment_table(conn)
    indexes = {r[1]: r for r in conn.execute(
        "PRAGMA index_list(grape_t_scene_comment)")}
    for name, want_unique in COMMENT_INDEXES.items():
        assert name in indexes
        assert int(indexes[name][2]) == (1 if want_unique else 0)


def test_scene_comment_seq_unique_constraint():
    """(scene_id, seq) 唯一约束存在：跨进程撞号必须被库拒绝而不是静默重序。"""
    sid = _scene_id("issue6780-comment-unique")
    try:
        user_db.create_scene_comment(sid, "u-6780", "tester", "第一条")
        with pytest.raises(sqlite3.IntegrityError):
            with user_db.db_lock:
                c = user_db._mg_db.cursor()
                c.execute(
                    "INSERT INTO grape_t_scene_comment "
                    "(id, scene_id, content, seq, created_at) VALUES ('dup', ?, 'x', 1, '')",
                    (sid,))
                user_db._mg_db.commit()
    finally:
        with user_db.db_lock:
            user_db._mg_db.rollback()
        _cleanup(sid)


def test_migration_adds_seq_column_to_legacy_table():
    """早期已建（无 seq）的单行评论由迁移幂等补列，旧行 seq 落默认 0。"""
    from src.domains.mgmt.migrations import scene_comment_table as mig

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_scene_comment ("
        "id TEXT PRIMARY KEY, scene_id INTEGER NOT NULL DEFAULT 0, "
        "user_id TEXT DEFAULT '', user_name TEXT DEFAULT '', "
        "content TEXT NOT NULL DEFAULT '', created_at TEXT DEFAULT '')")
    conn.execute(
        "INSERT INTO grape_t_scene_comment (id, scene_id, content, created_at) "
        "VALUES ('legacy', 1, '旧评论', '2026-01-01 00:00:00')")
    mig.create_scene_comment_table(conn)
    mig.create_scene_comment_table(conn)
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(grape_t_scene_comment)")}
    assert mig.SEQ_COLUMN in cols
    mig.verify_scene_comment_table(conn)
    seq = conn.execute(
        "SELECT seq FROM grape_t_scene_comment WHERE id='legacy'").fetchone()[0]
    assert seq == 0
