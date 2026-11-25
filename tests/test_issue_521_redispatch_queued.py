"""Issue #521 回归测试：重派 queued 任务副本原子收敛 + 回执 task_id 一致性。

覆盖 spec 验收标准：
- UT-1 plugin 模式 queued→重派：复用原任务行（task_id 不变、runtime_id 重选）、
       同一事件仅一个可领取（queued）任务、enqueue_task 不被调用、回执=原 task_id
- UT-2 终态重建回执一致性：返回新任务 ID（旧实现返回旧终态 task_id）
- UT-3 local_only + queued：同事务复用原行，不新建副本，回执=原 task_id
- UT-4 dispatched/running 回归：仍走 requeue（不进入 queued 复用分支），回执=原 task_id
- UT-5 领取竞态守卫：UPDATE ... WHERE status='queued' rowcount=0 → 409，无半状态
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

import pytest

RK = "gitcode:test/i521r"


@pytest.fixture()
def setup_db(redispatch_mem_db):
    """共享脚手架别名（DDL/接线单一来源见 tests/conftest.py redispatch_mem_db，
    Issue #2547 QA 复审收敛——schema 取并集，521 侧用法完全兼容）。"""
    yield redispatch_mem_db


def _mk_engine(c, rid, name, tag, cred=63):
    import datetime as _dt
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
              "last_seen_at, busy_slots, max_concurrent, probe_status) VALUES (?,?, 'online', 1, 1, ?, ?, 0, 4, 'ok')",
              (rid, name, cred, _dt.datetime.now(_dt.timezone.utc).isoformat()))
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) VALUES (?,?,4,1)",
              (rid, tag))
    c.execute("INSERT INTO runtime_credentials (id, scope) VALUES (?, 'global')", (cred,))


def _mk_task(c, tid, status, runtime_id=0, pool_tag="", pool_eids="", seq=9401, prompt="do work"):
    c.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, "
        "agent_session_id, issue_session_id, created_at, agent_type, event_seq, repo_key, "
        "issue_id, prompt, skill, event_type, account) "
        "VALUES (?,?,?,?,?,?, 'is', datetime('now'), 'coding', ?, ?, '5', ?, 'skillx', 'push', 'tester')",
        (tid, status, runtime_id, pool_tag, pool_eids, "s1", seq, RK, prompt))


_EVT = {"seq": 9401, "repo_key": RK, "issue_id": "5", "event_type": "push",
        "status": "running", "payload": "{}", "source": "gitcode", "actor": "tester",
        "agent_type": "coding", "scene_id": ""}


