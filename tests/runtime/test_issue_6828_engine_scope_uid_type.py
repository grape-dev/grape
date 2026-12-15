"""Issue #6828：user 档引擎 scope 判定必须与 uid 的物理类型无关。

同一台 user 档引擎、同一个任务归属人，入队路径不同导致 task_user_id 的物理类型不同
（agent_tasks.user_id 是 TEXT → '25'；autopilot_tasks.created_by 是 INT → 25）。
修复前 `'25' != 25` 恒成立，合法绑定被判 scope 不匹配、任务入队即 failed。

本用例锁三条：
1. int / str 两种形态都必须放行；
2. 真正解析到另一个账号 → 判不匹配；
3. owner_name 解析不到账号 → 维持原有 fail-closed（本次不动兜底/安全口径）。
"""
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402

_UID = 682801
_UNAME = "t6828owner"
_OTHER_UID = 682802
_EID = 682810
_CID = 682811


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_EID,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (_CID,))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (_UID, _OTHER_UID))
        c.execute("INSERT INTO grape_accounts (id, username) VALUES (?,?)", (_UID, _UNAME))
        c.execute("INSERT INTO grape_accounts (id, username) VALUES (?,?)", (_OTHER_UID, "t6828other"))
        c.execute(
            "INSERT INTO runtime_credentials (id, token_hash, name, device_name, scope, "
            "owner_name, owner_id, repo_key, org_id, status) "
            "VALUES (?,?,?,?, 'user', ?, '', '', '', 'active')",
            (_CID, "h6828", "t6828-cred", "t6828-dev", _UNAME))
        c.execute(
            "INSERT INTO agent_runtimes (id, credential_id, name, display_name, installed, "
            "healthy, scope, owner_id, org_id, status) VALUES (?,?,?,?,1,1,'user','','','online')",
            (_EID, _CID, "t6828-hermes", "t6828-Hermes"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_EID,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (_CID,))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (_UID, _OTHER_UID))
        db.commit()


def _ok(task_user_id, repo_key="gitcode:t6828owner/repo"):
    from src.domains.runtime.engine.service import _engine_scope_ok
    with db_lock:
        return _engine_scope_ok(db.cursor(), _EID, repo_key=repo_key, task_user_id=task_user_id)


@pytest.mark.parametrize("uid", [_UID, str(_UID)])
def test_same_owner_allowed_whatever_the_type(uid):
    assert _ok(uid) is True, f"同一归属人的 user 档引擎必须放行，task_user_id={uid!r}"


def test_other_account_rejected():
    assert _ok(_OTHER_UID) is False, "引擎 owner 是另一个账号时必须判不匹配"


def test_unresolved_owner_still_fail_closed():
    """owner_name 解析不到账号时维持原有 fail-closed（本次只修 id 类型，不改兜底/安全口径）。"""
    with db_lock:
        db.cursor().execute(
            "UPDATE runtime_credentials SET owner_name='t6828-ghost' WHERE id=?", (_CID,))
        db.commit()
    assert _ok(_UID) is False
