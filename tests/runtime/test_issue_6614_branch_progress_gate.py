"""Issue #6614：最后有效进展门控覆盖 opencode 引擎与云沙箱（cubesandbox）分支。

现象（event seq=211435 / engine=opencode / provider=88-sandbox）：心跳存活、引擎仍在
执行的长任务，静默 1011s 被判 `NO_PROGRESS_REQUEUE(reason=no_activity)`；重派额度
（attempt=1/limit=1）耗尽后收口 failed，而 `result_text` 只剩 worker 的
`[heartbeat] engine=opencode executing`——判据、豁免与重派轮次全不可归因。

根因（本单修复的三处缺口，都在「谁把事实写进判据真源 task_messages」这一侧）：
1. 判据只有三态（progress / reasoning_idle / stalled），工具在飞期间没有新进展是
   正常现象（长命令/长终端输出），却被归为 `stalled`——云沙箱与 opencode 这类长命令
   分支没有 executor 的进程心跳可依赖，工具在飞是它们唯一的非致命信号；
2. 云沙箱轮把 text/reasoning 分片压在内存里等到边界事件才上报，一段长推理/长输出
   期间 `task_messages` 无任何写入 → 判据看到静默；
3. 收口不写 `result_text`，失败任务只能读到 worker 最后一条进度文案（心跳）。

本用例覆盖：判据的四态与在飞上限、在飞事实的采集、任务侧双向回归（在飞不重派 /
真中断重派一次并 supersede 旧执行）、收口文案可归因、云沙箱合并窗口有界、
读侧卡片与判据同口径。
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
from src.domains.runtime.engine import liveness as lv
from src.domains.runtime.engine import no_progress_policy as npp
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import stall_observe as so
from src.domains.runtime.engine import task_activity as ta

RK = "gitcode:issue6614/branch-gate"
SEQ_BASE = 96614
RT = 66141
RT_HEARTBEAT = 66142
WINDOW = float(lv.PENDING_STREAM_ACTIVE_WINDOW_SECONDS)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
              "NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS",
              "PENDING_STREAM_ACTIVE_WINDOW_SECONDS",
              "GRAPE_TASK_TIMEOUT_CONFIG", "RUNTIME_HEARTBEAT_INTERVAL",
              "RUNTIME_STALE_WINDOW"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i6614_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i6614_%'", ()),
            ("DELETE FROM agent_runtimes WHERE id=?", (RT_HEARTBEAT,)),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 100)),
        ):
            c.execute(sql, args)
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(tid, seq, started_secs_ago=1500, status="running", errors=None,
               env_extra="{}", result_text="", runtime_id=RT):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, skill, event_seq, started_at, "
            "errors, result_text) VALUES (?,?,?,?, 'qa', ?, 'x', '', '{}', ?, ?, ?, ?, ?, ?)",
            (tid, "sess-" + tid, runtime_id, RK, status, env_extra, "qa-cli", seq,
             _iso_ago(started_secs_ago),
             json.dumps(errors) if errors is not None else None,
             result_text))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'qa','running','A2A: → qa','')",
            (seq, RK, "a2a_event"))
        db.commit()


def _seed_messages(tid, specs):
    """specs: [(type, secs_ago), ...] —— 按列表顺序写 seq（尾部即最新）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, "
                "created_at) VALUES (?,?,?,?,?, 'x', ?)",
                (tid, i, typ, "bash" if typ == "tool_use" else "", "{}", _iso_ago(ago)))
        db.commit()


def _task_row(tid):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, started_at, errors, runtime_id, result_text "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()


def _diag(raw, code):
    # 断言辅助：输入由被测代码写出，按 JSON 解析失败即视为用例失败，不吞异常
    for e in json.loads(raw or "[]"):
        if isinstance(e, dict) and e.get("error_code") == code:
            return e
    return None


def _codes(raw):
    return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]


# ── 1. 判据：四态 + 工具在飞的有界豁免 ────────────────────────────────────

