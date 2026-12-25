"""LLM 未配置：任务级 blocked 标记（runtime 域 owner 写，幂等、不改 status/attempts）。

对应修复：缺凭据不再直接 fail + 烧 attempts，而是写结构化 blocked_reason 后回队；
配置恢复后下一轮认领自动覆盖，无需人工重置。
"""
import json

import pytest


@pytest.fixture()
def task_row(tmp_path, monkeypatch):
    """在真实 schema 上插一行 queued 任务（NOT NULL 列用空串/0 兜底）。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("PRAGMA table_info(agent_tasks)")
        cols = [r[1] for r in (c.fetchall() or [])]
        c.execute("PRAGMA table_info(agent_tasks)")
        info = c.fetchall() or []
        notnull = [r[1] for r in info if int(r[3] or 0) and r[4] in (None, "")]
        c.execute("DELETE FROM agent_tasks WHERE id=?", ("t_llm_marker",))
        fields = {"id": "t_llm_marker", "status": "queued", "attempts": 1, "errors": ""}
        for col in notnull:
            if col not in fields:
                fields[col] = ""
        names = ",".join(fields)
        ph = ",".join("?" for _ in fields)
        c.execute(f"INSERT INTO agent_tasks ({names}) VALUES ({ph})", tuple(fields.values()))
        db.commit()
    return "t_llm_marker"


def test_mark_blocked_appends_and_keeps_status(task_row):
    from src.domains.runtime.public import mark_task_llm_blocked
    from src.kernel.session_manager import db, db_lock
    out = mark_task_llm_blocked(task_row, reason="no_system_credential",
                                message="缺少系统 LLM 凭据",
                                hint="请在管理台配置 system LLM",
                                source="", engine_type="hermes", mode="system")
    assert out == "appended"
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT status,attempts,errors FROM agent_tasks WHERE id=?",
                        (task_row,)).fetchone()
    status, attempts, errors = row
    assert status == "queued" and attempts == 1, "blocked 标记不得改状态/attempts"
    errs = json.loads(errors)
    assert errs[-1]["error_code"] == "LLM_NOT_CONFIGURED"
    br = errs[-1]["blocked_reason"]
    assert br["schema"] == "grape.blocked_reason.v1"
    assert br["reason"] == "no_system_credential"
    assert br["auto_recover"] is True and br["action"] == "queue_wait"


def test_mark_blocked_is_idempotent(task_row):
    from src.domains.runtime.public import mark_task_llm_blocked
    assert mark_task_llm_blocked(task_row, reason="no_user_credential",
                                 message="m1", hint="h") == "appended"
    assert mark_task_llm_blocked(task_row, reason="no_user_credential",
                                 message="m1", hint="h") == "present"


def test_mark_blocked_updates_when_reason_changes(task_row):
    from src.domains.runtime.public import mark_task_llm_blocked
    from src.kernel.session_manager import db, db_lock
    mark_task_llm_blocked(task_row, reason="no_system_credential", message="m", hint="h")
    assert mark_task_llm_blocked(task_row, reason="no_user_credential",
                                 message="m2", hint="h") == "updated"
    with db_lock:
        c = db.cursor()
        errs = json.loads(c.execute("SELECT errors FROM agent_tasks WHERE id=?",
                                    (task_row,)).fetchone()[0])
    llm_entries = [e for e in errs if e.get("error_code") == "LLM_NOT_CONFIGURED"]
    assert len(llm_entries) == 1, "同类标记只保留一条（不堆积）"
    assert llm_entries[0]["blocked_reason"]["reason"] == "no_user_credential"
