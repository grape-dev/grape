# -*- coding: utf-8 -*-
"""Issue #6048：agent_tasks 创建/入队失败 fail-closed + 结构化归因回归。

覆盖验收：
1. 入队异常 → 事件 final=failed，failure_info.error_code=CREATE_TASK_FAILED；
2. _fail_event 自身写库失败 → 重试 + 补偿直写终态，不停留 running（ERROR+指标）；
3. sweeper 主/降级路径对已有结构化归因的事件不改写 result；缺失时补
   error_code=NO_TASK_ROW；
4. create_task_failed 指标 + 连续失败告警阈值。
"""
import json
import uuid

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:test/issue6048"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session",
                  "issue_agent_session", "agent_runtimes", "runtime_credentials"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'gitcode:test/issue6048%'")
            except Exception:
                pass
        c.execute("DELETE FROM devops_agent_session WHERE id LIKE 'sess-6048-%'")
        db.commit()


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def _append_event(status="running") -> int:
    from src.api.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="issue6048",
        issue_id="#6048", source="a2a", agent_type="coding", actor="tester",
        summary="issue6048", payload={}, status=status)


def _event_row(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result, failure_info, payload FROM events WHERE seq=?", (seq,))
        return c.fetchone()


def test_fail_event_writes_create_task_failed_error_code():
    from src.domains.runtime.pipeline.event_pipeline import _fail_event
    seq = _append_event()
    _fail_event(seq, "任务行创建失败", diag={
        "code": "CREATE_TASK_FAILED", "phase": "dispatch",
        "module": "event_pipeline._enqueue_pipeline_task",
        "first_frame": "event_pipeline.py:1:_enqueue_pipeline_task",
    })
    row = _event_row(seq)
    assert row[0] == "failed"
    assert row[1].startswith("[CREATE_TASK_FAILED]")
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "CREATE_TASK_FAILED"
    diag = json.loads(row[3] or "{}").get("_fail_diag") or {}
    assert diag.get("code") == "CREATE_TASK_FAILED"


def test_fail_event_write_failure_compensates(monkeypatch):
    """_fail_event 终态写库连抛 3 次 → 补偿直写 failed，不留 running。"""
    from src.domains.runtime.pipeline.event_pipeline import _fail_event
    seq = _append_event()

    def _boom(*a, **k):
        raise RuntimeError("模拟 DB 异常")

    monkeypatch.setattr("src.api.event_store.update_event_complete", _boom)
    _fail_event(seq, "写库失败补偿测试", diag={"code": "CREATE_TASK_FAILED"})
    row = _event_row(seq)
    assert row[0] == "failed", "写库重试耗尽后必须补偿直写 failed，不得停留 running"
    assert "写库失败补偿测试" in (row[1] or "")


def test_enqueue_exception_marks_create_task_failed(monkeypatch, tmp_path):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine import instances as inst
    from src.api import session_store as ss
    from src.domains.runtime import event_store as evs
    import src.kernel.prompt_builder as pb

    seq = _append_event()

    monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
    monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **k: "")
    monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
    monkeypatch.setattr(inst, "runtime_instance_name", lambda *a, **k: "coding-test")
    monkeypatch.setattr(ss, "get_or_create_agent_session", lambda *a, **k: {"id": "sess-6048-a"})
    monkeypatch.setattr(ss, "get_or_create_issue_session", lambda *a, **k: {"id": "isess-6048"})
    monkeypatch.setattr(ss, "guard_issue_session_pointer", lambda *a, **k: "")
    monkeypatch.setattr(evs, "update_event_config", lambda *a, **k: None)
    monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "prompt-6048")
    monkeypatch.setattr(pb, "resolve_task_server_env", lambda *a, **k: {})
    monkeypatch.setattr("src.api.event_archive.init_event_json", lambda *a, **k: None)

    def _raise(**kwargs):
        raise RuntimeError("INSERT INTO agent_tasks failed")

    monkeypatch.setattr("src.domains.runtime.engine.service.enqueue_task", _raise)

    tid = ep._enqueue_pipeline_task(
        _REPO, seq, "coding", "opencode", "", {"type": "a2a_event"},
        skill_id=0, skill_path="", runtime_id=1, issue_id="#6048")
    assert tid == ""
    row = _event_row(seq)
    assert row[0] == "failed"
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "CREATE_TASK_FAILED", fi
    assert "RuntimeError" in (fi.get("message") or ""), fi
    assert fi.get("first_frame"), "异常首帧应落库，便于排障"


