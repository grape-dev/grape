
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.engine import service as svc

REPO = "gitcode:hs/repo"
ISSUE_NUM = 8801

NODES = [
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _wipe():
    with db_lock:
        c = db.cursor()
        for tid in ("t_r1", "t_r1_ok", "t_r1_busy", "t_r1_nocap", "t_r1_nosess",
                    "t_r1_mate", "t_r1_second", "t_fq_1", "t_fq_2"):
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(ISSUE_NUM)))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-5425'")
        c.execute("DELETE FROM issue_agent_session WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function(_fn):
    _wipe()


def teardown_function(_fn):
    _wipe()


def _seed(task_id="t_r1", *, agent_type="coding", status="running",
          runtime_id=0, runtime_session_id="", issue_session_id="", errors=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO devops_pipeline_scene "
            "(scene_id, name, nodes_json, is_active, repo_key) VALUES ('scene-5425', 's', ?, 1, ?)",
            (json.dumps(NODES, ensure_ascii=False), REPO),
        )
        c.execute(
            "INSERT OR IGNORE INTO issue "
            "(user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', 'processing', 'scene-5425')",
            (REPO, str(ISSUE_NUM)),
        )
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, event_seq, started_at, runtime_session_id, "
            "issue_session_id, errors) "
            "VALUES (?, 'sess-5425', ?, ?, ?, 'ORIGINAL PROMPT', ?, ?, 0, "
            "'2026-12-01T00:00:00+00:00', ?, ?, ?)",
            (task_id, runtime_id, REPO, agent_type, status, f"#{ISSUE_NUM}",
             runtime_session_id, issue_session_id, errors),
        )
        db.commit()


def _row(task_id="t_r1"):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, prompt, started_at, stream_ended, self_reported, errors, "
            "runtime_session_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()


def _errors_of(row):
    raw = row[5] or ""
    return json.loads(raw) if raw else []


def _alert_spy(monkeypatch):
    calls = []
    monkeypatch.setattr(hg, "notify_missing_handoff",
                        lambda t, r: calls.append(t["id"]) or True)
    return calls



def test_first_stream_end_requeues_with_same_guidance(monkeypatch):
    _seed(runtime_session_id="oc-abc")
    assert svc.finalize_by_stream_end("t_r1", "stream ended", 0) is False

    row = _row()
    assert row[0] == "queued"
    assert row[2] in (None, "")
    assert row[3] == 0 and row[4] == 0
    assert row[6] == "oc-abc"
    assert row[1] == hg._guidance("coding")
    codes = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RESUME" in codes
    resume = next(e for e in _errors_of(row) if e.get("error_code") == "HANDOFF_RESUME")
    assert resume["source"] == "stream_end"
    assert "prompt_sha256_12" in resume and "prompt" not in resume

    calls = _alert_spy(monkeypatch)
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET status='running' WHERE id='t_r1'")
        db.commit()
    assert svc.finalize_by_stream_end("t_r1", "round2 done, still no handoff", 0) is True
    resumes = [e for e in _errors_of(_row())
               if isinstance(e, dict) and e.get("error_code") == "HANDOFF_RESUME"]
    assert len(resumes) == 1
    assert calls == ["t_r1"]
    assert _row()[0] == "completed"


def test_second_attempt_never_resumes(monkeypatch):
    _seed("t_r1_second", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1}]))
    calls = _alert_spy(monkeypatch)
    monkeypatch.setattr(hg, "resume_missing_handoff",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not resume")))
    assert svc.finalize_by_stream_end("t_r1_second", "round2", 0) is True
    assert calls == ["t_r1_second"]
    assert _row("t_r1_second")[0] == "completed"


def test_no_resume_capability_degrades(monkeypatch):
    _seed("t_r1_nocap", runtime_session_id="oc-abc")
    monkeypatch.setattr(hg, "_engine_name", lambda rid: "codearts-worker-1")
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_nocap", "stream", 0) is True
    row = _row("t_r1_nocap")
    assert row[0] == "completed"
    assert any(e.get("error_code") == "HANDOFF_RESUME_SKIPPED"
               and e.get("reason") == "engine_no_resume" for e in _errors_of(row))
    assert calls == ["t_r1_nocap"]


def test_missing_session_pointer_degrades(monkeypatch):
    _seed("t_r1_nosess")
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_nosess", "stream", 0) is True
    assert any(e.get("reason") == "no_session" for e in _errors_of(_row("t_r1_nosess")))
    assert calls == ["t_r1_nosess"]


def test_same_session_busy_does_not_resume(monkeypatch):
    _seed("t_r1_busy", runtime_session_id="oc-abc")
    _seed("t_r1_mate", status="running", runtime_session_id="oc-abc")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET issue_session_id='isess-5425' WHERE id IN (?,?)",
            ("t_r1_busy", "t_r1_mate"))
        db.commit()
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_busy", "stream", 0) is True
    assert any(e.get("reason") == "session_busy" for e in _errors_of(_row("t_r1_busy")))
    assert calls == ["t_r1_busy"]


