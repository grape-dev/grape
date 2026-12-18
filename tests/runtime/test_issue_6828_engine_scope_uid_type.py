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


# ===== 以下为复审整改回归（QA 第 12 轮 F1/F2/F5）=====

_UUID = "018f6828-0aaa-7bbb-8ccc-000000000001"  # D105 后 grape_accounts.id 的 UUIDv7 形态
_EID2 = 682820
_CID2 = 682821
_UUID_UNAME = "t6828uuidowner"


@pytest.fixture()
def _uuid_seed():
    """UUID 主键账号 + 其名下 user 档引擎（正反两向用例共用）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_EID2,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (_CID2,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_UUID,))
        c.execute("INSERT INTO grape_accounts (id, username) VALUES (?,?)", (_UUID, _UUID_UNAME))
        c.execute(
            "INSERT INTO runtime_credentials (id, token_hash, name, device_name, scope, "
            "owner_name, owner_id, repo_key, org_id, status) "
            "VALUES (?,?,?,?, 'user', ?, '', '', '', 'active')",
            (_CID2, "h6828u", "t6828-cred-u", "t6828-dev-u", _UUID_UNAME))
        c.execute(
            "INSERT INTO agent_runtimes (id, credential_id, name, display_name, installed, "
            "healthy, scope, owner_id, org_id, status) VALUES (?,?,?,?,1,1,'user','','','online')",
            (_EID2, _CID2, "t6828-hermes-u", "t6828-Hermes-U"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (_EID2,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (_CID2,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_UUID,))
        db.commit()


def _ok2(task_user_id, repo_key="gitcode:t6828uuidowner/repo"):
    from src.domains.runtime.engine.service import _engine_scope_ok
    with db_lock:
        return _engine_scope_ok(db.cursor(), _EID2, repo_key=repo_key,
                                task_user_id=task_user_id)


def test_uuid_owner_allowed(_uuid_seed):
    """UUID 主键账号的 user 档引擎：同一 UUID 形 task_user_id 必须放行（F5 UUID 正向）。"""
    assert _ok2(_UUID) is True


def test_uuid_owner_rejects_int_task(_uuid_seed):
    """UUID 主引擎属主遇 int 形任务归属人：必须判不匹配（F5 UUID 反向，防类型混淆放行）。"""
    assert _ok2(_UID) is False


def test_bad_ttl_env_survives_import():
    """F1 回归：TTL env 配错（3600s）不得让 import 期抛 ValueError 连带引擎域起不来。"""
    import subprocess
    env = {**os.environ,
           "GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_TTL": "3600s",
           "DEVOPS_DB_BACKEND": "sqlite", "OBS_LOG_DB": "0"}
    r = subprocess.run(
        [sys.executable, "-c", "import src.domains.runtime.engine.service"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, f"import 期崩溃：\n{r.stderr[-1000:]}"


def test_bad_skill_ttl_env_survives_pipeline_import():
    """F3 回归：skill scope TTL env 配错（3600s）时 pipeline 仍可导入，TTL 回落默认 0。"""
    import subprocess
    env = {**os.environ,
           "GRAPE_SKILL_SCOPE_MISMATCH_ALERT_TTL": "3600s",
           "DEVOPS_DB_BACKEND": "sqlite", "OBS_LOG_DB": "0"}
    code = ("import src.domains.runtime.pipeline.event_pipeline as p;"
            "print(p._SKILL_SCOPE_MISMATCH_ALERT_TTL)")
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, f"import 期崩溃：\n{r.stderr[-1000:]}"
    assert r.stdout.strip() == "0", f"非法 TTL 必须回落默认 0，实际 {r.stdout!r}"


def test_alert_failure_keeps_deny(monkeypatch):
    """F2 回归：告警通道异常不得把「判不匹配」翻成放行（deny 先定、告警自防）。"""
    from src.domains.runtime.engine import service as svc

    def _boom(*a, **kw):
        raise RuntimeError("alert channel down")

    monkeypatch.setattr(svc, "_alert_engine_scope_mismatch_once", _boom)
    assert _ok(_OTHER_UID) is False, "告警抛异常时他账号仍必须判不匹配"


def test_dedupe_window_suppresses_repeat_alerts(monkeypatch, caplog):
    """F5 回归：TTL>0 时同键重复判定只告警一次、异键照常；TTL=0 时每次都告警。"""
    import logging

    from src.domains.runtime.engine import service as svc
    from src.kernel import log_dedupe

    log_dedupe.alert_state("engine_scope_mismatch").clear()
    try:
        monkeypatch.setattr(svc, "_ENGINE_SCOPE_MISMATCH_ALERT_TTL", 3600)
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            first = svc._alert_engine_scope_mismatch_once(
                _EID, _UNAME, _UID, _UID, "gitcode:t6828owner/repo")
            repeat = svc._alert_engine_scope_mismatch_once(
                _EID, _UNAME, _UID, _UID, "gitcode:t6828owner/repo")
            other = svc._alert_engine_scope_mismatch_once(
                _EID, _UNAME, _UID, _OTHER_UID, "gitcode:t6828owner/repo")
        assert (first, repeat, other) == (True, False, True), (
            "TTL>0 时同键二连应去重、异键应照常告警")
        warns = [r for r in caplog.records
                 if "engine_scope_mismatch" in r.getMessage()]
        assert len(warns) == 2, f"同键去重后应只打出首条 + 异键一条，实际 {len(warns)} 条"

        monkeypatch.setattr(svc, "_ENGINE_SCOPE_MISMATCH_ALERT_TTL", 0)
        assert svc._alert_engine_scope_mismatch_once(
            _EID, _UNAME, _UID, _UID, "gitcode:t6828owner/repo") is True, (
            "TTL=0 即去重关闭，每次都应告警")
    finally:
        log_dedupe.alert_state("engine_scope_mismatch").clear()
