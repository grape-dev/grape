"""Issue #4888：沙箱平台限流/资源耗尽与引擎自身失败分离。

覆盖：
- 结构化分类只认 failure_info.error_type/message + 130597/no more resource，业务
  result_text 含 throttled 不误判；
- fail_task 命中 sandbox_resource → 回队（queued）不判死；queued 收到迟到 failed 不覆盖；
- 健康分聚合排除 sandbox_resource 类别，历史订正后 17953/17954 可被 filter_healthy 选中；
- transient_retry 补齐 throttled/no more resource/130597 且 queued 视为已回队；
- 云端 probe 证据要求模板探测新鲜（心跳不能单独证明沙箱可执行）；
- 看板指标聚合 limit/throttle 计数。
"""
import inspect
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer
from src.domains.runtime.engine import sandbox_resource as sr
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import transient_retry as tr

TID = "t_4888_sandbox"
REPO = "gitcode:test/issue4888"


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for table, where, params in (
            ("agent_tasks", "id=?", (TID,)),
            ("events", "repo_key=?", (REPO,)),
        ):
            try:
                c.execute(f"DELETE FROM {table} WHERE {where}", params)
            except Exception:
                pass
        try:
            c.execute("DELETE FROM agent_runtimes WHERE id IN (48881,48882)")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN (48881,48882)")
        except Exception:
            pass
        db.commit()


def _seed_event(status="running", failure_info=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, failure_info) "
            "VALUES (?, ?, 'a2a_event', ?, ?)",
            (4888001, REPO, status, json.dumps(failure_info) if failure_info else None))
        db.commit()
    return 4888001


def _seed_task(status="running", *, event_seq=4888001, errors=None, runtime_id=0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, "
            "started_at, created_at, failure_category) "
            "VALUES (?, 'sess-4888', ?, ?, 'coding', 'a2a_event', ?, 'x', '', '{}', '{}', "
            "'#4888', 0, 1, 1, 'partial', ?, ?, NULL, "
            "'2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00', '')",
            (TID, runtime_id, REPO, status, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, exit_code, result_text, errors, failure_category "
            "FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _event_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, result FROM events WHERE seq=?", (4888001,)).fetchone()


def _errors():
    raw = _task_row()[3]
    try:
        return json.loads(raw) if raw else []
    except Exception:
        return []


# ── 分类 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("info,exit_code,infra,reason", [
    ({"error_type": "ProcessKilled", "phase": "terminated", "message": "throttled"},
     -1, True, sr.REASON_THROTTLED),
    ({"error_type": "ProcessKilled", "message": "CubeMaster 130597 no more resource"},
     -1, True, sr.REASON_PLATFORM_RESOURCE),
    ({"error_type": "ProcessExitError", "message": "no more resource"}, 1,
     True, sr.REASON_NO_MORE_RESOURCE),
    # 业务失败文本含 throttled，但非被终止 / 非平台资源码 → 不误赦免
    ({"error_type": "ProcessExitError", "message": "upstream throttled our quota"}, 1,
     False, ""),
])
def test_classify_structured_only(info, exit_code, infra, reason):
    cls = sr.classify_failure(info, exit_code=exit_code)
    assert cls["infra"] is infra
    if infra:
        assert cls["reason"] == reason


def test_classify_ignores_result_text_by_signature():
    """分类入口没有 result_text 参数：业务 result_text 含 throttled 不进入判定。"""
    import inspect
    params = inspect.signature(sr.classify_failure).parameters
    assert "result_text" not in params


def test_transient_patterns_cover_platform_resource_but_not_business_throttle():
    assert tr.classify_stream_failure(1, "sandbox process killed: throttled", False)["transient"]
    assert tr.classify_stream_failure(1, "CubeMaster 130597", False)["transient"]
    assert tr.classify_stream_failure(1, "no more resource", False)["transient"]
    assert not tr.classify_stream_failure(
        1, "the server was overloaded last week so we throttled the client", False)["transient"]


# ── fail_task 回队 / 幂等 ────────────────────────────────────

def test_fail_task_requeues_process_killed_throttled_without_failed():
    _seed_event()
    _seed_task()
    svc.fail_task(TID, "engine exit_code=-1, errors: throttled (sandbox killed)",
                  exit_code=-1)
    row = _task_row()
    assert row[0] == "queued", f"限流任务不得判死，实际 {row[0]}"
    assert row[1] is None and row[2] == ""
    ev = _event_row()
    assert ev[0] == "pending" and "回队重试" in (ev[1] or "")
    st = next(e for e in _errors() if isinstance(e, dict) and e.get("error_code") == sr.STATS_CODE)
    assert st["requeue_count"] == 1 and st["throttled_count"] == 1


def test_fail_task_requeues_130597_without_failed():
    _seed_event()
    _seed_task()
    svc.fail_task(TID, "engine exit_code=-1, errors: CubeMaster 130597 resource busy",
                  exit_code=-1)
    assert _task_row()[0] == "queued"


def test_queued_task_late_failed_not_overwritten():
    _seed_event(status="pending")
    _seed_task(status="queued")
    svc.fail_task(TID, "engine exit_code=-1, errors: throttled", exit_code=-1)
    assert _task_row()[0] == "queued", "queued 收到迟到 failed 不得覆盖终态"
    assert _event_row()[0] == "pending"


def test_business_failure_with_throttled_text_still_failed():
    _seed_event()
    _seed_task()
    svc.fail_task(TID, "业务任务输出含 throttled，但不是平台限流", exit_code=1)
    assert _task_row()[0] == "failed"


