import os
import sys
import uuid
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.event_store import append_event, event_type_for_seq
from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import service as service_mod
from src.domains.runtime.engine.service import enqueue_task
from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime.agents import executor as ex
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/test-5030-eventtype"
LABEL = "[Agent:coding|repo:owner/test-5030|engine:hermes-1] "


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE ?", (REPO + "%",))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE ?", (REPO + "%",))
        c.execute("DELETE FROM events WHERE repo_key LIKE ?", (REPO + "%",))
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name='t5030rt')")
        c.execute("DELETE FROM agent_runtimes WHERE name='t5030rt'")
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _clean()
    yield
    _clean()


def _seed_session(agent_type="coding"):
    with db_lock:
        c = db.cursor()
        sid = "t5030sess-%s" % uuid.uuid4().hex[:8]
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, status, skill) "
            "VALUES (?,?,?,?,?)", (sid, REPO, agent_type, "idle", "t5030skill"))
        db.commit()
    return sid


def _seed_runtime():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, installed, "
                  "healthy, status, scope, owner_id) "
                  "VALUES ('t5030rt','t5030rt',0,1,1,'online','global','')")
        rid = c.lastrowid
        db.commit()
    return rid


def _task_row(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT id, event_type FROM agent_tasks WHERE repo_key=? AND event_seq=?",
            (REPO, seq)).fetchone()



def test_create_direct_task_persists_real_event_type():
    _seed_session()
    seq = append_event(REPO, "a2a_event", title="t5030", issue_id="#5030", agent_type="coding")
    assert seq > 0
    tid = ep._create_direct_task(
        REPO, seq, "coding", "", "t5030skill", skill_path="", engine_id=0,
        evt={"type": "a2a_event", "issue_id": "#5030",
             "repository": "owner/test-5030-eventtype"},
        skip_event_config=True)
    assert tid, "direct 任务行必须创建成功"
    row = _task_row(seq)
    assert row and row[1] == "a2a_event", f"落库 event_type 必须取事件的真实类型，实际 {row}"


def test_create_direct_task_accepts_event_type_key():
    _seed_session()
    seq = append_event(REPO, "issue_comment", title="t5030", issue_id="#5030", agent_type="coding")
    tid = ep._create_direct_task(
        REPO, seq, "coding", "", "t5030skill", skill_path="", engine_id=0,
        evt={"event_type": "issue_comment", "issue_id": "#5030",
             "repository": "owner/test-5030-eventtype"},
        skip_event_config=True)
    assert tid
    assert _task_row(seq)[1] == "issue_comment"


def test_create_direct_task_falls_back_to_events_by_seq():
    _seed_session()
    seq = append_event(REPO, "pull_request_updated", title="t5030", issue_id="#5030",
                       agent_type="coding")
    tid = ep._create_direct_task(
        REPO, seq, "coding", "", "t5030skill", skill_path="", engine_id=0,
        evt={"issue_id": "#5030", "repository": "owner/test-5030-eventtype"},
        skip_event_config=True)
    assert tid
    assert _task_row(seq)[1] == "pull_request_updated"



def test_enqueue_task_backfills_event_type_from_event_seq():
    sid = _seed_session("vod")
    rid = _seed_runtime()
    seq = append_event(REPO, "a2a_event", title="t5030", issue_id="#5030", agent_type="vod")
    tid = enqueue_task(
        agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
        event_type="", repo_key=REPO, agent_type="vod", skill="", env_extra={},
        event_seq=seq)
    assert tid
    assert _task_row(seq)[1] == "a2a_event", "空 event_type 必须由 events 兜底落库"


def test_enqueue_task_keeps_caller_supplied_event_type():
    sid = _seed_session("vod")
    rid = _seed_runtime()
    seq = append_event(REPO, "a2a_event", title="t5030", issue_id="#5030", agent_type="vod")
    tid = enqueue_task(
        agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
        event_type="issue_comment", repo_key=REPO, agent_type="vod", skill="",
        env_extra={}, event_seq=seq)
    assert tid
    assert _task_row(seq)[1] == "issue_comment", "调用方显式传值必须优先"


def test_enqueue_task_backfill_failure_does_not_block():
    sid = _seed_session("vod")
    rid = _seed_runtime()
    seq = append_event(REPO, "a2a_event", title="t5030", issue_id="#5030", agent_type="vod")
    with patch("src.domains.runtime.event_store.db") as _boom_db:
        _boom_db.cursor.side_effect = RuntimeError("boom")
        tid = enqueue_task(
            agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".",
            event_type="", repo_key=REPO, agent_type="vod", skill="", env_extra={},
            event_seq=seq)
    assert tid, "兜底查询失败不得阻断入队（补偿逻辑不升级为任务失败）"
    assert _task_row(seq)[1] == ""



