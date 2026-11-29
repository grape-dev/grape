"""Issue #4962: 项目关注（收藏）持久化、幂等写入与关注优先排序/名称搜索。

覆盖：
- grape_t_user_repo_favorites 表的存在与幂等 set（重复关注保留原 favorite_at，重复取消不报错）；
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
        c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=?", (UID,))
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
    # 关注写入现在要求仓库在该用户的列表里（user_repos 行）：先种一行，断言保持不变。
    user_db.mark_user_repo_join(UID, "gitcode:me/a", is_join=False, is_admin=True)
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

def test_favorite_table_uses_grape_t_prefix():
    """A6（架构守护 3.0）：mgmt 新表必须 grape_t_ 前缀，不得出现裸名回退。"""
    with db_lock:
        c = db.cursor()
        names = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%user_repo_favorites%'")}
    assert "grape_t_user_repo_favorites" in names, f"缺 grape_t_ 前缀表: {names}"
    assert "user_repo_favorites" not in names, f"存在裸名旧表: {names}"


def test_favorite_routes_write_audit_without_secrets(monkeypatch):
    """C3（架构守护 3.0）：关注/取消关注必须落审计，且 action 已登记白名单（未登记会被静默丢弃）。"""
    import src.domains.mgmt.auth.audit as audit_mod

    for action in ("repos_favorite_add", "repos_favorite_remove"):
        assert action in audit_mod.EVENT_TYPES, f"{action} 未登记进审计白名单 → 写了等于没写"

    _clean()
    # 同上：先种 user_repos 行，满足关注写入的存在性判据（断言不变）。
    user_db.mark_user_repo_join(UID, "gitcode:me/a", is_join=False, is_admin=True)
    audits: list = []
    monkeypatch.setattr(repos_mod, "log_audit", lambda ev, **kw: audits.append((ev, kw)), raising=True)

    user = {"id": UID, "username": "u4962", "auth_type": "jwt", "org_id": 0}
    repos_mod.add_repo_favorite(repo_key="me/a", user=user)
    repos_mod.remove_repo_favorite(repo_key="gitcode:me/a", user=user)

    assert [a[0] for a in audits] == ["repos_favorite_add", "repos_favorite_remove"], f"未按序落审计: {audits}"
    add_detail = audits[0][1].get("detail") or ""
    rm_detail = audits[1][1].get("detail") or ""
    assert "repo=gitcode:me/a" in add_detail and "before_is_favorite=false" in add_detail
    assert "after_is_favorite=true" in add_detail
    assert "before_is_favorite=true" in rm_detail and "after_is_favorite=false" in rm_detail
    for detail in (add_detail, rm_detail):
        low = detail.lower()
        assert "token" not in low and "password" not in low and "secret" not in low, f"审计 detail 含敏感字样: {detail}"
    assert audits[0][1].get("user_id") == UID and audits[0][1].get("operator_id") == UID
    _clean()

def test_favorites_anchor_is_text_not_int():
    """Issue #4962：user_id 必须能存 uuid7 文本。历史上声明 INTEGER 时 MySQL 会把
    '2ec8bad0-…' 强转成 2，关注记录串到 id=2 的另一个用户名下（真实事故）。"""
    from src.domains.mgmt.user import db as _udb
    ddl = _udb._USER_REPO_FAVORITES_DDL
    assert "user_id TEXT NOT NULL" in ddl, ddl
    assert "user_id INTEGER" not in ddl, ddl


def test_uuid_user_favorite_roundtrip():
    """uuid 主键用户（dev 现网账号形态）写入/读取/取消都按文本锚点走。"""
    uuid_uid = "2ec8bad0-8ea1-4f71-9416-e508dc36f97e"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=?", (uuid_uid,))
        db.commit()
    try:
        r = user_db.set_user_repo_favorite(uuid_uid, "gitee:probe/uuid-repo", True)
        assert r["repo_key"] == "gitee:probe/uuid-repo"
        assert user_db.get_user_repo_favorites(uuid_uid) == {"gitee:probe/uuid-repo": r["favorite_at"]}
        # 另一个用户（int id）不得看到 uuid 用户的关注
        assert "gitee:probe/uuid-repo" not in user_db.get_user_repo_favorites(2)
        assert user_db.set_user_repo_favorite(uuid_uid, "gitee:probe/uuid-repo", False)["is_favorite"] is False
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=?", (uuid_uid,))
            db.commit()


def test_foreign_org_is_not_exposed_to_non_member():
    """Issue #4962 联调：仓库被别的账号托管进「用户不是成员」的组织时，

    不能把该 org_id 透给前端（否则前端把它当组织上下文 → 整站 403，表现为
    明明有仓库却打不开工作台）。仅透出本人是成员的组织归属。
    """
    foreign_org = "org-foreign-4962"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", ("gitcode:me/foreign",))
        try:
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                      "webhook_id, org_id, host_status, webhook_url) VALUES (?,?,?,?,?,?,?,?)",
                      ("gitcode:me/foreign", "me", "foreign", "me/foreign", 0, foreign_org, "", ""))
        except Exception as e:  # 测试库缺列时显式跳过，不掩盖逻辑
            import pytest
            pytest.skip(f"managed_repos 写入受限: {e}")
        db.commit()
    try:
        out = repos_mod._filter_repos(UID, [_repo("foreign")])
        assert len(out) == 1
        assert out[0]["org_id"] == "", "非成员组织不得透出 org_id"
        assert out[0]["org_name"] == "", "非成员组织不得透出 org_name"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", ("gitcode:me/foreign",))
            db.commit()
