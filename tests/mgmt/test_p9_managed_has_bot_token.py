import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import uuid

from src.kernel.session_manager import db, db_lock


def _iso(provider: str) -> str:
    return f"{provider}:p9/{uuid.uuid4().hex[:10]}"


def _seed(provider: str, repo_key: str, *, col_token: str = "", rc_token: str = ""):
    from src.domains.mgmt.user.db import add_managed_repo, mark_user_repo_join, _encrypt_repo_secret
    owner, name = repo_key.split(":", 1)[1].split("/")
    ok = add_managed_repo(repo_key, owner, name, host_user_id=0, webhook_id=0)
    assert ok, f"播种托管行失败: {repo_key}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "CREATE TABLE IF NOT EXISTS grape_t_repo_credentials ("
            "id TEXT, repo_key TEXT, cred_type TEXT, value TEXT, updated_at TEXT)")
        if col_token:
            _col = f"bot_{provider}_token"
            _have_col = _col in {
                r[1] for r in c.execute("PRAGMA table_info(managed_repos)").fetchall()}
            if not _have_col:
                c.execute(
                    f"ALTER TABLE managed_repos ADD COLUMN {_col} TEXT DEFAULT ''")
            c.execute(
                f"UPDATE managed_repos SET {_col}=? WHERE repo_key=?",
                (_encrypt_repo_secret(col_token), repo_key))
        if rc_token:
            from src.domains.mgmt.user.db import _upsert_repo_credential
            _upsert_repo_credential(c, repo_key, "bot", rc_token)
        db.commit()
    mark_user_repo_join(1, repo_key, is_join=True)


def _cleanup(repo_key: str):
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (repo_key,))
        db.cursor().execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        db.commit()


def _client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import require_org_member
    app.dependency_overrides[require_org_member] = lambda: {"id": 1, "org_id": 0}
    return TestClient(app)



def test_p9_gitee_rc_credential_list_has_bot_token_true():
    rk = _iso("gitee")
    _seed("gitee", rk, rc_token="p9_gitee_tok")
    client = _client()
    try:
        r = client.get("/api/repos/managed", headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:300]
        hit = [x for x in r.json()["repos"] if x["repo_key"] == rk]
        assert hit, f"仓库应在列表: {r.json()['repos'][:2]}"
        assert hit[0]["has_bot_token"] is True, \
            "gitee 仓 rc 凭据有值应 True（写死 bot_gitcode_token 列的缺陷回潮）"
    finally:
        client.app.dependency_overrides.clear()
        _cleanup(rk)



def test_p9_gitee_single_repo_endpoint_same_answer():
    from src.api.deps import require_no_session_token
    from fastapi.testclient import TestClient
    from src.api.main import app
    rk = _iso("gitee")
    _seed("gitee", rk, rc_token="p9_gitee_tok2")
    app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "p9"}
    client = TestClient(app)
    try:
        owner, name = rk.split(":", 1)[1].split("/")
        r = client.get(f"/api/repos/bot-token/{owner}/{name}",
                       headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:300]
        assert r.json()["has_bot_token"] is True, \
            "单仓接口应与列表同口径（gitee rc 凭据 → True）"
    finally:
        app.dependency_overrides.clear()
        _cleanup(rk)



def test_p9_gitcode_column_path_regression():
    rk = _iso("gitcode")
    _seed("gitcode", rk, col_token="p9_gitcode_tok")
    client = _client()
    try:
        r = client.get("/api/repos/managed", headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:300]
        hit = [x for x in r.json()["repos"] if x["repo_key"] == rk]
        assert hit, f"仓库应在列表: {r.json()['repos'][:2]}"
        assert hit[0]["has_bot_token"] is True, "gitcode 列路径应保持 True"
    finally:
        client.app.dependency_overrides.clear()
        _cleanup(rk)


def test_p9_github_column_path_regression():
    rk = _iso("github")
    _seed("github", rk, col_token="p9_github_tok")
    client = _client()
    try:
        r = client.get("/api/repos/managed", headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:300]
        hit = [x for x in r.json()["repos"] if x["repo_key"] == rk]
        assert hit, f"仓库应在列表: {r.json()['repos'][:2]}"
        assert hit[0]["has_bot_token"] is True, "github 列路径应保持 True"
    finally:
        client.app.dependency_overrides.clear()
        _cleanup(rk)



def test_p9_gitee_legacy_column_not_trusted():
    rk = _iso("gitee")
    _seed("gitee", rk, col_token="p9_legacy_gitee_tok")
    client = _client()
    try:
        r = client.get("/api/repos/managed", headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:300]
        hit = [x for x in r.json()["repos"] if x["repo_key"] == rk]
        assert hit, f"仓库应在列表: {r.json()['repos'][:2]}"
        assert hit[0]["has_bot_token"] is False, \
            "终态平台历史列不采信（与判定/运行同源），存量值须回填 rc 才可见"
    finally:
        client.app.dependency_overrides.clear()
        _cleanup(rk)


def test_p9_gitee_legacy_column_token_not_returned_by_get_bot_token():
    from src.domains.mgmt.user.db import get_bot_token_by_repo
    rk = _iso("gitee")
    _seed("gitee", rk, col_token="p9_legacy_gitee_tok2")
    try:
        owner, name = rk.split(":", 1)[1].split("/")
        assert get_bot_token_by_repo(owner, name) == "", \
            "取值与存在性必须同一读序：历史列不采信时不得返回值"
    finally:
        _cleanup(rk)



def test_p9_gitee_no_credential_false():
    rk = _iso("gitee")
    _seed("gitee", rk)
    client = _client()
    try:
        r = client.get("/api/repos/managed", headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:300]
        hit = [x for x in r.json()["repos"] if x["repo_key"] == rk]
        assert hit, f"仓库应在列表: {r.json()['repos'][:2]}"
        assert hit[0]["has_bot_token"] is False, "无凭据应 False"
    finally:
        client.app.dependency_overrides.clear()
        _cleanup(rk)