def test_transient_retry_queued_treated_as_already_requeued():
    _seed_task(status="queued")
    assert tr.retry_transient_task(TID, 1, "sandbox process killed: throttled") is True


# ── 健康分排除 / 历史订正 ───────────────────────────────────

def test_aggregate_excludes_sandbox_resource_failures():
    # 行形状随基线 Issue #4902 扩列：status, completed_at, exit_code, failure_category
    rows = [
        ("failed", "2026-01-01T00:00:00+00:00", -1, sr.FAILURE_CATEGORY),
        ("failed", "2026-01-01T00:00:00+00:00", -1, sr.FAILURE_CATEGORY),
        ("completed", "2026-01-01T00:00:00+00:00", 0, ""),
    ]
    agg = health_scorer._aggregate_task_rows(rows, "2020-01-01T00:00:00+00:00")
    assert agg["total"] == 1
    assert agg["failed"] == 0
    assert agg["completed"] == 1
    assert agg["consecutive_failures"] == 0


def test_historic_failed_corrected_and_filter_healthy_selects_engine():
    _seed_event(failure_info={"error_type": "ProcessKilled", "phase": "terminated",
                              "message": "throttled", "exit_code": -1})
    _seed_task(status="failed", runtime_id=48881)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
            "last_seen_at, probe_ok_streak, probe_last) "
            "VALUES (48881, 'sandbox-4888', 'online', 1, 1, ?, 0, '')",
            (datetime.now(timezone.utc).isoformat(),))
        db.commit()
    out = sr.correct_failed_tasks([48881])
    assert out["corrected"] == 1
    assert _task_row()[4] == sr.FAILURE_CATEGORY
    agg = health_scorer._fetch_task_stats(48881)
    assert agg["failed"] == 0 and agg["consecutive_failures"] == 0
    assert health_scorer.filter_healthy([48881]) == [48881]


def test_correct_failed_tasks_dry_run_does_not_write():
    _seed_event(failure_info={"error_type": "ProcessKilled", "message": "throttled"})
    _seed_task(status="failed")
    out = sr.correct_failed_tasks(dry_run=True)
    assert out["corrected"] == 1
    assert _task_row()[4] == ""


# ── 云端 probe 证据 ──────────────────────────────────────────

def test_cloud_probe_evidence_requires_fresh_template_probe():
    now = datetime.now(timezone.utc).isoformat()
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
                  "probe_ok_streak, probe_last) VALUES "
                  "(48881, 'cloud-fresh', 'online', 1, 1, 2, ?)", (now,))
        c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
                  "probe_ok_streak, probe_last) VALUES "
                  "(48882, 'cloud-stale', 'online', 1, 1, 2, ?)", (old,))
        db.commit()
    assert health_scorer._probe_evidence_streak(48881) == 2
    assert health_scorer._probe_evidence_streak(48882) == 0


# ── 看板指标 ─────────────────────────────────────────────────

def test_alerts_sandbox_resource_metrics_aggregates_counts():
    from src.domains.runtime import public as rt_public
    _seed_task(errors=[{
        "error_code": sr.STATS_CODE, "reason": sr.REASON_THROTTLED,
        "provider": "88-sandbox", "requeue_count": 3, "throttled_count": 2,
        "resource_count": 1, "last_seen_at": "2099-01-01T00:00:00+00:00",
    }])
    rows = rt_public.alerts_sandbox_resource_metrics("2000-01-01T00:00:00+00:00")
    hit = [r for r in rows if r[0] == REPO]
    assert hit and hit[0][1:] == (sr.REASON_THROTTLED, "88-sandbox", 3, 2, 1)


def test_cloud_worker_and_agent_use_structured_requeue_markers():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    cw = (root / "src/domains/runtime/engine/cloud_worker.py").read_text()
    ag = (root / "src/domains/runtime/engine/agent.py").read_text()
    assert '"_requeued": True' in cw and '"_infra": True' in cw
    assert '_result.get("_requeued")' in ag and '_result.get("_infra")' in ag


# ── PR #2481 复审 Required：probe 证据刷新节拍 ≤10 分钟自愈 SLA ───────────

