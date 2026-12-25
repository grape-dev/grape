import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import uuid

import pytest

from src.kernel.session_manager import db, db_lock


def _iso_repo_key() -> str:
    return f"gitcode:uc40/{uuid.uuid4().hex[:10]}"


def _seed_managed_repo(repo_key: str):
    from src.domains.mgmt.user.db import add_managed_repo, mark_user_repo_join
    ok = add_managed_repo(repo_key, repo_key.split(":", 1)[1].split("/")[0],
                          repo_key.split("/")[-1], host_user_id=1, webhook_id=0)
    assert ok, f"播种托管行失败: {repo_key}"
    mark_user_repo_join(1, repo_key, is_join=True)


def _cleanup(repo_key: str):
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        db.cursor().execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (repo_key,))
        db.commit()



def test_uc40_1_manual_token_write_lands_in_rc():
    from src.domains.mgmt.user.db import update_managed_repo_bot_token, get_repo_credential_value
    rk = _iso_repo_key()
    _seed_managed_repo(rk)
    try:
        r = update_managed_repo_bot_token(rk, "uc40_tok_abc123")
        assert r.get("ok") is True
        val = get_repo_credential_value(rk, "bot")
        assert val == "uc40_tok_abc123", f"rc 未同步写入（双权威分裂回潮）: {val!r}"
    finally:
        _cleanup(rk)


def test_uc40_2_has_bot_gate_sees_manual_token():
    from src.domains.mgmt.user.db import update_managed_repo_bot_token, any_repo_credential_for_repos
    rk = _iso_repo_key()
    _seed_managed_repo(rk)
    try:
        update_managed_repo_bot_token(rk, "uc40_tok_gate")
        assert any_repo_credential_for_repos([rk]) is True
    finally:
        _cleanup(rk)


def test_uc40_3_rc_upsert_idempotent_value_updates():
    from src.domains.mgmt.user.db import update_managed_repo_bot_token, get_repo_credential_value
    rk = _iso_repo_key()
    _seed_managed_repo(rk)
    try:
        update_managed_repo_bot_token(rk, "uc40_tok_v1")
        assert get_repo_credential_value(rk, "bot") == "uc40_tok_v1"
        update_managed_repo_bot_token(rk, "uc40_tok_v2")
        assert get_repo_credential_value(rk, "bot") == "uc40_tok_v2", \
            "重复设置应收敛为最新值"
    finally:
        _cleanup(rk)



def test_uc40_4_managed_endpoint_has_bot_token_true():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import require_org_member
    from src.domains.mgmt.user.db import update_managed_repo_bot_token

    rk = _iso_repo_key()
    _seed_managed_repo(rk)
    owner, name = rk.split(":", 1)[1].split("/")
    app.dependency_overrides[require_org_member] = lambda: {"id": 1, "org_id": 0}
    client = TestClient(app)
    try:
        update_managed_repo_bot_token(rk, "uc40_tok_ep")
        r = client.get("/api/repos/managed", headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:200]
        hit = [x for x in r.json()["repos"] if x["repo_key"] == rk]
        assert hit, f"仓库应在列表: {r.json()['repos'][:2]}"
        assert hit[0]["has_bot_token"] is True, \
            "has_bot_token 应 True（_r 笔误致 NameError 500 的回归锁 + rc 收敛语义）"
    finally:
        app.dependency_overrides.clear()
        with db_lock:
            db.cursor().execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
            db.commit()
        _cleanup(rk)



def test_uc40_5_settings_bot_username_card_derived():
    import uuid as _uuid
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import require_no_session_token
    from src.kernel.session_manager import db as _db

    rk = f"gitee:uc40/{_uuid.uuid4().hex[:8]}"
    owner, name = rk.split(":", 1)[1].split("/")
    card_bot = "uc40_card_bot"
    with db_lock:
        _db.cursor().execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, bot_username)"
            " VALUES (?,?,?,?,?)", (rk, owner, name, f"{owner}/{name}", card_bot))
        _db.cursor().execute(
            "INSERT INTO user_repos (user_id, repo_key, is_join) VALUES (1, ?, 1)", (rk,))
        _db.commit()
    app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "uc40"}
    client = TestClient(app)
    try:
        r = client.get(f"/api/settings/gitcode-repo/{owner}/{name}",
                       headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text[:200]
        d = r.json()
        assert d["bot_username"] == card_bot, \
            f"bot_username 应取托管行/来源链值，Got {d['bot_username']!r}（devops-bot 硬编码回潮）"
    finally:
        app.dependency_overrides.clear()
        with db_lock:
            _db.cursor().execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
            _db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            _db.commit()



def test_uc40_6_round9_seams_migrated():
    os.environ["GRAPE_PYTEST_NESTED"] = "1"
    try:
        code = pytest.main(["tests/domains/runtime/engine/test_issue_372_round9_audit.py", "-q", "--no-header",
                            "-p", "no:cacheprovider"])
    finally:
        os.environ.pop("GRAPE_PYTEST_NESTED", None)
    assert code == 0, "round9 缝迁移后有失败（见上方输出）"
