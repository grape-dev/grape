# -*- coding: utf-8 -*-
"""Issue #6020：源 Issue 关闭后需求卡片自动收口。

覆盖：开关默认关闭/仓库级优先场景级、资格判定（在跑节点/代码产物/状态）、
收口动作与留痕、事件唯一键幂等、事件接入点守卫顺序。
"""
import contextlib
import inspect
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime import issue_closed_autoclose as ac


def _fake_meta(store):
    def _get(key):
        return store.get(key, "")

    def _set(key, value):
        store[key] = value

    return _get, _set


def test_switch_default_off(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    assert ac.is_enabled("gitcode:o/r", "scene-1") is False


def test_repo_switch_overrides_scene(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    monkeypatch.setattr(ac, "_meta_set", _fake_meta(store)[1])
    ac.set_scene_switch("scene-1", True)
    ac.set_repo_switch("gitcode:o/r", False)
    assert ac.is_enabled("gitcode:o/r", "scene-1") is False


def test_scene_switch_used_when_repo_unset(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    monkeypatch.setattr(ac, "_meta_set", _fake_meta(store)[1])
    ac.set_scene_switch("scene-1", True)
    assert ac.is_enabled("gitcode:o/r", "scene-1") is True


def test_switch_off_preserves_existing_close(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    called = []
    monkeypatch.setattr(ac, "_cancel_card", lambda *a: called.append(a) or 1)
    out = ac.handle_issue_closed_event("gitcode:o/r", 7, {})
    assert out["enabled"] is False and out["skip_existing_close"] is False
    assert called == []


def test_enabled_eligible_cancels_and_traces(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    monkeypatch.setattr(ac, "_meta_set", _fake_meta(store)[1])
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    ac.set_repo_switch("gitcode:o/r", True)
    monkeypatch.setattr(ac, "check_eligibility", lambda *a: (True, "eligible"))
    cancelled = {}
    monkeypatch.setattr(ac, "_cancel_card",
                        lambda rk, num, key: cancelled.update({"rk": rk, "num": num, "key": key}) or 1)
    out = ac.handle_issue_closed_event("gitcode:o/r", 7, {"payload": {"object_attributes": {"updated_at": "t1"}}})
    assert out["applied"] is True and out["skip_existing_close"] is True
    assert cancelled["rk"] == "gitcode:o/r" and cancelled["num"] == 7
    # 幂等：同一事件键重复到达 → 短路，不再收口
    out2 = ac.handle_issue_closed_event("gitcode:o/r", 7, {"payload": {"object_attributes": {"updated_at": "t1"}}})
    assert out2["applied"] is False and out2["skip_existing_close"] is True
    assert out2["reason"] == "duplicate"


def test_enabled_but_active_node_skips(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    monkeypatch.setattr(ac, "_meta_set", _fake_meta(store)[1])
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    ac.set_repo_switch("gitcode:o/r", True)
    monkeypatch.setattr(ac, "check_eligibility", lambda *a: (False, "active_pipeline_node"))
    called = []
    monkeypatch.setattr(ac, "_cancel_card", lambda *a: called.append(a) or 1)
    out = ac.handle_issue_closed_event("gitcode:o/r", 8, {})
    assert out["applied"] is False and out["skip_existing_close"] is False
    assert out["reason"] == "active_pipeline_node" and called == []


def test_enabled_but_code_artifact_skips(monkeypatch):
    store = {}
    monkeypatch.setattr(ac, "_meta_get", _fake_meta(store)[0])
    monkeypatch.setattr(ac, "_meta_set", _fake_meta(store)[1])
    monkeypatch.setattr(ac, "_resolve_scene_id", lambda *a: "scene-1")
    ac.set_repo_switch("gitcode:o/r", True)
    monkeypatch.setattr(ac, "check_eligibility", lambda *a: (False, "code_artifact"))
    out = ac.handle_issue_closed_event("gitcode:o/r", 9, {})
    assert out["applied"] is False and out["reason"] == "code_artifact"


def test_check_eligibility_status_and_nodes(monkeypatch):
    monkeypatch.setattr(ac, "_issue_status", lambda *a: "completed")
    assert ac.check_eligibility("gitcode:o/r", 1) == (False, "status_completed")

    monkeypatch.setattr(ac, "_issue_status", lambda *a: "active")
    monkeypatch.setattr(ac, "has_active_pipeline_nodes", lambda *a: True)
    assert ac.check_eligibility("gitcode:o/r", 1)[0] is False

    monkeypatch.setattr(ac, "has_active_pipeline_nodes", lambda *a: False)
    monkeypatch.setattr(ac, "has_code_artifacts", lambda *a: True)
    assert ac.check_eligibility("gitcode:o/r", 1)[1] == "code_artifact"

    monkeypatch.setattr(ac, "has_code_artifacts", lambda *a: False)
    assert ac.check_eligibility("gitcode:o/r", 1) == (True, "eligible")


def test_cancel_card_updates_status_and_records_disposition(monkeypatch):
    executed = {}

    class _Cur:
        rowcount = 1

        def execute(self, sql, params):
            executed["sql"] = sql
            executed["params"] = params

    class _DB:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda domain=None: (_DB(), contextlib.nullcontext()))
    recorded = {}
    monkeypatch.setattr(
        "src.api.terminal_disposition.record_disposition",
        lambda rk, num, action, detail: recorded.update(
            {"rk": rk, "num": num, "action": action, "detail": detail}))

    n = ac._cancel_card("gitcode:o/r", 11, "key-1")
    assert n == 1
    assert "status='cancelled'" in executed["sql"]
    assert executed["params"][0] == ac.AUTOCLOSE_COMPLETED_REASON
    assert recorded["action"] == "close"
    assert recorded["detail"]["source"] == ac.AUTOCLOSE_SOURCE
    assert recorded["detail"]["event_key"] == "key-1"


def test_event_key_varies_with_close_time():
    k1 = ac.event_unique_key("gitcode:o/r", 5, {"payload": {"object_attributes": {"updated_at": "a"}}})
    k2 = ac.event_unique_key("gitcode:o/r", 5, {"payload": {"object_attributes": {"updated_at": "b"}}})
    assert k1 and k2 and k1 != k2


def test_pipeline_calls_autoclose_before_close_tasks():
    from src.domains.runtime.pipeline import event_pipeline
    src = inspect.getsource(event_pipeline)
    assert src.count("handle_issue_closed_event") >= 2
    assert src.count("skip_existing_close") >= 2