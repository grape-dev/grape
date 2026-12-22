"""Issue #6586：A2A 直投（未带 queue）与 queue=true 的失败口径一致。

覆盖验收：
- 未声明 queue 的直投遇「目标引擎不可达」→ 与 queue=true 同口径持久排队；
- 显式 queue=false 保留 #5418 即时失败语义，但失败事件必带结构化诊断；
- listener 异步派发失败同样按上述口径收口；
- 失败事件在 pipeline 视图无任务行时仍透出 failure_info / result_ref / 非空 logs。
"""
import asyncio
import json

import pytest

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/repo6586"
REPO_FULL = "owner/repo6586"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "agent_tasks", "event_active_guard",
                      "managed_repos", "agent_runtimes"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _append_event(status="running", agent_type="qa", payload=None):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id="#5", source="a2a", agent_type=agent_type, actor="owner/repo6586",
        summary="A2A: → qa",
        payload=payload or {"repository": REPO_FULL, "issue_number": "5",
                            "context": "Issue #6586 direct dispatch test"},
        status=status)


def _row(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, result, payload, failure_info FROM events WHERE seq=?",
            (seq,)).fetchone()
    if not row:
        return {}
    payload = {}
    try:
        payload = json.loads(row[2] or "{}")
    except Exception:
        payload = {}
    failure_info = {}
    try:
        failure_info = json.loads(row[3] or "{}")
    except Exception:
        failure_info = {}
    return {"status": row[0], "result": row[1] or "", "payload": payload,
            "failure_info": failure_info}


def _handoff_event(seq, *, queue_explicit=False, target="qa"):
    from src.api.event_bus import GrapeEvent, EventDomain
    return GrapeEvent(
        domain=EventDomain.AGENT, type="agent/handoff",
        repo_key=REPO_KEY, issue_id="#5", agent_type=target, seq=int(seq),
        payload={
            "target_agent": target, "node_id": target, "scene_id": "default",
            "queue": False, "queue_explicit": bool(queue_explicit),
            "evt": {"type": "a2a_event", "ref_seq": 0,
                    "payload": {"idempotency_key": "issue6586", "context": "c"}},
        },
    )


def _patch_no_engine(monkeypatch):
    import src.domains.runtime.a2a_dispatch as a2ad
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: None)


def test_direct_no_queue_no_engine_requeues_like_queue_true(monkeypatch):
    _clean()
    _patch_no_engine(monkeypatch)
    import src.domains.runtime.a2a_dispatch as a2ad

    seq = _append_event()
    result = a2ad.run_a2a_dispatch(
        REPO_KEY, seq, "qa", {"payload": {"issue_number": "5"}},
        runtime_id=0, issue_number="", queue_requested=False, queue_explicit=False)

    assert result.get("status") == "queued", result
    assert result.get("queued") is True
    row = _row(seq)
    assert row["status"] == "queued", row
    assert row["payload"]["_a2a_queue"]["state"] == "queued"


def test_explicit_queue_false_no_engine_keeps_fail_with_diag(monkeypatch):
    _clean()
    _patch_no_engine(monkeypatch)
    import src.domains.runtime.a2a_dispatch as a2ad

    seq = _append_event()
    result = a2ad.run_a2a_dispatch(
        REPO_KEY, seq, "qa", {"payload": {"issue_number": "5"}},
        runtime_id=0, issue_number="", queue_requested=False, queue_explicit=True)

    assert result.get("status") == "failed", result
    row = _row(seq)
    assert row["status"] == "failed", row
    assert row["result"], row
    diag = row["payload"].get("_fail_diag") or {}
    assert diag.get("code") == "a2a_no_available_engine", diag
    assert diag.get("phase") == "dispatch", diag
    assert diag.get("target_node") == "qa", diag
    assert diag.get("retryable") is True, diag
    assert diag.get("suggested_action"), diag
    fi = row["failure_info"]
    assert fi.get("error_code") == "a2a_no_available_engine", fi
    assert fi.get("retryable") is True, fi
    assert fi.get("suggested_action"), fi


def test_listener_direct_unreachable_requeues_without_compensation(monkeypatch):
    _clean()
    seq = _append_event()
    calls = []

    async def _failed_dispatch(**kwargs):
        calls.append(kwargs)
        return {"status": "failed", "node": "qa", "error": "no available engine"}

    monkeypatch.setattr("src.api.pipeline_executor.dispatch_node", _failed_dispatch)
    from src.domains.runtime.a2a_dispatch import _on_handoff_dispatch
    asyncio.run(_on_handoff_dispatch(_handoff_event(seq, queue_explicit=False)))

    row = _row(seq)
    assert row["status"] == "queued", row
    assert row["payload"]["_a2a_queue"]["state"] == "queued", row
    assert len(calls) == 1, "引擎不可达应直接排队，不再消耗自动补偿"


