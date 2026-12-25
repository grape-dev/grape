import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.pipeline.event_pipeline import db, db_lock

REPO_PREFIX = "gitcode:owner/test-fallback-bot-token"


def _clean(repo_key):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo_key,))
        db.commit()


def setup_function():
    pass


def teardown_function():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE ?", (REPO_PREFIX + "%",))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE ?", (REPO_PREFIX + "%",))
        db.commit()


def _get_bot_gitcode_token(repo_key):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT bot_gitcode_token, host_user_id FROM managed_repos WHERE repo_key=?",
            (repo_key,),
        ).fetchone()
    return row


def test_path_a_fallback_bot_token_empty():
    from src.domains.mgmt.user.db import add_managed_repo
    import uuid

    repo_key = f"{REPO_PREFIX}-fallback-{uuid.uuid4().hex[:6]}"
    _clean(repo_key)

    global_bot_token = "GLOBAL_BOT_THAT_FAILED"
    _use_path_b = True

    add_managed_repo(
        repo_key, "owner", "test-repo", webhook_id=123,
        gitcode_webhook_token="USER_TOKEN",
        bot_gitcode_token=(global_bot_token if not _use_path_b else ""),
        bot_username="grape_bot", org_id=0,
        host_user_id=(999 if _use_path_b else 0),
        webhook_secret="RANDOM_SECRET",
    )

    row = _get_bot_gitcode_token(repo_key)
    assert row is not None, "managed_repos 应有记录"
    assert row[0] == "", f"路径 A 降级后 bot_gitcode_token 应为空，实际: {row[0]!r}"
    assert str(row[1]) == "999", f"host_user_id 应为 999（路径 B），实际: {row[1]!r}"


def test_path_a_normal_bot_token_written():
    from src.domains.mgmt.user.db import add_managed_repo, get_repo_credential_meta
    import uuid

    repo_key = f"{REPO_PREFIX}-normal-{uuid.uuid4().hex[:6]}"
    _clean(repo_key)

    global_bot_token = "GLOBAL_BOT_OK"
    _use_path_b = False

    add_managed_repo(
        repo_key, "owner", "test-repo", webhook_id=456,
        gitcode_webhook_token="BOT_TOKEN",
        bot_gitcode_token=(global_bot_token if not _use_path_b else ""),
        bot_username="grape_bot", org_id=0,
        host_user_id=(0 if not _use_path_b else 999),
        webhook_secret="",
    )

    row = _get_bot_gitcode_token(repo_key)
    assert row is not None
    _rc = get_repo_credential_meta(repo_key, "bot") or {}
    assert _rc.get("value") == "GLOBAL_BOT_OK", \
        f"路径 A 正常时 bot token 应落 rc，实际: {_rc.get('value')!r}"
    assert str(row[1]) == "0", f"host_user_id 应为 0（路径 A），实际: {row[1]!r}"


def test_path_b_from_start_bot_token_empty():
    from src.domains.mgmt.user.db import add_managed_repo
    import uuid

    repo_key = f"{REPO_PREFIX}-pathb-{uuid.uuid4().hex[:6]}"
    _clean(repo_key)

    global_bot_token = ""
    _use_path_b = True

    add_managed_repo(
        repo_key, "owner", "test-repo", webhook_id=789,
        gitcode_webhook_token="USER_TOKEN",
        bot_gitcode_token=(global_bot_token if not _use_path_b else ""),
        bot_username="", org_id=0,
        host_user_id=999,
        webhook_secret="RANDOM_SECRET",
    )

    row = _get_bot_gitcode_token(repo_key)
    assert row is not None
    assert row[0] == "", f"路径 B bot_gitcode_token 应为空，实际: {row[0]!r}"
