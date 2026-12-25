# -*- coding: utf-8 -*-
"""Issue #6048：agent_tasks 创建/入队失败 fail-closed + 结构化归因回归。

覆盖验收：
1. 入队异常 → 事件 final=failed，failure_info.error_code=CREATE_TASK_FAILED；
2. _fail_event 自身写库失败 → 重试 + 补偿直写终态，不停留 running（ERROR+指标）；
3. sweeper 主/降级路径对已有结构化归因的事件不改写 result；result 为空时按归因码
   补齐（终态⇔result 非空 #1503）；缺失时补 error_code=NO_TASK_ROW；
4. create_task_failed 指标 + 连续失败告警阈值；
5. _create_direct_task INSERT / 装配失败 fail-closed（活代码回归）；
6. a2a direct / remote 分支入队失败回执 failed、接管跳过仍回执 skipped。
"""
import json
import time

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
    from src.domains.runtime.event_store import append_event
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
    """R1 复审：在 cursor 层注入写库故障（非函数边界 patch），验证 _fail_event
    的 3 次重试 + 补偿直写路径在生产形态下真实可达，不留 running。

    此前 patch ``update_event_complete`` 抛错的用例绕过了其内部 ``except`` 吞异常，
    属伪阳性；这里让低层终态 ``UPDATE events SET status=...`` 前 3 次真实抛错，
    第 4 次（补偿直写）放行。
    """
    import src.domains.runtime.event_store as evs
    from src.domains.runtime.pipeline.event_pipeline import _fail_event

    seq = _append_event()
    _real_db = evs.db
    _state = {"fails": 3}

    class _FlakyCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=None):
            _norm = " ".join(str(sql or "").split()).upper()
            if _norm.startswith("UPDATE EVENTS SET STATUS=") and _state["fails"] > 0:
                _state["fails"] -= 1
                raise RuntimeError("模拟终态写库故障")
            return self._cur.execute(sql, params) if params is not None else self._cur.execute(sql)

        def __getattr__(self, item):
            return getattr(self._cur, item)

    class _FlakyDB:
        def cursor(self, *a, **k):
            return _FlakyCursor(_real_db.cursor(*a, **k))

        def __getattr__(self, item):
            return getattr(_real_db, item)

    monkeypatch.setattr(evs, "db", _FlakyDB())
    _fail_event(seq, "写库失败补偿测试", diag={"code": "CREATE_TASK_FAILED"})
    assert _state["fails"] == 0, "终态写入应经 3 次真实故障后进入补偿"
    row = _event_row(seq)
    assert row[0] == "failed", "写库重试耗尽后必须补偿直写 failed，不得停留 running"
    assert "写库失败补偿测试" in (row[1] or "")


def test_enqueue_exception_marks_create_task_failed(monkeypatch, tmp_path):
    import src.kernel.prompt_builder as pb
    from src.api import session_store as ss
    from src.domains.runtime import event_store as evs
    from src.domains.runtime.engine import instances as inst
    from src.domains.runtime.pipeline import event_pipeline as ep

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
    monkeypatch.setattr(pb, "resolve_task_server_env",
                        lambda *a, **k: {"GRAPE_SERVER_URL": "http://biz.6048"})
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
    assert "INSERT INTO agent_tasks failed" in (fi.get("message") or ""), fi
    assert fi.get("first_frame"), "异常首帧应落库，便于排障"


def test_redispatch_enqueue_failure_marks_create_task_failed(monkeypatch):
    """三链之一：redispatch 入队失败 → 统一收口（CREATE_TASK_FAILED + 409/500）。"""
    from fastapi import HTTPException

    from src.domains.runtime.routes import events as routes_events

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


def test_sweeper_fills_result_from_partial_attribution():
    """payload._fail_diag 存在但 result 为空 → 置 failed 并按归因码补齐 result。

    Issue #6048 复审：原实现只置 failed 留空 result，违反 event_store
    「终态 ⇔ result 非空」不变量（#1503）；现按 _fail_diag.code 补可读文案，
    且不覆盖已有非空 result。
    """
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
    assert row[1].startswith("[dispatch_failed] "), row[1]
    assert row[1].strip(), "终态事件 result 必须非空（#1503 不变量）"


