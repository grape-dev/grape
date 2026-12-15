"""Issue #4707：agent_statuses 按 Issue 实际场景 nodes 派生（后端派生 + 解析顺序）。

缺陷：`_batch_fetch_agent_statuses(keys)` 固定循环 `AGENT_ORDER`（5 个经典 Agent），
无场景入参；`_query_tasks` 里「Issue 级 scene_id → 仓库默认场景」的解析发生在调用
**之后**，卡片落字段时拿不到场景 → 4 节点场景多画 SRE、2/3 节点场景多画 Coding/QA。

Seam：
  ① 单元 `_batch_fetch_agent_statuses(keys, scene_ids=..., stages=...)`（纯派生契约）；
  ② 出口 `_query_tasks(...)`（`/issues/mine` 与「仓库全部」共用，逐 Issue 场景解析）。

覆盖：4/2/5 节点场景、org 场景 id≠tag、未知/空场景回退 AGENT_ORDER、去重留痕排除、
skipped_takeover 排除、takeover→running、done 阶段 skipped/cancelled→completed。
"""
import json

import pytest

from src.domains.runtime import issues_center as ic
from src.domains.mgmt import public as mgmt_public
from src.kernel.session_manager import db, db_lock

RK = "gitcode:test/i4707"

_CLEAN_SQL = [
    "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i4707%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i4707%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i4707%'",
    "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i4707%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i4707%'",
]

SCENE_4 = {
    "scene_id": "scene-4",
    "name": "四节点",
    "nodes": [
        {"id": "vod", "tag": "vod", "name": "VOD"},
        {"id": "issue", "tag": "issue", "name": "Issue"},
        {"id": "coding", "tag": "coding", "name": "Coding"},
        {"id": "qa", "tag": "qa", "name": "QA"},
    ],
}
SCENE_2 = {
    "scene_id": "scene-2",
    "name": "两节点",
    "nodes": [
        {"id": "vod", "tag": "vod", "name": "VOD"},
        {"id": "issue", "tag": "issue", "name": "Issue"},
    ],
}
SCENE_5 = {
    "scene_id": "scene-5",
    "name": "五节点",
    "nodes": [{"id": a, "tag": a, "name": n} for a, n in
              zip(("vod", "issue", "coding", "qa", "sre"),
                  ("VOD", "Issue", "Coding", "QA", "SRE"))],
}
# 组织场景：节点 id 为 org_*，事件 agent_type 记录的是 tag（Issue #2268 双匹配）
SCENE_ORG = {
    "scene_id": "scene-org",
    "name": "组织场景",
    "nodes": [
        {"id": "org_vod", "tag": "vod", "name": "组织受理"},
        {"id": "org_dispatch", "tag": "issue", "name": "组织派发"},
        {"id": "org_aggregate", "tag": "coding", "name": "组织汇总"},
    ],
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql in _CLEAN_SQL:
            c.execute(sql)
        db.commit()


def _patch_scenes(monkeypatch, scenes: dict, default_scene: str = ""):
    """把场景配置与仓库默认场景换成内存表（`get_pipeline_config` 进程缓存不参与本次断言）。"""
    def _get_pipeline_config(scene_id="default", repo_key="", use_cache=True):
        return scenes.get(scene_id)

    def _get_repo_scene(repo_key):
        return default_scene

    monkeypatch.setattr(mgmt_public, "get_pipeline_config", _get_pipeline_config)
    monkeypatch.setattr(mgmt_public, "get_repo_scene", _get_repo_scene)


def _seed_event(num, agent_type, status, seq_hint_title="事件", scene_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, source, agent_type,"
            " title, actor, summary, payload, status, result, scene_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (RK, f"#{num}", "agent_event", "gitcode", agent_type,
             seq_hint_title, "alice", "summary", json.dumps({}), status, "", scene_id))
        db.commit()


