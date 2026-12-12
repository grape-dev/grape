"""Issue #6073：runtime_register org_id 类型失配（TEXT '0' vs int 0）。

`agent_runtimes.org_id` 经 D105 org 域字符串化后为 TEXT（未归属哨兵 ''，历史行可能残留
'0'），而旧凭据侧 `cred_org_id` 归一为 int 0；Python 中 `'0' != 0` 恒真，user-scope 引擎
每次注册都误判「漂移」，刷 `engine_scope_synced` 事件并无谓 UPDATE。修复后比较、写回均
复用 settings._org_key 字符串口径（'0'/''/None/0 同权折叠为 ''，uuid 组织原样保留）。

回归覆盖：
1. TEXT 列存 '0' + 凭据 org_id 空（归一 ''）→ 不产生事件、UPDATE 未执行；
2. 真实漂移（列存 '5'）仍须产生事件并回写为字符串哨兵 ''，不被类型归一误吞。
"""
import os
import sys
import hashlib

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6073.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_USER_ID = 6073001
_USER_NAME = "t6073user"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        # 全表清空：消费者回归断言 remote_engines/自动选机结果集必须只含本用例行，
        # 残留他用例在线引擎会把 org 过滤断言污染成假绿/假红。
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
                  (_USER_ID, _USER_NAME))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        db.commit()


class _FakeRequest:
    headers = {}
    client = None