def test_probe_retry_wait_accelerates_when_evidence_expires():
    """证据过期后重探节拍必须压到 ≤300s；证据新鲜时保留指数退避/1800s 封顶。

    行为口径（不是源码字符串）：`probe_retry_wait` 就是 `_probe_retry_loop` 每轮
    计算 sleep 秒数所用的函数，这里按「平台资源耗尽持续失败（证据永不刷新）」的真实
    时间线推进，直接验证 Issue #4888 验收「平台恢复后 10 分钟内自愈」。
    """
    from src.domains.runtime.engine.cloud_worker import probe_retry_wait

    TTL = sr.PROBE_EVIDENCE_TTL_SECONDS            # 600
    REFRESH = sr.probe_evidence_refresh_seconds()  # 300（硬上限）
    MAX_BACKOFF = 1800

    # 证据仍在 TTL 内（刚上报成功）：指数退避与 1800s 封顶照旧
    assert probe_retry_wait(pending=1, backoff=MAX_BACKOFF, evidence_age=10,
                            evidence_ttl=TTL, evidence_refresh=REFRESH) == MAX_BACKOFF
    # 证据过期：压到刷新上限（否则最坏等 1800s，远超 10 分钟 SLA）
    assert probe_retry_wait(pending=1, backoff=MAX_BACKOFF, evidence_age=TTL + 1,
                            evidence_ttl=TTL, evidence_refresh=REFRESH) == REFRESH
    # 看护态（pending=0）不走退避上限
    assert probe_retry_wait(pending=0, backoff=MAX_BACKOFF, evidence_age=1e9,
                            evidence_ttl=TTL, evidence_refresh=REFRESH) == MAX_BACKOFF
    # 硬上限：env 调大也不得把恢复探测推到 10 分钟之外
    assert probe_retry_wait(pending=1, backoff=MAX_BACKOFF, evidence_age=1e9,
                            evidence_ttl=TTL,
                            evidence_refresh=sr.probe_evidence_refresh_seconds()) <= 300

    # 时间线：每轮探测都失败 → 证据年龄 == 当前时刻，永不刷新
    timeline = [0.0]
    backoff = 120
    for _ in range(16):
        wait = probe_retry_wait(pending=1, backoff=backoff, evidence_age=timeline[-1],
                                evidence_ttl=TTL, evidence_refresh=REFRESH)
        timeline.append(timeline[-1] + wait)
        backoff = min(backoff * 2, MAX_BACKOFF)

    # 任意时刻平台恢复：下一次探测必须落在 10 分钟窗口内
    for recovery in (0.0, 90.0, 200.0, 480.0, 700.0, 1200.0, 2400.0):
        nxt = min(t for t in timeline if t >= recovery)
        assert nxt - recovery <= 600.0, (
            f"平台在 {recovery}s 恢复，下一次探测要等 {nxt - recovery}s——超出 10 分钟自愈 SLA")
    # 证据一旦过期（>TTL），节拍收敛到 ≤300s 并保持
    expired_gaps = [b - a for a, b in zip(timeline, timeline[1:]) if a >= TTL]
    assert expired_gaps and max(expired_gaps) <= REFRESH, expired_gaps


def test_probe_evidence_update_does_not_override_healthy():
    """probe 证据只写 probe_*，不得无条件把 healthy 改回 1（PR #2481 复审 Optional）。

    `healthy=1` 会覆盖注册链按 `llm_provider_ok=0` / backend 不可用置下的排除态，
    把本该不派发的引擎放回调度池——`healthy` 归既有 probe/capability 判定所有。
    """
    import inspect
    from src.domains.runtime.routes import runtime as rt
    _src = inspect.getsource(rt.sandbox_provider_report)
    _start = _src.index("probe_status='ok'")
    _stmt = _src[_start:_start + 240]
    _set_clause = _stmt.split("WHERE")[0]
    assert "healthy" not in _set_clause, (
        "probe 证据更新不得写 healthy（会覆盖 llm_provider/backend 的排除态）")
    assert "probe_last=?" in _set_clause and "probe_ok_streak=" in _set_clause


def test_probe_evidence_ttl_has_single_env_entry():
    """TTL 的 env 读取只有一个入口（sandbox_resource），health_scorer/cloud_worker 同源。"""
    from src.domains.runtime.engine import cloud_worker as cw
    assert health_scorer._PROBE_EVIDENCE_TTL_SECONDS == sr.PROBE_EVIDENCE_TTL_SECONDS
    assert "SANDBOX_PROBE_EVIDENCE_TTL_SECONDS" not in inspect.getsource(cw)
    assert "SANDBOX_PROBE_EVIDENCE_TTL_SECONDS" not in inspect.getsource(health_scorer)


# ── PR #2481 复审 Optional：订正后健康分重算落盘 ──────────────────

