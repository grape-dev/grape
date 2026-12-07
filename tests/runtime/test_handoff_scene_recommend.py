"""智能推荐派发事件的交接义务判定（handoff guard）。

智能推荐任务只判定 scene_id，交棒由平台在任务收尾后补建 a2a_event。若按普通
节点要求 agent 交棒，流结束那一刻事件通常还没落库（实测差 0.9~2 秒），每一单
都会误报「未交接」。写侧在派发时回填 `scene_recommend` 标记，读侧据此跳过。

这里只验判定本身（直接喂库里的模拟 issue/events/场景配置）：标记命中 → 不要求
交接；无标记/标记不可解析 → 维持原有义务判定，不放宽。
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
from src.domains.runtime.event_store import append_event
from src.domains.runtime.pipeline import event_pipeline as ep

REPO = "gitcode:ho/recorepo"

NODES = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "issue", "tag": "issue", "next": "coding", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _fresh(scene_id: str, nodes=NODES):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, ?, ?, 1, '')",
            (scene_id, scene_id, json.dumps(nodes, ensure_ascii=False)),
        )
        db.commit()


def _issue(scene_id: str, number: int, status: str = "processing"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(number)))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', ?, ?)",
            (REPO, str(number), status, scene_id),
        )
        db.commit()


def _task(number: int, agent_type: str = "vod", event_seq: int = 0):
    return {
        "id": f"t-{number}-{agent_type}",
        "repo_key": REPO,
        "agent_type": agent_type,
        "issue_id": f"#{number}",
        "event_seq": event_seq,
        "started_at": "2026-12-01T00:00:00+00:00",
        "created_at": "2026-12-01T00:00:00+00:00",
    }


def _source_event(number: int, marked: bool) -> int:
    payload = {"issue_number": number}
    if marked:
        payload["scene_recommend"] = True
    return append_event(
        repo_key=REPO, event_type="issue_opened", issue_id=f"#{number}",
        agent_type="vod", payload=payload, status="completed",
    )


def _corrupt_payload(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET payload=? WHERE seq=?", ("{not-json", seq))
        db.commit()


def _payload(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def test_scene_recommend_task_has_no_handoff_obligation():
    _fresh("scene-rec-1")
    _issue("scene-rec-1", 91001)
    seq = _source_event(91001, marked=True)

    rep = hg.check_task_handoff(_task(91001, "vod", event_seq=seq))

    assert rep["status"] == hg.STATUS_NOT_REQUIRED, rep
    assert rep["reason"] == "scene_recommend_platform_handoff", rep


def test_regular_task_keeps_handoff_obligation():
    _fresh("scene-rec-2")
    _issue("scene-rec-2", 91002)
    seq = _source_event(91002, marked=False)

    rep = hg.check_task_handoff(_task(91002, "vod", event_seq=seq))

    assert rep["status"] == hg.STATUS_MISSING, rep
    assert rep["reason"] == "no_handoff", rep


def test_unparsable_payload_falls_back_to_obligation():
    _fresh("scene-rec-3")
    _issue("scene-rec-3", 91003)
    seq = _source_event(91003, marked=False)
    _corrupt_payload(seq)

    rep = hg.check_task_handoff(_task(91003, "vod", event_seq=seq))

    assert rep["status"] == hg.STATUS_MISSING, rep


def test_marker_helper_is_idempotent_and_flips_the_judgement():
    _fresh("scene-rec-4")
    _issue("scene-rec-4", 91004)
    seq = _source_event(91004, marked=False)

    before = hg.check_task_handoff(_task(91004, "vod", event_seq=seq))
    assert before["status"] == hg.STATUS_MISSING, before

    assert ep._mark_scene_recommend_event(seq) is True
    assert _payload(seq).get("scene_recommend") is True
    assert ep._mark_scene_recommend_event(seq) is True

    after = hg.check_task_handoff(_task(91004, "vod", event_seq=seq))
    assert after["status"] == hg.STATUS_NOT_REQUIRED, after


def test_marker_helper_rejects_missing_seq():
    assert ep._mark_scene_recommend_event(0) is False
    assert ep._mark_scene_recommend_event(None) is False


def test_enqueue_marks_recommend_dispatch():
    import inspect

    source = inspect.getsource(ep._enqueue_pipeline_task)
    assert "_mark_scene_recommend_event(seq)" in source
    assert "if is_scene_recommend:" in source