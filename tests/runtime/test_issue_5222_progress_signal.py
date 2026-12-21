"""Issue #5222：ndjson 引擎「最后工具调用 / 最后有效进展」指标与无进展判据口径。

现象（seq=151404 / runtime_id=17789）：codearts 引擎在持续输出 reasoning 后中断，静默
831s 被判 `NO_PROGRESS_REQUEUE(reason=no_activity)` 重派。原判据只看「最后活动时间」，
无法区分「reasoning 空转」与「引擎流中断/真实卡死」，而两者处置完全不同。

本用例覆盖 Spec 的验收点：
1. 判据单点（`liveness.classify_progress`）：有进展 / reasoning 空转（有界豁免）/
   引擎流中断三态可区分；Issue #6726 起 reasoning 仍在流式即不重派/不判死（超豁免
   上限转 `reasoning_held` 诊断，收口交给任务总时长预算）；
2. 指标可观测：`task_activity.progress_timestamps` 四类时间戳 → `task_errors` 的
   `progress_verdict` / `stall_kind` / `last_*_sec`（追加式，不改既有键名）；
3. 双向回归：持续 reasoning 不误判重派；真实静默仍按阈值检出；
4. seq=151404 回放：同一轨迹下调整前后结论一致（真静默仍重派），但诊断细分为
   `stream_silent`；若同一轨迹的 reasoning 持续到判死时刻，则不再误判（正是本单要修的形态）；
5. 事件侧 `cleanup._pending_self_report_live_seqs` 与任务侧同一把尺子（reasoning 豁免有界）。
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
from src.domains.runtime.engine import task_activity as ta

RK = "gitcode:issue5222/progress"
SEQ_BASE = 95222
RT = 52221
WINDOW = float(lv.PENDING_STREAM_ACTIVE_WINDOW_SECONDS)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS",
              "PENDING_STREAM_ACTIVE_WINDOW_SECONDS",
              "GRAPE_TASK_TIMEOUT_CONFIG",
              # CS8-03：判活窗 env 必须清——宿主工位的 runtime.env 可能注入
              # RUNTIME_STALE_WINDOW（如 45s），不清则事件侧窗口用例假红
              # （CI 工位装 runtime.env 即触发）。
              "RUNTIME_HEARTBEAT_INTERVAL", "RUNTIME_STALE_WINDOW"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i5222_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i5222_%'", ()),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 100)),
        ):
            # 清理失败必须显式失败（原实现 except/pass 会把 schema 漂移吞成静默空跑）
            c.execute(sql, args)
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_task(tid, seq, started_secs_ago=831, status="running", errors=None,
               env_extra="{}", skill="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "status, prompt, cwd, skill_files, env_extra, skill, event_seq, started_at, errors) "
            "VALUES (?,?,?,?, 'coding', ?, 'x', '', '{}', ?, ?, ?, ?, ?)",
            (tid, "sess-" + tid, RT, RK, status, env_extra, skill, seq,
             _iso_ago(started_secs_ago),
             json.dumps(errors) if errors is not None else None))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'coding','running','A2A: → coding','')",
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
        return c.execute("SELECT status, started_at, errors FROM agent_tasks WHERE id=?",
                         (tid,)).fetchone()


def _diag(raw, code):
    # 断言辅助：输入由被测代码写出，按 JSON 解析失败即视为用例失败，不吞异常
    for e in json.loads(raw or "[]"):
        if isinstance(e, dict) and e.get("error_code") == code:
            return e
    return None


def _codes(raw):
    return [e.get("error_code") for e in json.loads(raw or "[]") if isinstance(e, dict)]


# ── 1. 判据单点（liveness.classify_progress）───────────────────────────────

class TestClassifyProgress:
    def test_effective_progress_within_window(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 5000, threshold=600,
                                 last_activity_at=now - 100, last_tool_call_at=now - 100,
                                 last_effective_progress_at=now - 100)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_PROGRESS
        assert r["last_effective_progress_sec"] == 100

    def test_reasoning_idle_is_exempted_within_cap(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 5000, threshold=600,
                                 last_activity_at=now - 30, last_reasoning_at=now - 30,
                                 last_effective_progress_at=now - 700)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_REASONING_IDLE
        assert r["reasoning_active"] is True
        assert r["last_tool_call_sec"] is None          # 无工具调用 → 可观测
        assert r["reasoning_exemption_max_sec"] == 1800

    def test_reasoning_exhausted_past_cap_is_stalled(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 5000, threshold=600,
                                 last_activity_at=now - 30, last_reasoning_at=now - 30,
                                 last_effective_progress_at=now - 2000)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_REASONING_EXHAUSTED

    def test_stream_silent_when_nothing_streams(self):
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 831, threshold=600,
                                 last_activity_at=now - 616, last_reasoning_at=now - 616)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_STREAM_SILENT
        assert r["last_tool_call_sec"] is None
        assert r["last_effective_progress_sec"] == 831   # 无有效进展 → 用起点计时

    def test_engine_heartbeat_without_progress(self):
        """有 step_finish 心跳但无任何产出/工具调用 → 仍判 stalled（细分原因不同）。"""
        now = 1_000_000.0
        r = lv.classify_progress(now_epoch=now, since_epoch=now - 900, threshold=600,
                                 last_activity_at=now - 10, last_effective_progress_at=now - 900)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_ENGINE_IDLE

    def test_no_data_at_all(self):
        r = lv.classify_progress(now_epoch=1_000_000.0, since_epoch=None, threshold=600)
        assert r["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert r["stall_kind"] == lv.STALL_NO_DATA
        assert r["last_effective_progress_sec"] is None

    def test_exemption_cap_env_override_and_floor(self, monkeypatch):
        monkeypatch.setenv("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS", "2400")
        assert lv.reasoning_exemption_max(600) == 2400
        # 低于阈值不接受（否则豁免等于判死，配置形同关闭）
        monkeypatch.setenv("NO_PROGRESS_REASONING_EXEMPTION_MAX_SECONDS", "120")
        assert lv.reasoning_exemption_max(600) == 600

    def test_diagnostic_fields_are_stable(self):
        r = lv.classify_progress(now_epoch=1_000_000.0, since_epoch=999_000.0, threshold=600)
        d = lv.diagnostic_fields(r)
        assert set(d) == set(lv.DIAGNOSTIC_FIELD_NAMES)
        # 追加式：不含任何既有键名（silent_sec/threshold/reason 等由调用方自己写）
        assert "silent_sec" not in d and "threshold" not in d and "reason" not in d


# ── 2. 指标采集（task_activity.progress_timestamps / 类型分类）──────────────

class TestProgressTimestamps:
    def test_four_timestamps_by_event_type(self):
        tid = "t_i5222_ts"
        _seed_messages(tid, [("text", 900), ("tool_use", 700), ("reasoning", 30)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        _now = time.time()

        def _age(key):
            return _now - ts[key]

        assert 25 <= _age("last_activity_at") <= 35             # 最新一条 = reasoning(30s)
        # 工具调用与「有效进展」都落在 700s 前那条 tool_use 上
        assert 695 <= _age("last_tool_call_at") <= 705
        assert ts["last_tool_call_at"] == ts["last_effective_progress_at"]
        assert 25 <= _age("last_reasoning_at") <= 35

    def test_reasoning_never_counts_as_effective_progress(self):
        tid = "t_i5222_ts_reasoning"
        _seed_messages(tid, [("reasoning", 30), ("reasoning", 60)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        assert ts["last_reasoning_at"] is not None
        assert ts["last_effective_progress_at"] is None
        assert ts["last_tool_call_at"] is None

    def test_step_finish_is_activity_not_progress(self):
        tid = "t_i5222_ts_step"
        _seed_messages(tid, [("step_start", 40), ("step_finish", 20)])
        with db_lock:
            ts = ta.progress_timestamps(db.cursor(), tid)
        assert ts["last_activity_at"] is not None
        assert ts["last_effective_progress_at"] is None

    def test_event_classification_single_source(self):
        assert lv.classify_event("tool_use") == "tool_call"
        assert lv.classify_event("tool_result") == "tool_call"
        assert lv.classify_event("text") == "progress"
        assert lv.classify_event("reasoning") == "reasoning"
        assert lv.classify_event("step_finish") == "activity"
        assert lv.classify_event("from-the-future") == "unknown"


class TestStreamActive:
    def test_window_boundaries(self):
        assert lv.stream_active(10) is True
        assert lv.stream_active(WINDOW - 1) is True
        assert lv.stream_active(WINDOW) is False
        assert lv.stream_active(None) is False
        assert lv.stream_active(150, window_seconds=200) is True


# ── 3. 任务侧判据（scheduler 巡检）+ 双向回归 ──────────────────────────────

class TestSweepJudge:
    def test_original_no_activity_case_still_requeues(self):
        """回归：原「真静默」判据不能被放宽吞掉。"""
        tid, seq = "t_i5222_stall", SEQ_BASE + 1
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1
        row = _task_row(tid)
        assert row[0] == "queued"
        diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
        assert diag["threshold"] == npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC
        assert diag["progress_verdict"] == "stalled"
        assert diag["stall_kind"] == lv.STALL_STREAM_SILENT

    def test_continuous_reasoning_is_not_requeued(self):
        tid, seq = "t_i5222_reasoning_idle", SEQ_BASE + 2
        _seed_task(tid, seq, started_secs_ago=900)
        # 900s 前有过产出，之后只有 reasoning 持续输出（空转形态）
        _seed_messages(tid, [("text", 900), ("reasoning", 30), ("reasoning", 10)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None   # 未重派、旧执行未被 supersede
        diag = _diag(row[2], "NO_PROGRESS_REASONING_IDLE")
        assert diag is not None
        assert diag["progress_verdict"] == "reasoning_idle"
        assert diag["last_effective_progress_sec"] >= 900
        assert diag["last_tool_call_sec"] is None
        # 诊断只写一次（不刷屏）
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        assert _codes(_task_row(tid)[2]).count("NO_PROGRESS_REASONING_IDLE") == 1

    def test_reasoning_beyond_exemption_is_held_not_requeued(self):
        """Issue #6726：reasoning 超豁免上限仍在流式 → 不重派/不耗尽/不判死，只留诊断。"""
        tid, seq = "t_i5222_reasoning_exhausted", SEQ_BASE + 3
        _seed_task(tid, seq, started_secs_ago=2400)
        _seed_messages(tid, [("text", 2400), ("reasoning", 20)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        codes = _codes(row[2])
        assert "NO_PROGRESS_REQUEUE" not in codes
        assert "NO_PROGRESS_FAILED" not in codes
        diag = _diag(row[2], "NO_PROGRESS_REASONING_HELD")
        assert diag["stall_kind"] == lv.STALL_REASONING_EXHAUSTED
        assert diag["reasoning_exemption_max_sec"] == lv.reasoning_exemption_max(
            npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC)

    def test_tool_heartbeat_is_progress(self):
        tid, seq = "t_i5222_tool_heartbeat", SEQ_BASE + 4
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("tool_use", 120), ("tool_result", 60)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        assert _task_row(tid)[0] == "running"

    def test_disabled_switch_still_diagnostic_only(self, monkeypatch):
        """豁免/判死都在开关之下：关闭时连 reasoning_idle 诊断也不写（只留 DISABLED）。"""
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_ENABLED", "0")
        tid, seq = "t_i5222_disabled", SEQ_BASE + 5
        _seed_task(tid, seq, started_secs_ago=900)
        _seed_messages(tid, [("text", 900), ("reasoning", 10)])
        scheduler._sweep_no_progress_tasks(now_epoch=time.time())
        row = _task_row(tid)
        assert row[0] == "running"
        codes = _codes(row[2])
        assert "NO_PROGRESS_REQUEUE" not in codes
        assert "NO_PROGRESS_REASONING_IDLE" not in codes
        assert codes.count("NO_PROGRESS_DISABLED") == 1


# ── 4. seq=151404 回放 ────────────────────────────────────────────────────

class TestReplay151404:
    """回放旧会话（06:45:26Z 起跑 → 06:49:01Z 最后一次 reasoning → 06:59:17Z 判死，silent=831s）。"""

    def test_replay_real_silence_still_detected_with_refined_diagnosis(self):
        tid, seq = "t_i5222_replay_silent", SEQ_BASE + 10
        # 起点 831s 前；reasoning 在 616s 前（= 起跑后 215s）中断，之后彻底静默；
        # 全程无工具调用（该轨迹唯一可见产出是 reasoning）。
        # 该轨迹是 #5222 判死窗口（600s）下的真静默样本：任务级 env 把窗口钉在 600s，
        # 使这条回归不受默认阈值上调影响（默认窗口放宽后的行为见下一个用例）。
        _seed_task(tid, seq, started_secs_ago=831,
                   env_extra='{"RUNTIME_NO_PROGRESS_TIMEOUT": "600"}')
        _seed_messages(tid, [("reasoning", 616), ("reasoning", 618)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) >= 1
        row = _task_row(tid)
        assert row[0] == "queued"
        diag = _diag(row[2], "NO_PROGRESS_REQUEUE")
        # 调整前后结论一致（真静默仍重派），但诊断现在把三类时间戳摊开：
        assert diag["reason"] == "no_activity"
        assert diag["progress_verdict"] == "stalled"
        assert diag["stall_kind"] == lv.STALL_STREAM_SILENT
        assert diag["last_tool_call_sec"] is None           # 全程无工具调用 → 引擎/模型流侧
        assert abs(diag["last_reasoning_sec"] - 616) <= 5
        assert abs(diag["last_activity_sec"] - 616) <= 5
        assert diag["silent_sec"] >= 831

    def test_replay_at_new_default_window_is_held_not_requeued(self):
        """同一轨迹在 660s 默认窗口下：616s 前的 reasoning 仍在 3x 豁免内 → 只诊断不重派。"""
        tid, seq = "t_i5222_replay_silent_660", SEQ_BASE + 12
        _seed_task(tid, seq, started_secs_ago=831)
        _seed_messages(tid, [("reasoning", 616), ("reasoning", 618)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])
        diag = _diag(row[2], "NO_PROGRESS_REASONING_HELD") or _diag(row[2], "NO_PROGRESS_REASONING_IDLE")
        assert diag is not None
        assert diag["reasoning_exemption_max_sec"] == lv.reasoning_exemption_max(
            npp.DEFAULT_NO_PROGRESS_TIMEOUT_SEC)

    def test_replay_counterfactual_streaming_reasoning_not_requeued(self):
        """同一轨迹若 reasoning 持续到判死时刻（模型流没断、只是慢）→ 不再误判重派。"""
        tid, seq = "t_i5222_replay_reasoning", SEQ_BASE + 11
        _seed_task(tid, seq, started_secs_ago=831)
        _seed_messages(tid, [("reasoning", 616), ("reasoning", 5)])
        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0
        row = _task_row(tid)
        assert row[0] == "running" and row[1] is not None
        assert "NO_PROGRESS_REQUEUE" not in _codes(row[2])
        assert "NO_PROGRESS_REASONING_IDLE" in _codes(row[2])


# ── 5. 事件侧同源（cleanup.sweep_stuck_events_once 的活跃探针）──────────────

class TestEventSideSharesJudge:
    def _seed_pending(self, tid, seq, started_secs_ago, msg_specs):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
                "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
                "started_at) VALUES (?,?,?,?, 'issue', 'a2a_event', 'pending_self_report', "
                "'x', '', '{}', '{}', ?, 'issue', ?)",
                (tid, "sess-" + tid, RT, RK, seq, _iso_ago(started_secs_ago)))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result) VALUES (?,?,?,'issue','running','A2A: → issue','')",
                (seq, RK, "a2a_event"))
            db.commit()
        _seed_messages(tid, msg_specs)

    def test_reasoning_only_stream_is_live_within_exemption(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 20
        self._seed_pending("t_i5222_ev_reasoning", seq, 900, [("text", 900), ("reasoning", 20)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == {seq}

    def test_reasoning_beyond_exemption_is_not_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 21
        self._seed_pending("t_i5222_ev_exhausted", seq, 2400, [("text", 2400), ("reasoning", 20)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == set()

    def test_stale_stream_is_not_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 22
        self._seed_pending("t_i5222_ev_stale", seq, 900, [("text", 900), ("reasoning", 700)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == set()

    def test_recent_output_is_live(self):
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 23
        self._seed_pending("t_i5222_ev_recent", seq, 900, [("text", 60), ("reasoning", 50)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == {seq}
    def test_heartbeat_only_stream_is_live(self):
        """#5222 架构守护复审 Medium：heartbeat-only 任务（长构建/静默期只发结构化心跳）
        事件侧必须豁免——旧实现取「最新一条任意类型消息」，heartbeat 行可豁免；
        classify_event 归 unknown 会丢弃该行 → 事件侧判 stalled、任务侧心跳存活不回炉。"""
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 24
        self._seed_pending("t_i5222_ev_hbonly", seq, 900, [("text", 900), ("heartbeat", 30)])
        with db_lock:
            live = _pending_self_report_live_seqs(db.cursor(), [seq])
        assert live == {seq}



# ── 6. worker 侧探针（ProgressProbe，journalctl 诊断）─────────────────────

class TestProgressProbe:
    def test_probe_distinguishes_reasoning_idle_from_stream_silence(self, caplog):
        import logging
        t0 = 1_000_000.0
        probe = lv.ProgressProbe(label="[test]", window_seconds=600)
        probe.started_at = t0
        for i in range(0, 700, 50):          # 持续 reasoning（每 50s 一条）到 t0+700
            probe.feed("reasoning", now=t0 + i)
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            snap = probe.check(now=t0 + 700)
        assert snap is not None
        assert snap["progress_verdict"] == lv.PROGRESS_VERDICT_REASONING_IDLE
        assert snap["last_tool_call_sec"] is None
        assert any("[progress][test]" in r.message for r in caplog.records)

        # 之后彻底静默到 t0+2000 → 判死 (stream_silent)，工具调用仍是 None
        silent = lv.ProgressProbe(label="[test2]", window_seconds=600)
        silent.started_at = t0
        silent.feed("reasoning", now=t0 + 10)
        snap2 = silent.snapshot(now=t0 + 2000)
        assert snap2["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
        assert snap2["stall_kind"] == lv.STALL_STREAM_SILENT

    def test_probe_tool_call_keeps_progress(self):
        t0 = 1_000_000.0
        probe = lv.ProgressProbe(label="[t]", window_seconds=600)
        probe.started_at = t0
        probe.feed("reasoning", now=t0 + 100)
        probe.feed("tool_use", now=t0 + 500)
        probe.feed("tool_finish", now=t0 + 520)
        snap = probe.snapshot(now=t0 + 600)
        assert snap["progress_verdict"] == lv.PROGRESS_VERDICT_PROGRESS
        assert snap["tool_calls"] == 2
        assert snap["last_tool_call_sec"] == 80

    def test_probe_never_raises_on_bad_event_type(self):
        probe = lv.ProgressProbe(label="[t]")
        probe.feed(None)
        probe.feed(object())
        assert probe.snapshot()["progress_verdict"] in (
            lv.PROGRESS_VERDICT_PROGRESS, lv.PROGRESS_VERDICT_STALLED,
            lv.PROGRESS_VERDICT_REASONING_IDLE)

    def test_heartbeat_is_activity_not_progress(self):
        """心跳归 activity（豁免信号）但绝不算有效进展：只有心跳、无任何产出的流
        在超窗后仍判 stalled（避免「心跳洗白空转」）。"""
        lv2 = lv
        assert lv2.classify_event("heartbeat") == "activity"
        assert "heartbeat" not in lv2.EFFECTIVE_PROGRESS_EVENT_TYPES
        probe = lv2.ProgressProbe(label="t")
        probe.started_at = 100.0            # 显式锚定起点（缺省取真实 now，注入时钟会失真）
        probe.feed("heartbeat", now=770.0)  # 心跳 30s 前仍在窗内（activity 活着）
        snap = probe.snapshot(now=800.0)
        assert snap["progress_verdict"] == "stalled"
        assert snap["stall_kind"] == lv2.STALL_ENGINE_IDLE
        # 心跳也停了（超窗）→ stream_silent（连执行流都没了）
        probe2 = lv2.ProgressProbe(label="t")
        probe2.started_at = 100.0
        probe2.feed("heartbeat", now=100.0)
        snap2 = probe2.snapshot(now=800.0)
        assert snap2["stall_kind"] == lv2.STALL_STREAM_SILENT


class TestEventSideHeartbeatWindowSource:
    """架构守护第 4 轮 Medium：事件侧心跳 stale 窗必须与任务侧 timeout_policy
    同源读 env（RUNTIME_HEARTBEAT_INTERVAL / RUNTIME_STALE_WINDOW），非默认配置
    （长周期心跳/显式 stale）下两侧判活窗不得分叉——默认配置仍 90s。"""

    def test_default_window_is_90s(self):
        from src.domains.runtime.engine.timeout_policy import (
            DEFAULT_SILENT_WINDOW_SECONDS, derive_heartbeat_interval, derive_stale_window)
        iv = derive_heartbeat_interval(DEFAULT_SILENT_WINDOW_SECONDS, None)
        assert derive_stale_window(iv) == 90.0

    def test_env_interval_scales_event_side_window(self, monkeypatch):
        """RUNTIME_HEARTBEAT_INTERVAL=120 → 周期被 600 静默窗钳到 60s → 任务侧派生
        stale=180s；事件侧同读 env → heartbeat 150s 前的任务事件侧仍豁免
        （90s 写死版会误回收——心跳 150s > 90s）。"""
        from src.domains.runtime.engine import cleanup as _cleanup_mod
        from src.domains.runtime.engine import timeout_policy as tp
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "120")
        from src.domains.runtime.engine.cleanup import _pending_self_report_live_seqs
        seq = SEQ_BASE + 25
        # 借 EventSide 夹具（类外直接用模块级 _seed 工具不可得 → 内联最小夹具）
        with db_lock:
            c = db.cursor()
            tid = "t_i5222_ev_hbenv"
            c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
                "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
                "started_at) VALUES (?,?,?,?, 'issue','a2a_event','pending_self_report',"
                "'x','','{}','{}',?,'issue',?)",
                (tid, "sess-" + tid, RT, RK, seq, _iso_ago(900)))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, status, "
                "summary, result) VALUES (?,?,?,'issue','running','A2A: → issue','')",
                (seq, RK, "a2a_event"))
            for i, (typ, ago) in enumerate([("text", 900), ("heartbeat", 150)], 1):
                c.execute(
                    "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, "
                    "created_at) VALUES (?,?,?, '', '{}','x',?)", (tid, i, typ, _iso_ago(ago)))
            db.commit()
        try:
            with db_lock:
                live = _pending_self_report_live_seqs(db.cursor(), [seq])
            # 任务侧同 env 的派生窗：120s 请求被 600 静默窗 tenth=60s 钳制 → 3×60=180s
            _win = tp.derive_stale_window(tp.derive_heartbeat_interval(600.0, "120"))
            assert _win == 180.0
            assert live == {seq}, (
                "事件侧 stale 窗未随 env 缩放（90s 写死）→ 心跳 150s 前的存活任务被误回收")
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
                c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
                c.execute("DELETE FROM events WHERE seq=?", (seq,))
                db.commit()

    def test_explicit_stale_env_overrides_derivation(self, monkeypatch):
        """RUNTIME_STALE_WINDOW 显式覆盖优先于 3× 派生（与 resolve_policy 同优先级）。"""
        from src.domains.runtime.engine import timeout_policy as tp
        monkeypatch.setenv("RUNTIME_STALE_WINDOW", "300")
        p = tp.resolve_policy(env=None)
        assert p["stale_window"] == 300.0