def test_sweeper_does_not_overwrite_concurrent_result():
    """归因 SELECT 与兜底 UPDATE 之间的并发写入不得被兜底文案覆盖。"""
    from src.domains.runtime.engine import cleanup
    seq = _append_event()
    _real_read = cleanup._read_event_attribution

    def _read_then_concurrent_write(cursor, s):
        info = _real_read(cursor, s)
        if s == seq:  # 模拟另一写者已落真实归因（SELECT 之后、UPDATE 之前）
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE events SET status='failed', result=?, failure_info=? "
                          "WHERE seq=?",
                          ("[CREATE_TASK_FAILED] 并发归因", json.dumps(
                              {"error_type": "CREATE_TASK_FAILED", "error_code": "CREATE_TASK_FAILED"}), seq))
                db.commit()
        return info

    cleanup._read_event_attribution = _read_then_concurrent_write
    try:
        fixed = cleanup._recover_stuck_events([seq], {}, "2026-12-04T00:00:00+00:00")
    finally:
        cleanup._read_event_attribution = _real_read
    assert fixed == 0, "并发写者已收敛该行，本次兜底不应再计为修复"
    row = _event_row(seq)
    assert row[0] == "failed"
    assert row[1] == "[CREATE_TASK_FAILED] 并发归因", "兜底不得覆盖并发写入的真实 result"


def test_create_task_metrics_consecutive_alert(monkeypatch):
    from prometheus_client import CollectorRegistry

    from src.kernel import create_task_metrics as m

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

# ===== R4 复审：_create_direct_task 是活代码（scheduler / pr_merged_sre_retry /
# a2a_dispatch 三处调用），补 INSERT / 装配失败 + a2a direct 分支回归 =====


def test_create_direct_task_insert_failure_fails_event(monkeypatch):
    """direct 建任务 INSERT 失败 → 统一 fail-closed（事件 failed + CREATE_TASK_FAILED）。"""
    from src.api import session_store as ss
    from src.domains.runtime.pipeline import event_pipeline as ep

    seq = _append_event()
    monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
    monkeypatch.setattr(ss, "get_or_create_agent_session",
                        lambda *a, **k: {"id": "sess-6048-d"})
    monkeypatch.setattr("src.domains.runtime.event_store.update_event_config", lambda *a, **k: None)

    def _insert_boom(*a, **k):
        raise RuntimeError("INSERT INTO agent_tasks failed")

    monkeypatch.setattr(ep, "_task_insert_row", _insert_boom)

    tid = ep._create_direct_task(
        _REPO, seq, "coding", "opencode", "implementation", "", 1,
        {"type": "a2a_event", "issue_id": "#6048", "payload": {}}, "#6048")
    assert tid == ""
    row = _event_row(seq)
    assert row[0] == "failed"
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "CREATE_TASK_FAILED", fi
    assert "INSERT INTO agent_tasks failed" in (fi.get("message") or ""), fi


def test_create_direct_task_no_session_fails_event(monkeypatch):
    """direct 装配失败（无 agent_session_id）→ 统一 fail-closed，不留 running。"""
    from src.api import session_store as ss
    from src.domains.runtime.pipeline import event_pipeline as ep

    seq = _append_event()
    monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
    monkeypatch.setattr(ss, "get_or_create_agent_session", lambda *a, **k: {})
    monkeypatch.setattr("src.domains.runtime.event_store.update_event_config", lambda *a, **k: None)

    tid = ep._create_direct_task(
        _REPO, seq, "coding", "opencode", "implementation", "", 1,
        {"type": "a2a_event", "issue_id": "#6048", "payload": {}}, "#6048")
    assert tid == ""
    row = _event_row(seq)
    assert row[0] == "failed"
    fi = json.loads(row[2] or "{}")
    assert fi.get("error_code") == "CREATE_TASK_FAILED", fi


def _patch_a2a_legacy(monkeypatch, kind):
    from src.domains.runtime.engine import engine_select as es
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)
    monkeypatch.setattr(es, "pick_engine", lambda *a, **k: 42)
    monkeypatch.setattr(es, "engine_name", lambda *a, **k: "opencode")
    monkeypatch.setattr(es, "get_scene_pool_engine_ids", lambda *a, **k: [])
    monkeypatch.setattr(svc, "runtime_execution_kind", lambda rid: kind)
    return ep


def _mark_event_failed(seq, result="[CREATE_TASK_FAILED] 建任务失败"):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='failed', result=? WHERE seq=?", (result, seq))
        db.commit()