def test_requeue_failure_degrades(monkeypatch):
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    monkeypatch.setattr(svc, "requeue_task", lambda *a, **k: False)
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_ok", "stream", 0) is True
    assert any(e.get("reason") == "requeue_failed" for e in _errors_of(_row("t_r1_ok")))
    assert calls == ["t_r1_ok"]


def test_stale_complete_cannot_kill_pending_resume(monkeypatch):
    _seed("t_r1_ok", status="queued", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_RESUME", "attempt": 1}]))
    assert svc.complete_task("t_r1_ok", "stale client completion", 0) is None
    assert _row("t_r1_ok")[0] == "queued"


def test_failed_run_skips_handoff_gate(monkeypatch):
    calls = _alert_spy(monkeypatch)
    _seed("t_fq_1", status="running", runtime_session_id="sess-fq")
    assert svc.finalize_by_stream_end("t_fq_1", "boom: agent crashed", 1) is True
    row = _row("t_fq_1")
    marks = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert row[0] != "queued", "失败运行不得被回队续跑"
    assert "HANDOFF_RESUME" not in marks
    assert "HANDOFF_MISSING" not in marks
    assert calls == [], "失败运行不得发升级告警"
    assert (row[1] or "").startswith("ORIGINAL"), "prompt 不得被引导语覆盖"


def test_structured_output_with_nonzero_exit_still_gates(monkeypatch):
    _alert_spy(monkeypatch)
    out = json.dumps({"actions": ["noop"], "conclusion": "done"})
    _seed("t_fq_2", status="running", runtime_session_id="sess-fq2")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET result_text=?, self_reported=1 WHERE id=?",
                  (out, "t_fq_2"))
        db.commit()
    assert svc.finalize_by_stream_end("t_fq_2", out, 1) is False
    row = _row("t_fq_2")
    assert row[0] == "queued"
    marks = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_RESUME" in marks


def test_stale_stream_end_cannot_kill_pending_resume(monkeypatch):
    calls = _alert_spy(monkeypatch)
    _seed("t_r1_ok", status="queued", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1},
                             {"error_code": "HANDOFF_RESUME", "attempt": 1,
                              "source": "stream_end"}]))
    assert svc.finalize_by_stream_end("t_r1_ok", "stale stream end", 0) is False
    row = _row("t_r1_ok")
    assert row[0] == "queued"
    codes = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_RESUME" in codes
    missing = next(e for e in _errors_of(row) if e.get("error_code") == "HANDOFF_MISSING")
    assert missing["attempt"] == 1
    assert calls == []
    assert svc.finalize_by_stream_end("t_r1_ok", "stale again", 0) is False
    assert calls == []
    assert _row("t_r1_ok")[0] == "queued"


def test_stream_end_resumes_on_first_missing(monkeypatch):
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    assert svc.finalize_by_stream_end("t_r1_ok", "stream", 0) is False
    assert _row("t_r1_ok")[0] == "queued"



def test_alert_card_payload_has_structured_fields(monkeypatch):
    from src.domains.runtime.im import notify as N

    task = {"id": "t_card", "repo_key": REPO, "issue_id": f"#{ISSUE_NUM}",
            "agent_type": "coding", "event_seq": 42,
            "server_url": "https://grape.example.com"}
    rep = {"node": "coding", "target_agent": "qa", "attempt": 2}
    fields = hg._alert_fields(task, rep, 2)
    assert ("📦 仓库", "hs/repo") in fields
    assert ("🎯 Issue", f"#{ISSUE_NUM}") in fields
    assert ("🧩 节点", "coding") in fields
    assert ("➡️ 下一棒", "qa") in fields
    assert ("🔁 连续自报", "2 次") in fields
    assert any(k == "🧭 建议下一步" for k, _ in fields)

    url = hg.event_detail_url(task)
    assert url.endswith("/app/hs/repo/#event/42")
    payload = N._make_payload("handoff_alert", hg._alert_text(task, rep, 2), REPO,
                              ISSUE_NUM, "", 1, "", event_url=url,
                              card_fields=fields, attempt=2)
    assert set(payload) <= set(N._PAYLOAD_KEYS)
    card, text_card = N.build_cards_from_payload(payload)
    pairs = dict(f for b in card.blocks if b.kind == "fields" for f in b.fields)
    assert pairs["📦 仓库"] == "hs/repo" and pairs["➡️ 下一棒"] == "qa"
    assert "连续 2 次未交接" in card.title
    from src.domains.runtime.im.channel.card import render_text
    flat = render_text(text_card)
    for token in ("仓库", "Issue", "节点", "下一棒", "建议下一步", url):
        assert token in flat



def test_resume_markers_never_evict_attempt_counter():
    _seed("t_r1_ok", runtime_session_id="oc-abc")

    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET errors=? WHERE id='t_r1_ok'",
            (json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1}]),))
        db.commit()
    for _ in range(4):
        hg._store_resume_entry("t_r1_ok", {"error_code": "HANDOFF_RESUME_SKIPPED",
                                           "reason": "requeue_failed"})
        svc._mark_requeue_guard(db.cursor(), "t_r1_ok")
    entries = _errors_of(_row("t_r1_ok"))
    codes = [e.get("error_code") for e in entries if isinstance(e, dict)]
    assert "HANDOFF_MISSING" in codes
    assert next(e for e in entries
                if e.get("error_code") == "HANDOFF_MISSING")["attempt"] == 1
    assert len(entries) <= 8