def _create_user_cred(name="t6073-worker"):
    """user-scope 凭据，org_id 留空（NULL）→ 归一字符串哨兵 ''。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, "
            "owner_id, repo_key, org_id, status) VALUES (?,?,?,?,?,?,?,NULL,'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, name, "user", _USER_NAME, "", ""))
        cid = c.lastrowid
        db.commit()
        return cid


def _register(cid, engine="t6073-opencode"):
    from src.domains.runtime.routes.runtime import runtime_register, RuntimeRegBody
    body = RuntimeRegBody(device_name="t6073-dev", runtimes=[{"name": engine, "version": "v1"}])
    return runtime_register(body, _FakeRequest(), credential_id=cid)


def _force_org_id(rid, value):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET org_id=? WHERE id=?", (value, rid))
        db.commit()


def _stored_org_id(rid):
    with db_lock:
        return db.cursor().execute(
            "SELECT org_id, typeof(org_id) FROM agent_runtimes WHERE id=?", (rid,)).fetchone()


def _capture_next_register_sql(cid):
    sqls = []
    db.set_trace_callback(sqls.append)
    try:
        _register(cid)
    finally:
        db.set_trace_callback(None)
    return sqls


def _scope_sync_update(sqls):
    return [s for s in sqls
            if "UPDATE agent_runtimes SET scope=" in " ".join(s.split())]


class TestOrgIdTypeMismatch:
    def test_text_zero_does_not_emit_false_sync(self, caplog):
        cid = _create_user_cred()
        rid = _register(cid)["runtimes"][0]["id"]
        # 构造现场：TEXT 列存字符串 '0'，凭据 org_id 空（归一字符串哨兵 ''）
        _force_org_id(rid, "0")
        assert _stored_org_id(rid) == ("0", "text"), "前置：列值应为 TEXT '0'"

        with caplog.at_level("INFO"):
            sqls = _capture_next_register_sql(cid)

        assert not any("engine_scope_synced" in r.message for r in caplog.records), \
            "TEXT '0' 与归一字符串哨兵 '' 同值，不应误报 engine_scope_synced"
        assert not _scope_sync_update(sqls), \
            f"org_id 未变化时不应执行 scope 同步 UPDATE，实际 SQL={_scope_sync_update(sqls)}"
        assert _stored_org_id(rid) == ("0", "text"), "无 UPDATE 时列值应保持原样"

    def test_real_org_drift_still_emits_event(self, caplog):
        cid = _create_user_cred()
        rid = _register(cid)["runtimes"][0]["id"]
        # 真实漂移：列存 '5'，凭据仍为未归属
        _force_org_id(rid, "5")

        with caplog.at_level("INFO"):
            sqls = _capture_next_register_sql(cid)

        assert any("engine_scope_synced" in r.message for r in caplog.records), \
            "真实 org_id 漂移必须仍输出 engine_scope_synced"
        assert _scope_sync_update(sqls), "真实漂移必须执行 scope 同步 UPDATE"
        assert _stored_org_id(rid) == ("", "text"), "写回应为字符串哨兵 ''"

    def test_uuid_org_id_preserved_not_collapsed_to_zero(self, caplog):
        """非个人组织凭据存 uuid 字符串：旧 int() 会 ValueError→0，字符串归一须原样保留。"""
        cid = _create_user_cred()
        uuid_org = "0193f0aa-7c2b-7a3e-8d1f-abcdef012345"
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET org_id=? WHERE id=?", (uuid_org, cid))
            db.commit()

        rid = _register(cid)["runtimes"][0]["id"]
        assert _stored_org_id(rid) == (uuid_org, "text"), "uuid 组织 org_id 必须原样落库，不得折叠为 0"

        # 二次注册同值不应误判漂移
        with caplog.at_level("INFO"):
            sqls = _capture_next_register_sql(cid)
        assert not any("engine_scope_synced" in r.message for r in caplog.records), \
            "uuid 组织同值注册不应误报 engine_scope_synced"
        assert not _scope_sync_update(sqls), "uuid 组织同值注册不应执行 scope 同步 UPDATE"


# ---- F3 回归：runtime_register 落库的在线引擎必须被下游消费者看见 ----

def _online_engine_rows():
    with db_lock:
        cur = db.cursor()
        cur.execute("SELECT id, name, org_id FROM agent_runtimes "
                    "WHERE status='online' AND healthy=1 ORDER BY id")
        return list(cur.fetchall() or [])


def _onboarding(user):
    """真实调用 engine-onboarding 消费者（只屏蔽本机扫描与 base_url 外部依赖）。"""
    from unittest.mock import patch
    import src.domains.mgmt.public as _mgmt_public
    import src.domains.runtime.engine.executor as _engine_exec
    from src.domains.runtime.routes.runtime import runtime_engine_onboarding
    with patch.object(_mgmt_public, "get_server_base_url", return_value="https://t6073"), \
         patch.object(_engine_exec, "discover_backends", return_value=[]):
        return runtime_engine_onboarding(repo="", user=user)


class TestRegisteredEngineVisibleToConsumers:
    def test_registered_engine_visible_to_readers(self):
        """经 runtime_register 落库 org_id='' 的在线引擎，两个读侧消费者都必须看见。

        F3 锁点：旧读侧 `org_id=0` 字面量在 SQLite 是 TEXT 比较（'' ≠ 0）→
        engine-onboarding 过滤掉该行误报 needs_worker=true、无绑定自动选机选不中
        直接建 failed task；MySQL 侧 '' 被转成 0 却可见——跨库结论分叉。
        读侧改 `_org_key` 同源归一后，两处都必须命中注册出来的 '' 行。
        """
        from src.domains.runtime.pipeline.event_pipeline import _select_online_engine_for_org
        cid = _create_user_cred()
        rid = _register(cid, engine="t6073-onboard")["runtimes"][0]["id"]
        assert _stored_org_id(rid) == ("", "text"), "前置：注册链路应把未归属 org_id 落 ''"

        # 读侧 1：engine-onboarding（needs_worker / remote_engines）
        r = _onboarding({"username": _USER_NAME, "id": _USER_ID, "org_id": 0})
        assert r["needs_worker"] is False, "在线引擎存在仍误报 needs_worker（读侧 org 过滤分叉）"
        assert [e["id"] for e in r["remote_engines"]] == [rid]

        # 读侧 2：无绑定自动选机（事件管线）
        rows = _online_engine_rows()
        picked = _select_online_engine_for_org(rows, 0, True)
        assert picked is not None and picked[0] == rid, "未归属 ''/个人组织分支应选中该在线引擎"

        # 非个人组织严格分支：同组织 uuid 命中，未归属与他组织均不得命中。
        uuid_org = "0193f0aa-7c2b-7a3e-8d1f-abcdef012345"
        assert _select_online_engine_for_org([(rid, "x", uuid_org)], uuid_org, False)[0] == rid
        assert _select_online_engine_for_org([(rid, "x", "")], uuid_org, False) is None
        assert _select_online_engine_for_org([(rid, "x", "other-org")], uuid_org, False) is None