def test_a2a_direct_create_task_failure_returns_failed(monkeypatch):
    """a2a direct 分支：_create_direct_task 失败（事件 failed）→ 回执 failed，不是 skipped。"""
    from src.domains.runtime import a2a_dispatch as ad

    seq = _append_event()
    _mark_event_failed(seq)
    ep = _patch_a2a_legacy(monkeypatch, "direct")
    monkeypatch.setattr(ep, "_create_direct_task", lambda *a, **k: "")

    res = ad.run_a2a_dispatch(
        _REPO, seq, "coding", {"type": "a2a_event", "issue_id": "#6048", "payload": {}},
        skill_name="", issue_number="", repository="test/issue6048",
    )
    assert res["status"] == "failed", res
    assert res.get("seq") == seq


def test_a2a_remote_enqueue_failure_returns_failed(monkeypatch):
    """a2a remote 分支：_enqueue_pipeline_task 失败（事件 failed）→ 回执 failed。"""
    from src.domains.runtime import a2a_dispatch as ad

    seq = _append_event()
    _mark_event_failed(seq)
    ep = _patch_a2a_legacy(monkeypatch, "queue_remote")
    monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: "")

    res = ad.run_a2a_dispatch(
        _REPO, seq, "coding", {"type": "a2a_event", "issue_id": "#6048", "payload": {}},
        skill_name="", issue_number="", repository="test/issue6048",
    )
    assert res["status"] == "failed", res
    assert res.get("seq") == seq


def test_a2a_remote_takeover_still_returns_skipped(monkeypatch):
    """对照：入队返回空串但事件非 failed（接管跳过）→ 仍按 skipped 回执。"""
    from src.domains.runtime import a2a_dispatch as ad

    seq = _append_event(status="skipped_takeover")
    ep = _patch_a2a_legacy(monkeypatch, "queue_remote")
    monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: "")

    res = ad.run_a2a_dispatch(
        _REPO, seq, "coding", {"type": "a2a_event", "issue_id": "#6048", "payload": {}},
        skill_name="", issue_number="", repository="test/issue6048",
    )
    assert res["status"] == "skipped", res


# ===== R2 复审 CS-03：新行为补测试（env 回落 / 窗口过期归零 / 超限淘汰） =====


def test_create_task_metrics_env_invalid_falls_back(monkeypatch):
    """CS-03：env 非法值回落默认（不抛、不夹 0）。"""
    from src.kernel import create_task_metrics as m

    m.reset_streaks()
    monkeypatch.setenv(m.ALERT_THRESHOLD_ENV, "not-a-number")
    assert m.alert_threshold() == m.DEFAULT_ALERT_THRESHOLD
    monkeypatch.setenv(m.ALERT_THRESHOLD_ENV, "  ")
    assert m.alert_threshold() == m.DEFAULT_ALERT_THRESHOLD
    monkeypatch.setenv(m._STREAK_WINDOW_ENV, "abc")
    assert m._streak_window_s() == m._STREAK_WINDOW_S
    monkeypatch.setenv(m._STREAK_STATE_CAP_ENV, "oops")
    assert m._streak_state_cap() == m._STREAK_STATE_CAP


def test_create_task_metrics_window_expiry_resets_streak(monkeypatch):
    """CS-03：窗口过期后连续计数归零（时效语义，不是永久累计）。"""
    from src.kernel import create_task_metrics as m

    m.reset_streaks()
    monkeypatch.setenv(m._STREAK_WINDOW_ENV, "1")  # 窗口 1s
    m.observe_failure("insert_failed", _REPO)
    m.observe_failure("insert_failed", _REPO)
    assert m.consecutive_failures(_REPO) == 2
    fake_now = [time.monotonic() + 2.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: fake_now[0])
    assert m.consecutive_failures(_REPO) == 0, "窗口外计数必须归零"
    # 窗口过期后的下一次失败从 1 重新起算
    obs = m.observe_failure("insert_failed", _REPO)
    assert obs["consecutive"] == 1


def test_create_task_metrics_cap_force_evicts_oldest_when_all_fresh(monkeypatch):
    """CS-03：超限时按最旧时间戳强制淘汰至 cap（窗口内全新鲜也要淘汰最旧）。"""
    from src.kernel import create_task_metrics as m

    m.reset_streaks()
    cap = 16  # 与 env 下限一致，避免合法 env 值被夹紧改变测试口径
    monkeypatch.setenv(m._STREAK_STATE_CAP_ENV, str(cap))
    for i in range(cap + 5):
        m.observe_failure("insert_failed", f"{_REPO}/cap{i}")
    assert len(m._STREAKS) <= cap, "超限必须强制淘汰至 cap（全新鲜不能豁免）"
    assert f"{_REPO}/cap0" not in m._STREAKS, "最旧的键必须被淘汰"
    assert f"{_REPO}/cap{cap + 4}" in m._STREAKS, "最新的键必须保留"