def test_transient_requeue_carries_handoff_markers(monkeypatch):
    from src.domains.runtime.engine import transient_retry as tr

    _seed("t_r1", runtime_session_id="oc-abc")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET errors=? WHERE id='t_r1'",
            (json.dumps([
                {"error_code": "HANDOFF_MISSING", "attempt": 2},
                {"error_code": "HANDOFF_RESUME", "attempt": 1, "source": "stream_end"},
                {"error_code": "HANDOFF_ALERTED", "attempt": 2},
                {"error_code": "HANDOFF_RESUME_SKIPPED", "reason": "requeue_failed"},
                {"error_code": "NO_TOKEN", "reason": "x"},
            ]),))
        db.commit()
    tr._do_requeue("t_r1")
    entries = _errors_of(_row("t_r1"))
    codes = [e.get("error_code") for e in entries if isinstance(e, dict)]
    assert "TRANSIENT_RETRY" in codes
    assert "NO_TOKEN" not in codes
    missing = next(e for e in entries if e.get("error_code") == "HANDOFF_MISSING")
    assert missing["attempt"] == 2
    assert "HANDOFF_RESUME" in codes
    assert "HANDOFF_ALERTED" in codes
    assert "HANDOFF_RESUME_SKIPPED" in codes


def test_append_task_error_keeps_handoff_pins():
    from src.domains.runtime.engine import transient_retry as tr

    _seed("t_r1", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1},
                             {"error_code": "HANDOFF_RESUME", "attempt": 1}]))
    for i in range(6):
        tr._append_task_error("t_r1", {"error_code": "BUSINESS_ERR", "n": i})
    entries = _errors_of(_row("t_r1"))
    codes = [e.get("error_code") for e in entries if isinstance(e, dict)]
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RESUME" in codes
    assert len(entries) <= 5


# ---------------------------------------------------------------- 自愈标记保活（Issue #7026）

def test_store_resume_entry_pins_all_carry_codes():
    """keep_codes 与 HANDOFF_CARRY_CODES 同源：RESUME/RECOVERED 也被保活。"""
    _seed("t_r1", runtime_session_id="oc-abc",
          errors=json.dumps([
              {"error_code": "HANDOFF_MISSING", "attempt": 1},
              {"error_code": "HANDOFF_RESUME", "attempt": 1, "source": "stream_end"},
              {"error_code": "HANDOFF_RECOVERED", "from": "issue_waiting", "attempt": 1},
          ]))
    for _ in range(6):
        hg._store_resume_entry("t_r1", {"error_code": "BUSINESS_ERR", "n": 1})
    codes = [e.get("error_code") for e in _errors_of(_row("t_r1"))]
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RESUME" in codes
    assert "HANDOFF_RECOVERED" in codes


def test_recovered_marker_survives_slot_trimming():
    """5 槽裁剪（transient_retry 路径）不得挤掉 RECOVERED（否则指标回到固定噪声）。"""
    from src.domains.runtime.engine import transient_retry as tr

    _seed("t_r1", runtime_session_id="oc-abc",
          errors=json.dumps([
              {"error_code": "HANDOFF_MISSING", "attempt": 2},
              {"error_code": "HANDOFF_RESUME", "attempt": 1, "source": "stream_end"},
              {"error_code": "HANDOFF_RECOVERED", "from": "a2a_event", "attempt": 2},
          ]))
    for i in range(8):
        tr._append_task_error("t_r1", {"error_code": "BUSINESS_ERR", "n": i})
    entries = _errors_of(_row("t_r1"))
    codes = [e.get("error_code") for e in entries if isinstance(e, dict)]
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RECOVERED" in codes
    assert codes.count("HANDOFF_RECOVERED") == 1


def test_store_resume_entry_drops_skipped_when_recovered_written():
    """RECOVERED 写入时取代 RESUME_SKIPPED：pinned ≤4（+MODEL_CONFIG_ALERT=5=槽位）。"""
    _seed("t_r1", runtime_session_id="oc-abc",
          errors=json.dumps([
              {"error_code": "HANDOFF_MISSING", "attempt": 1},
              {"error_code": "HANDOFF_RESUME_SKIPPED", "reason": "session_busy"},
              {"error_code": "HANDOFF_RESUME", "attempt": 1, "source": "stream_end"},
          ]))
    hg._store_resume_entry("t_r1", {
        "error_code": "HANDOFF_RECOVERED", "from": "issue_waiting", "attempt": 1,
    }, drop_codes=frozenset({"HANDOFF_RESUME_SKIPPED"}))
    entries = _errors_of(_row("t_r1"))
    codes = [e.get("error_code") for e in entries if isinstance(e, dict)]
    assert "HANDOFF_RESUME_SKIPPED" not in codes
    assert codes.count("HANDOFF_RECOVERED") == 1
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RESUME" in codes