def _common_patches(monkeypatch, plugin):
    from unittest.mock import MagicMock
    from src.domains.runtime.routes import events as ev
    from src.domains.runtime.pipeline import event_pipeline as epl
    from src.api import event_store as est
    from src.api import deps as _deps
    from src.domains.mgmt.user import db as udb
    from src.domains.runtime.engine import service as svc

    monkeypatch.setattr(ev, "_load_event", lambda s: dict(_EVT))
    monkeypatch.setattr(_deps, "check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: plugin)
    monkeypatch.setattr(est, "reset_event_terminal", MagicMock())
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr(svc, "enqueue_task", MagicMock(return_value="t_new_521"))
    monkeypatch.setattr(svc, "requeue_task", MagicMock())
    monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
    return ev, svc


# ===== UT-1：plugin 模式 queued→重派 → 复用原行，仅一个可领取任务，回执=原 task_id =====

def test_ut1_plugin_queued_redispatch_reuses_row(setup_db, monkeypatch):
    c = setup_db
    _mk_engine(c, 301, "codex-w", tag="coding")
    _mk_task(c, "t_q1", "queued", runtime_id=0, pool_tag="coding", pool_eids="[301]")
    setup_db.commit()
    ev, svc = _common_patches(monkeypatch, plugin=True)

    res = ev.redispatch_event(9401, user={"username": "admin"})

    assert res["status"] == "redispatched"
    assert res["task_id"] == "t_q1", f"回执应为原任务 ID，实际 {res['task_id']}"
    svc.enqueue_task.assert_not_called(), "queued 重派必须复用原行，不得 enqueue 新任务"
    rows = c.execute("SELECT id, status, runtime_id FROM agent_tasks WHERE event_seq=9401").fetchall()
    assert len(rows) == 1, f"同一事件应仅一个任务行，实际 {len(rows)}"
    assert rows[0][0] == "t_q1" and rows[0][1] == "queued"
    assert rows[0][2] == 301, "复用行应重选在线引擎 rid=301"
    n_claimable = c.execute(
        "SELECT COUNT(*) FROM agent_tasks WHERE event_seq=9401 AND status='queued'").fetchone()[0]
    assert n_claimable == 1, f"可领取（queued）任务应仅 1 个，实际 {n_claimable}"


# ===== UT-2：终态重建回执一致性 → 返回新任务 ID（非旧终态 task_id） =====

def test_ut2_terminal_rebuild_receipt_returns_new_task_id(setup_db, monkeypatch):
    from unittest.mock import MagicMock
    c = setup_db
    _mk_engine(c, 501, "codex-t", tag="coding")
    _mk_task(c, "t_old2", "failed", runtime_id=0, seq=9402)
    c.execute("INSERT INTO events (seq, repo_key, status) VALUES (9402, ?, 'failed')", (RK,))
    setup_db.commit()
    ev, svc = _common_patches(monkeypatch, plugin=False)
    monkeypatch.setattr(ev, "_load_event", lambda s: dict(_EVT, seq=9402))
    import src.api.session_store as sst
    from src.domains.runtime.engine import engine_select as esel
    monkeypatch.setattr(sst, "get_issue_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(esel, "pick_engine", lambda *a, **k: 501)

    # Issue #2547：入队后置校验要求新任务真实落库——桩须模拟 enqueue_task 成功语义
    def _enqueue_and_insert(**kwargs):
        c2 = setup_db.cursor()
        c2.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, agent_session_id, created_at, "
            "agent_type, event_seq, repo_key, issue_id, prompt) "
            "VALUES ('t_new_521', 'queued', 501, 's1', datetime('now'), 'coding', 9402, ?, '5', 'do work')",
            (RK,))
        setup_db.commit()
        return "t_new_521"

    monkeypatch.setattr(svc, "enqueue_task", MagicMock(side_effect=_enqueue_and_insert))

    res = ev.redispatch_event(9402, user={"username": "admin"})

    assert res["task_id"] == "t_new_521", f"终态重建回执应为新任务 ID，实际 {res['task_id']}"
    svc.enqueue_task.assert_called_once()
    old_row = c.execute("SELECT status FROM agent_tasks WHERE id='t_old2'").fetchone()
    assert old_row[0] == "failed", "旧终态行不被复活为可领取副本"


# ===== UT-3：local_only + queued → 同事务复用原行，不新建副本 =====

def test_ut3_local_only_queued_reuses_row(setup_db, monkeypatch):
    c = setup_db
    _mk_engine(c, 77, "local-w", tag="coding")
    _mk_task(c, "t_q3", "queued", runtime_id=77)
    setup_db.commit()
    ev, svc = _common_patches(monkeypatch, plugin=True)

    res = ev.redispatch_event(9401, local_only=True, user={"username": "admin"})

    assert res["task_id"] == "t_q3", f"local_only queued 重试应复用原行，实际 {res['task_id']}"
    assert res.get("local_only") is True
    svc.enqueue_task.assert_not_called(), "local_only queued 不得 enqueue 新任务"
    rows = c.execute("SELECT id, status, runtime_id FROM agent_tasks WHERE event_seq=9401").fetchall()
    assert len(rows) == 1 and rows[0][0] == "t_q3" and rows[0][1] == "queued"
    assert rows[0][2] == 77


# ===== UT-4：dispatched/running 回归 → 仍走 requeue，回执=原 task_id =====

def test_ut4_running_redispatch_still_requeues(setup_db, monkeypatch):
    c = setup_db
    _mk_task(c, "t_run4", "running", runtime_id=301, seq=9403)
    setup_db.commit()
    ev, svc = _common_patches(monkeypatch, plugin=False)
    monkeypatch.setattr(ev, "_load_event", lambda s: dict(_EVT, seq=9403))

    res = ev.redispatch_event(9403, user={"username": "admin"})

    assert res["task_id"] == "t_run4"
    svc.requeue_task.assert_called_once_with("t_run4")
    svc.enqueue_task.assert_not_called()


# ===== UT-5：领取竞态守卫 → 快照读为 queued 但行已被领取 → 409 无半状态 =====

def test_ut5_race_claimed_during_redispatch_409(setup_db, monkeypatch):
    from fastapi import HTTPException
    from unittest.mock import MagicMock
    c = setup_db
    _mk_engine(c, 301, "codex-w", tag="coding")
    # DB 行初始为 queued（进入 queued 复用分支）；get_task 读取快照时模拟窗口期内被引擎领取
    # （领取 = UPDATE status='running'），随后原子收敛 UPDATE ... WHERE status='queued' 落空
    _mk_task(c, "t_q5", "queued", runtime_id=0, pool_tag="coding", pool_eids="[301]")
    setup_db.commit()
    ev, svc = _common_patches(monkeypatch, plugin=True)
    _snap = {"id": "t_q5", "status": "queued", "runtime_id": 0, "pool_tag": "coding",
             "pool_engine_ids": "[301]", "repo_key": RK, "issue_id": "5", "user_id": 0,
             "agent_type": "coding", "agent_session_id": "s1", "issue_session_id": "is",
             "event_seq": 9401, "prompt": "p", "skill": "skillx", "event_type": "push",
             "account": "tester", "cwd": "/tmp/w", "runtime_session_id": "",
             "repo_gitcode_token": "", "server_url": "", "skill_id": 0}

    def _claim_during_read(tid):
        with svc.db_lock:
            svc.db.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (tid,))
            svc.db.commit()
        return dict(_snap)

    monkeypatch.setattr(svc, "get_task", MagicMock(side_effect=_claim_during_read))

    with pytest.raises(HTTPException) as ei:
        ev.redispatch_event(9401, user={"username": "admin"})
    assert ei.value.status_code == 409, "竞态窗口被领取 → 409 拒绝，无半状态"
    svc.enqueue_task.assert_not_called()
    # 行状态未被半改动（仍为领取后的 running）
    assert c.execute("SELECT status FROM agent_tasks WHERE id='t_q5'").fetchone()[0] == "running"
