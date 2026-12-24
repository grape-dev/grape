import inspect
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sqlite3
import sys as _sys

from src.kernel import session_manager as _sm

db_lock = _sm.db_lock

RK = "gitcode:org/issue5281"
PROGRESS_TEXT = "已完成 12 个文件审查，继续处理剩余 3 个文件（预计还需 10 分钟）"
EXCEEDED_FRAME = ("ProviderError: upstream returned 400: prompt is too long: "
                  "exceeds the usable context window (context_window_exceeded)")


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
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



class TestEvidencePriority:
    def test_turn_error_frame_beats_progress_narration(self):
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
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        evidence = select_failure_evidence(
            ["atomcode exited rc=1",
             "agent_logs tail (last 50 lines/4KB):\nTraceback ... error",
             EXCEEDED_FRAME])
        assert evidence["message"] == EXCEEDED_FRAME
        assert evidence["error_source"] == "engine_classified"

    def test_no_evidence_marked_process_exit(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        fi = failure_info_for_exit([], PROGRESS_TEXT, 1)
        assert fi["error_source"] == "process_exit"
        assert fi["message"] != PROGRESS_TEXT
        assert PROGRESS_TEXT not in fi["message"]
        assert fi["progress"] == PROGRESS_TEXT

    def test_failure_reason_text_kept_as_process_exit(self):
        from src.domains.runtime.agents.failure_info import finalize_failure_info

        fi = finalize_failure_info(None, result="派发失败：引擎离线", exit_code=1)
        assert "派发失败" in fi["message"]
        assert fi["phase"] == "dispatch"
        assert fi["error_source"] == "process_exit"
        assert "progress" not in fi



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
        from src.domains.runtime.agents.failure_info import build_failure_info

        info = build_failure_info(error_type="TimeoutError", phase="timeout", message="m")
        assert "error_source" not in info
        assert "progress" not in info

    def test_unknown_source_normalized_to_process_exit(self):
        from src.domains.runtime.agents.failure_info import build_failure_info

        info = build_failure_info(message="m", error_source="made_up")
        assert info["error_source"] == "process_exit"

    def test_event_store_persists_source_and_strips_narration(self):
        from src.domains.runtime.event_store import update_event_complete

        _seed_event(528101)
        update_event_complete(528101, "failed", exit_code=1, result=PROGRESS_TEXT)
        fi = _failure_info(528101)
        assert fi["error_source"] == "process_exit"
        assert fi["message"] != PROGRESS_TEXT
        assert fi["progress"] == PROGRESS_TEXT



class TestEvidencePlumbing:

    @pytest.mark.parametrize("engine_uid", ["", "6f1c-engine-uid"])
    def test_worker_report_carries_clipped_task_errors(self, monkeypatch, engine_uid):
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



class TestKeywordLabelsNeverDropEvidence:
    SILENT_FRAMES = ("socket hang up",
                     "upstream returned 502 Bad Gateway",
                     "connection reset by peer")

    def test_unclassified_frame_still_becomes_message(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        for frame in self.SILENT_FRAMES:
            fi = failure_info_for_exit([frame], "", 1)
            assert fi["message"] == frame
            assert fi["error_source"] == "unclassified"
            assert "未捕获到错误帧" not in fi["message"]

    def test_keyword_free_frames_return_evidence(self):
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(["upstream returned 502 Bad Gateway"]) == {
            "message": "upstream returned 502 Bad Gateway", "error_source": "unclassified"}
        assert select_failure_evidence(["socket hang up"]) == {
            "message": "socket hang up", "error_source": "unclassified"}

    def test_timeout_frame_is_not_treated_as_synthetic(self):
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(["request timed out"]) == {
            "message": "request timed out", "error_source": "turn_error"}

    def test_synthetic_entry_deprioritized_but_kept(self):
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(None, ["atomcode exited rc=1"]) == {
            "message": "atomcode exited rc=1", "error_source": "unclassified"}

    def test_structured_code_beats_text_substring(self):
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        by_code = select_failure_evidence(error_frames=[
            {"error_code": "context_window_exceeded", "message": "引擎自述超限"}])
        assert by_code["error_source"] == "engine_classified"
        by_raw_type = select_failure_evidence(error_frames=[
            {"raw_type": "ProviderError", "message": "上游 400"}])
        assert by_raw_type["error_source"] == "engine_classified"
        assert by_raw_type["message"] == "上游 400"

    def test_code_only_entry_yields_evidence_text(self):
        from src.domains.runtime.agents.failure_info import select_failure_evidence

        assert select_failure_evidence(error_frames=[
            {"error_code": "context_window_exceeded"}]) == {
            "message": "context_window_exceeded", "error_source": "engine_classified"}

    def test_unclassified_source_survives_structure_roundtrip(self):
        from src.domains.runtime.agents.failure_info import build_failure_info

        info = build_failure_info(message="socket hang up", error_source="unclassified")
        assert info["error_source"] == "unclassified"

    def test_failure_reason_result_not_duplicated_into_progress(self):
        from src.domains.runtime.agents.failure_info import resolve_failure_message

        resolved = resolve_failure_message(
            error_frames=["socket hang up"],
            result="连接失败：socket hang up", exit_code=1)
        assert resolved["message"] == "socket hang up"
        assert resolved["progress"] == ""

    def test_task_error_clipping_leaves_visible_marker(self):
        from src.domains.runtime.engine.client import clip_task_errors

        long_frames = ["f%d-" % i + "x" * 400 for i in range(7)]
        clipped = clip_task_errors(long_frames)
        assert clipped and "truncated" in clipped[-1]
        assert "2 more error frames dropped" in clipped[-1]
        assert "truncated" in clipped[0]
        assert clip_task_errors(["boom"]) == ["boom"]
