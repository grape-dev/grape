"""Issue #4412：静默停摆可观测性与恢复（阻塞分类 / 三分进展 / stalled / 通知留痕 / 重试）。

验收对齐 Spec（评论 203857745）：
- 阻塞类错误（401/403/缺配置）分类为结构化 blocked_reason，含修复指引；
- 三分进展（设备健康 / 日志连接 / 有效进展）+ 阶段链 + 最后有效进展 + 心跳；
- stalled 只按有效进展信号判定，长耗时工具命令阈值放大（不误判长计算）；
- 时间线留痕与多级通知幂等；retry_preview 保留 Issue/PR/输入/历史 attempt，
  幂等键同轮稳定。
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import stall_observe as so
from src.domains.runtime import pipeline_status as ps

RK = "gitcode:issue4412/stall"
SEQ_BASE = 94412


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i4412_%'")
            c.execute("DELETE FROM task_messages WHERE task_id LIKE 't_i4412_%'")
            c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_STALL_TIMEOUT", "RUNTIME_STALL_OBSERVE_ENABLED",
              "RUNTIME_BLOCKED_OBSERVE_ENABLED", "GRAPE_TASK_TIMEOUT_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(tid, seq, *, status="running", started_secs_ago=900, runtime_id=7,
               errors=None, attempts=0, env_extra="{}", skill="coding", agent_type="coding",
               issue_id="#4412", cwd="/tmp/ws"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, skill, event_seq, issue_id, started_at, "
            "errors, attempts, stream_ended) "
            "VALUES (?,?,?,?,?,?, 'p', ?, '', ?, ?, ?, ?, ?, ?, ?, 0)",
            (tid, "s-" + tid, runtime_id, RK, agent_type, status, cwd, env_extra, skill, seq,
             issue_id, _iso_ago(started_secs_ago),
             json.dumps(errors) if errors is not None else "", attempts))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,'a2a_event',?,'running','A2A: → coding','')",
            (seq, RK, agent_type))
        db.commit()


def _seed_message(tid, seq, secs_ago, mtype="text", tool="", input_json="", content="x"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (tid, seq, mtype, tool, content, input_json, _iso_ago(secs_ago)))
        db.commit()


def _timeline_events(event_type):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT status, summary FROM events WHERE repo_key=? AND event_type=? "
            "ORDER BY seq", (RK, event_type)).fetchall()
    return rows


def _task_errors(tid):
    with db_lock:
        row = db.cursor().execute("SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    try:
        return json.loads(row[0]) if row and row[0] else []
    except Exception:
        return []


# ── 阻塞分类 ──────────────────────────────────────────────────

class TestBlockedClassification:
    def test_credential_401(self):
        r = so.classify_blocking_error("git clone failed: 401 Unauthorized", exit_code=-1,
                                       phase="coding", agent_type="coding", engine="e1")
        assert r and r["kind"] == so.BLOCK_KIND_CREDENTIAL
        assert r["http_status"] == 401
        assert r["error_code"] == "BLOCKED_CREDENTIAL"
        assert r["retryable"] is False
        assert "重新绑定" in r["fix_hint"]
        assert r["phase"] == "coding" and r["engine"] == "e1"

    def test_permission_403(self):
        r = so.classify_blocking_error("API returned 403 Forbidden")
        assert r and r["kind"] == so.BLOCK_KIND_PERMISSION
        assert r["error_code"] == "BLOCKED_PERMISSION"

    def test_missing_config(self):
        r = so.classify_blocking_error(
            "dependency check failed: skill not configured; repo_key is empty")
        assert r and r["kind"] == so.BLOCK_KIND_CONFIG

    def test_workspace_unavailable(self):
        r = so.classify_blocking_error("[workspace_unavailable] Issue #4 git worktree 创建失败")
        assert r and r["kind"] == so.BLOCK_KIND_WORKSPACE

    def test_issue_number_not_401(self):
        assert so.classify_blocking_error("fixes #401 but build failed on tests") is None

    def test_bare_number_counts_not_blocking(self):
        # QA #4412 第二轮：裸数字 401/403 不得判 blocked（瞬时构建/测试失败误判）。
        assert so.classify_blocking_error("401 tests failed") is None
        assert so.classify_blocking_error("pytest: 403 files failed") is None

    def test_number_with_context_is_blocking(self):
        assert (so.classify_blocking_error("HTTP 401 from remote") or {})["kind"] \
            == so.BLOCK_KIND_CREDENTIAL
        assert (so.classify_blocking_error("git push exit code 401") or {})["kind"] \
            == so.BLOCK_KIND_CREDENTIAL
        assert (so.classify_blocking_error("API error 403 from upstream") or {})["kind"] \
            == so.BLOCK_KIND_PERMISSION

    def test_non_blocking_returns_none(self):
        assert so.classify_blocking_error("task timed out after 7200s") is None
        assert so.classify_blocking_error("") is None

    def test_notification_text_contains_fix_hint(self):
        r = so.classify_blocking_error("401 Unauthorized")
        text = so.build_blocked_notification_text(r, repo_key=RK, issue_number=4412)
        assert "任务已阻塞" in text and "修复指引" in text and "重新绑定" in text


# ── 三分进展 / 阶段链 ─────────────────────────────────────────

class TestProgressSnapshot:
    def _task(self, **kw):
        t = {"id": "t_i4412_p", "status": "running", "started_at": _iso_ago(900),
             "cwd": "/tmp/ws", "heartbeat_at": _iso_ago(5)}
        t.update(kw)
        return t

    def test_effective_progress_and_phase_chain(self):
        msgs = [
            {"type": "text", "created_at": _iso_ago(600), "seq": 1},
            {"type": "tool_use", "tool": "bash", "input_json": '{"cmd":"ls"}',
             "created_at": _iso_ago(60), "seq": 2},
        ]
        snap = so.compute_progress_snapshot(
            self._task(), msgs,
            {"healthy": 1, "status": "online", "last_seen_at": _iso_ago(3)})
        assert snap["effective_progress"]["count"] == 2
        assert snap["effective_progress"]["last_type"] == "tool_use"
        assert snap["effective_silent_sec"] <= 70
        assert snap["device_health"]["healthy"] is True
        assert snap["log_connected"] is True
        assert snap["heartbeat_at"]
        phases = {p["phase"]: p["status"] for p in snap["phase_chain"]}
        assert phases[so.PHASE_TOOL] == "active"
        assert phases[so.PHASE_QUEUED] == "completed"

    def test_no_messages_means_no_progress(self):
        snap = so.compute_progress_snapshot(self._task(), [])
        assert snap["effective_progress"]["count"] == 0
        assert snap["effective_silent_sec"] >= 890
        # QA #4412 第二轮：无消息流证据不得冒充「日志通道已连接」。
        assert snap["log_connected"] is False

    def test_blocked_phase_chain_has_no_active(self):
        # QA #4412 第二轮：blocked 是终态，阶段链不得固定停在 queued active。
        t = self._task(status="blocked", started_at=_iso_ago(900))
        snap = so.compute_progress_snapshot(t, [])
        phases = {p["phase"]: p["status"] for p in snap["phase_chain"]}
        assert "active" not in phases.values()
        assert phases[so.PHASE_QUEUED] == "completed"
        assert phases[so.PHASE_PICKED] == "completed"

    def test_stall_reason_distinguishes_signal_source(self):
        # 仅日志连接（设备心跳未知/不健康）→ log_without_progress，不再恒 heartbeat。
        snap = {"status": "running", "effective_silent_sec": 900,
                "device_health": {"known": True, "healthy": 0},
                "log_connected": True,
                "effective_progress": {}}
        r = so.evaluate_stall(snap, threshold_sec=600)
        assert r["stalled"] is True and r["reason"] == so.STALL_REASON_LOG_ONLY


# ── stalled 判定 ─────────────────────────────────────────────

class TestStalled:
    def _snap(self, silent, status="running", healthy=True, connected=True,
              long_running=False):
        return {"status": status, "effective_silent_sec": silent,
                "device_health": {"healthy": healthy}, "log_connected": connected,
                "effective_progress": {"long_running_hint": long_running}}

    def test_heartbeat_connected_but_no_progress_is_stalled(self):
        r = so.evaluate_stall(self._snap(900), threshold_sec=600)
        assert r["stalled"] is True
        assert r["reason"] == so.STALL_REASON_HEARTBEAT_ONLY

    def test_recent_effective_progress_not_stalled(self):
        assert so.evaluate_stall(self._snap(120), threshold_sec=600)["stalled"] is False

    def test_non_running_not_stalled(self):
        assert so.evaluate_stall(self._snap(900, status="completed"),
                                 threshold_sec=600)["stalled"] is False

    def test_long_running_tool_extends_threshold(self):
        base = 600.0
        assert so.effective_threshold(self._snap(900, long_running=True), base) == base * 4.0
        # 900s 在放大阈值（2400s）内 → 不误判长计算
        assert so.evaluate_stall(self._snap(900, long_running=True),
                                 threshold_sec=so.effective_threshold(
                                     self._snap(900, long_running=True), base))["stalled"] is False


# ── 配置链 ───────────────────────────────────────────────────

class TestConfig:
    def test_default(self):
        assert so.stall_threshold_sec({"skill": "s", "repo_key": "r"}, cfg={}) \
            == (so.DEFAULT_STALL_THRESHOLD_SEC, "default")

    def test_task_env_wins(self):
        t = {"skill": "s", "repo_key": "r",
             "env_extra": json.dumps({"RUNTIME_STALL_TIMEOUT": "120"})}
        assert so.stall_threshold_sec(t, cfg={"stall_timeout_sec": 900}) == (120.0, "task-env")

    def test_per_skill_override(self):
        cfg = {"per_skill": {"slow": {"stall_timeout_sec": 1200}}}
        assert so.stall_threshold_sec({"skill": "slow", "repo_key": "r"}, cfg=cfg)[0] == 1200.0

    def test_invalid_falls_back(self):
        cfg = {"stall_timeout_sec": -1}
        assert so.stall_threshold_sec({"skill": "s", "repo_key": "r"}, cfg=cfg) \
            == (so.DEFAULT_STALL_THRESHOLD_SEC, "default")

    def test_observe_switch(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_STALL_OBSERVE_ENABLED", "0")
        assert so.stall_observe_enabled(cfg={}) is False


# ── 阻塞收口 / 时间线与通知 ──────────────────────────────────

class TestBlockedHandling:
    def test_handle_writes_diagnostic_and_timeline(self, monkeypatch):
        tid, seq = "t_i4412_blocked", SEQ_BASE + 1
        _seed_task(tid, seq)
        calls = []
        monkeypatch.setattr(so, "record_observability_timeline",
                            lambda **kw: calls.append(("timeline", kw)) or 1)
        monkeypatch.setattr(so, "dispatch_observability_notification",
                            lambda **kw: calls.append(("notify", kw)) or {})
        reason = so.maybe_handle_blocked_failure(tid, {"id": tid, "repo_key": RK,
                                                       "issue_id": "#4412",
                                                       "agent_type": "coding"},
                                                 "401 Unauthorized", -1)
        assert reason and reason["kind"] == so.BLOCK_KIND_CREDENTIAL
        errs = _task_errors(tid)
        assert any(e.get("error_code") == "BLOCKED_CREDENTIAL" for e in errs if isinstance(e, dict))
        assert [c[0] for c in calls] == ["timeline", "notify"]
        # 幂等：第二次不再写诊断/重复留痕
        calls.clear()
        so.maybe_handle_blocked_failure(tid, {"id": tid, "repo_key": RK,
                                               "issue_id": "#4412"}, "401 Unauthorized", -1)
        errs2 = _task_errors(tid)
        assert sum(1 for e in errs2 if isinstance(e, dict)
                   and e.get("error_code") == "BLOCKED_CREDENTIAL") == 1
        # QA #4412 第二轮：诊断已存在时不得重复留痕/通知（幂等自洽）。
        assert calls == []

    def test_extract_blocked_reason_from_errors(self):
        raw = json.dumps([{"error_code": "BLOCKED_PERMISSION",
                           "blocked_reason": {"kind": "permission", "message": "403"}}])
        assert ps.extract_blocked_reason(raw)["kind"] == "permission"
        assert ps.extract_blocked_reason("not-json") == {}


# ── stalled 巡检（观测不改派 + 同一停滞期幂等） ───────────────

class TestStallSweep:
    def test_detects_and_is_idempotent(self, monkeypatch):
        tid, seq = "t_i4412_stall", SEQ_BASE + 10
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_message(tid, 1, 900)
        monkeypatch.setattr(so, "_runtime_for",
                            lambda rid: {"healthy": 1, "status": "online",
                                         "last_seen_at": _iso_ago(5)})
        notified = []
        monkeypatch.setattr(so, "dispatch_observability_notification",
                            lambda **kw: notified.append(kw) or {})
        n = so.sweep_stall_observability(now_epoch=time.time())
        assert n >= 1
        codes = [e.get("error_code") for e in _task_errors(tid) if isinstance(e, dict)]
        assert "STALL_DETECTED" in codes
        assert len(notified) == 1
        # QA #4412 第二轮：running 任务未失败，时间线 status 用 running（非终态），
        # 不得计入失败节点/红卡统计。
        stalled_rows = _timeline_events(so.EVENT_TYPE_STALLED)
        assert stalled_rows and all(r[0] == "running" for r in stalled_rows)
        # 同一停滞期（last_effective_at 未变）不重复留痕/通知
        assert so.sweep_stall_observability(now_epoch=time.time()) == 0
        assert len(notified) == 1

    def test_blocked_error_stream_observed_while_running(self, monkeypatch):
        # QA #4412 第二轮 Spec 兜底：running 任务错误流出现 401 → ≤一个巡检周期
        # 内留痕/通知一次（只观测，不改派、不写终态）。
        tid, seq = "t_i4412_blkhint", SEQ_BASE + 13
        _seed_task(tid, seq, started_secs_ago=90)
        _seed_message(tid, 1, 30, mtype="error", content="git push: HTTP 401 Unauthorized")
        monkeypatch.setattr(so, "_runtime_for", lambda rid: {})
        notified = []
        monkeypatch.setattr(so, "dispatch_observability_notification",
                            lambda **kw: notified.append(kw) or {})
        assert so.sweep_stall_observability(now_epoch=time.time()) == 0  # 非 stalled
        rows = _timeline_events(so.EVENT_TYPE_BLOCKED)
        assert rows and all(r[0] == "running" for r in rows)
        assert len(notified) == 1
        with db_lock:
            st = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert st and st[0] == "running"  # 不写终态
        # 同一错误消息时间戳不重复留痕/通知
        so.sweep_stall_observability(now_epoch=time.time())
        assert len(notified) == 1
        assert len(_timeline_events(so.EVENT_TYPE_BLOCKED)) == 1
        # QA 复评判断项：同一轮内新增不同时间戳的同类错误不重复告警（无通知风暴）
        _seed_message(tid, 2, 5, mtype="error",
                      content="git push retry: HTTP 401 Unauthorized")
        so.sweep_stall_observability(now_epoch=time.time())
        assert len(notified) == 1
        assert len(_timeline_events(so.EVENT_TYPE_BLOCKED)) == 1

    def test_recent_progress_not_stalled(self, monkeypatch):
        tid, seq = "t_i4412_active", SEQ_BASE + 11
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_message(tid, 1, 30)
        monkeypatch.setattr(so, "_runtime_for",
                            lambda rid: {"healthy": 1, "status": "online",
                                         "last_seen_at": _iso_ago(5)})
        assert so.sweep_stall_observability(now_epoch=time.time()) == 0
        assert not any(e.get("error_code") == "STALL_DETECTED"
                       for e in _task_errors(tid) if isinstance(e, dict))

    def test_disabled_switch_skips(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_STALL_OBSERVE_ENABLED", "0")
        tid, seq = "t_i4412_off", SEQ_BASE + 12
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_message(tid, 1, 900)
        assert so.sweep_stall_observability(now_epoch=time.time()) == 0


# ── 重试预览 / 幂等 ──────────────────────────────────────────

class TestRetryPreview:
    def test_preview_preserves_and_redos(self):
        t = {"id": "t_i4412_r", "issue_id": "#4412", "event_seq": 10, "attempts": 2,
             "prompt": "do work", "status": "failed", "cwd": "/tmp/ws",
             "pr_number": "88", "started_at": "2026-01-01T00:00:00+00:00"}
        p = so.build_retry_preview(t)
        assert p["preserved"]["issue_id"] == "#4412"
        assert p["preserved"]["pr_number"] == "88"
        assert p["preserved"]["historical_attempts"] == 2
        assert p["preserved"]["input_prompt_digest"]
        assert p["redo"]["from"] == "failed"
        assert p["idempotency_key"]

    def test_idempotency_key_stable_per_round(self):
        t = {"id": "t1", "event_seq": 5, "attempts": 1}
        assert so.retry_idempotency_key(t) == so.retry_idempotency_key(dict(t))
        t2 = dict(t, attempts=2)
        assert so.retry_idempotency_key(t) != so.retry_idempotency_key(t2)

    def test_preview_from_prior_task_preserves_history(self):
        # QA #4412 第二轮：重派重建新任务后，预览必须基于被取代的旧任务生成
        # ——historical_attempts 不归零、redo.task_id 指向新任务。
        prior = {"id": "t_old", "issue_id": "#4412", "event_seq": 10, "attempts": 3,
                 "prompt": "do work", "status": "failed", "cwd": "/tmp/ws",
                 "pr_number": "88", "started_at": "2026-01-01T00:00:00+00:00"}
        p = so.build_retry_preview(prior, new_task_id="t_new")
        assert p["preserved"]["historical_attempts"] == 3
        assert p["preserved"]["prior_task_id"] == "t_old"
        assert p["redo"]["task_id"] == "t_new"
        assert p["idempotency_key"] == so.retry_idempotency_key(prior)

# ── 阻塞终态（fail_task 落 blocked） ─────────────────────────

class TestBlockedTerminal:
    def test_fail_task_blocked_for_401(self, monkeypatch):
        from src.domains.runtime.engine import service
        tid, seq = "t_i4412_blocked_term", SEQ_BASE + 20
        _seed_task(tid, seq, status="running", started_secs_ago=30)
        # 观测派发在单测里不需要真正发通知（避免依赖 IM 绑定）
        monkeypatch.setattr(so, "maybe_handle_blocked_failure", lambda *a, **k: None)
        service.fail_task(tid, "git clone failed: 401 Unauthorized", exit_code=-1)
        with db_lock:
            row = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row and row[0] == "blocked"

    def test_fail_task_plain_failure_stays_failed(self, monkeypatch):
        from src.domains.runtime.engine import service
        tid, seq = "t_i4412_plain_fail", SEQ_BASE + 21
        _seed_task(tid, seq, status="running", started_secs_ago=30)
        monkeypatch.setattr(so, "maybe_handle_blocked_failure", lambda *a, **k: None)
        service.fail_task(tid, "task timed out after 7200s", exit_code=-1)
        with db_lock:
            row = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row and row[0] == "failed"

    def test_complete_task_cannot_override_blocked(self):
        # QA #4412 第二轮 Spec-P1：迟到成功上报（含结构化产出）不得把 blocked
        # 终态改写回 completed——违反「迟到上报不改写终态」。
        from src.domains.runtime.engine import service
        tid, seq = "t_i4412_blk_late", SEQ_BASE + 22
        structured = json.dumps({"actions": ["done"], "conclusion": "ok"})
        _seed_task(tid, seq, status="blocked", started_secs_ago=60)
        service.complete_task(tid, "late success report\n" + structured, exit_code=0)
        with db_lock:
            row = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row and row[0] == "blocked"

# ── 流水线视图可观测性 ────────────────────────────────────────

class TestPipelineObservability:
    def test_blocked_reason_visible_in_pipeline(self):
        tid, seq = "t_i4412_pipe", SEQ_BASE + 30
        reason = {"schema": "grape.blocked_reason.v1", "kind": "credential",
                  "error_code": "BLOCKED_CREDENTIAL", "message": "401 Unauthorized",
                  "fix_hint": "重新绑定 Token"}
        _seed_task(tid, seq, status="blocked", started_secs_ago=120,
                   errors=[{"error_code": "BLOCKED_CREDENTIAL",
                            "blocked": True, "blocked_reason": reason}])
        obs = ps.load_pipeline_observability([RK], [{"seq": seq}])
        assert obs["available"] is True
        assert obs["blocked"] is True
        assert obs["blocked_reason"]["error_code"] == "BLOCKED_CREDENTIAL"
        assert obs["progress"]["phase_chain"], "阶段链必须可见"
        assert ps.derive_review_status("coding", "blocked") == "blocked"

    def test_attach_observability_marks_review_status_blocked(self):
        # QA #4412 第二轮：issue.status 不扩散 blocked 枚举，review_status=blocked
        # 由 attach_observability 叠加（三视图：pipeline / 详情内嵌 pipeline / 仓库级）。
        tid, seq = "t_i4412_pipe2", SEQ_BASE + 31
        _seed_task(tid, seq, status="blocked", started_secs_ago=120,
                   errors=[{"error_code": "BLOCKED_PERMISSION", "blocked": True,
                            "blocked_reason": {"kind": "permission",
                                              "error_code": "BLOCKED_PERMISSION",
                                              "message": "HTTP 403"}}])
        target = {"review_status": "in_progress",
                  "pipeline": {"review_status": "in_progress"}}
        ps.attach_observability(target, [RK], [{"seq": seq}])
        assert target["observability"]["blocked"] is True
        assert target["review_status"] == "blocked"
        assert target["pipeline"]["review_status"] == "blocked"

    def test_attach_observability_keeps_terminal_review_status(self):
        tid, seq = "t_i4412_pipe3", SEQ_BASE + 32
        _seed_task(tid, seq, status="blocked", started_secs_ago=120,
                   errors=[{"error_code": "BLOCKED_CONFIG", "blocked": True,
                            "blocked_reason": {"kind": "missing_config",
                                              "error_code": "BLOCKED_CONFIG"}}])
        target = {"review_status": "cancelled"}
        ps.attach_observability(target, [RK], [{"seq": seq}])
        assert target["review_status"] == "cancelled"  # 已终态不改写
