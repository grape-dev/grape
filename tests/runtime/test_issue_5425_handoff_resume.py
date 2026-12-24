# -*- coding: utf-8 -*-
"""Issue #5425：缺交接的「原会话续跑」补救闭环（R1）——流收尾单一闸门版。

架构口径（收敛后）：自报端点 = 纯记录器（产物而非闸门）；交接判定、续跑、
升级告警的唯一入口是 service.finalize_by_stream_end（引擎流收尾）。
这些用例直接驱动 finalize_by_stream_end 验证状态机。

覆盖验收：
- attempt=1 触发且仅触发一次续跑；回队后不落终态、prompt=guidance 单源；
- attempt≥2 不再续跑（直接升级）；
- 无能力/无会话/会话占用/回队失败 → 记录结构化原因后走既有行为（升级+收尾）；
- stale 客户端收尾不得杀掉等待中的续跑轮（complete_task 侧 resume_pending 守卫）；
- 升级卡片 payload 带仓库/Issue/节点/下一棒/连续次数/事件深链，文本 fallback 保留。
"""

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
    """监听升级告警调用（避免测试环境真发通知）。"""
    calls = []
    monkeypatch.setattr(hg, "notify_missing_handoff",
                        lambda t, r: calls.append(t["id"]) or True)
    return calls


# ---------------------------------------------------------------- R1 主链（流收尾驱动）

