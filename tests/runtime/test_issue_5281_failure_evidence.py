"""Issue #5281：failure_info 失败原因取真实错误证据，禁止复用进度叙述。

覆盖：
① 证据源优先级：turn/stream 级 error 帧 > 引擎 parse_output 失败分类 > 通用 process_exit；
② failure_info.message 不得与 result_text（任务自述进度叙述）同源复用，叙述移入 progress；
③ error_source 标记（turn_error / engine_classified / unclassified / process_exit）可读写并落库；
④ 非超限失败回归：phase / error_type 维持 #3433 / #4448 既有口径；
⑤ 接线守卫：executor → direct/worker → 服务端收口的一手证据透传链路不丢帧；
⑥ 复审 F1/F2 回归：关键词清单只排序/标注、不淘汰真实一手证据；来源判定优先读结构化
   `error_code` / `raw_type`；复审 F4：陈述失败原因的 result 文本不得混入 progress；
   复审 F5：帧上报截断/超限必须留可见标记。
"""
import inspect
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sqlite3  # noqa: E402
import sys as _sys  # noqa: E402

from src.kernel import session_manager as _sm  # noqa: E402

db_lock = _sm.db_lock  # noqa: E402

RK = "gitcode:org/issue5281"
PROGRESS_TEXT = "已完成 12 个文件审查，继续处理剩余 3 个文件（预计还需 10 分钟）"
EXCEEDED_FRAME = ("ProviderError: upstream returned 400: prompt is too long: "
                  "exceeds the usable context window (context_window_exceeded)")


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """每条用例独占内存库：#5281 只用 events 表，不再写真库拖红同进程的其它套件。

    进程里已有模块按值持有了 session_manager.db 的旧对象（如 service），它们
    不会跟随 monkeypatch 走到新连接，故把仍指向旧库的模块级 db 一并改绑。
    """
    conn = sqlite3.connect(str(tmp_path / "t5281.db"), check_same_thread=False)
    conn.executescript(
        """
        CREATE TABLE events (
            seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT,
            issue_id TEXT, title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '',
            agent_type TEXT, runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER,
            duration REAL, agent_logs TEXT, result TEXT, structured_output TEXT,
            failure_info TEXT, created_at TEXT, started_at TEXT, completed_at TEXT,
            entity_type TEXT DEFAULT ''
        );
        """
    )
    conn.commit()
    old = _sm.db
    monkeypatch.setattr(_sm, "db", conn)
    for mod in list(_sys.modules.values()):
        if getattr(mod, "db", None) is old:
            monkeypatch.setattr(mod, "db", conn, raising=False)
    yield conn
    conn.close()


def _db():
    return _sm.db


def _seed_event(seq, *, status="running", result="", failure_info="",
                agent_type="qa", runtime="atomcode"):
    with db_lock:
        c = _db().cursor()
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
            "actor, payload, agent_type, runtime, skill, status, exit_code, duration, "
            "agent_logs, result, created_at, started_at, completed_at, failure_info) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),?,?)",
            (seq, RK, "a2a_event", "a2a", "#5281", "t", "s", "", "{}",
             agent_type, runtime, "qa", status, None, None, "[]", result, "", failure_info))
        _db().commit()


