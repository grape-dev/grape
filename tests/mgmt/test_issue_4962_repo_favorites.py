"""Issue #4962: 项目关注（收藏）持久化、幂等写入与关注优先排序/名称搜索。

覆盖：
- user_repo_favorites 表的存在与幂等 set（重复关注保留原 favorite_at，重复取消不报错）；
- _filter_repos 批量标注 is_favorite/favorite_at 并按关注优先排序；
- q 名称子串过滤（大小写不敏感、trim）；
- 关注/取消关注路由的 repo_key 归一化与幂等返回。
运行：python3 -m pytest tests/mgmt/test_issue_4962_repo_favorites.py -q
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.routes import repos as repos_mod

UID = 4962001


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repo_favorites WHERE user_id=?", (UID,))
        db.commit()


def _repo(name, **extra):
    return {"repo_key": f"gitcode:me/{name}", "full_name": f"me/{name}",
            "owner": "me", "name": name, "description": "", "is_admin": True,
            **extra}


def test_favorites_table_and_idempotent_set():
    _clean()
    first = user_db.set_user_repo_favorite(UID, "gitcode:me/a", True)
    assert first["is_favorite"] is True
    assert first["favorite_at"]

    again = user_db.set_user_repo_favorite(UID, "gitcode:me/a", True)
    assert again["favorite_at"] == first["favorite_at"], "重复关注不得刷新关注时间（位次稳定）"
    assert user_db.get_user_repo_favorites(UID)["gitcode:me/a"] == first["favorite_at"]

    removed = user_db.set_user_repo_favorite(UID, "gitcode:me/a", False)
    assert removed == {"repo_key": "gitcode:me/a", "is_favorite": False, "favorite_at": ""}
    # 重复取消 = 幂等 no-op
    assert user_db.set_user_repo_favorite(UID, "gitcode:me/a", False)["is_favorite"] is False
    assert user_db.get_user_repo_favorites(UID) == {}
    _clean()


def test_filter_repos_annotates_favorite_and_orders_first():
    _clean()
    user_db.set_user_repo_favorite(UID, "gitcode:me/b", True)
    out = repos_mod._filter_repos(UID, [_repo("a"), _repo("b")])
    assert [r["repo_key"] for r in out] == ["gitcode:me/b", "gitcode:me/a"]
    assert out[0]["is_favorite"] is True and out[0]["favorite_at"]
    assert out[1]["is_favorite"] is False and out[1]["favorite_at"] == ""
    _clean()


def test_apply_favorite_order_favorite_at_desc_and_stable_others():
    rows = [
        _repo("plain1"),
        _repo("old", is_favorite=True, favorite_at="2026-01-01 00:00:00"),
        _repo("plain2"),
        _repo("new", is_favorite=True, favorite_at="2026-02-01 00:00:00"),
    ]
    ordered = repos_mod._apply_favorite_order(rows)
    assert [r["name"] for r in ordered] == ["new", "old", "plain1", "plain2"]


def test_filter_by_query_name_substring_case_insensitive_trim():
    rows = [_repo("Alpha"), _repo("beta"), _repo("gamma")]
    assert [r["name"] for r in repos_mod._filter_by_query(rows, " AL ") ] == ["Alpha"]
    assert [r["name"] for r in repos_mod._filter_by_query(rows, "a")] == ["Alpha", "beta", "gamma"]
    assert repos_mod._filter_by_query(rows, "") == rows
    assert repos_mod._filter_by_query(rows, "   ") == rows


def test_favorite_routes_normalize_key_and_are_idempotent():
    _clean()
    user = {"id": UID, "username": "u4962", "auth_type": "jwt", "org_id": 0}
    added = repos_mod.add_repo_favorite(repo_key="me/a", user=user)
    assert added["repo_key"] == "gitcode:me/a" and added["is_favorite"] is True
    added2 = repos_mod.add_repo_favorite(repo_key="gitcode:me/a", user=user)
    assert added2["favorite_at"] == added["favorite_at"]
    removed = repos_mod.remove_repo_favorite(repo_key="gitcode:me/a", user=user)
    assert removed["is_favorite"] is False
    _clean()


def test_favorite_route_rejects_invalid_repo_key():
    import pytest
    from fastapi import HTTPException

    user = {"id": UID, "username": "u4962", "auth_type": "jwt", "org_id": 0}
    with pytest.raises(HTTPException) as exc:
        repos_mod.add_repo_favorite(repo_key="not-a-repo-key", user=user)
    assert exc.value.status_code == 400

def test_account_purge_clears_favorites():
    """账号注销 purge 分支必须同步物理清除关注记录（不得残留）。"""
    from src.domains.mgmt.routes import grape_auth

    _clean()
    user_db.set_user_repo_favorite(UID, "gitcode:me/a", True)
    assert "gitcode:me/a" in user_db.get_user_repo_favorites(UID)

    grape_auth._clear_user_repos_cache(UID, purge=True)

    assert user_db.get_user_repo_favorites(UID) == {}
    _clean()