class TestToolRunningVerdict:
    def test_in_flight_tool_is_not_stalled(self):
        """长命令执行中（tool_use 已落、无回执）：判据只诊断，不判死。"""
        now = 1_000_000.0
        r = lv.classify_progress(
            now_epoch=now, since_epoch=now - 1500, threshold=600,
            last_activity_at=now - 900, last_tool_call_at=now - 900,
            last_effective_progress_at=now - 900, tool_open_since=now - 900)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_TOOL_RUNNING
        assert r["stall_kind"] == "tool_in_flight"
        assert r["last_tool_open_sec"] == 900
        assert r["tool_in_flight_max_sec"] == 2400

    def test_in_flight_exemption_is_bounded(self):
        """卡死的工具不能永久豁免：超过在飞上限仍判死。"""
        now = 1_000_000.0
        r = lv.classify_progress(
            now_epoch=now, since_epoch=now - 6000, threshold=600,
            last_activity_at=now - 3000, last_tool_call_at=now - 3000,
            last_effective_progress_at=now - 3000, tool_open_since=now - 3000)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_STREAM_SILENT

    def test_tool_finished_means_real_interruption(self):
        """工具已收尾（无在飞工具）→ 超过窗口即真中断，仍按原语义判死。"""
        now = 1_000_000.0
        r = lv.classify_progress(
            now_epoch=now, since_epoch=now - 1500, threshold=600,
            last_activity_at=now - 900, last_tool_call_at=now - 900,
            last_effective_progress_at=now - 900, tool_open_since=None)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_STREAM_SILENT

    def test_effective_progress_wins_over_in_flight(self):
        """工具刚产出回执（有效进展在窗内）→ progress，比在飞结论更靠前。"""
        now = 1_000_000.0
        r = lv.classify_progress(
            now_epoch=now, since_epoch=now - 1500, threshold=600,
            last_activity_at=now - 30, last_tool_call_at=now - 30,
            last_effective_progress_at=now - 30, tool_open_since=now - 700)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_PROGRESS

    def test_in_flight_cap_env_floor(self, monkeypatch):
        monkeypatch.setenv("NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS", "3600")
        assert lv.tool_in_flight_max(600) == 3600
        # 低于阈值不接受（否则在飞豁免等于没有，长命令回到 #5222 之前的误判形态）
        monkeypatch.setenv("NO_PROGRESS_TOOL_IN_FLIGHT_MAX_SECONDS", "120")
        assert lv.tool_in_flight_max(600) == 600

    def test_stall_verdict_does_not_stall_on_in_flight_tool(self):
        """组合判据（心跳 + 进展）：在飞工具不构成 no_progress 理由。"""
        now = 1_000_000.0
        v = lv.stall_verdict(now_epoch=now, last_progress_epoch=now - 900,
                             since_epoch=now - 1500, progress_window=600,
                             tool_open_since=now - 900)
        assert v["stalled"] is False
        assert v["progress_verdict"] == lv.PROGRESS_VERDICT_TOOL_RUNNING


# ── 2. 在飞事实的采集（task_activity.open_tool_epoch）────────────────────