def _failure_info(seq):
    with db_lock:
        c = _db().cursor()
        c.execute("SELECT failure_info FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    assert row is not None
    return json.loads(row[0]) if row[0] else {}


# ── ① 证据源优先级 ──────────────────────────────────────────────────────

class TestEvidencePriority:
    def test_turn_error_frame_beats_progress_narration(self):
        """AC1：超限失败 → message 取 ProviderError/超限文案，且不等于 result_text。"""
        from src.domains.runtime.agents.failure_info import failure_info_for_stream

        fi = failure_info_for_stream(
            "failed", ["atomcode exited rc=1"], PROGRESS_TEXT, 1,
            error_frames=[EXCEEDED_FRAME])
        assert "exceeds the usable context window" in fi["message"]
        assert "context_window_exceeded" in fi["message"]
        assert fi["message"] != PROGRESS_TEXT
        assert fi["progress"] == PROGRESS_TEXT
        assert fi["error_source"] == "engine_classified"

    def test_turn_error_frame_source_without_engine_classification(self):
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        frame = "AtomCode turn failed: tool_execution_error (exit=1)"
        assert select_failure_evidence([frame]) == {
            "message": frame, "error_source": "turn_error"}

    def test_synthetic_exit_entries_do_not_beat_frame(self):
        """合成条目（退出口径/遗言补采）不得抢占一手错误帧。"""
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        evidence = select_failure_evidence(
            ["atomcode exited rc=1",
             "agent_logs tail (last 50 lines/4KB):\nTraceback ... error",
             EXCEEDED_FRAME])
        assert evidence["message"] == EXCEEDED_FRAME
        assert evidence["error_source"] == "engine_classified"

    def test_no_evidence_marked_process_exit(self):
        """AC3：无一手证据时明确标记 process_exit，不静默复用进度叙述。"""
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        fi = failure_info_for_exit([], PROGRESS_TEXT, 1)
        assert fi["error_source"] == "process_exit"
        assert fi["message"] != PROGRESS_TEXT
        assert PROGRESS_TEXT not in fi["message"]
        assert fi["progress"] == PROGRESS_TEXT

    def test_failure_reason_text_kept_as_process_exit(self):
        """#3433 口径回归：像失败原因的 result 文本仍作兜底原因（派发失败等）。"""
        from src.domains.runtime.agents.failure_info import finalize_failure_info

        fi = finalize_failure_info(None, result="派发失败：引擎离线", exit_code=1)
        assert "派发失败" in fi["message"]
        assert fi["phase"] == "dispatch"
        assert fi["error_source"] == "process_exit"
        assert "progress" not in fi


# ── ② 非超限失败回归（AC4）──────────────────────────────────────────────

class TestNonExceededRegression:
    def test_non_exceeded_failure_keeps_phase_and_error_type(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        fi = failure_info_for_exit(
            ["AtomCode turn failed: unexpected argument --output-format (exit=2)"],
            PROGRESS_TEXT, 2, error_frames=[], )
        assert fi["phase"] == "execution"
        assert fi["error_type"] == "ProcessExitError"
        assert "unexpected argument" in fi["message"]
        assert fi["error_source"] == "turn_error"
        assert fi["message"] != PROGRESS_TEXT

    def test_terminated_semantics_unchanged(self):
        """#4448 / #3433 口径：killed + exit<0 仍判 terminated / ProcessKilled。"""
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        fi = failure_info_for_exit(["killed"], "进程被 kill", -9)
        assert fi["phase"] == "terminated"
        assert fi["error_type"] == "ProcessKilled"

    def test_timeout_cause_semantics_unchanged(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_stream

        fi = failure_info_for_stream(
            "failed", [], "SIGTERM(cause=task_timeout) exit_code=-15 | ", -15)
        assert fi["phase"] == "timeout"
        assert fi["error_type"] == "TimeoutError"

    def test_fake_completion_unchanged(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        fake = failure_info_for_exit([], "无可信产出", 0, fake_completion=True)
        assert fake["phase"] == "completion_gate"
        assert fake["error_type"] == "FakeCompletion"


# ── ③ error_source / progress 结构读写 ──────────────────────────────────

class TestStructureRoundtrip:
    def test_build_parse_finalize_preserve_source_and_progress(self):
        from src.domains.runtime.agents.failure_info import (
            build_failure_info, parse_failure_info, finalize_failure_info,
            failure_info_json)

        info = build_failure_info(error_type="ProcessExitError", phase="execution",
                                  message=EXCEEDED_FRAME, error_source="engine_classified",
                                  progress=PROGRESS_TEXT)
        assert info["error_source"] == "engine_classified"
        assert info["progress"] == PROGRESS_TEXT
        parsed = parse_failure_info(failure_info_json(info))
        assert parsed["error_source"] == "engine_classified"
        assert parsed["progress"] == PROGRESS_TEXT
        finalized = finalize_failure_info(parsed, result=PROGRESS_TEXT, exit_code=1)
        assert finalized["error_source"] == "engine_classified"
        assert finalized["message"] == EXCEEDED_FRAME

    def test_defaults_keep_legacy_structure(self):
        """兼容：不传新参数时不得凭空多出 error_source / progress 字段。"""
        from src.domains.runtime.agents.failure_info import build_failure_info

        info = build_failure_info(error_type="TimeoutError", phase="timeout", message="m")
        assert "error_source" not in info
        assert "progress" not in info

    def test_unknown_source_normalized_to_process_exit(self):
        from src.domains.runtime.agents.failure_info import build_failure_info

        info = build_failure_info(message="m", error_source="made_up")
        assert info["error_source"] == "process_exit"

    def test_event_store_persists_source_and_strips_narration(self):
        """AC2/AC3：失败事件落库后 error_source 可读，message 不再是进度叙述。"""
        from src.domains.runtime.event_store import update_event_complete

        _seed_event(528101)
        update_event_complete(528101, "failed", exit_code=1, result=PROGRESS_TEXT)
        fi = _failure_info(528101)
        assert fi["error_source"] == "process_exit"
        assert fi["message"] != PROGRESS_TEXT
        assert fi["progress"] == PROGRESS_TEXT


# ── ④ 接线守卫：一手证据不得在透传链路上丢失 ────────────────────────────

class TestEvidencePlumbing:
    """只断言可观测行为：实际发出的上报体、实际落库的 failure_info。

    生产侧（executor / direct_executor / agent）的帧装配由运行时套件与 E2E 覆盖，
    这里不再对源码文本断言——那种断言只在改名/挪行时红，抓不到丢帧。
    """

    @pytest.mark.parametrize("engine_uid", ["", "6f1c-engine-uid"])
    def test_worker_report_carries_clipped_task_errors(self, monkeypatch, engine_uid):
        """v1 与 v2 两条上报路径都必须带一手错误帧，且超限部分留可见痕迹。"""
        import asyncio

        from src.domains.runtime.engine import client as client_mod

        sent = []

        async def _fake_raw(self, method, path, body=None, retries=1, session=None):
            sent.append((path, body))
            return 200, {}, "{}"

        async def _fake_request(self, method, path, body=None, retries=4,
                                error_sink=None, session=None):
            sent.append((path, body))
            return {}

        monkeypatch.setattr(client_mod.RuntimeClient, "_request_raw", _fake_raw)
        monkeypatch.setattr(client_mod.RuntimeClient, "_request", _fake_request)
        rc = client_mod.RuntimeClient("http://127.0.0.1:1", "tok")
        long_frame = "ProviderError: " + "x" * 600
        frames = [long_frame] + [f"frame-{i}" for i in range(2, 8)]
        asyncio.run(rc.complete("task-1", "progress narration", 1,
                                engine_uid=engine_uid, task_errors=frames))
        path, body = sent[0]
        assert ("complete-v2" if engine_uid else "/complete") in path
        reported = body["task_errors"]
        assert reported[0].startswith("ProviderError:")
        assert reported[0].endswith(client_mod._TRUNCATED_MARK), \
            "超长帧必须带截断标记，不能静默截掉"
        assert any("dropped" in f for f in reported), \
            "被丢弃的帧数必须留痕"


# ── ⑤ 复审 F1/F2：关键词只排序/标注，不淘汰一手证据 ────────────────────────

class TestKeywordLabelsNeverDropEvidence:
    SILENT_FRAMES = ("socket hang up",
                     "upstream returned 502 Bad Gateway",
                     "connection reset by peer")

    def test_unclassified_frame_still_becomes_message(self):
        """F1 验收：无关键词命中的一手帧原样进 message，不再退化为通用文案。"""
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        for frame in self.SILENT_FRAMES:
            fi = failure_info_for_exit([frame], "", 1)
            assert fi["message"] == frame
            assert fi["error_source"] == "unclassified"
            assert "未捕获到错误帧" not in fi["message"]

    def test_keyword_free_frames_return_evidence(self):
        """F1 验收：select_failure_evidence 不再对无关键词帧返回 {}。"""
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(["upstream returned 502 Bad Gateway"]) == {
            "message": "upstream returned 502 Bad Gateway", "error_source": "unclassified"}
        assert select_failure_evidence(["socket hang up"]) == {
            "message": "socket hang up", "error_source": "unclassified"}

    def test_timeout_frame_is_not_treated_as_synthetic(self):
        """F1 验收：一手帧里的 `request timed out` 不得被合成条目清单吞成空证据。"""
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(["request timed out"]) == {
            "message": "request timed out", "error_source": "turn_error"}

    def test_synthetic_entry_deprioritized_but_kept(self):
        """F1 验收：本仓合成条目只是降到末位，唯一证据时仍必须原样可用。"""
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(None, ["atomcode exited rc=1"]) == {
            "message": "atomcode exited rc=1", "error_source": "unclassified"}

    def test_structured_code_beats_text_substring(self):
        """F2 验收：来源判定优先读结构化 error_code / raw_type。"""
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        by_code = select_failure_evidence(error_frames=[
            {"error_code": "context_window_exceeded", "message": "引擎自述超限"}])
        assert by_code["error_source"] == "engine_classified"
        by_raw_type = select_failure_evidence(error_frames=[
            {"raw_type": "ProviderError", "message": "上游 400"}])
        assert by_raw_type["error_source"] == "engine_classified"
        assert by_raw_type["message"] == "上游 400"

    def test_code_only_entry_yields_evidence_text(self):
        """F2 验收：只有分类码、没有文案的帧不得被当成空条目丢掉。"""
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(error_frames=[
            {"error_code": "context_window_exceeded"}]) == {
            "message": "context_window_exceeded", "error_source": "engine_classified"}

    def test_unclassified_source_survives_structure_roundtrip(self):
        """unclassified 是合法来源值，build 时不得被归一成 process_exit。"""
        from src.domains.runtime.agents.failure_info import build_failure_info

        info = build_failure_info(message="socket hang up", error_source="unclassified")
        assert info["error_source"] == "unclassified"

    def test_failure_reason_result_not_duplicated_into_progress(self):
        """F4 验收：已经是失败陈述的 result 文本不得混入 progress。"""
        from src.domains.runtime.agents.failure_info import resolve_failure_message

        resolved = resolve_failure_message(
            error_frames=["socket hang up"],
            result="连接失败：socket hang up", exit_code=1)
        assert resolved["message"] == "socket hang up"
        assert resolved["progress"] == ""

    def test_task_error_clipping_leaves_visible_marker(self):
        """F5 验收：帧数量/长度上限之外必须留痕，不静默截断。"""
        from src.domains.runtime.engine.client import clip_task_errors

        long_frames = ["f%d-" % i + "x" * 400 for i in range(7)]
        clipped = clip_task_errors(long_frames)
        assert clipped and "truncated" in clipped[-1]
        assert "2 more error frames dropped" in clipped[-1]
        assert "truncated" in clipped[0]
        assert clip_task_errors(["boom"]) == ["boom"]