def test_worker_backfills_empty_event_type_from_events(caplog):
    seq = append_event(REPO, "issue_comment", title="t5030", issue_id="#5030",
                       agent_type="coding")
    task = {"id": "t5030w1", "event_type": "", "event_seq": seq,
            "repo_key": REPO, "agent_type": "coding"}
    with caplog.at_level("INFO"):
        assert agent_mod._backfill_task_event_type(task) is True
    assert task["event_type"] == "issue_comment"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert f"seq={seq}" in text and "issue_comment" in text, "回填必须留 seq → 回填值日志"

    env = {}
    ex._apply_runtime_env_contract(env, event_type=task["event_type"], account="alice",
                                   repo_key=REPO, label=LABEL, backend_name="hermes",
                                   event_seq=seq)
    assert env["DEVOPS_EVENT_TYPE"] == "issue_comment"


def test_worker_keeps_existing_event_type_and_skips_without_seq():
    task = {"id": "t5030w2", "event_type": "a2a_event", "event_seq": 123456}
    assert agent_mod._backfill_task_event_type(task) is False
    assert task["event_type"] == "a2a_event"

    task2 = {"id": "t5030w3", "event_type": "", "event_seq": 0}
    assert agent_mod._backfill_task_event_type(task2) is False
    assert task2["event_type"] == ""


def test_worker_backfill_unknown_seq_keeps_empty():
    task = {"id": "t5030w4", "event_type": "", "event_seq": 999999999}
    assert agent_mod._backfill_task_event_type(task) is False
    assert task["event_type"] == ""


def test_event_type_for_seq_returns_events_value():
    seq = append_event(REPO, "issue_opened", title="t5030", issue_id="#5030",
                       agent_type="issue")
    assert event_type_for_seq(seq) == "issue_opened"
    assert event_type_for_seq(0) == ""
    assert event_type_for_seq(999999999) == ""



def test_pr_pseudo_card_does_not_warn_grape_issue_id():
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(msg)), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="weekly-13"):
        ex._apply_runtime_env_contract(
            {"DEVOPS_EVENT_TYPE": "pull_request_updated", "ACCOUNT": "alice",
             "PR_NUMBER": "42"},
            event_type="pull_request_updated", repo_key=REPO, label=LABEL,
            backend_name="hermes")
    text = " ".join(warnings)
    assert "GRAPE_ISSUE_ID" not in text
    assert "GRAPE_WORK_BRANCH" not in text


def test_repo_without_scene_branch_warns_declared_missing():
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(msg)), \
            patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                  return_value="18794"), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value=""):
        env = {"ISSUE_NUMBER": "5030", "ACCOUNT": "alice"}
        ex._apply_runtime_env_contract(env, event_type="issue_opened", repo_key=REPO,
                                       label=LABEL, backend_name="hermes")
    text = " ".join(warnings)
    assert "GRAPE_WORK_BRANCH" in text, "无场景基线须显式告警（#6419 声明一致性口径）"
    assert env["GRAPE_ISSUE_ID"] == "18794"


def test_missing_required_var_still_warns_with_context():
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(msg)):
        ex._apply_runtime_env_contract(
            {}, event_type="", repo_key="", label=LABEL,
            backend_name="hermes", event_seq=153212)
    text = " ".join(warnings)
    assert "DEVOPS_EVENT_TYPE" in text, "必知量缺失仍必须 WARNING"
    assert "seq=153212" in text
    assert "issue_id=" in text
    assert "backend=hermes" in text

def test_issue_card_resolve_failure_warns_not_silenced():
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(msg)), \
            patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                  side_effect=RuntimeError("db down")), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="weekly-13"):
        ex._apply_runtime_env_contract(
            {"ISSUE_NUMBER": "5030", "ACCOUNT": "alice"},
            event_type="issue_opened", repo_key=REPO, label=LABEL,
            backend_name="hermes")
    text = " ".join(warnings)
    assert "GRAPE_ISSUE_ID resolve failed" in text, "查询故障必须打 WARNING"
    assert "runtime env contract missing" in text
    assert "GRAPE_ISSUE_ID" in text