def _seed_cloud_engine(rid: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, credential_id, "
            "last_seen_at, probe_ok_streak, probe_last) "
            "VALUES (?, 'sandbox-4888', 'online', 1, 1, ?, 1, ?)",
            (rid, datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def _seed_persisted_score(rid: int, score: int, consecutive: int):
    """预置 runtime_health_scores 旧低分档（模拟上一轮刷新落下的污染分）。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_health_scores "
            "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
            "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rid, score, 4, 3, 1, consecutive, 0.75, "failed", 7,
             datetime.now(timezone.utc).isoformat()))
        db.commit()


def test_corrected_health_score_recomputed_from_persisted_row():
    """订正必须重算并覆盖 runtime_health_scores 持久化行，订正当轮即可被选中。

    回归的正是「只清内存缓存不清表」：`filter_healthy` 读的是持久化行，订正后若不
    force_refresh 落盘，会继续读到污染低分（最长等下一轮 60s 刷新）。
    """
    _seed_event(failure_info={"error_type": "ProcessKilled", "phase": "terminated",
                              "message": "throttled", "exit_code": -1})
    _seed_task(status="failed", runtime_id=48881)
    _seed_cloud_engine(48881)
    _seed_persisted_score(48881, score=0, consecutive=4)
    assert health_scorer.filter_healthy([48881]) == [], "预置污染档下应被排除"

    out = sr.correct_failed_tasks([48881])
    assert out["corrected"] == 1 and out["runtimes"] == [48881]
    with db_lock:
        _row = db.cursor().execute(
            "SELECT health_score, consecutive_failures FROM runtime_health_scores "
            "WHERE runtime_id=?", (48881,)).fetchone()
    assert _row is not None
    assert _row[0] >= health_scorer._HEALTH_THRESHOLD, f"持久化健康分未重算：{_row}"
    assert _row[1] == 0
    assert health_scorer.filter_healthy([48881]) == [48881], "订正当轮就必须可被选中"


def test_full_correction_recomputes_every_touched_engine():
    """全量订正（runtime_ids=None）同样要逐条重算——旧实现 `for rid in rids or []` 空转。"""
    _seed_event(failure_info={"error_type": "ProcessKilled", "message": "CubeMaster 130597"})
    _seed_task(status="failed", runtime_id=48881)
    _seed_cloud_engine(48881)
    _seed_persisted_score(48881, score=0, consecutive=4)
    out = sr.correct_failed_tasks()
    assert out["corrected"] == 1
    assert out["runtimes"] == [48881], "全量订正必须从订正行派生受影响引擎"
    with db_lock:
        _score = db.cursor().execute(
            "SELECT health_score FROM runtime_health_scores WHERE runtime_id=?",
            (48881,)).fetchone()[0]
    assert _score >= health_scorer._HEALTH_THRESHOLD


# ── PR #2481 复审 Nit：errors 列表不被整表切片丢弃 ─────────────────

def test_append_stats_preserves_unrelated_error_entries():
    _seed_event()
    _seed_task(errors=[{"error_code": "ENGINE_OFFLINE", "note": "keep-me"},
                       {"error_code": "OTHER_AUDIT", "note": "keep-me-too"}])
    svc.fail_task(TID, "engine exit_code=-1, errors: throttled", exit_code=-1)
    codes = [e.get("error_code") for e in _errors() if isinstance(e, dict)]
    assert "ENGINE_OFFLINE" in codes and "OTHER_AUDIT" in codes, codes
    assert sr.STATS_CODE in codes


# ── QA 第 6 轮 C1：禁止同域嵌套事务，回队写入与返回值一致性 ─────────────────

def test_stats_write_failure_does_not_roll_back_requeue_writes(monkeypatch):
    """C1 回归①：指标写失败（_append_stats 内部吞掉）不得回滚外层回队写入。

    旧缺陷形态：_append_stats 嵌套开第二个 transaction_for("runtime")，子事务异常
    rollback 连带回滚外层 agent_tasks.status='queued' / events.status='pending'，
    而 _requeue_for_infra 仍返回 True——回队静默失效。cursor 透传后指标写入与
    回队写同一事务：指标失败只丢指标条目（best-effort），回队照常提交。
    """
    _seed_event()
    _seed_task(status="running")
    _monkey_service_db(monkeypatch)
    # 让 _append_stats 的写入路径内部失败（其 except 吞掉 → 只丢指标，不外溢）
    monkeypatch.setattr(sr, "parse_errors", _raise_value_error)
    ok = sr._requeue_for_infra(TID, reason=sr.REASON_THROTTLED, provider="p1")
    assert ok is True, "回队主路径不受指标失败影响"
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "queued", "指标写失败不得回滚回队写入（C1：回队必须落库）"


def test_transaction_failure_reports_failure_not_success(monkeypatch):
    """C1 回归②：外层事务整体失败 → 必须返回 False（不得返回成功）。

    与①合起来钉死一致性不变量：返回 True ⟺ 写入已持久化。旧缺陷的
    「回滚了却返回 True」在单事务 + 异常传播下不再可能出现。
    """
    _seed_event()
    _seed_task(status="running")
    _monkey_service_db(monkeypatch)
    # _append_stats 直接抛穿（绕过其内部吞异常）→ 外层 transaction_for 回滚
    monkeypatch.setattr(sr, "_append_stats", _raise_runtime_error)
    ok = sr._requeue_for_infra(TID, reason=sr.REASON_THROTTLED, provider="p1")
    assert ok is False, "事务回滚时不得返回成功"
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (TID,)).fetchone()
    assert row[0] == "running", "返回 False 与写入回滚一致（无假成功）"


def test_append_stats_shares_outer_cursor_no_nested_transaction():
    """C1 静态守卫（AST 级，QA 双轨第 7 轮 CS8-03）：_append_stats 支持外层 cursor；
    _requeue_for_infra 内**每个** _append_stats 调用点都必须透传 cursor=c——
    子串断言删掉任一处调用仍绿，AST 计数才能钉死两处全部透传（防嵌套回退）。"""
    import ast as _ast

    src = inspect.getsource(sr._append_stats)
    assert "cursor=None" in src, "_append_stats 必须支持外层游标透传"
    # _append_stats 函数体内不得在游标透传分支再开 transaction_for（防回退嵌套）
    fn = _ast.parse(inspect.getsource(sr._append_stats)).body[0]
    tx_calls = [n for n in _ast.walk(fn)
                if isinstance(n, _ast.Call) and isinstance(n.func, _ast.Name)
                and n.func.id == "transaction_for"]
    assert len(tx_calls) <= 1, "_append_stats 只允许独立路径一处自建事务"
    req = inspect.getsource(sr._requeue_for_infra)
    tree = _ast.parse(req)
    calls = [n for n in _ast.walk(tree)
             if isinstance(n, _ast.Call) and getattr(n.func, "id", "") == "_append_stats"]
    assert len(calls) == 2, f"_requeue_for_infra 应恰有 2 处 _append_stats 调用，实际 {len(calls)}"
    for call in calls:
        kw = {k.arg for k in call.keywords}
        assert "cursor" in kw, "_requeue_for_infra 内每个 _append_stats 调用点都必须透传 cursor"
        # 透传的一侧是外层事务游标 c，不是字面量/None
        v = [k.value for k in call.keywords if k.arg == "cursor"][0]
        assert getattr(v, "id", None) == "c", "cursor 透传的必须是外层事务游标 c"


def test_correct_failed_tasks_reads_events_off_lock_and_chunked(monkeypatch):
    """C2 看护（QA 双轨第 7 轮 R1 + 第 8 轮 R2/R3）：批量订正的 events 读取必须
    发生在进程级 db_lock **之外**、且按块批取。正控（第 8 轮 R2）：探针计数
    下限 + events 批次数/每批绑定参数上限断言——`cursor_for` 被 monkeypatch 后
    若因局部 import 等价重构不再命中调用点，本用例必须红（防守卫空跑绿）。
    >500 行覆盖分块边界；插入行按本用例 ID 集回收（R3：不残留共享测试库）。"""
    import math
    from src.kernel import db_registry as _dbreg
    from src.kernel.session_manager import db_lock as _proc_lock

    lock_states: list = []
    event_queries: list = []          # 每次 events 查询的绑定参数数

    class _GuardCursor:
        def __init__(self):
            self._cur = db.cursor()

        def execute(self, sql, params=()):
            if "FROM events" in sql:
                event_queries.append(len(params) if isinstance(params, tuple) else 0)
            return self._cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class _GuardCtx:
        def __init__(self):
            pass

        def __enter__(self):
            if _proc_lock.acquire(blocking=False):
                _proc_lock.release()
                lock_states.append("free")
            else:
                lock_states.append("HELD")
            return _GuardCursor()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(_dbreg, "cursor_for", lambda domain, write=False: _GuardCtx())
    # 正控前提：探针真的替换了被调用对象（等价重构把局部 import 提到模块顶层时，
    # monkeypatch 目标不变仍命中 db_registry——若未来改 import 方式，此处断言守住
    # 「探针生效」本身，防止 lock_states 恒空导致的空跑绿）。
    assert _dbreg.cursor_for.__name__ != "cursor_for", "探针未生效（空跑绿风险）"

    _clean()
    _ids = [f"t_c2chk_{i}" for i in range(501, 521 + 500)]
    # >500 条带独立 event_seq 的 failed 行：覆盖分块边界（500/块）
    with db_lock:
        c = db.cursor()
        for i, tid in enumerate(_ids, start=501):
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, status, failure_info) "
                "VALUES (?, ?, 'a2a_event', 'running', NULL)", (i, REPO))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
                "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
                "errors, exit_code, started_at, created_at, failure_category) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, "s", 0, REPO, "coding", "a2a_event", "failed",
                 "", "", "{}", "{}", "#c2", 0, 0, 0, "", i, "[]", None,
                 None, "2026-12-02T00:00:00+00:00", ""))
        db.commit()
    try:
        out = sr.correct_failed_tasks(dry_run=True, runtime_ids=None)
        # R3：按插入集断言（下界），不耦合全局库状态里其它 failed+未分类行
        assert out["scanned"] >= len(_ids), \
            f"分块边界未覆盖：scanned={out['scanned']} < 插入 {len(_ids)}"
        # events 读取不得在进程锁被持有时进入（C2 主断言）
        assert "HELD" not in lock_states, \
            "events/任务行读取发生在进程级 db_lock 临界区内（C2 回归）"
        # R2 正控①：探针必须真实命中——1 次任务行读 + events 分块读，绝无零探针
        assert len(lock_states) >= 1 + math.ceil(len(_ids) / 500), \
            f"探针命中次数 {len(lock_states)} 低于预期（任务行读+分块读），守卫空跑"
        # R2 正控②：events 批次数与每批绑定参数上限（500/块防退化成单条不分块）
        assert len(event_queries) == math.ceil(len(_ids) / 500), \
            f"events 批次数 {len(event_queries)} != 预期分块数（按块批取被破坏）"
        assert event_queries and max(event_queries) <= 500, \
            f"单批绑定参数 {max(event_queries)} 超 500 上限"
    finally:
        # R3：按本用例插入集回收，不依赖 _clean() 的全局键（其不覆盖 t_c2chk_* 行）
        with db_lock:
            c = db.cursor()
            c.executemany("DELETE FROM agent_tasks WHERE id=?", [(t,) for t in _ids])
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
            db.commit()


def _raise_value_error(*_a, **_k):
    raise ValueError("simulated stats parse failure (swallowed by _append_stats)")


def _raise_runtime_error(*_a, **_k):
    raise RuntimeError("simulated hard failure inside outer transaction")


def _monkey_service_db(monkeypatch):
    """_requeue_for_infra 内 release_busy_slot/report_messages 走 service 的 db
    视图——指向与 session_manager 同一主库对象（本测试环境即进程主库）。"""
    monkeypatch.setattr(svc, "db", db)


def test_correct_failed_tasks_tolerates_non_numeric_event_seq():
    """双轨第 8 轮 CS8-02：脏 event_seq（SQLite INTEGER 列可存文本）只跳过该行，
    不中断全量订正；正常行照常订正，跳过计数落 warning（运维可见出口）。"""
    import logging as _logging

    _clean()
    _dirty_id, _ok_id = "t_c2dirty_1", "t_c2ok_1"
    with db_lock:
        c = db.cursor()
        # 正常行：结构化沙箱资源失败 → 应被订正
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, failure_info) "
            "VALUES (?, ?, 'a2a_event', 'running', ?)",
            (4888101, REPO, json.dumps({"error_type": "ProcessKilled",
                                       "message": "CubeMaster 130597"})))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_ok_id, "s", 0, REPO, "coding", "a2a_event", "failed",
             "", "", "{}", "{}", "#c2", 0, 0, 0, "", 4888101, "[]", None,
             None, "2026-12-02T00:00:00+00:00", ""))
        # 脏行：event_seq 非数值（历史脏数据）→ 跳过不抛
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_dirty_id, "s", 0, REPO, "coding", "a2a_event", "failed",
             "", "", "{}", "{}", "#c2", 0, 0, 0, "", "abc-not-a-seq", "[]", None,
             None, "2026-12-02T00:00:00+00:00", ""))
        db.commit()
    try:
        with mock.patch.object(sr.log, "warning") as _warn:
            out = sr.correct_failed_tasks(dry_run=False)
        # 正常行被订正；脏行不在 ids（跳过不中断）
        assert _ok_id in out["ids"], "正常行必须被订正（脏行不得拖垮全量）"
        assert _dirty_id not in out["ids"]
        # 跳过计数落 warning（可观测出口）
        _warns = " | ".join(str(_w.args) for _w in _warn.call_args_list)
        assert "non-numeric event_seq" in _warns, \
            "跳过计数必须落 warning，不得只在 debug 级（运维失明）"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id IN (?,?)", (_dirty_id, _ok_id))
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
            db.commit()


# ── QA 双轨第 8/9 轮 carry-over Required：CS7-06 / CS7-10 ─────────────────

def test_release_capacity_pinned_scan_runs_under_process_lock(monkeypatch):
    """CS7-06 看护：`_release_capacity_pinned_tasks` 的批量 JOIN 扫描必须在进程级
    db_lock 临界区内执行（SQLite 单连接共享拓扑下无锁批量读是线程不安全的）；
    容量判定在锁外，回池写回在 db_lock 临界区内（I5 措辞订正：共享连接下必要
    且正确），A7「不在锁内做慢工作」的意图不变。"""
    from src.kernel.session_manager import db_lock as _plock
    from src.kernel import db_registry as _dbreg
    from src.domains.runtime.engine import sandbox_capacity as _sc

    scan_lock_owned: list = []

    class _ScanCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=()):
            if "FROM agent_tasks t JOIN agent_runtimes" in sql:
                # RLock 同线程可重入，用 _is_owned 探真实持有
                scan_lock_owned.append(bool(_plock._lock._is_owned()))
            return self._cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    import contextlib as _cl
    _orig_cursor_for = _dbreg.cursor_for

    @_cl.contextmanager
    def _probe_cursor_for(domain, write=False):
        # 包装原 cursor_for（保真锁行为），只包一层探针游标
        with _orig_cursor_for(domain, write) as cur:
            yield _ScanCursor(cur)

    # 扫描现在走 cursor_for("runtime")（CS7-06 修法）——local 分支持 db_lock，
    # 探针经 db_registry 包装命中；写回路径仍走 svc._rt_db + db_lock（保持原样）。
    monkeypatch.setattr(_dbreg, "cursor_for", _probe_cursor_for)
    monkeypatch.setattr(_sc, "claim_capacity_block", lambda rid, rtype, rinfo: (True, "provider full"))
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=95061")
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
            "credential_id, provider, runtime_type, runtime_info) "
            "VALUES (95061, 'hermes:cube:p9:1', 'online', 1, 1, 63, 'cubesandbox', "
            "'cloud', '{\"provider_id\": \"p1\"}')")
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("t_pin_1", "s", 95061, REPO, "coding", "a2a_event", "queued",
             "", "", "{}", "{}", "#pin", 0, 0, 0, "", None, "[]", None,
             None, "2026-11-01T00:00:00+00:00", ""))
        db.commit()
    try:
        out = svc._release_capacity_pinned_tasks()
        assert out["scanned"] >= 1 and out["released"] == 1, \
            f"回池行为回归：{out}"
        assert scan_lock_owned and all(scan_lock_owned), \
            "批量 JOIN 扫描必须在 db_lock 临界区内执行（CS7-06：SQLite 单连接无锁读线程不安全）"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id='t_pin_1'")
            c.execute("DELETE FROM agent_runtimes WHERE id=95061")
            db.commit()


def test_append_stats_cas_retries_on_concurrent_write():
    """CS7-10 看护：独立读改写路径的丢失更新窗口已由 CAS 关闭——首次 UPDATE 因
    并发写入抢先（compare 不匹配）失败时，必须重读重试并最终落库，并发写入的
    条目不得被覆盖丢失。"""
    _clean()
    _seed_event()
    _seed_task(status="queued",
               errors=[{"error_code": "OTHER_AUDIT", "note": "concurrent-writer"}])
    selects: list = []

    class _CASCursor:
        """第一次 UPDATE 前先模拟并发写者改写 errors（CAS compare 必失配），
        之后透传真库——第二轮重读重试应成功且保留并发条目。"""
        def __init__(self):
            self._cur = db.cursor()
            self._update_calls = 0

        def execute(self, sql, params=()):
            if sql.startswith("SELECT errors FROM agent_tasks"):
                selects.append(1)
                return self._cur.execute(sql, params)
            if sql.startswith("UPDATE agent_tasks SET errors="):
                self._update_calls += 1
                if self._update_calls == 1:
                    # 并发写者抢先把 errors 改写成自己的条目（与初读值不同 → CAS 必失配）
                    self._cur.execute(
                        "UPDATE agent_tasks SET errors=? WHERE id=?",
                        (json.dumps([{"error_code": "OTHER_AUDIT",
                                      "note": "concurrent-writer-v2"}]), TID))
                return self._cur.execute(sql, params)
            return self._cur.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    out = sr._append_stats(TID, reason=sr.REASON_THROTTLED, provider="p1",
                            cursor=_CASCursor())
    assert out["throttled_count"] == 1
    assert len(selects) == 2, "CAS 首次失配后必须重读（重试生效）"
    codes = [e.get("error_code") for e in _errors() if isinstance(e, dict)]
    assert "OTHER_AUDIT" in codes, "并发写者的条目不得被覆盖丢失（丢失更新窗口）"
    assert sr.STATS_CODE in codes, "重试后本方指标条目必须落库"


# ── QA 双轨第 9 轮整改：CS7-02 / CS4-13 / CS3-08 ──────────────────────────

def test_reconcile_reads_provider_config_off_process_lock(monkeypatch):
    """CS7-02 看护：reconcile_cloud_max_concurrent 的 provider 配置读（mgmt 域跨域）
    必须在进程 db_lock **外**执行——mgmt 慢不得长期持锁拖住 claim/complete 热路径；
    批量扫描/逐行写回各走 cursor_for("runtime") 短临界区，收敛结果照常落库。"""
    from src.kernel.session_manager import db_lock as _plock
    from src.domains.runtime.engine import sandbox_capacity as _sc

    owned: list = []

    def _max_spy(pid):
        owned.append(bool(_plock._lock._is_owned()))
        return 2

    monkeypatch.setattr(_sc, "provider_max_sandboxes", _max_spy)
    monkeypatch.setattr(_sc, "_last_reconcile_ts", 0.0)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=48881")
        c.execute(
            "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
            "credential_id, provider, runtime_type, runtime_info, max_concurrent) "
            "VALUES (48881, 'hermes:cube:p9:1', 'online', 1, 1, 63, 'cubesandbox', "
            "'cloud', ?, 20)", ('{"provider_id": "p_cs702"}',))
        db.commit()
    try:
        out = _sc.reconcile_cloud_max_concurrent(force=True)
        assert out["scanned"] >= 1 and out["updated"] == 1, \
            f"锁域拆分不得破坏收敛行为: {out}"
        assert owned, "provider 配置读必须发生（否则收敛失去数据源）"
        assert not any(owned), \
            "provider 配置（mgmt 跨域读）不得在进程 db_lock 内执行（CS7-02）"
        with db_lock:
            row = db.execute(
                "SELECT max_concurrent FROM agent_runtimes WHERE id=48881").fetchone()
        assert row and row[0] == 2, f"收敛写回必须落库: {row}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id=48881")
            db.commit()


def test_release_capacity_pinned_dedupes_capacity_checks(monkeypatch):
    """CS4-13 看护：同 provider 的容量判定只跑一次——两个钉住在**同 provider
    不同引擎**上的任务，claim_capacity_block 只被调用 1 次，两个任务都回池；
    不同 provider 各判一次（去重键是 provider，不是引擎）。"""
    from src.domains.runtime.engine import sandbox_capacity as _sc

    calls: list = []

    def _spy(rid, rtype, rinfo):
        calls.append(rid)
        return (True, f"provider full engine={rid}")

    monkeypatch.setattr(_sc, "claim_capacity_block", _spy)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id IN (95061,95062,95063)")
        for rid in (95061, 95062, 95063):
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
                "credential_id, provider, runtime_type, runtime_info) "
                "VALUES (?, ?, 'online', 1, 1, 63, 'cubesandbox', 'cloud', ?)",
                (rid, f"hermes:cube:p{rid}:1",
                 '{"provider_id": "p_dup"}' if rid != 95063
                 else '{"provider_id": "p_other"}'))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
                "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
                "errors, exit_code, started_at, created_at, failure_category) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"t_dedup_{rid}", "s", rid, REPO, "coding", "a2a_event", "queued",
                 "", "", "{}", "{}", "#pin", 0, 0, 0, "", None, "[]", None,
                 None, "2026-11-01T00:00:00+00:00", ""))
        db.commit()
    try:
        out = svc._release_capacity_pinned_tasks()
        assert out["released"] == 3, f"三个钉住任务都应回池: {out}"
        assert sorted(calls) == [95061, 95063], \
            f"同 provider 只判一次、不同 provider 各判一次（CS4-13）: {calls}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_dedup_%'")
            c.execute("DELETE FROM agent_runtimes WHERE id IN (95061,95062,95063)")
            db.commit()


def test_priority_gate_caches_capacity_per_provider(monkeypatch):
    """CS4-02/CS7-02 看护（QA round-19 Required）：单次优先级判定内同 provider 的
    容量判定只算一次——两个同 provider 引擎 + 一个异 provider 引擎，
    claim_capacity_block 只被调 2 次（p_dup 一次 + p_other 一次），且缓存返回值
    与首判一致（blocked 口径不因引擎而异）。"""
    from src.domains.runtime.engine import sandbox_capacity as _sc

    calls: list = []

    def _spy(rid, rtype, rinfo):
        calls.append(rid)
        return (True, f"provider full engine={rid}")

    monkeypatch.setattr(_sc, "claim_capacity_block", _spy)
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id IN (95071,95072,95073)")
        for rid in (95071, 95072, 95073):
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
                "credential_id, provider, runtime_type, runtime_info) "
                "VALUES (?, ?, 'online', 1, 1, 63, 'cubesandbox', 'cloud', ?)",
                (rid, f"hermes:cube:p{rid}:1",
                 '{"provider_id": "p_dup"}' if rid != 95073
                 else '{"provider_id": "p_other"}'))
        db.commit()
    try:
        cache: dict = {}
        with db_lock:
            c = db.cursor()
            s1 = svc._engine_claim_capacity_state(c, 95071, cache)
            s2 = svc._engine_claim_capacity_state(c, 95072, cache)
            s3 = svc._engine_claim_capacity_state(c, 95073, cache)
        assert s1 == s2, f"同 provider 缓存返回须与首判一致: {s1} vs {s2}"
        assert s1[0] is True and s3[0] is True
        assert sorted(calls) == [95071, 95073], \
            f"同 provider 只判一次、不同 provider 各判一次: {calls}"
        assert set(cache) == {"p_dup", "p_other"}
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id IN (95071,95072,95073)")
            db.commit()


def _import_with_env(env_extra: dict, probe: str) -> "object":
    """子进程隔离验证模块 import 期 env 解析（模块常量在 import 时求值，
    进程内 reload service 风险大——service 顶层有连接/线程状态）。"""
    import subprocess
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(env_extra)
    return subprocess.run([sys.executable, "-c", probe], capture_output=True,
                          text=True, cwd=root, env=env, timeout=300)


def test_bad_capacity_env_values_do_not_break_import():
    """CS3-08 看护：容量相关 env 配成非数字（如 "300s"）不得让模块 import 失败
    ——sandbox_capacity / service 是路由与引擎启动依赖；坏值分别按「窗口未配置」
    （0.0，env-only 无硬默认口径）与默认 300 降级。"""
    r = _import_with_env(
        {"GRAPE_SANDBOX_REJECT_WINDOW_S": "300s",
         "SANDBOX_CAPACITY_PIN_RELEASE_S": "300s"},
        "from src.domains.runtime.engine import sandbox_capacity as sc\n"
        "from src.domains.runtime.engine import service as svc\n"
        "assert sc._REJECT_WINDOW_S == 0.0, sc._REJECT_WINDOW_S\n"
        "assert svc._CAPACITY_PIN_RELEASE_S == 300.0, svc._CAPACITY_PIN_RELEASE_S\n"
        "print('OK')\n")
    assert r.returncode == 0, \
        f"坏 env 值不得炸模块 import（CS3-08）: rc={r.returncode}\n{r.stderr[-800:]}"


def test_good_capacity_env_values_still_parse():
    """CS3-08 反向看护：合法 env 值照常解析（降级守卫不得吞掉正常配置），
    拒绝窗口下限 60s 防误配守卫保持生效。"""
    r = _import_with_env(
        {"GRAPE_SANDBOX_REJECT_WINDOW_S": "30",
         "SANDBOX_CAPACITY_PIN_RELEASE_S": "600"},
        "from src.domains.runtime.engine import sandbox_capacity as sc\n"
        "from src.domains.runtime.engine import service as svc\n"
        "assert sc._REJECT_WINDOW_S == 60.0, sc._REJECT_WINDOW_S\n"
        "assert svc._CAPACITY_PIN_RELEASE_S == 600.0, svc._CAPACITY_PIN_RELEASE_S\n"
        "print('OK')\n")
    assert r.returncode == 0, f"合法 env 不得被降级守卫误伤: {r.stderr[-800:]}"

def test_bad_env_values_do_not_break_resource_and_route_import():
    """CS3-08（QA round-21 Required）看护：SANDBOX_PROBE_EVIDENCE_TTL_SECONDS /
    RUNTIME_ATTRIBUTION_FALLBACK_LIMIT 配成非数字（如 "600s"）不得炸模块 import
    ——sandbox_resource 是 health_scorer/cloud_worker 依赖、routes.runtime 是路由链
    依赖；坏值须回落缺省 600/500（与 sandbox_capacity/service 容量 env 同口径）。"""
    r = _import_with_env(
        {"SANDBOX_PROBE_EVIDENCE_TTL_SECONDS": "600s",
         "RUNTIME_ATTRIBUTION_FALLBACK_LIMIT": "500s"},
        "from src.domains.runtime.engine import sandbox_resource as sr\n"
        "from src.domains.runtime.routes import runtime as rt\n"
        "assert sr.PROBE_EVIDENCE_TTL_SECONDS == 600, sr.PROBE_EVIDENCE_TTL_SECONDS\n"
        "assert rt._FALLBACK_TASK_SCAN_LIMIT == 500, rt._FALLBACK_TASK_SCAN_LIMIT\n"
        "print('OK')\n")
    assert r.returncode == 0, \
        f"坏 env 值不得炸模块 import（CS3-08 round-21）: rc={r.returncode}\n{r.stderr[-800:]}"


def test_good_env_values_still_parse_resource_and_route():
    """CS3-08 反向看护：上述两处合法 env 值照常解析（降级守卫不得吞正常配置）。"""
    r = _import_with_env(
        {"SANDBOX_PROBE_EVIDENCE_TTL_SECONDS": "900",
         "RUNTIME_ATTRIBUTION_FALLBACK_LIMIT": "900"},
        "from src.domains.runtime.engine import sandbox_resource as sr\n"
        "from src.domains.runtime.routes import runtime as rt\n"
        "assert sr.PROBE_EVIDENCE_TTL_SECONDS == 900, sr.PROBE_EVIDENCE_TTL_SECONDS\n"
        "assert rt._FALLBACK_TASK_SCAN_LIMIT == 900, rt._FALLBACK_TASK_SCAN_LIMIT\n"
        "print('OK')\n")
    assert r.returncode == 0, f"合法 env 不得被降级守卫误伤: {r.stderr[-800:]}"