def test_first_stream_end_requeues_with_same_guidance(monkeypatch):
    """attempt=1 流收尾：回队续跑一次，prompt 来自 _guidance 单源，任务不落终态。"""
    _seed(runtime_session_id="oc-abc")
    assert svc.finalize_by_stream_end("t_r1", "stream ended", 0) is False

    row = _row()
    assert row[0] == "queued"                     # 回队等待续跑轮
    assert row[2] in (None, "")                   # started_at 复位（新代次）
    assert row[3] == 0 and row[4] == 0            # stream_ended/self_reported 复位
    assert row[6] == "oc-abc"                     # 会话指针保留（沿用原会话）
    assert row[1] == hg._guidance("coding")
    codes = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RESUME" in codes
    resume = next(e for e in _errors_of(row) if e.get("error_code") == "HANDOFF_RESUME")
    assert resume["source"] == "stream_end"
    assert "prompt_sha256_12" in resume and "prompt" not in resume

    # 只续跑一次：模拟续跑轮被认领（running）后流再收尾 → attempt=2 升级收尾，不再回队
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
    """attempt≥2：直接升级，不再发起续跑。"""
    _seed("t_r1_second", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1}]))
    calls = _alert_spy(monkeypatch)
    monkeypatch.setattr(hg, "resume_missing_handoff",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not resume")))
    assert svc.finalize_by_stream_end("t_r1_second", "round2", 0) is True
    assert calls == ["t_r1_second"]
    assert _row("t_r1_second")[0] == "completed"


def test_no_resume_capability_degrades(monkeypatch):
    """引擎不可续跑 → 记录 engine_no_resume，升级告警后照常收尾（不挂 running）。"""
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
    """无会话指针（runtime/issue_session_id 全空）→ no_session，升级后收尾。"""
    _seed("t_r1_nosess")
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_nosess", "stream", 0) is True
    assert any(e.get("reason") == "no_session" for e in _errors_of(_row("t_r1_nosess")))
    assert calls == ["t_r1_nosess"]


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
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_busy", "stream", 0) is True
    assert any(e.get("reason") == "session_busy" for e in _errors_of(_row("t_r1_busy")))
    assert calls == ["t_r1_busy"]


def test_requeue_failure_degrades(monkeypatch):
    """回队失败 → requeue_failed，升级后收尾。"""
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    monkeypatch.setattr(svc, "requeue_task", lambda *a, **k: False)
    calls = _alert_spy(monkeypatch)
    assert svc.finalize_by_stream_end("t_r1_ok", "stream", 0) is True
    assert any(e.get("reason") == "requeue_failed" for e in _errors_of(_row("t_r1_ok")))
    assert calls == ["t_r1_ok"]


def test_stale_complete_cannot_kill_pending_resume(monkeypatch):
    """已发起续跑但续跑轮尚未认领 → 迟到收尾不得定案。"""
    _seed("t_r1_ok", status="queued", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_RESUME", "attempt": 1}]))
    assert svc.complete_task("t_r1_ok", "stale client completion", 0) is None
    assert _row("t_r1_ok")[0] == "queued"


def test_failed_run_skips_handoff_gate(monkeypatch):
    """失败结束（exit!=0、无结构化产出）不触发交接闸门——失败归重试机器，
    不得被当成「待补交接」回队（否则 crash 的运行会拿着引导语再跑一轮）。"""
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
    """exit!=0 但带 actions+conclusion（可复活为成功）→ 仍按成功运行判交接。"""
    _alert_spy(monkeypatch)
    out = json.dumps({"actions": ["noop"], "conclusion": "done"})
    _seed("t_fq_2", status="running", runtime_session_id="sess-fq2")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET result_text=?, self_reported=1 WHERE id=?",
                  (out, "t_fq_2"))
        db.commit()
    assert svc.finalize_by_stream_end("t_fq_2", out, 1) is False  # 闸门命中 → 回队续跑
    row = _row("t_fq_2")
    assert row[0] == "queued"
    marks = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_RESUME" in marks


def test_stale_stream_end_cannot_kill_pending_resume(monkeypatch):
    """架构守护 #2979 C-1 回归：流收尾侧 resume_pending 守卫——续跑排队中重复流收尾
    不得推 attempt 到 2、不得发升级告警、任务保持 queued。"""
    calls = _alert_spy(monkeypatch)
    _seed("t_r1_ok", status="queued", runtime_session_id="oc-abc",
          errors=json.dumps([{"error_code": "HANDOFF_MISSING", "attempt": 1},
                             {"error_code": "HANDOFF_RESUME", "attempt": 1,
                              "source": "stream_end"}]))
    # 模拟老 worker 迟到流收尾（不带 run_token 的重试）
    assert svc.finalize_by_stream_end("t_r1_ok", "stale stream end", 0) is False
    row = _row("t_r1_ok")
    assert row[0] == "queued"                     # 未被定案
    codes = [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]
    assert "HANDOFF_RESUME" in codes
    # attempt 仍为 1（未被推到 2）
    missing = next(e for e in _errors_of(row) if e.get("error_code") == "HANDOFF_MISSING")
    assert missing["attempt"] == 1
    # 无升级告警
    assert calls == []
    # 再投一次，幂等
    assert svc.finalize_by_stream_end("t_r1_ok", "stale again", 0) is False
    assert calls == []
    assert _row("t_r1_ok")[0] == "queued"


def test_stream_end_resumes_on_first_missing(monkeypatch):
    """流结束首次缺交接也先续跑（成功则不收尾）。"""
    _seed("t_r1_ok", runtime_session_id="oc-abc")
    assert svc.finalize_by_stream_end("t_r1_ok", "stream", 0) is False
    assert _row("t_r1_ok")[0] == "queued"


# ---------------------------------------------------------------- R2 升级卡片

def test_alert_card_payload_has_structured_fields(monkeypatch):
    """升级卡片：字段齐备 + 事件深链；outbox payload 重投同样还原字段。"""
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


# ---------------------------------------------------------------- 标记保活（防无限续跑）

def test_resume_markers_never_evict_attempt_counter():
    """errors 只留 5 条：续跑/回队/跳过标记不得挤掉 HANDOFF_MISSING 计数。

    否则续跑轮再收尾时 attempt 归 1 → 每轮都续跑 → 无限回队（验收里「仅 1 次」失效）。
    """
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
    """瞬时回炉不得清掉交接计数/续跑标记（否则续跑轮可再次续跑）。"""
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
