"""Issue #6477: 星标写入按精确 repo_key 命中，同名仓跨平台互不影响。

前端点击某一行后，只有该行的 repo_key 进入 /repos/favorite；任何按候选集顺序
或按裸 full_name 匹配的实现都会把同名仓串在一起（本次错位的后端防线）。

运行：python3 -m pytest tests/mgmt/test_issue_6477_favorite_exact_key.py -q
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.user import db as user_db
from src.kernel.session_manager import db, db_lock

UID = 6477001
GITCODE = "gitcode:same-owner/same-repo"
GITHUB = "github:same-owner/same-repo"
USER = {"id": UID, "username": "u6477", "auth_type": "jwt", "org_id": 0}


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_user_repo_favorites WHERE user_id=?", (UID,))
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key IN (?, ?)",
                  (UID, GITCODE, GITHUB))
        db.commit()


def _row(repo_key):
    return {
        "repo_key": repo_key,
        "full_name": "same-owner/same-repo",
        "owner": "same-owner",
        "name": "same-repo",
        "is_admin": True,
    }


def test_favorite_hits_only_the_clicked_platform_key():
    _clean()
    try:
        user_db.mark_user_repo_join(UID, GITCODE, is_join=False, is_admin=True)
        user_db.mark_user_repo_join(UID, GITHUB, is_join=False, is_admin=True)

        added = repos_mod.add_repo_favorite(repo_key=GITHUB, user=USER)

        assert added["repo_key"] == GITHUB
        assert added["is_favorite"] is True
        favorites = user_db.get_user_repo_favorites(UID)
        assert favorites.keys() == {GITHUB}, f"同名仓不得串写: {favorites}"
        assert GITCODE not in favorites
    finally:
        _clean()


def test_filter_repos_marks_only_the_clicked_same_named_row():
    _clean()
    try:
        user_db.mark_user_repo_join(UID, GITCODE, is_join=False, is_admin=True)
        user_db.mark_user_repo_join(UID, GITHUB, is_join=False, is_admin=True)
        user_db.set_user_repo_favorite(UID, GITHUB, True)

        rows = repos_mod._filter_repos(UID, [_row(GITCODE), _row(GITHUB)])
        by_key = {r["repo_key"]: r for r in rows}

        assert by_key[GITHUB]["is_favorite"] is True
        assert by_key[GITCODE]["is_favorite"] is False, "另一个平台的同名仓不得被点亮"
    finally:
        _clean()


def test_unfavorite_removes_only_the_clicked_platform_key():
    _clean()
    try:
        user_db.mark_user_repo_join(UID, GITCODE, is_join=False, is_admin=True)
        user_db.mark_user_repo_join(UID, GITHUB, is_join=False, is_admin=True)
        user_db.set_user_repo_favorite(UID, GITCODE, True)
        user_db.set_user_repo_favorite(UID, GITHUB, True)

        repos_mod.remove_repo_favorite(repo_key=GITHUB, user=USER)

        favorites = user_db.get_user_repo_favorites(UID)
        assert GITCODE in favorites, "取消 github 同名的星标不得清除 gitcode 的星标"
        assert GITHUB not in favorites
    finally:
        _clean()