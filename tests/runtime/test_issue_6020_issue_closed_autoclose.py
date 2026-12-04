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
    assert recorded["action"] == "auto_cancel"
    assert recorded["detail"]["source"] == ac.AUTOCLOSE_SOURCE
    assert recorded["detail"]["event_key"] == "key-1"


def test_event_key_varies_with_close_time():
    k1 = ac.event_unique_key("gitcode:o/r", 5, {"payload": {"object_attributes": {"updated_at": "a"}}})
    k2 = ac.event_unique_key("gitcode:o/r", 5, {"payload": {"object_attributes": {"updated_at": "b"}}})
    assert k1 and k2 and k1 != k2


def test_pipeline_autoclose_entry_is_single_reachable_hook():
    """真实入口必须在「无路由早退」之前，且不再依赖 L1/3.2 两处重复接入。"""
    from src.domains.runtime.pipeline import event_pipeline
    src = inspect.getsource(event_pipeline)
    assert src.count("_maybe_autoclose_issue_closed(") >= 2  # 定义 + 唯一调用
    hook_at = src.index("_maybe_autoclose_issue_closed(repo_key")
    early_return_at = src.index("if not agent_type:\n        _reason")
    assert hook_at < early_return_at, "自动收口入口必须在无路由早退之前"


def _run_issue_closed(monkeypatch, store, eligible=True):
    """走真实 run_pipeline：GitCode Issue Hook close 归一为 issue_closed。"""
    import json
    import src.domains.runtime.pipeline.event_pipeline as ep

    monkeypatch.setattr(ac, "_meta_get", lambda k: store.get(k, ""))
    monkeypatch.setattr(ac, "_meta_set", lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(ac, "check_eligibility",
                        lambda *a: (True, "eligible") if eligible else (False, "active_pipeline_node"))
    cancelled = []
    monkeypatch.setattr(ac, "_cancel_card",
                        lambda rk, num, key: cancelled.append((rk, num, key)) or 1)
    payload = {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i6020"},
        "object_attributes": {"iid": 42, "number": 42, "action": "close",
                              "state": "closed", "title": "closed"},
        "user": {"username": "human_user"},
    }
    raw = json.dumps(payload).encode()
    ep.run_pipeline(raw, {"X-GitCode-Event": "Issue Hook"},
                    account="test/i6020", repo_key_override="gitcode:test/i6020")
    return cancelled


def test_run_pipeline_reaches_autoclose_when_switch_on(monkeypatch):
    store = {f"{ac._SWITCH_PREFIX}:repo:gitcode:test/i6020": "1"}
    cancelled = _run_issue_closed(monkeypatch, store, eligible=True)
    assert cancelled and cancelled[0][:2] == ("gitcode:test/i6020", 42)


def test_run_pipeline_switch_off_does_not_cancel(monkeypatch):
    cancelled = _run_issue_closed(monkeypatch, {}, eligible=True)
    assert cancelled == []


def test_run_pipeline_active_node_does_not_cancel(monkeypatch):
    store = {f"{ac._SWITCH_PREFIX}:repo:gitcode:test/i6020": "1"}
    cancelled = _run_issue_closed(monkeypatch, store, eligible=False)
    assert cancelled == []

def test_meta_set_verifies_persistence(monkeypatch):
    """set_meta_value 吞异常时，写入方必须回读自检并显式失败（#487 口径）。"""
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: None)
    monkeypatch.setattr(udb, "get_meta_value", lambda k: "")
    try:
        ac.set_repo_switch("gitcode:o/r", True)
    except RuntimeError as e:
        assert "not persisted" in str(e)
    else:
        raise AssertionError("落库未生效时必须抛出异常，不能静默成功")


def test_eligibility_only_active_or_processing(monkeypatch):
    """只有处理中僵尸卡片可自动取消；待审核/失败/暂停态不越权收口。"""
    monkeypatch.setattr(ac, "has_active_pipeline_nodes", lambda *a: False)
    monkeypatch.setattr(ac, "has_code_artifacts", lambda *a: False)
    for st in ("pending_review", "failed", "awaiting_input", "completed", "cancelled"):
        monkeypatch.setattr(ac, "_issue_status", lambda *a, _s=st: _s)
        assert ac.check_eligibility("gitcode:o/r", 1) == (False, f"status_{st}")
    for st in ("active", "processing"):
        monkeypatch.setattr(ac, "_issue_status", lambda *a, _s=st: _s)
        assert ac.check_eligibility("gitcode:o/r", 1) == (True, "eligible")
