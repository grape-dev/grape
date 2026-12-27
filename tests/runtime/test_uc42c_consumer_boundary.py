import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import hashlib
import json
import uuid

from src.kernel.session_manager import db, db_lock



def test_uc42c_1_assemble_env_no_platform_tokens():
    from src.domains.runtime.agents.executor import _assemble_env
    env = {}
    _assemble_env(env, kind="chat", label="uc42c",
                  bot_token="BOT_SECRET_SHOULD_NOT_APPEAR",
                  user_token="USER_SECRET_SHOULD_NOT_APPEAR",
                  user_id=1, repo_key="gitcode:uc42c/repo")
    joined = json.dumps(env)
    assert "BOT_SECRET_SHOULD_NOT_APPEAR" not in joined, "bot token 泄漏进 env"
    assert "USER_SECRET_SHOULD_NOT_APPEAR" not in joined, "user token 泄漏进 env"
    for banned in ("USER_GITCODE_TOKEN", "USER_GITHUB_TOKEN",
                   "BOT_GITCODE_TOKEN", "BOT_GITHUB_TOKEN", "BOT_TOKEN"):
        assert banned not in env, f"平台 token 键回潮: {banned}"


def test_uc42c_1b_devops_stream_no_user_token():
    import inspect
    from src.domains.runtime.agents import executor
    sig = inspect.signature(executor.stream_devops_agent)
    assert "user_token" not in sig.parameters, \
        "stream_devops_agent 出现 user_token 参数（事件链用户身份写平台回潮）"



def test_uc42c_2_session_token_shape():
    from src.kernel.auth_sdk import auth_token
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_TTL, SESSION_TOKEN_PREFIX
    sk = "uc42c:" + uuid.uuid4().hex[:8]
    rk = "gitcode:uc42c/repo"
    tok = auth_token.issue_session_token(session_key=sk, repo_key=rk,
                                         agent_type="chat", user_id=424242)
    try:
        assert tok.startswith(SESSION_TOKEN_PREFIX)
        digest = hashlib.sha256(tok.encode()).hexdigest()
        with db_lock:
            row = db.execute(
                "SELECT session_key, repo_key, agent_type, user_id, token_sha256, expires_at "
                "FROM session_api_tokens WHERE session_key=?", (sk,)).fetchone()
        assert row, "tk_ 未落库（存在即有效语义破坏）"
        assert row[4] == digest, "库内非 sha256（明文落盘！）"
        assert row[0] == sk and row[1] == rk and row[2] == "chat" and str(row[3]) == "424242"
        import time
        now = time.time()
        assert abs(row[5] - (now + SESSION_TOKEN_TTL)) < 120, \
            f"TTL 偏移异常: {row[5]} vs now+{SESSION_TOKEN_TTL}"
    finally:
        with db_lock:
            db.execute("DELETE FROM session_api_tokens WHERE session_key=?", (sk,))
            db.commit()


def test_uc42c_3_session_token_platform_invalid():
    from src.kernel.auth_sdk import auth_token
    sk = "uc42c3:" + uuid.uuid4().hex[:8]
    tok = auth_token.issue_session_token(session_key=sk, repo_key="gitcode:uc42c3/r",
                                         agent_type="chat", user_id=1)
    try:
        assert auth_token.verify_session_token(tok) is not None
        with db_lock:
            db.execute("DELETE FROM session_api_tokens WHERE session_key=?", (sk,))
            db.commit()
        assert auth_token.verify_session_token(tok) is None, "删行后仍有效（可撤销性破坏）"
    finally:
        with db_lock:
            db.execute("DELETE FROM session_api_tokens WHERE session_key=?", (sk,))
            db.commit()



def test_uc42c_4_task_row_plaintext_current_state():
    from src.domains.runtime.pipeline.event_pipeline import _get_task_repo_token
    rk = "gitcode:uc42c4/repo"
    tok = _get_task_repo_token(rk)
    import inspect
    from src.domains.runtime.pipeline import event_pipeline as ep
    fn_src = inspect.getsource(ep._get_task_repo_token)
    assert "encrypt" not in fn_src, \
        "_get_task_repo_token 已接入加密（FR-9 已修复）——请同步翻转本用例为密文断言"


def test_uc42c_4b_path_d_user_token_never_in_task_row():
    from src.domains.runtime.pipeline.event_pipeline import _get_task_repo_token
    from src.domains.mgmt.auth.grape_account_db import (
        create_grape_account, create_external_identity, delete_external_identity)
    from src.domains.mgmt.user.db import add_managed_repo
    uname = "uc42c4b_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@t.local", password="pw123")
    uid = u["id"]
    rk = "gitee:uc42c4b/repo"
    try:
        add_managed_repo(rk, "uc42c4b", "repo", host_user_id=uid, webhook_id=0)
        create_external_identity(uid, "gitee", "uc42c4b_ext",
                                 external_login=uname,
                                 access_token="USER_TOKEN_SHOULD_NOT_LAND")
        tok = _get_task_repo_token(rk)
        assert tok == "", f"路径 D 用户 token 泄漏进 task 行: {tok[:8]}..."
        import inspect
        from src.domains.runtime.pipeline import event_pipeline as ep
        src = inspect.getsource(ep)
        assert 'user_gitcode_token="")' in src or "user_gitcode_token='')" in src or \
               'user_gitcode_token=""' in src, "user_gitcode_token 直写形态未找到（写隔离断言失效）"
    finally:
        delete_external_identity(uid, "gitee")
        with db_lock:
            db.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            db.commit()