def _seed_issue(num, stage="coding", scene_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
            " task_description, status, stage, scene_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (2, "alice", RK, num, f"需求 #{num}", "desc", "processing", stage, scene_id))
        db.commit()


def _agents(rows):
    return [r["agent"] for r in rows]


# ═══════════ ① 单元：按场景 nodes 派生 ═══════════

def test_four_node_scene_has_no_sre(monkeypatch):
    """4 节点场景 → 恰好 4 个节点、无 sre，顺序与场景配置一致，label 取 node.name。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(11)
    out = ic._batch_fetch_agent_statuses([(RK, "#11")], scene_ids={(RK, "#11"): "scene-4"})
    rows = out[(RK, "#11")]
    assert _agents(rows) == ["vod", "issue", "coding", "qa"]
    assert "sre" not in _agents(rows)
    assert [r["label"] for r in rows] == ["VOD", "Issue", "Coding", "QA"]
    # 输出字段不变（下游 DSH 插件 / 前端兜底依赖固定形状）
    assert set(rows[0]) <= {"agent", "label", "status", "status_num", "latest_seq",
                            "latest_title", "raw_status", "takeover"}
    assert {"agent", "label", "status", "status_num", "latest_seq", "latest_title"} <= set(rows[0])


def test_two_node_scene_drops_coding_qa_sre(monkeypatch):
    """2 节点场景 → 只 2 个节点，不得出现 coding/qa/sre（即便有 coding 事件）。"""
    _patch_scenes(monkeypatch, {"scene-2": SCENE_2})
    _seed_issue(12)
    _seed_event(12, "coding", "running")
    out = ic._batch_fetch_agent_statuses([(RK, "#12")], scene_ids={(RK, "#12"): "scene-2"})
    rows = out[(RK, "#12")]
    assert _agents(rows) == ["vod", "issue"]
    for gone in ("coding", "qa", "sre"):
        assert gone not in _agents(rows)


def test_five_node_scene_keeps_five(monkeypatch):
    """5 节点场景 → 仍 5 个（顺序与 AGENT_ORDER 一致）。"""
    _patch_scenes(monkeypatch, {"scene-5": SCENE_5})
    _seed_issue(13)
    out = ic._batch_fetch_agent_statuses([(RK, "#13")], scene_ids={(RK, "#13"): "scene-5"})
    assert _agents(out[(RK, "#13")]) == ["vod", "issue", "coding", "qa", "sre"]


def test_org_scene_matches_events_by_tag(monkeypatch):
    """org 场景节点 id=org_* / tag=事件 agent_type → 按 tag 兜底匹配，label 用 name。"""
    _patch_scenes(monkeypatch, {"scene-org": SCENE_ORG})
    _seed_issue(14)
    _seed_event(14, "vod", "completed")
    _seed_event(14, "coding", "running")
    out = ic._batch_fetch_agent_statuses([(RK, "#14")], scene_ids={(RK, "#14"): "scene-org"})
    rows = out[(RK, "#14")]
    assert _agents(rows) == ["org_vod", "org_dispatch", "org_aggregate"]
    assert [r["label"] for r in rows] == ["组织受理", "组织派发", "组织汇总"]
    assert [r["status"] for r in rows] == ["completed", "pending", "running"]
    assert rows[0]["latest_seq"] is not None  # 匹配到真实事件


def test_unknown_or_empty_scene_falls_back_to_agent_order(monkeypatch):
    """场景未配置 / nodes 为空 → 回退 AGENT_ORDER 5 节点（不因场景缺失把卡片清空）。"""
    _patch_scenes(monkeypatch, {"scene-empty": {"scene_id": "scene-empty", "nodes": []}})
    _seed_issue(15)
    _seed_issue(16)
    out = ic._batch_fetch_agent_statuses(
        [(RK, "#15"), (RK, "#16")],
        scene_ids={(RK, "#15"): "scene-missing", (RK, "#16"): "scene-empty"})
    for num in ("#15", "#16"):
        rows = out[(RK, num)]
        assert _agents(rows) == ["vod", "issue", "coding", "qa", "sre"]
        assert [r["label"] for r in rows] == ["VOD", "Issue", "Coding", "QA", "SRE"]


def test_scene_resolution_exception_falls_back(monkeypatch):
    """get_pipeline_config 抛异常 → 同样回退 AGENT_ORDER（批量路径不因单场景故障整页空卡）。"""
    def _boom(*a, **k):
        raise RuntimeError("scene store down")

    monkeypatch.setattr(mgmt_public, "get_pipeline_config", _boom)
    _seed_issue(17)
    out = ic._batch_fetch_agent_statuses([(RK, "#17")], scene_ids={(RK, "#17"): "scene-4"})
    assert _agents(out[(RK, "#17")]) == ["vod", "issue", "coding", "qa", "sre"]


def test_no_scene_ids_keeps_legacy_shape(monkeypatch):
    """不传 scene_ids（既有调用方）→ 与旧行为一致：5 节点 + 固定 label。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(18)
    out = ic._batch_fetch_agent_statuses([(RK, "#18")])
    assert _agents(out[(RK, "#18")]) == ["vod", "issue", "coding", "qa", "sre"]


# ═══════════ ② 事件口径：留痕排除 / takeover 别名 / done 阶段 ═══════════

def test_dedup_leftover_does_not_override_real_status(monkeypatch):
    """skipped(去重留痕) 不得覆盖真实 completed（与 compute_node_statuses 同口径）。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(19)
    _seed_event(19, "coding", "completed")
    _seed_event(19, "coding", "skipped")
    out = ic._batch_fetch_agent_statuses([(RK, "#19")], scene_ids={(RK, "#19"): "scene-4"})
    coding = next(r for r in out[(RK, "#19")] if r["agent"] == "coding")
    assert coding["status"] == "completed"
    assert coding["status_num"] == 2


def test_skipped_takeover_is_ignored(monkeypatch):
    """skipped_takeover 是「被守门忽略」事件，不参与节点状态映射。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(20)
    _seed_event(20, "qa", "skipped_takeover")
    out = ic._batch_fetch_agent_statuses([(RK, "#20")], scene_ids={(RK, "#20"): "scene-4"})
    qa = next(r for r in out[(RK, "#20")] if r["agent"] == "qa")
    assert qa["status"] == "pending"
    assert qa["latest_seq"] is None


def test_takeover_alias_running_on_scene_nodes(monkeypatch):
    """takeover → running（status_num=1），原始值留 raw_status，场景派生路径同样生效。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(21)
    _seed_event(21, "coding", "takeover")
    out = ic._batch_fetch_agent_statuses([(RK, "#21")], scene_ids={(RK, "#21"): "scene-4"})
    coding = next(r for r in out[(RK, "#21")] if r["agent"] == "coding")
    assert coding["status"] == "running"
    assert coding["status_num"] == 1
    assert coding["raw_status"] == "takeover"
    assert coding["takeover"] is True


def test_done_stage_marks_unrun_nodes_skipped(monkeypatch):
    """done/pending_review 阶段未执行节点给 skipped(5)，与流水线卡一致；cancelled→completed。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(22, stage="done")
    _seed_event(22, "vod", "completed")
    _seed_event(22, "coding", "cancelled")
    out = ic._batch_fetch_agent_statuses(
        [(RK, "#22")], scene_ids={(RK, "#22"): "scene-4"}, stages={(RK, "#22"): "done"})
    rows = {r["agent"]: r for r in out[(RK, "#22")]}
    assert rows["qa"]["status"] == "skipped" and rows["qa"]["status_num"] == 5
    assert rows["coding"]["status"] == "completed" and rows["coding"]["status_num"] == 2


def test_running_stage_keeps_unrun_nodes_pending(monkeypatch):
    """非 done 阶段未执行节点仍 pending(0)（不得提前标 skipped）。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(23)
    out = ic._batch_fetch_agent_statuses(
        [(RK, "#23")], scene_ids={(RK, "#23"): "scene-4"}, stages={(RK, "#23"): "coding"})
    qa = next(r for r in out[(RK, "#23")] if r["agent"] == "qa")
    assert qa["status"] == "pending" and qa["status_num"] == 0


def test_passed_failure_when_later_stage_advanced(monkeypatch):
    """Issue #6539：前置 coding 失败后 sre 已进入，则卡片兜底帧显示 failed_passed(6)。"""
    _patch_scenes(monkeypatch, {"scene-5": SCENE_5})
    _seed_issue(24, stage="sre", scene_id="scene-5")
    _seed_event(24, "coding", "failed")
    _seed_event(24, "sre", "running")
    out = ic._batch_fetch_agent_statuses(
        [(RK, "#24")], scene_ids={(RK, "#24"): "scene-5"}, stages={(RK, "#24"): "sre"})
    rows = {r["agent"]: r for r in out[(RK, "#24")]}
    assert rows["coding"]["status"] == "failed_passed"
    assert rows["coding"]["status_num"] == 6
    assert rows["sre"]["status"] == "running"


# ═══════════ ③ 出口：_query_tasks 逐 Issue 场景解析 ═══════════

def test_query_tasks_derives_nodes_per_issue_scene(monkeypatch):
    """`/issues/mine` 出口：Issue 级场景 4 节点 → 4 个；无 Issue 级场景 → 仓库默认 5 个。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4, "scene-5": SCENE_5}, default_scene="scene-5")
    _seed_issue(31, scene_id="scene-4")
    _seed_issue(32, scene_id="")
    _seed_event(31, "coding", "running")
    out = {it["issue_number"]: it for it in ic._query_tasks("repo_key=?", [RK], "created_at DESC")}
    assert _agents(out[31]["agent_statuses"]) == ["vod", "issue", "coding", "qa"]
    assert _agents(out[32]["agent_statuses"]) == ["vod", "issue", "coding", "qa", "sre"]
    # 其余字段不变：场景来源 / stage / is_running 语义保持原样
    assert out[31]["scene_id"] == "scene-4" and out[31]["scene_source"] == "vod"
    assert out[32]["scene_id"] == "scene-5" and out[32]["scene_source"] == "repo_default"
    assert out[31]["stage"] == "coding"
    assert out[31]["is_running"] is False and out[32]["is_running"] is False
    coding = next(r for r in out[31]["agent_statuses"] if r["agent"] == "coding")
    assert coding["status"] == "running"


def test_query_tasks_respects_issue_stage_for_skipped(monkeypatch):
    """出口同样按 issue.stage 判定 done：未执行节点 skipped，而不是恒 pending。"""
    _patch_scenes(monkeypatch, {"scene-4": SCENE_4})
    _seed_issue(33, stage="pending_review", scene_id="scene-4")
    _seed_event(33, "vod", "completed")
    out = {it["issue_number"]: it for it in ic._query_tasks("repo_key=?", [RK], "created_at DESC")}
    rows = {r["agent"]: r for r in out[33]["agent_statuses"]}
    assert rows["qa"]["status"] == "skipped" and rows["qa"]["status_num"] == 5