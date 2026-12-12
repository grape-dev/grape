"""Issue #6577 场景市场改版：迁移 / 赞踩 / 实践可见性 / 留言 / 仓库口径。

覆盖验收 A7、A9、A10、A12 的服务端行为；前端渲染由棘轮与构建守卫覆盖。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi import HTTPException

from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.migrations import scene_market_detail_v2 as mig
from src.domains.mgmt.routes import scenes as scenes_mod


def _scene_id(scope: str, name: str) -> int:
    with user_db.db_lock:
        c = user_db._mg_db.cursor()
        c.execute(
            "INSERT INTO scene_market (name, display_name, scope, repo_key, is_active, "
            "like_count, dislike_count) VALUES (?,?,?,?,1,0,0)",
            (name, name, scope, ""),
        )
        sid = c.lastrowid
        user_db._mg_db.commit()
    return sid


def _cleanup(sid: int) -> None:
    with user_db.db_lock:
        c = user_db._mg_db.cursor()
        c.execute("DELETE FROM scene_likes WHERE scene_id=?", (sid,))
        c.execute("DELETE FROM grape_t_scene_practice WHERE scene_id=?", (sid,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE market_scene_id=?", (sid,))
        c.execute("DELETE FROM scene_market WHERE id=?", (sid,))
        user_db._mg_db.commit()


def test_reaction_one_vote_mutually_exclusive_and_toggle_off():
    sid = _scene_id("official", "issue6577-reaction")
    try:
        assert user_db.set_scene_reaction(sid, "u-6577", 1) == {"mine": 1, "up": 1, "down": 0}
        assert user_db.set_scene_reaction(sid, "u-6577", -1) == {"mine": -1, "up": 0, "down": 1}
        assert user_db.set_scene_reaction(sid, "u-6577", -1) == {"mine": 0, "up": 0, "down": 0}
        assert user_db.get_scene_reaction(sid, "u-6577") == {"mine": 0, "up": 0, "down": 0}
    finally:
        _cleanup(sid)


def test_practice_pending_visible_only_to_author():
    sid = _scene_id("official", "issue6577-practice")
    try:
        item = user_db.create_scene_practice(
            sid, "author-6577", "tester13", "一次实践", "背景", "做法", "结果")
        assert item["status"] == "pending"
        mine, total = user_db.list_scene_practices(sid, "author-6577")
        assert total == 1 and mine[0]["title"] == "一次实践"
        assert user_db.get_scene_practice_count(sid, "author-6577") == 1
        other, total_other = user_db.list_scene_practices(sid, "other-6577")
        assert total_other == 0 and other == []
        assert user_db.get_scene_practice_count(sid, "other-6577") == 0
    finally:
        _cleanup(sid)


def test_repo_count_and_repos_are_distinct_by_repo_key():
    sid = _scene_id("official", "issue6577-repo-count")
    try:
        with user_db.db_lock:
            c = user_db._mg_db.cursor()
            for i, repo in enumerate(("gitcode:o/r", "gitcode:o/r", "gitcode:o/other")):
                c.execute(
                    "INSERT INTO devops_pipeline_scene "
                    "(scene_id, name, repo_key, market_scene_id, is_active) VALUES (?,?,?,?,1)",
                    (f"scene-{sid}-{i}", f"name-{i}", repo, sid),
                )
            user_db._mg_db.commit()
        assert user_db.get_scene_repo_count(sid) == 2
        assert user_db.batch_scene_repo_count([sid])[sid] == 2
        assert {r["repo_key"] for r in user_db.get_scene_repos(sid)} == {
            "gitcode:o/r", "gitcode:o/other"}
    finally:
        _cleanup(sid)


def test_wish_is_submitted():
    wish = user_db.create_scene_wish(
        "u-6577", "tester13", "数据库迁移巡检场景", "缺少巡检场景", "先检查再执行", "a@b.c")
    try:
        assert wish["id"] and wish["created_at"]
        with user_db.db_lock:
            c = user_db._mg_db.cursor()
            c.execute("SELECT status FROM grape_t_scene_wish WHERE id=?", (wish["id"],))
            assert c.fetchone()[0] == "submitted"
    finally:
        with user_db.db_lock:
            c = user_db._mg_db.cursor()
            c.execute("DELETE FROM grape_t_scene_wish WHERE id=?", (wish["id"],))
            user_db._mg_db.commit()


def test_migration_adds_columns_and_tables_on_stale_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE scene_market (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("CREATE TABLE scene_likes (id INTEGER PRIMARY KEY, user_id TEXT, "
                 "scene_id INTEGER, UNIQUE(user_id, scene_id))")
    mig.migrate_scene_market_detail(conn)
    mig.verify_scene_market_detail(conn)
    scene_cols = {r[1] for r in conn.execute("PRAGMA table_info(scene_market)")}
    like_cols = {r[1] for r in conn.execute("PRAGMA table_info(scene_likes)")}
    assert {mig.INTRO_COLUMN, mig.DISLIKE_COLUMN} <= scene_cols
    assert mig.LIKE_VALUE_COLUMN in like_cols
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {mig.PRACTICE_TABLE, mig.WISH_TABLE} <= tables


def test_reaction_rejects_unknown_value(monkeypatch):
    monkeypatch.setattr(user_db, "get_scene_market_by_id",
                        lambda mid: {"id": mid})
    with pytest.raises(HTTPException) as ei:
        scenes_mod.set_scene_reaction(
            "1", scenes_mod.SceneReactionRequest(value=2), user={"id": "u-6577"})
    assert ei.value.status_code == 400


def test_practice_requires_title_and_how(monkeypatch):
    monkeypatch.setattr(user_db, "get_scene_market_by_id",
                        lambda mid: {"id": mid})
    with pytest.raises(HTTPException) as ei:
        scenes_mod.create_scene_practice(
            "1", scenes_mod.ScenePracticeRequest(title="", how="x"), user={"id": "u-6577"})
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei2:
        scenes_mod.create_scene_practice(
            "1", scenes_mod.ScenePracticeRequest(title="t", how=""), user={"id": "u-6577"})
    assert ei2.value.status_code == 400


def test_legacy_toggle_like_replaces_dislike_and_keeps_counts():
    sid = _scene_id("official", "issue6577-legacy-like")
    try:
        user_db.set_scene_reaction(sid, "u-6577", -1)
        assert user_db.get_scene_reaction(sid, "u-6577") == {"mine": -1, "up": 0, "down": 1}
        liked, like_count = user_db.toggle_scene_like("u-6577", sid)
        assert liked is True and like_count == 1
        assert user_db.get_scene_reaction(sid, "u-6577") == {"mine": 1, "up": 1, "down": 0}
    finally:
        _cleanup(sid)


def test_practices_pagination():
    sid = _scene_id("official", "issue6577-pagination")
    try:
        for i in range(3):
            user_db.create_scene_practice(
                sid, "author-6577", "tester13", f"实践{i}", "", "做法", "")
        first, total = user_db.list_scene_practices(sid, "author-6577", 1, 2)
        assert total == 3 and len(first) == 2
        second, total2 = user_db.list_scene_practices(sid, "author-6577", 2, 2)
        assert total2 == 3 and len(second) == 1
        ids = {p["id"] for p in first} | {p["id"] for p in second}
        assert len(ids) == 3
    finally:
        _cleanup(sid)


def test_wish_rejects_too_long():
    with pytest.raises(HTTPException) as ei:
        scenes_mod.create_scene_wish(
            scenes_mod.SceneWishRequest(scene_name="s", problem="x" * 2001),
            user={"id": "u-6577"})
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "WISH_TOO_LONG"


def test_wish_requires_scene_name_and_problem():
    with pytest.raises(HTTPException) as ei:
        scenes_mod.create_scene_wish(
            scenes_mod.SceneWishRequest(scene_name="", problem="p"),
            user={"id": "u-6577"})
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei2:
        scenes_mod.create_scene_wish(
            scenes_mod.SceneWishRequest(scene_name="s", problem=""),
            user={"id": "u-6577"})
    assert ei2.value.status_code == 400


# ── QA C3（Issue #6577）：三个新写路由补审计断言 ──

def test_wish_create_writes_audit(monkeypatch):
    """create_scene_wish 必须落 scene_wish_create 审计行，contact 不落明文。"""
    audits = []
    from src.domains.mgmt.auth import audit as auth_audit
    monkeypatch.setattr(auth_audit, "log_audit",
                        lambda event, **kw: audits.append((event, kw)))
    monkeypatch.setattr(user_db, "get_scene_market_by_id",
                        lambda mid: {"id": mid})
    monkeypatch.setattr(user_db, "create_scene_wish",
                        lambda *a, **kw: {"id": 1, "created_at": "now"})
    scenes_mod.create_scene_wish(
        scenes_mod.SceneWishRequest(
            scene_name="巡检场景", problem="缺少巡检", contact="secret@email"),
        user={"id": "u-audit"})
    assert audits and audits[0][0] == "scene_wish_create"
    detail = audits[0][1]["detail"]
    assert detail["scene_name"] == "巡检场景"
    assert "contact" not in detail  # contact 不落明文
    assert detail["has_contact"] is True


def test_practice_create_writes_audit(monkeypatch):
    """create_scene_practice 必须落 scene_practice_create 审计行。"""
    audits = []
    from src.domains.mgmt.auth import audit as auth_audit
    monkeypatch.setattr(auth_audit, "log_audit",
                        lambda event, **kw: audits.append((event, kw)))
    monkeypatch.setattr(user_db, "get_scene_market_by_id",
                        lambda mid: {"id": mid})
    monkeypatch.setattr(user_db, "create_scene_practice",
                        lambda *a, **kw: {"id": 1, "status": "pending"})
    scenes_mod.create_scene_practice(
        "1", scenes_mod.ScenePracticeRequest(title="实践", how="做法"),
        user={"id": "u-audit"})
    assert audits and audits[0][0] == "scene_practice_create"
    assert audits[0][1]["detail"]["scene_id"] == 1
    assert audits[0][1]["detail"]["title"] == "实践"


def test_reaction_writes_audit(monkeypatch):
    """set_scene_reaction 必须落 scene_reaction 审计行。"""
    audits = []
    from src.domains.mgmt.auth import audit as auth_audit
    monkeypatch.setattr(auth_audit, "log_audit",
                        lambda event, **kw: audits.append((event, kw)))
    monkeypatch.setattr(user_db, "get_scene_market_by_id",
                        lambda mid: {"id": mid})
    monkeypatch.setattr(user_db, "set_scene_reaction",
                        lambda *a, **kw: {"mine": 1, "up": 1, "down": 0})
    scenes_mod.set_scene_reaction(
        "1", scenes_mod.SceneReactionRequest(value=1),
        user={"id": "u-audit"})
    assert audits and audits[0][0] == "scene_reaction"
    assert audits[0][1]["detail"]["scene_id"] == 1
    assert audits[0][1]["detail"]["value"] == 1