def test_redispatch_enqueue_failure_marks_create_task_failed(monkeypatch):
    """三链之一：redispatch 入队失败 → 统一收口（CREATE_TASK_FAILED + 409/500）。"""
    from src.domains.runtime.routes import events as routes_events
    from fastapi import HTTPException

    seq = _append_event()

    def _raise(**kwargs):
        raise RuntimeError("redispatch enqueue boom")

    monkeypatch.setattr("src.domains.runtime.engine.service.enqueue_task", _raise)
    with pytest.raises(HTTPException) as ei:
        routes_events._enqueue_task_verified(
            seq, agent_session_id="sess-6048-r", runtime_id=1, event_seq=seq,
            issue_id="#6048", repo_key=_REPO, agent_type="coding", skill="",
            prompt="p", cwd="/tmp", env_extra={}, skill_path="", skill_id=0)
    assert ei.value.status_code == 500
    row = _event_row(seq)
    assert row[0] == "failed"
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "CREATE_TASK_FAILED", fi


def test_sweeper_preserves_existing_attribution():
    from src.domains.runtime.engine import cleanup
    seq = _append_event()
    _fi = {"error_type": "CREATE_TASK_FAILED", "phase": "dispatch",
           "message": "[CREATE_TASK_FAILED] 已有归因", "error_code": "CREATE_TASK_FAILED"}
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET result=?, failure_info=? WHERE seq=?",
                  ("[CREATE_TASK_FAILED] 已有归因", json.dumps(_fi), seq))
        db.commit()
    fixed = cleanup._recover_stuck_events([seq], {}, "2026-12-04T00:00:00+00:00")
    assert fixed == 1
    row = _event_row(seq)
    assert row[0] == "failed"
    assert row[1] == "[CREATE_TASK_FAILED] 已有归因", "已有归因不得被 sweeper 覆盖"
    assert json.loads(row[2] or "{}").get("error_code") == "CREATE_TASK_FAILED"


def test_sweeper_writes_no_task_row_code_when_missing():
    from src.domains.runtime.engine import cleanup
    seq = _append_event()
    fixed = cleanup._recover_stuck_events([seq], {}, "2026-12-04T00:00:00+00:00")
    assert fixed == 1
    row = _event_row(seq)
    assert row[0] == "failed"
    assert row[1] == cleanup._NO_TASK_TXT
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "NO_TASK_ROW", fi


def test_sweeper_only_marks_failed_without_overwriting_on_partial_attribution():
    """payload._fail_diag 存在但 result 为空 → 置 failed 且不覆盖（result 仍空）。"""
    from src.domains.runtime.engine import cleanup
    seq = _append_event()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps({"_fail_diag": {"code": "dispatch_failed"}}), seq))
        db.commit()
    fixed = cleanup._recover_stuck_events([seq], {}, "2026-12-04T00:00:00+00:00")
    assert fixed == 1
    row = _event_row(seq)
    assert row[0] == "failed"
    assert not row[1], "已有 _fail_diag 时不得用兜底文案覆盖 result"


def test_create_task_metrics_consecutive_alert(monkeypatch):
    from src.kernel import create_task_metrics as m
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False, "同一 registry 重复安装应幂等"
    m.reset_streaks()
    monkeypatch.setenv(m.ALERT_THRESHOLD_ENV, "3")
    m.observe_failure("enqueue_failed", _REPO)
    m.observe_failure("enqueue_failed", _REPO)
    obs = m.observe_failure("enqueue_failed", _REPO)
    assert obs["consecutive"] == 3 and obs["alert"] is True
    assert m.consecutive_failures(_REPO) == 3
    m.observe_success(_REPO)
    assert m.consecutive_failures(_REPO) == 0


def test_redact_summary_masks_tokens():
    from src.kernel.create_task_metrics import redact_summary
    out = redact_summary("boom tk_abc123secret Bearer xyz.abc")
    assert "tk_abc123secret" not in out
    assert "Bearer" not in out or "[REDACTED]" in out