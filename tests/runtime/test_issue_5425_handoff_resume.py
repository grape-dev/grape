"""Issue #5425：缺交接自报完成的「原会话续跑」补救闭环（R1）。

覆盖验收：
- attempt=1 触发且仅触发一次续跑；回队后不落终态、prompt=guidance 单源；
- attempt≥2 不再续跑；
- 无能力/无会话/会话占用/回队失败 → 记录结构化原因后走既有行为（升级）；
- stale 收尾不得杀掉等待中的续跑轮；
- 升级卡片 payload 带仓库/Issue/节点/下一棒/连续次数/事件深链，文本 fallback 保留。
"""

from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from fastapi.testclient import TestClient

from src.api import auth_token
from src.api.db_setup import init_database
from src.api.main import app
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:hs/repo"
ISSUE_NUM = 8801
CLIENT = TestClient(app)

NODES = [
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _wipe():
    with db_lock:
        c = db.cursor()
        for tid in ("t_r1", "t_r1_ok", "t_r1_busy", "t_r1_nocap", "t_r1_nosess",
                    "t_r1_mate", "t_r1_second"):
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


def _token(task_id="t_r1"):
    return auth_token.issue_session_token(session_key=task_id, repo_key=REPO,
                                          agent_type="coding")


def _complete(task_id, payload=None):
    return CLIENT.post("/api/tasks/complete",
                       json={"result_text": "done", **(payload or {})},
                       headers={"Authorization": f"Bearer {_token(task_id)}"})


def _row(task_id="t_r1"):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, prompt, started_at, stream_ended, self_reported, errors, "
            "runtime_session_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()


def _errors_of(row):
    raw = row[5] or ""
    return json.loads(raw) if raw else []


def test_first_missing_report_requeues_with_same_guidance(monkeypatch):
    """attempt=1：回队续跑一次，prompt 来自 _guidance 单源，任务不落终态。"""
    _seed(runtime_session_id="oc-abc")
    body = _complete("t_r1").json()
    assert body["ok"] is True
    assert body["self_reported"] is False and body["pending_finalize"] is True
    assert body["handoff_required"] is True
    assert body["handoff_resume"] == {"started": True}

    row = _row()
    assert row[0] == "queued"                     # 回队等待续跑轮
    assert row[2] in (None, "")                   # started_at 复位（新代次）
    assert row[3] == 0 and row[4] == 0            # stream_ended/self_reported 复位
    assert row[6] == "oc-abc"                     # 会话指针保留（沿用原会话）
    from src.domains.runtime import handoff_guard as hg
    assert row[1] == hg._guidance(REPO, str(ISSUE_NUM), "qa", "coding")
    codes = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_RESUME" in codes
    resume = next(e for e in _errors_of(row) if e.get("error_code") == "HANDOFF_RESUME")
    assert resume["source"] == "complete"
    assert "prompt_sha256_12" in resume and "prompt" not in resume

    # 只续跑一次：同一任务再自报不能二次回队（第二次走既有升级路径）
    again = _complete("t_r1", {"client_version": "0.3.5"}).json()
    assert again["ok"] is True
    assert (again.get("handoff_resume") or {}).get("started") is not True
    assert _row()[0] == "queued"
    resumes = [e for e in _errors_of(_row())
               if isinstance(e, dict) and e.get("error_code") == "HANDOFF_RESUME"]
    assert len(resumes) == 1


def test_second_attempt_never_resumes(monkeypatch):
    """attempt≥2：直接升级，不再发起续跑。"""
    _seed("t_r1_second", runtime_session_id="oc-abc")
    from src.domains.runtime import handoff_guard as hg
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET errors=? WHERE id=?",
            (json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1}]), "t_r1_second"))
        db.commit()
    calls = []
    monkeypatch.setattr(hg, "notify_missing_handoff", lambda t, r: calls.append(t["id"]) or True)
    monkeypatch.setattr(hg, "resume_missing_handoff",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not resume")))
    body = _complete("t_r1_second", {"client_version": "0.3.5"}).json()
    assert body["self_reported"] is True and body["handoff"]["escalated"] is True
    assert calls == ["t_r1_second"]


def test_no_resume_capability_degrades_to_old_behavior(monkeypatch):
    """引擎不可续跑 → 记录 engine_no_resume，版本门内仍按既有拒绝契约。"""
    from src.domains.runtime import handoff_guard as hg
    _seed("t_r1_nocap", runtime_session_id="oc-abc")
    monkeypatch.setattr(hg, "_engine_name", lambda rid: "codearts-worker-1")
    body = _complete("t_r1_nocap", {"client_version": "0.3.5"}).json()
    assert body["self_reported"] is False
    assert body["handoff_resume"] == {"started": False, "reason": "engine_no_resume"}
    row = _row("t_r1_nocap")
    assert row[0] == "running" and row[1] == "ORIGINAL PROMPT"
    assert any(e.get("error_code") == "HANDOFF_RESUME_SKIPPED"
               and e.get("reason") == "engine_no_resume" for e in _errors_of(row))


def test_missing_session_pointer_degrades():
    _seed("t_r1_nosess")
    body = _complete("t_r1_nosess", {"client_version": "0.3.5"}).json()
    assert body["handoff_resume"] == {"started": False, "reason": "no_session"}
    assert _row("t_r1_nosess")[0] == "running"


def test_same_session_busy_does_not_resume(monkeypatch):
    """同会话已有 running 兄弟 → session_busy，不制造同会话双跑。"""
    _seed("t_r1_busy", runtime_session_id="oc-abc")
    _seed("t_r1_mate", status="running", runtime_session_id="oc-abc")
    with db_lock:
        # 兄弟同 issue_session_id（串行粒度）
        db.cursor().execute(
            "UPDATE agent_tasks SET issue_session_id='isess-5425' WHERE id IN (?,?)",
            ("t_r1_busy", "t_r1_mate"))
        db.commit()
    body = _complete("t_r1_busy", {"client_version": "0.3.5"}).json()
    assert body["handoff_resume"] == {"started": False, "reason": "session_busy"}
    assert _row("t_r1_busy")[0] == "running"


def test_requeue_failure_degrades(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    monkeypatch.setattr(svc, "requeue_task", lambda *a, **k: False)
    body = _complete("t_r1_ok", {"client_version": "0.3.5"}).json()
    assert body["handoff_resume"] == {"started": False, "reason": "requeue_failed"}
    assert _row("t_r1_ok")[0] == "running"


def test_stale_complete_cannot_kill_pending_resume(monkeypatch):
    """已发起续跑但续跑轮尚未认领 → 迟到收尾不得定案。"""
    _seed("t_r1_ok", status="queued", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_RESUME", "attempt": 1}]))
    from src.domains.runtime.engine import service as svc
    assert svc.complete_task("t_r1_ok", "stale client completion", 0) is None
    assert _row("t_r1_ok")[0] == "queued"


def test_stream_end_resumes_on_first_missing(monkeypatch):
    """流结束首次缺交接也先续跑（成功则不收尾）。"""
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    from src.domains.runtime.engine import service as svc
    assert svc.finalize_by_stream_end("t_r1_ok", "stream", 0) is False
    assert _row("t_r1_ok")[0] == "queued"


def test_alert_card_payload_has_structured_fields(monkeypatch):
    """升级卡片：字段齐备 + 事件深链；outbox payload 重投同样还原字段。"""
    from src.domains.runtime import handoff_guard as hg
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
    """errors 只留 5 条：续跑/回队/跳过标记不得挤掉 HANDOFF_MISSING 计数。

    否则续跑轮再自报时 attempt 归 1 → 每轮都续跑 → 无限回队（验收里「仅 1 次」失效）。
    """
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    from src.domains.runtime import handoff_guard as hg
    from src.domains.runtime.engine import service as svc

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
    """瞬时回炉不得清掉交接计数/续跑标记（否则续跑轮可再次续跑）。"""
    from src.domains.runtime.engine import transient_retry as tr

    _seed("t_r1", runtime_session_id="oc-abc")
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET errors=? WHERE id='t_r1'",
            (json.dumps([
                {"error_code": "HANDOFF_MISSING", "attempt": 2},
                {"error_code": "HANDOFF_RESUME", "attempt": 1, "source": "complete"},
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
    assert missing["attempt"] == 2                      # 计数不归零
    assert "HANDOFF_RESUME" in codes
    assert "HANDOFF_ALERTED" in codes
    assert "HANDOFF_RESUME_SKIPPED" in codes


def test_append_task_error_keeps_handoff_pins():
    """普通错误追加到 5 槽上限时，交接计数/续跑标记不被挤出窗口。"""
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
