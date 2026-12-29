"""Issue #7706：failed→resume 后 clarify 续跑按当前节点派发，不再误派 VOD。

get_events 契约按 seq 倒序返回（最新在前）。修复前两处 `reversed(events)`
把最早事件当成最新：resume 取到最早完成节点 vod（stage 落回 issue），clarify
续跑兜底又取到 vod 而非最近被打断的 coding。
"""
import json
from unittest.mock import patch

from src.api import a2a_dispatch as ad
from src.domains.runtime import issue_resume as ir

RK = "gitcode:test/issue7706"
NUM = 7706
NODES = [
    {"id": "vod", "tag": "vod", "next": "issue"},
    {"id": "issue", "tag": "issue", "next": "coding"},
    {"id": "coding", "tag": "coding", "next": "qa"},
    {"id": "qa", "tag": "qa", "next": "done"},
]


def _events_desc():
    """与 get_events 契约一致：seq 倒序（最新在前）。"""
    return [
        {"seq": 104, "agent_type": "coding", "status": "failed"},
        {"seq": 103, "agent_type": "issue", "status": "completed"},
        {"seq": 102, "agent_type": "vod", "status": "completed"},
        {"seq": 101, "agent_type": "vod", "status": "completed"},
    ]


def _resolve(stage, owner, events=None):
    patches = [
        patch("src.api.session_store.get_issue_stage",
              return_value={"stage": stage, "owner_agent": owner}),
        patch("src.api.session_store.get_issue_scene", return_value=("default", 0)),
        patch("src.domains.mgmt.pipeline_config.get_node_by_tag",
              side_effect=lambda scene, tag, **kw: {"id": tag, "skill": ""}),
        patch("src.domains.runtime.event_store.get_events",
              return_value=[] if events is None else events),
        patch("src.domains.runtime.engine.a2a_skill_selection.select_target_skill",
              return_value={}),
    ]
    for _p in patches:
        _p.start()
    try:
        return ad._resolve_continuation_target(RK, NUM, "请开发")
    finally:
        for _p in reversed(patches):
            _p.stop()


def test_resolve_continuation_target_resume_uses_latest_interrupted_node():
    info = _resolve("issue", "resume", _events_desc())
    assert info["agent"] == "coding", info


def test_resolve_continuation_target_resume_keeps_recorded_stage():
    events = [{"seq": 103, "agent_type": "issue", "status": "completed"}]
    info = _resolve("coding", "resume", events)
    assert info["agent"] == "coding", info


def test_resolve_continuation_target_resume_without_events_uses_stage():
    info = _resolve("coding", "resume")
    assert info["agent"] == "coding", info


def test_resolve_continuation_target_normal_issue_owner_not_regressed():
    info = _resolve("issue", "issue", _events_desc())
    assert info["agent"] == "issue", info


def test_resolve_continuation_target_missing_owner_uses_stage():
    info = _resolve("coding", "", _events_desc())
    assert info["agent"] == "coding", info


def test_resolve_continuation_target_missing_owner_and_stage_falls_back_issue():
    info = _resolve("", "", [])
    assert info["agent"] == "issue", info


class _FakeCursor:
    rowcount = 1

    def execute(self, *args, **kwargs):
        return None

    def fetchall(self):
        return []


class _FakeDB:
    def cursor(self):
        return _FakeCursor()

    def commit(self):
        return None


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_issue_resume_targets_next_of_latest_completed_agent():
    captured_stage = {}
    dispatched = {}

    def _fake_set_stage(repo_key, issue_id, stage, owner, **kw):
        captured_stage.update({"stage": stage, "owner": owner})

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=0):
        dispatched.update(json.loads(req.data.decode()))
        return _Resp()

    patches = [
        patch.object(ir, "db_pair", return_value=(_FakeDB(), _FakeLock())),
        patch.object(ir, "get_events", return_value=_events_desc()),
        patch.object(ir, "get_issue_scene", return_value=("default", 0)),
        patch.object(ir, "get_pipeline_config", return_value={"nodes": NODES}),
        patch.object(ir, "set_issue_stage", side_effect=_fake_set_stage),
        patch.object(ir, "resolve_a2a_base", return_value="https://example.test"),
        patch("urllib.request.urlopen", side_effect=_fake_urlopen),
        patch.object(ir, "replay_terminal_comments", return_value={"replayed": 0}),
    ]
    for _p in patches:
        _p.start()
    try:
        out = ir.issue_resume_core(RK, NUM)
    finally:
        for _p in reversed(patches):
            _p.stop()

    assert out["affected"] == 1
    assert out["resume_stage"] == "coding", out
    assert captured_stage == {"stage": "coding", "owner": "resume"}
    assert dispatched["agent"] == "coding", dispatched
    assert out["dispatch"] == "ok"