def test_scene_work_branch_resolve_failure_warns_not_silenced():
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(msg)), \
            patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                  return_value="18794"), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  side_effect=RuntimeError("scene db down")):
        ex._apply_runtime_env_contract(
            {"ISSUE_NUMBER": "5030", "ACCOUNT": "alice"},
            event_type="issue_opened", repo_key=REPO, label=LABEL,
            backend_name="hermes")
    text = " ".join(warnings)
    assert "GRAPE_WORK_BRANCH declared lookup failed" in text, "查询故障必须打 WARNING"
    assert "runtime env contract missing" in text
    assert "GRAPE_WORK_BRANCH" in text


def test_streak_full_missing_ignores_not_applicable_vars():
    key = ("hermes", "coding")
    ex._contract_streak.pop(key, None)
    try:
        with patch.object(ex.log, "error", lambda *a, **k: None), \
                patch.object(ex.log, "warning", lambda *a, **k: None), \
                patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                      return_value=""), \
                patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                      return_value=""):
            ex._apply_runtime_env_contract(
                {"ISSUE_NUMBER": "5030"},
                event_type="issue_opened", repo_key=REPO, label=LABEL,
                backend_name="hermes")
        assert ex._contract_streak.get(key, 0) == 0, "不适用变量不得计入连续全缺"
    finally:
        ex._contract_streak.pop(key, None)


def test_not_applicable_card_is_counted_separately():
    seen = []
    debugs = []
    with patch("src.domains.insight.observability.record_runtime_env_contract_not_applicable",
               lambda backend, agent_type, var: seen.append((backend, agent_type, var))), \
            patch.object(ex.log, "debug", lambda msg, *a, **k: debugs.append(msg)), \
            patch.object(ex.log, "warning", lambda *a, **k: None), \
            patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                  return_value=""):
        ex._apply_runtime_env_contract(
            {"ISSUE_NUMBER": "5030", "ACCOUNT": "alice"},
            event_type="issue_opened", repo_key=REPO, label=LABEL,
            backend_name="hermes")
    normalized = [(b.lower(), a.lower(), v.upper()) for b, a, v in seen]
    assert ("hermes", "coding", "GRAPE_ISSUE_ID") in normalized, \
        "卡片结构性不适用必须计入独立 Counter（否则无法与真缺失区分）"
    assert any("GRAPE_ISSUE_ID" in d for d in debugs), "不适用分支保留 debug 便于排查"
    assert any("not applicable" in m and "GRAPE_ISSUE_ID" in m for m in debugs), \
        "debug 文案保持不变"



def test_claim_response_backfills_empty_event_type_for_remote_worker():
    sid = _seed_session("coding")
    rid = _seed_runtime()
    seq = append_event(REPO, "issue_comment", title="t5030", issue_id="#5030",
                       agent_type="coding")
    tid = enqueue_task(
        agent_session_id=sid, runtime_id=rid, prompt="p", cwd=".", event_type="",
        repo_key=REPO, agent_type="coding", skill="t5030skill", env_extra={},
        event_seq=seq)
    assert tid
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET event_type='' WHERE id=?", (tid,))
        db.commit()
    task = service_mod.claim(rid)
    assert task and task["id"] == tid, "claim 必须认领到该任务"
    assert task["event_type"] == "issue_comment", \
        "claim 响应必须按 event_seq 回填 events.event_type（远端 worker 无需本地库）"


def test_claim_by_tag_response_backfills_empty_event_type_for_remote_worker():
    sid = _seed_session("coding")
    rid = _seed_runtime()
    with db_lock:
        db.cursor().execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
            (rid, "coding"))
        db.commit()
    service_mod._CLAIM_HEALTH_CACHE.clear()
    seq = append_event(REPO, "issue_comment", title="t5030", issue_id="#5030",
                       agent_type="coding")
    tid = enqueue_task(
        agent_session_id=sid, runtime_id=0, prompt="p", cwd=".", event_type="",
        repo_key=REPO, agent_type="coding", skill="t5030skill", env_extra={},
        event_seq=seq, pool_agent_type="coding", pool_tag="coding")
    assert tid
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET event_type='' WHERE id=?", (tid,))
        db.commit()
    task = service_mod.claim_by_tag("coding", rid)
    assert task and task["id"] == tid, "claim_by_tag 必须认领到该池任务"
    assert task["event_type"] == "issue_comment", \
        "claim_by_tag 响应必须按 event_seq 回填 events.event_type（与 claim 同口径）"