def test_listener_explicit_queue_false_fails_with_diag(monkeypatch):
    _clean()
    seq = _append_event()

    async def _failed_dispatch(**kwargs):
        return {"status": "failed", "node": "qa", "error": "no available engine"}

    monkeypatch.setattr("src.api.pipeline_executor.dispatch_node", _failed_dispatch)
    monkeypatch.setattr(
        "src.domains.runtime.engine.a2a_dispatch_compensate.claim_dispatch_compensation",
        lambda *a, **k: False)
    from src.domains.runtime.a2a_dispatch import _on_handoff_dispatch
    asyncio.run(_on_handoff_dispatch(_handoff_event(seq, queue_explicit=True)))

    row = _row(seq)
    assert row["status"] == "failed", row
    assert "no available engine" in row["result"], row
    diag = row["payload"].get("_fail_diag") or {}
    assert diag.get("code") == "a2a_dispatch_failed", diag
    assert diag.get("phase") == "dispatch", diag
    assert diag.get("target_node") == "qa", diag
    assert diag.get("retryable") is True, diag
    assert diag.get("suggested_action"), diag
    assert row["failure_info"].get("retryable") is True, row["failure_info"]


def test_failed_event_pipeline_has_diag_and_result_ref_without_task():
    from src.domains.runtime.routes.issues import _pipeline_from_events
    from src.domains.runtime.pipeline_status import enrich_pipeline_business_status

    seq = 6586001
    events = [{
        "seq": seq, "agent_type": "qa", "event_type": "a2a_event",
        "status": "failed", "created_at": "2026-12-10T00:00:00+00:00",
        "completed_at": "2026-12-10T00:00:03+00:00", "runtime": "", "skill": "",
        "summary": "A2A: → qa",
        "result": "[a2a_dispatch_failed] A2A 交办派发失败：no available engine",
        "exit_code": 1,
        "failure_info": {
            "error_type": "a2a_dispatch_failed", "error_code": "a2a_dispatch_failed",
            "phase": "dispatch", "phase_label": "派发阶段",
            "message": "A2A 交办派发失败：no available engine",
            "retryable": True, "suggested_action": "确认目标引擎在线后重试",
        },
        "logs": [],
    }]
    pipeline = _pipeline_from_events(REPO_KEY, "#5", events)
    enrich_pipeline_business_status(pipeline, "qa", "processing")

    seg = pipeline["segments"][0]
    out = seg["output"]
    assert out["failure_info"]["error_code"] == "a2a_dispatch_failed", out
    assert out["result_ref"]["status"] == "available", out["result_ref"]
    assert "no available engine" in out["result_ref"]["summary"], out["result_ref"]
    assert seg["logs"] and "no available engine" in seg["logs"][0], seg["logs"]


def test_endpoint_top_level_queue_false_is_explicit(monkeypatch):
    """端点 body 顶层 queue=false 视为显式（model_fields_set），保留即时失败；
    同请求未声明 queue 则与 queue=true 同口径转持久排队。"""
    from fastapi.testclient import TestClient
    from src.api.main import app

    _clean()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?, 'owner', 'repo6586', ?)", (REPO_KEY, REPO_FULL))
        db.commit()
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    monkeypatch.delenv("DEVOPS_EXECUTION_MODE", raising=False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: None)
    client = TestClient(app)
    base = {"agent": "qa", "payload": {
        "repository": REPO_FULL, "account": REPO_FULL,
        "issue_number": "5", "context": "c"}}

    explicit = client.post("/api/a2a", json=dict(base, queue=False))
    assert explicit.json().get("status") == "failed", explicit.text

    _clean()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?, 'owner', 'repo6586', ?)", (REPO_KEY, REPO_FULL))
        db.commit()
    undeclared = client.post("/api/a2a", json=base)
    assert undeclared.json().get("status") == "queued", undeclared.text


def test_endpoint_top_level_exception_returns_failed_envelope(monkeypatch):
    """Issue #7269：兜底 except 不得把内部异常吞成 status=ok+seq=0 假成功。

    注入 TypeError 时响应体必须可机检出 `status=failed`、`error_code` 与
    `reason`（异常类型:摘要）。
    """
    from fastapi.testclient import TestClient
    from src.api.main import app

    _clean()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?, 'owner', 'repo6586', ?)", (REPO_KEY, REPO_FULL))
        db.commit()
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    monkeypatch.delenv("DEVOPS_EXECUTION_MODE", raising=False)

    def _raise_type_error(*a, **k):
        raise TypeError("'int' object has no attribute 'get'")

    monkeypatch.setattr(
        "src.domains.runtime.routes.webhook.run_a2a_dispatch", _raise_type_error)
    client = TestClient(app)
    body = {"agent": "qa", "queue": False, "payload": {
        "repository": REPO_FULL, "account": REPO_FULL,
        "issue_number": "5", "context": "c"}}

    resp = client.post("/api/a2a", json=body)
    data = resp.json()
    assert data.get("status") == "failed", resp.text
    assert data.get("ok") is False, resp.text
    assert data.get("error_code") == "a2a_dispatch_exception", resp.text
    assert "TypeError" in str(data.get("reason") or ""), resp.text
    assert data.get("handoff_result") == "failed", resp.text