class TestOpenToolEpoch:
    def test_tool_use_without_result_is_in_flight(self):
        tid = "t_i6614_open_use"
        _seed_messages(tid, [("text", 1200), ("tool_use", 900)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        assert ts["tool_open_since"] is not None
        assert 890 <= time.time() - ts["tool_open_since"] <= 910

    def test_finished_tool_is_not_in_flight(self):
        tid = "t_i6614_open_finish"
        _seed_messages(tid, [("tool_use", 1200), ("tool_finish", 900)])
        with db_lock:
            assert ta.open_tool_epoch(db.cursor(), tid) is None

    def test_only_result_rows_are_not_in_flight(self):
        tid = "t_i6614_open_result"
        _seed_messages(tid, [("tool_result", 900)])
        with db_lock:
            assert ta.open_tool_epoch(db.cursor(), tid) is None

    def test_second_tool_in_flight_after_first_finished(self):
        """连续两条命令：上一条收尾、下一条在飞 → 以最新工具行为准。"""
        tid = "t_i6614_open_second"
        _seed_messages(tid, [("tool_use", 1500), ("tool_finish", 1200),
                             ("tool_use", 400)])
        with db_lock:
            _e = ta.open_tool_epoch(db.cursor(), tid)
        assert _e is not None
        assert 390 <= time.time() - _e <= 410

    def test_unparseable_row_does_not_hide_in_flight_tool(self):
        """一条时间脏行不得抹掉在飞事实（与 #5222 的脏行容错同口径）。"""
        tid = "t_i6614_open_dirty"
        _seed_messages(tid, [("tool_use", 900)])
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO task_messages (task_id, seq, type, tool, input_json, "
                      "content, created_at) VALUES (?,?,?,?,?, 'x', ?)",
                      (tid, 99, "tool_use", "bash", "{}", "not-a-timestamp"))
            db.commit()
        with db_lock:
            _e = ta.open_tool_epoch(db.cursor(), tid)
        assert _e is not None
        assert 890 <= time.time() - _e <= 910


# ── 3. 任务侧双向回归（opencode + cubesandbox 形态）───────────────────────

class TestSweepBranchGate:
    def test_long_command_in_flight_is_not_requeued(self):
        """心跳存活 + 有工具在跑的长任务不得被判无进展重派（AC1）。"""
        tid, seq = "t_i6614_sweep_flight", SEQ_BASE + 1
        _seed_task(tid, seq, started_secs_ago=1500)
        _seed_messages(tid, [("text", 1400), ("tool_use", 900)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])
        diag = _diag(row[2], "NO_PROGRESS_TOOL_RUNNING")
        assert diag is not None
        assert diag["progress_verdict"] == lv.PROGRESS_VERDICT_TOOL_RUNNING
        assert diag["last_tool_open_sec"] == pytest.approx(900, abs=15)
        assert diag["tool_in_flight_max_sec"] == lv.tool_in_flight_max(
            npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC)

    def test_trustworthy_heartbeat_dead_is_not_exempted_by_in_flight(self, monkeypatch):
        """可信心跳超窗时，工具在飞不得豁免心跳判据（REQ-D03）：落回重派路径。"""
        monkeypatch.setattr(
            "src.domains.runtime.engine.service.runtime_execution_kind",
            lambda rid: "queue_remote")
        tid, seq = "t_i6614_sweep_hb_dead", SEQ_BASE + 7
        _seed_task(tid, seq, started_secs_ago=1500, runtime_id=RT_HEARTBEAT)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT_HEARTBEAT,))
            c.execute(
                "INSERT INTO agent_runtimes (id, name, credential_id, status, last_seen_at) "
                "VALUES (?, 'hb-dead', 1, 'online', ?)",
                (RT_HEARTBEAT, _iso_ago(3000)))
            db.commit()
        # 心跳 3000s 前（超窗），工具 200s 前仍在飞——在飞豁免不能盖过已死心跳。
        _seed_messages(tid, [("heartbeat", 3000), ("tool_use", 200)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 1
        row = _task_row(tid)
        assert row[0] == "queued"
        assert "NO_PROGRESS_TOOL_RUNNING" not in _codes(row[2])
        diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert diag is not None
        assert diag["reason"] == "heartbeat_missing"
        assert diag["progress_verdict"] == lv.PROGRESS_VERDICT_TOOL_RUNNING

    def test_reported_once_per_execution(self):
        """诊断只写一次：sweeper 每轮都扫，不得把 errors 槽位刷爆。"""
        tid, seq = "t_i6614_sweep_once", SEQ_BASE + 2
        _seed_task(tid, seq, started_secs_ago=1500)
        _seed_messages(tid, [("tool_use", 900)])
        for _ in range(3):
            assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        assert _codes(_task_row(tid)[2]).count("NO_PROGRESS_TOOL_RUNNING") == 1

    def test_real_interruption_requeues_once_and_supersedes(self):
        """工具流真中断（无在飞工具）→ 回队一次并 supersede 旧执行（AC2/AC4）。"""
        tid, seq = "t_i6614_sweep_dead", SEQ_BASE + 3
        _seed_task(tid, seq, started_secs_ago=1500)
        _seed_messages(tid, [("tool_use", 1400), ("tool_finish", 900)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 1
        row = _task_row(tid)
        assert row[0] == "queued"
        assert row[1] is None            # started_at 复位 = 旧执行 superseded
        assert int(row[3] or 0) == 0     # runtime 归属归零，旧实例迟到上报判 stale
        diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert diag is not None
        assert diag["reason"] == "no_activity"
        assert diag["stall_kind"] == lv.STALL_STREAM_SILENT
        assert diag["superseded_started_at"]
        assert diag["attempt"] == 1 and diag["limit"] == 1

    def test_requeued_execution_is_not_requeued_twice(self):
        """supersede 后同一轮/下一轮不得对已被取代的旧执行再判一次。"""
        tid, seq = "t_i6614_sweep_twice", SEQ_BASE + 4
        _seed_task(tid, seq, started_secs_ago=1500)
        _seed_messages(tid, [("tool_finish", 900)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 1
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        assert _codes(_task_row(tid)[2]).count("NO_PROGRESS_REQUEUE") == 1

    def test_stuck_tool_past_cap_still_requeues(self):
        """卡死工具超过在飞上限后回到判死路径（有界豁免，不是永不判死）。"""
        tid, seq = "t_i6614_sweep_stuck", SEQ_BASE + 5
        _seed_task(tid, seq, started_secs_ago=6000)
        _seed_messages(tid, [("tool_use", 3000)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 1
        row = _task_row(tid)
        assert row[0] == "queued"
        assert "NO_PROGRESS_TOOL_RUNNING" not in _codes(row[2])


# ── 4. 收口可归因（AC3）───────────────────────────────────────────────────

class TestFinalizeAttribution:
    def test_exhausted_finalize_writes_attributable_result(self):
        """重派额度耗尽后 result 必须自证判据，不能只剩 worker 的心跳文案。"""
        tid, seq = "t_i6614_final_result", SEQ_BASE + 6
        prior = [{"error_code": "NO_PROGRESS_REQUEUE", "task_id": tid,
                  "reason": "no_activity", "attempt": 1, "limit": 1}]
        _seed_task(tid, seq, started_secs_ago=1500, errors=prior,
                   result_text="[heartbeat] engine=opencode executing")
        _seed_messages(tid, [("tool_finish", 900)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _task_row(tid)
        assert row[0] == "failed"
        assert "NO_PROGRESS(" in row[4]
        assert "stall_kind=" in row[4]
        assert "last_effective_progress=" in row[4]
        assert "requeues=1/1" in row[4]
        assert "heartbeat] engine=" not in row[4]

    def test_result_text_names_the_triggering_criterion(self):
        """reason 与真实触发判据一致：在飞形态被豁免后判死的是真静默，文案不得写成别的。"""
        _d = {"reason": "no_activity", "stall_kind": lv.STALL_STREAM_SILENT,
              "silent_sec": 1011, "threshold": 600,
              "last_effective_progress_sec": 900, "requeues": 1, "limit": 1}
        text = scheduler._no_progress_result_text(_d)
        assert text.startswith("NO_PROGRESS(no_activity)")
        assert "stall_kind=stream_silent" in text
        assert "silent=1011s" in text
        assert "threshold=600s" in text


# ── 5. 云沙箱轮的上报节奏（判据真源不能被合并窗口饿死）─────────────────

class TestCloudWorkerReportCadence:
    def test_merge_window_is_below_the_narrowest_judge_window(self):
        """合并窗口必须小于判据能收紧到的最小窗口（3× 心跳周期 = 90s）。"""
        from src.domains.runtime.engine import cloud_worker as cw
        from src.domains.runtime.engine import timeout_policy as tp
        _narrowest = tp.derive_stale_window(
            tp.derive_heartbeat_interval(tp.DEFAULT_SILENT_WINDOW_SECONDS, None))
        assert cw._LOG_MERGE_WINDOW_SECONDS < _narrowest

    def test_buffer_is_flushed_when_window_elapses(self):
        from src.domains.runtime.engine import cloud_worker as cw
        assert cw._merged_buffer_due(1000.0, 1000.0 + cw._LOG_MERGE_WINDOW_SECONDS)
        assert not cw._merged_buffer_due(1000.0, 1000.0 + cw._LOG_MERGE_WINDOW_SECONDS - 1)
        # 没有缓冲时不触发（否则会写出空消息）
        assert not cw._merged_buffer_due(0.0, 10_000.0)


# ── 6. 读侧卡片与判据同口径（附属联动：超时判定口径同步）──────────────────

class TestReadSideSharesJudge:
    def _task(self, started_secs_ago=1500):
        return {"id": "t_i6614_card", "status": "running",
                "started_at": _iso_ago(started_secs_ago), "stream_ended": "0"}

    def test_card_and_judge_agree_on_reasoning_exemption(self):
        """读侧与判据同结论：仅 reasoning 在窗口内输出时，判据 `reasoning_idle`、
        卡片也不得报停摆（方向不得反转）。"""
        _now = time.time()
        msgs = [
            {"seq": 1, "type": "text", "data": "x", "created_at": _iso_ago(900)},
            {"seq": 2, "type": "reasoning", "data": "thinking",
             "created_at": _iso_ago(30)},
        ]
        snap = so.compute_progress_snapshot(self._task(), msgs, now_epoch=_now)
        assert snap["effective_progress"]["last_reasoning_sec"] == pytest.approx(30, abs=15)
        judge = lv.classify_progress(
            now_epoch=_now, since_epoch=_now - 1500, threshold=600,
            last_reasoning_at=_now - 30, last_effective_progress_at=_now - 900)
        assert judge["progress_verdict"] == lv.PROGRESS_VERDICT_REASONING_IDLE
        assert so.evaluate_stall(snap, threshold_sec=600)["stalled"] is False

    def test_card_stalls_reasoning_past_exemption(self):
        """reasoning 豁免有界：超过上限后卡片与判据同时判停摆。"""
        _now = time.time()
        msgs = [
            {"seq": 1, "type": "text", "data": "x", "created_at": _iso_ago(1900)},
            {"seq": 2, "type": "reasoning", "data": "thinking",
             "created_at": _iso_ago(30)},
        ]
        snap = so.compute_progress_snapshot(self._task(started_secs_ago=2000), msgs,
                                            now_epoch=_now)
        judge = lv.classify_progress(
            now_epoch=_now, since_epoch=_now - 2000, threshold=600,
            last_reasoning_at=_now - 30, last_effective_progress_at=_now - 1900)
        assert judge["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert so.evaluate_stall(snap, threshold_sec=600)["stalled"] is True

    def test_pure_reasoning_past_exemption_stalls(self):
        """持续推理不算有效进展：无 text/tool 时有效静默随时间累积，超豁免上限即判停摆。"""
        _now = time.time()
        msgs = [
            {"seq": 1, "type": "reasoning", "data": "thinking",
             "created_at": _iso_ago(2400)},
            {"seq": 2, "type": "reasoning", "data": "thinking",
             "created_at": _iso_ago(30)},
        ]
        snap = so.compute_progress_snapshot(self._task(started_secs_ago=2500), msgs,
                                            now_epoch=_now)
        assert snap["effective_progress"]["last_reasoning_sec"] == pytest.approx(30, abs=15)
        assert snap["effective_silent_sec"] >= 600
        assert so.evaluate_stall(snap, threshold_sec=600)["stalled"] is True

    def test_card_shows_tool_in_flight_instead_of_stall(self):
        _now = time.time()
        msgs = [
            {"seq": 1, "type": "text", "data": "x", "created_at": _iso_ago(1400)},
            {"seq": 2, "type": "tool_use", "tool": "bash", "input_json": "{}",
             "created_at": _iso_ago(900)},
        ]
        snap = so.compute_progress_snapshot(self._task(), msgs, now_epoch=_now)
        assert snap["effective_progress"]["tool_in_flight"] is True
        assert snap["effective_progress"]["tool_in_flight_sec"] == pytest.approx(900, abs=15)
        assert so.evaluate_stall(snap, threshold_sec=600)["stalled"] is False

    def test_card_stalls_when_no_tool_in_flight(self):
        _now = time.time()
        msgs = [
            {"seq": 1, "type": "tool_use", "tool": "bash", "input_json": "{}",
             "created_at": _iso_ago(1400)},
            {"seq": 2, "type": "tool_finish", "tool": "bash", "created_at": _iso_ago(900)},
        ]
        snap = so.compute_progress_snapshot(self._task(), msgs, now_epoch=_now)
        assert snap["effective_progress"]["tool_in_flight"] is False
        stall = so.evaluate_stall(snap, threshold_sec=600)
        assert stall["stalled"] is True
        assert stall["reason"] == so.STALL_REASON_LOG_ONLY
