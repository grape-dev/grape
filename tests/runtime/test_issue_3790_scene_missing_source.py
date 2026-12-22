"""Issue #3790 回归测试：场景未纳入 scene pool 的派发降级可观测化。

覆盖：
1. `get_scene_pool_engine_ids(source_out=)`：仓内未登记场景上抛 scene_missing，返回语义不变；
2. 告警按 (repo_key, scene_id, agent_type) 窗口收敛：窗口内首条输出、后续计数抑制、窗口滚动汇总；
3. `_scene_pool_gate` 把来源带给调用方（pool 路径），selector 路径来源恒空；
4. `_resolve_pool_engine_source`：显式 scene_missing 不被「带 scene 上下文 → scene」覆盖；
5. `_enqueue_pipeline_task` 把来源随 enqueue_task 落 agent_tasks.pool_engine_source；
6. 事件 payload 回填 pool_engine_source / scene_id / repo_key / agent_type（事件中心可筛）；
7. mgmt 写侧提示：`scene_pool_binding_warning` + `set_repo_scene` 告警但写入。

测试风格对齐 tests/runtime/test_issue_541_template_scene_id.py（真实 sqlite 测试库）。
"""
import json
import logging
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.user.db import add_managed_repo, get_repo_scene, set_repo_scene  # noqa: E402
from src.domains.mgmt.pipeline_config import create_custom_scene, invalidate_scene_cache  # noqa: E402

LOGGER_NAME = "devops-bot"


def _unique_repo(prefix: str = "r3790") -> str:
    return f"repo-{prefix}-{uuid.uuid4().hex[:10]}"


def _repo_key(prefix: str = "r3790") -> str:
    return f"gitcode:test3790/{_unique_repo(prefix)}"


def _unique_name(prefix: str = "s3790") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _create_scene(repo_key: str, nodes: list | None = None) -> str:
    scene_id = f"custom-{uuid.uuid4().hex[:8]}"
    create_custom_scene(
        scene_id=scene_id, name=_unique_name("copy3790"), description="issue 3790 test",
        repo_key=repo_key, nodes=nodes or [])
    return scene_id


def _cleanup(repo_key: str, scene_ids: list):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo_key,))
        db.commit()
    for sid in scene_ids:
        invalidate_scene_cache(sid, repo_key)


def _insert_event(repo_key: str) -> int:
    from src.domains.runtime.event_store import append_event
    return append_event(repo_key=repo_key, event_type="a2a_event", title="t3790",
                        issue_id="#3790", agent_type="sre", source="a2a",
                        payload={"origin": "test3790"}, status="running")


class TestEngineSelectSourceOut:
    """1. 池解析上抛 scene_missing 来源（返回语义不变）。"""

    def test_missing_scene_reports_scene_missing(self):
        from src.domains.runtime.engine.engine_select import (
            POOL_SOURCE_SCENE_MISSING, get_scene_pool_engine_ids)
        repo_key = _repo_key()
        ghost = _unique_name("ghost3790")
        src: dict = {}
        ret = get_scene_pool_engine_ids(ghost, "sre", repo_key=repo_key, source_out=src)
        # 既有返回语义不变：仓内未登记 + 无绑定 → ""（不是 None）
        assert ret == ""
        assert src.get("pool_engine_source") == POOL_SOURCE_SCENE_MISSING
        assert POOL_SOURCE_SCENE_MISSING == "scene_missing"

    def test_registered_scene_has_no_source_marker(self):
        from src.domains.runtime.engine.engine_select import get_scene_pool_engine_ids
        repo_key = _repo_key()
        scene_id = _create_scene(repo_key)
        try:
            src: dict = {}
            ret = get_scene_pool_engine_ids(scene_id, "sre", repo_key=repo_key, source_out=src)
            assert ret == ""
            assert "pool_engine_source" not in src
        finally:
            _cleanup(repo_key, [scene_id])

    def test_source_out_is_optional(self):
        """既有调用点不传 source_out 时行为零变化（不抛、返回同值）。"""
        from src.domains.runtime.engine.engine_select import get_scene_pool_engine_ids
        repo_key = _repo_key()
        ghost = _unique_name("ghost3790")
        assert get_scene_pool_engine_ids(ghost, "sre", repo_key=repo_key) == ""


class TestSceneMissingAlertConvergence:
    """2. 告警窗口收敛：连续派发不再一等一刷屏。"""

    def test_same_key_first_emits_then_suppresses(self, monkeypatch, caplog):
        import src.domains.runtime.engine.engine_select as es
        monkeypatch.setattr(es, "_SCENE_MISSING_ALERT_WINDOW_SECONDS", 300)
        es._scene_missing_alert_state.clear()
        key = ("gitcode:test3790/conv-a", "scene-conv-a", "sre")
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            r1 = es._alert_scene_missing(*key)
            r2 = es._alert_scene_missing(*key)
            r3 = es._alert_scene_missing(*key)
        assert r1["emitted"] is True and r1["suppressed"] == 0
        assert r2["emitted"] is False and r3["emitted"] is False
        assert r3["suppressed"] == 2 and r3["window_count"] == 2 and r3["total_count"] == 3
        lines = [r.getMessage() for r in caplog.records if "scene_missing" in r.getMessage()]
        assert len(lines) == 1, f"窗口内应只输出 1 条，实际 {len(lines)}"
        assert "pool_engine_source=scene_missing" in lines[0]
        assert "scene=scene-conv-a" in lines[0]
        assert "agent=sre" in lines[0]
        # Loki 既有查询串保持可命中（口径统一）
        assert "get_scene_pool_engine_ids" in lines[0]

    def test_window_rollover_emits_summary_with_suppressed(self, monkeypatch, caplog):
        import src.domains.runtime.engine.engine_select as es
        monkeypatch.setattr(es, "_SCENE_MISSING_ALERT_WINDOW_SECONDS", 300)
        es._scene_missing_alert_state.clear()
        key = ("gitcode:test3790/conv-b", "scene-conv-b", "coding")
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            r1 = es._alert_scene_missing(*key)
            r2 = es._alert_scene_missing(*key)
            r3 = es._alert_scene_missing(*key)
            # 窗口到期（把上次输出时间整体前移一个窗口）→ 下一条输出汇总 + 被抑制条数
            es._scene_missing_alert_state[key]["last_emit"] -= 300
            r4 = es._alert_scene_missing(*key)
        assert r1["emitted"] is True
        assert r2["emitted"] is False and r3["suppressed"] == 2
        assert r4["emitted"] is True
        assert r4["suppressed"] == 2, "窗口滚动应输出被抑制条数"
        assert r4["window_count"] == 3, "窗口条数 = 本窗口（含被抑制）总条数"
        assert r4["total_count"] == 4
        lines = [r.getMessage() for r in caplog.records if "scene_missing" in r.getMessage()]
        assert len(lines) == 2, f"跨两个窗口应输出 2 条，实际 {len(lines)}"
        assert "suppressed=2" in lines[1] and "window_count=3" in lines[1]

    def test_distinct_keys_do_not_share_window(self, monkeypatch, caplog):
        import src.domains.runtime.engine.engine_select as es
        monkeypatch.setattr(es, "_SCENE_MISSING_ALERT_WINDOW_SECONDS", 300)
        es._scene_missing_alert_state.clear()
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            a = es._alert_scene_missing("gitcode:test3790/conv-c", "s1", "sre")
            b = es._alert_scene_missing("gitcode:test3790/conv-c", "s2", "sre")
        assert a["emitted"] is True and b["emitted"] is True


class TestScenePoolGatePropagation:
    """3. 门禁把来源带给调用方；selector 路径来源恒空。"""

    def test_pool_payload_carries_scene_missing(self, monkeypatch):
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(es, "get_scene_engine_selector", lambda *a, **kw: None)
        repo_key = _repo_key()
        ghost = _unique_name("ghost3790")
        mode, payload, fail = ep._scene_pool_gate(ghost, "sre", repo_key=repo_key, user_id=0)
        assert (mode, fail) == ("pool", None)
        assert payload["pool_engine_ids"] == ""
        assert payload["pool_engine_source"] == "scene_missing"

    def test_selector_payload_source_is_empty(self, monkeypatch):
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(es, "get_scene_engine_selector",
                            lambda *a, **kw: {"tags": ["scope:repo"]})
        monkeypatch.setattr(es, "selector_enqueue_failure_reason", lambda *a, **kw: "")
        mode, payload, fail = ep._scene_pool_gate("scene-x", "sre", repo_key="gitcode:t/x", user_id=0)
        assert (mode, fail) == ("selector", None)
        assert payload["pool_engine_source"] == ""
        assert payload["pool_selector"]


class TestSourceNotOverwritten:
    """4. 显式来源不被上下文推导覆盖。"""

    def test_explicit_scene_missing_wins_over_scene_context(self):
        import src.domains.runtime.pipeline.event_pipeline as ep
        evt = {"scene_id": "custom-abc"}
        assert ep._resolve_pool_engine_source("[1,2]", "scene_missing", evt) == "scene_missing"
        assert ep._resolve_pool_engine_source("", "scene_missing", evt) == "scene_missing"

    def test_inference_unchanged_when_no_explicit_source(self):
        import src.domains.runtime.pipeline.event_pipeline as ep
        assert ep._resolve_pool_engine_source("[1]", "", {"scene_id": "s"}) == "scene"
        assert ep._resolve_pool_engine_source("[1]", "", {"_scene_id": "s"}) == "scene"
        assert ep._resolve_pool_engine_source("[1]", "", {}) == "auto"
        assert ep._resolve_pool_engine_source("", "", {"scene_id": "s"}) == ""
        assert ep._resolve_pool_engine_source("[1]", "directed", {}) == "directed"


class TestEnqueuePersistsSource:
    """5. 来源随 enqueue_task 落 agent_tasks.pool_engine_source。"""

    def test_enqueue_pipeline_task_passes_source(self, monkeypatch, tmp_path):
        import src.api.session_store as ss
        import src.domains.runtime.engine.instances as inst
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.event_store as evs
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.kernel.prompt_builder as pb

        repo_key = _repo_key()
        seq = _insert_event(repo_key)
        captured = {}

        monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **kw: False)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **kw: str(tmp_path))
        monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **kw: "")
        monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **kw: None)
        monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **kw: None)
        monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **kw: None)
        monkeypatch.setattr(inst, "runtime_instance_name", lambda *a, **kw: "sre-test")
        monkeypatch.setattr(ss, "get_or_create_agent_session",
                            lambda *a, **kw: {"id": "sess-3790"})
        monkeypatch.setattr(ss, "get_or_create_issue_session",
                            lambda *a, **kw: {"id": "isess-3790"})
        monkeypatch.setattr(ss, "guard_issue_session_pointer", lambda *a, **kw: "")
        monkeypatch.setattr(evs, "update_event_config", lambda *a, **kw: None)
        monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **kw: "prompt-3790")
        monkeypatch.setattr(pb, "resolve_task_server_env",
                            lambda *a, **kw: {"GRAPE_SERVER_URL": "http://biz.3790"})
        monkeypatch.setattr("src.api.event_archive.init_event_json", lambda *a, **kw: None)

        def _fake_enqueue(**kwargs):
            captured.update(kwargs)
            return "t_3790"

        monkeypatch.setattr(svc, "enqueue_task", _fake_enqueue)

        tid = ep._enqueue_pipeline_task(
            repo_key, seq, "sre", "opencode", "", {"scene_id": "custom-ghost3790"},
            skill_id=0, skill_path="", runtime_id=0, issue_id="#3790",
            pool_engine_ids="", pool_engine_source="scene_missing")
        assert tid == "t_3790", "入队应成功返回真实 task id"
        assert captured.get("pool_engine_source") == "scene_missing", \
            f"来源被改写：{captured.get('pool_engine_source')!r}"

        # 事件 payload 同步回填（事件中心可筛）
        with db_lock:
            row = db.cursor().execute("SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
        payload = json.loads(row[0] or "{}")
        assert payload["pool_engine_source"] == "scene_missing"
        assert payload["scene_id"] == "custom-ghost3790"
        assert payload["repo_key"] == repo_key
        assert payload["agent_type"] == "sre"
        assert payload["origin"] == "test3790", "回填必须合并原 payload，不得覆盖"
        _cleanup(repo_key, [])


class TestEventPayloadMerge:
    """6. merge_event_payload 幂等 + 非法 JSON 重建。"""

    def test_merge_is_idempotent_and_preserves_existing(self):
        from src.domains.runtime.event_store import merge_event_payload
        repo_key = _repo_key()
        seq = _insert_event(repo_key)
        try:
            extra = {"pool_engine_source": "scene_missing", "scene_id": "s"}
            assert merge_event_payload(seq, extra) is True
            assert merge_event_payload(seq, extra) is True
            with db_lock:
                row = db.cursor().execute(
                    "SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
            payload = json.loads(row[0])
            assert payload["pool_engine_source"] == "scene_missing"
            assert payload["origin"] == "test3790"
        finally:
            _cleanup(repo_key, [])

    def test_merge_missing_event_returns_false(self):
        from src.domains.runtime.event_store import merge_event_payload
        assert merge_event_payload(0, {"a": 1}) is False
        assert merge_event_payload(999999999, {"a": 1}) is False


class TestMgmtBindingHint:
    """7. 场景保存/建仓写侧提示（不阻断保存）。"""

    def test_binding_warning_for_unregistered_scene(self):
        from src.domains.mgmt.pipeline_config import scene_pool_binding_warning
        repo_key = _repo_key()
        hint = scene_pool_binding_warning(_unique_name("ghost3790"), repo_key)
        assert "scene_missing" in hint
        assert repo_key in hint

    def test_binding_warning_empty_for_registered_scene(self):
        from src.domains.mgmt.pipeline_config import scene_pool_binding_warning
        repo_key = _repo_key()
        scene_id = _create_scene(repo_key)
        try:
            assert scene_pool_binding_warning(scene_id, repo_key) == ""
            assert scene_pool_binding_warning("", repo_key) == ""
        finally:
            _cleanup(repo_key, [scene_id])

    def test_set_repo_scene_warns_but_writes(self, caplog):
        repo_key = _repo_key()
        add_managed_repo(repo_key, "test3790", _unique_repo("managed"), dev_scene="")
        ghost = _unique_name("ghost3790")
        try:
            with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
                hint = set_repo_scene(repo_key, ghost)
            assert hint and "scene_missing" in hint
            assert any("scene_missing" in r.getMessage() for r in caplog.records), \
                "写侧应输出 scene_missing 提示日志"
            with db_lock:
                row = db.cursor().execute(
                    "SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,)).fetchone()
            assert row and row[0] == ghost, "提示不阻断写入（历史直写路径仍需落库）"
        finally:
            _cleanup(repo_key, [])

    def test_set_repo_scene_registered_scene_no_hint(self):
        repo_key = _repo_key()
        add_managed_repo(repo_key, "test3790", _unique_repo("managed"), dev_scene="")
        scene_id = _create_scene(repo_key)
        try:
            assert set_repo_scene(repo_key, scene_id) == ""
            assert get_repo_scene(repo_key) == scene_id
        finally:
            _cleanup(repo_key, [scene_id])


class TestAlertWindowEnvRobustness:
    """8. 告警窗口 env 解析健壮性（审查 R1）：非法/越界绝不炸导入期。"""

    def test_default_when_unset_or_empty(self, monkeypatch):
        import src.domains.runtime.engine.engine_select as es
        monkeypatch.delenv("SCENE_MISSING_ALERT_WINDOW", raising=False)
        assert es._scene_missing_alert_window_seconds() == 300
        assert es._scene_missing_alert_window_seconds("") == 300
        assert es._scene_missing_alert_window_seconds("   ") == 300

    def test_default_when_not_an_integer(self):
        import src.domains.runtime.engine.engine_select as es
        for raw in ("5m", "300s", "abc", "12.5", "None"):
            assert es._scene_missing_alert_window_seconds(raw) == 300, raw

    def test_default_when_out_of_range(self):
        import src.domains.runtime.engine.engine_select as es
        for raw in ("0", "-1", "-300", "86401", "999999999"):
            assert es._scene_missing_alert_window_seconds(raw) == 300, raw

    def test_valid_value_is_honoured(self):
        import src.domains.runtime.engine.engine_select as es
        assert es._scene_missing_alert_window_seconds("120") == 120
        assert es._scene_missing_alert_window_seconds(" 60 ") == 60
        assert es._scene_missing_alert_window_seconds("86400") == 86400

    def test_bad_env_does_not_break_module_import(self, monkeypatch):
        """导入期不得抛异常：非法 env 下重新加载 engine_select 仍可用。"""
        import importlib
        import src.domains.runtime.engine.engine_select as es
        monkeypatch.setenv("SCENE_MISSING_ALERT_WINDOW", "5m")
        reloaded = importlib.reload(es)
        try:
            assert reloaded._SCENE_MISSING_ALERT_WINDOW_SECONDS == 300
            assert callable(reloaded.get_scene_pool_engine_ids)
        finally:
            monkeypatch.delenv("SCENE_MISSING_ALERT_WINDOW", raising=False)
            importlib.reload(es)


class TestFailedTaskRecordsSource:
    """9. 失败快照落 pool_engine_source（审查 R1）：scene_missing 行可按来源筛选。"""

    def _patch_failed_task_deps(self, monkeypatch, tmp_path):
        import src.api.session_store as ss
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.kernel.prompt_builder as pb

        monkeypatch.setattr(ss, "get_or_create_agent_session",
                            lambda *a, **kw: {"id": "sess-3790-failed"})
        monkeypatch.setattr(svc, "_encrypt_env_extra_for_write", lambda env: "enc:v1:test")
        monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **kw: "prompt-3790")
        monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **kw: str(tmp_path))
        monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **kw: "")

    def test_failed_row_records_scene_missing(self, monkeypatch, tmp_path):
        import src.domains.runtime.pipeline.event_pipeline as ep
        repo_key = _repo_key()
        seq = _insert_event(repo_key)
        try:
            self._patch_failed_task_deps(monkeypatch, tmp_path)
            ep._create_failed_task(repo_key, seq, "sre", "opencode", "sre",
                                   "", 0, {"scene_id": "custom-ghost3790"},
                                   "#3790", 0, pool_engine_source="scene_missing")
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status, pool_engine_source FROM agent_tasks "
                    "WHERE repo_key=? AND event_seq=?", (repo_key, seq)).fetchone()
            assert row and row[0] == "failed"
            assert row[1] == "scene_missing", f"失败快照来源丢失：{row!r}"
        finally:
            _cleanup(repo_key, [])

    def test_failed_row_default_source_stays_empty(self, monkeypatch, tmp_path):
        """未传来源时保持历史空串语义（不改既有失败快照口径）。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        repo_key = _repo_key()
        seq = _insert_event(repo_key)
        try:
            self._patch_failed_task_deps(monkeypatch, tmp_path)
            ep._create_failed_task(repo_key, seq, "sre", "opencode", "sre",
                                   "", 0, {"scene_id": "s"}, "#3790", 0)
            with db_lock:
                row = db.cursor().execute(
                    "SELECT pool_engine_source FROM agent_tasks "
                    "WHERE repo_key=? AND event_seq=?", (repo_key, seq)).fetchone()
            assert row and row[0] == ""
        finally:
            _cleanup(repo_key, [])


class TestA2ABroadcastSourcePropagation:
    """10. A2A 直派链路透传门禁来源（审查 R1：a2a_dispatch 广播分支）。"""

    def test_broadcast_enqueue_carries_scene_missing(self, monkeypatch):
        import src.domains.runtime.a2a_dispatch as ad
        import src.api.event_bus as event_bus
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured = {}

        def _boom(*a, **kw):
            raise RuntimeError("force legacy dispatch")

        monkeypatch.setattr(event_bus, "get_event_bus", _boom)
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 0)
        monkeypatch.setattr(es, "resolve_directive_engine",
                            lambda *a, **kw: {"requested": 0, "runtime_id": 0,
                                              "hit": False, "reason": "",
                                              "engine_name": "", "tag_mismatch": False})
        monkeypatch.setattr(svc, "get_execution_mode", lambda: svc.EXEC_MODE_REMOTE)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        monkeypatch.setattr(ep, "_scene_pool_gate",
                            lambda *a, **kw: ("pool",
                                              {"pool_engine_ids": "",
                                               "pool_engine_source": "scene_missing"},
                                              None))

        def _fake_enqueue(*a, **kw):
            captured.update(kw)
            return "t_3790_bcast"

        monkeypatch.setattr(ep, "_enqueue_pipeline_task", _fake_enqueue)

        out = ad.run_a2a_dispatch(
            "gitcode:test3790/r3790-a2a", 0, "sre", {"payload": {}},
            skill_name="sre", issue_number="")
        assert out["status"] == "ok", out
        assert out.get("mode") == "broadcast", out
        assert captured.get("pool_engine_source") == "scene_missing", \
            f"A2A 广播入队丢弃了门禁来源：{captured!r}"


class TestPipelineExecutorSourcePropagation:
    """11. 事件驱动 A2A 入队透传门禁来源（审查 R1：pipeline_executor 插件分支）。"""

    def test_plugin_enqueue_carries_scene_missing(self, monkeypatch):
        import src.api.pipeline_executor as px
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured = {}

        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        monkeypatch.setattr(es, "resolve_directive_engine",
                            lambda *a, **kw: {"requested": 0, "runtime_id": 0,
                                              "hit": False, "reason": "",
                                              "engine_name": "", "tag_mismatch": False})
        monkeypatch.setattr(es, "resolve_scene_user_scope",
                            lambda *a, **kw: ("custom-ghost3790", 0))
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 12)
        monkeypatch.setattr(ep, "_scene_pool_gate",
                            lambda *a, **kw: ("pool",
                                              {"pool_engine_ids": "",
                                               "pool_engine_source": "scene_missing"},
                                              None))

        def _fake_enqueue(*a, **kw):
            captured.update(kw)
            return "t_3790_px"

        monkeypatch.setattr(ep, "_enqueue_pipeline_task", _fake_enqueue)

        out = px._enqueue_via_pipeline(
            "gitcode:test3790/r3790-px", 0, "sre", "sre", {"payload": {}},
            0, "#3790", "sre")
        assert out == {"task_id": "enqueued"}, out
        assert captured.get("pool_engine_source") == "scene_missing", \
            f"pipeline_executor 入队丢弃了门禁来源：{captured!r}"

    def test_gate_exception_falls_back_to_plain_pool(self, monkeypatch):
        """门禁异常 fail-open：回落既有池解析（来源空、广播语义不变）。"""
        import src.api.pipeline_executor as px
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured = {}

        def _bad_gate(*a, **kw):
            raise RuntimeError("gate boom")

        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        monkeypatch.setattr(es, "resolve_directive_engine",
                            lambda *a, **kw: {"requested": 0, "runtime_id": 0,
                                              "hit": False, "reason": "",
                                              "engine_name": "", "tag_mismatch": False})
        monkeypatch.setattr(es, "resolve_scene_user_scope", lambda *a, **kw: ("s", 0))
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 12)
        monkeypatch.setattr(ep, "_scene_pool_gate", _bad_gate)
        monkeypatch.setattr(es, "get_scene_pool_engine_ids",
                            lambda *a, **kw: "[12]")

        def _fake_enqueue(*a, **kw):
            captured.update(kw)
            return "t_3790_px2"

        monkeypatch.setattr(ep, "_enqueue_pipeline_task", _fake_enqueue)
        out = px._enqueue_via_pipeline(
            "gitcode:test3790/r3790-px2", 0, "sre", "sre", {"payload": {}},
            0, "#3790", "sre")
        assert out == {"task_id": "enqueued"}, out
        assert captured.get("pool_engine_ids") == "[12]"
        assert captured.get("pool_engine_source") == ""


class TestPrMergedSreRetrySource:
    """12. 重派链路来源收敛（审查 R1）：不再硬编码 scene。"""

    def test_pick_ready_engine_records_pool_source(self, monkeypatch):
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pr_merged_sre_retry as R

        def _fake_pool(scene_id, agent_type, repo_key="", user_id=0,
                       issue_creator="", source_out=None):
            if source_out is not None:
                source_out["pool_engine_source"] = "scene_missing"
            return ""

        monkeypatch.setattr(es, "get_scene_pool_engine_ids", _fake_pool)
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 0)
        p = {"scene_id": "custom-ghost3790", "agent_type": "sre",
             "repo_key": "gitcode:test3790/r3790-retry", "scene_uid": 0,
             "runtime_id": 0, "seq": 1}
        R._pick_ready_engine(p)
        assert p.get("_pool_engine_source") == "scene_missing"

    def test_dispatch_picked_uses_recorded_source(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.pr_merged_sre_retry as R

        captured = {}

        def _fake_enqueue(*a, **kw):
            captured.update(kw)
            return "t_retry"

        monkeypatch.setattr(ep, "_enqueue_pipeline_task", _fake_enqueue)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        p = {"seq": 11, "repo_key": "gitcode:test3790/r3790-retry",
             "agent_type": "sre", "backend": "opencode", "skill_name": "sre",
             "skill_id": 0, "skill_path": "", "evt": {"scene_id": "custom-ghost3790"},
             "issue_id": "#3790", "runtime_id": 0, "scene_id": "custom-ghost3790",
             "scene_uid": 0, "_pool_engine_source": "scene_missing"}
        R._dispatch_picked(p, 0, "")
        assert captured.get("pool_engine_source") == "scene_missing", \
            f"重派链路把来源改写成硬编码值：{captured!r}"

    def test_dispatch_picked_infers_scene_without_recorded_source(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.pr_merged_sre_retry as R

        captured = {}

        def _fake_enqueue(*a, **kw):
            captured.update(kw)
            return "t_retry2"

        monkeypatch.setattr(ep, "_enqueue_pipeline_task", _fake_enqueue)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        p = {"seq": 12, "repo_key": "gitcode:test3790/r3790-retry",
             "agent_type": "sre", "backend": "opencode", "skill_name": "sre",
             "skill_id": 0, "skill_path": "", "evt": {},
             "issue_id": "#3790", "runtime_id": 0, "scene_id": "custom-good",
             "scene_uid": 0}
        R._dispatch_picked(p, 0, '[1]')
        assert captured.get("pool_engine_source") == "scene", \
            f"无显式来源时应按场景上下文推导为 scene：{captured!r}"


class TestA2ANonBroadcastSourcePropagation:
    """13. A2A 非广播三分支来源闭环（复审 R1'：direct / remote / None）。"""

    def _force_legacy(self, monkeypatch):
        import src.api.event_bus as event_bus
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pipeline.event_pipeline as ep

        def _boom(*a, **kw):
            raise RuntimeError("force legacy dispatch")

        monkeypatch.setattr(event_bus, "get_event_bus", _boom)
        monkeypatch.setattr(es, "resolve_directive_engine",
                            lambda *a, **kw: {"requested": 0, "runtime_id": 0,
                                              "hit": False, "reason": "",
                                              "engine_name": "", "tag_mismatch": False})
        monkeypatch.setattr(ep, "_scene_pool_gate",
                            lambda *a, **kw: ("pool",
                                              {"pool_engine_ids": "",
                                               "pool_engine_source": "scene_missing"},
                                              None))

    def test_direct_branch_carries_scene_missing_and_payload_scene(self, monkeypatch):
        import src.domains.runtime.a2a_dispatch as ad
        import src.domains.runtime.engine.direct_executor as de
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured, landed = {}, []

        self._force_legacy(monkeypatch)
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 12)
        monkeypatch.setattr(svc, "runtime_execution_kind",
                            lambda rid: svc.EXEC_MODE_DIRECT)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)

        def _fake_create(*a, **kw):
            captured.update(kw)
            return "t_3790_direct"

        monkeypatch.setattr(ep, "_create_direct_task", _fake_create)
        monkeypatch.setattr(ep, "_land_scene_missing_payload",
                            lambda seq, repo_key, scene_id, agent: landed.append(scene_id) or True)
        monkeypatch.setattr(de, "start_direct_agent", lambda *a, **kw: None)

        out = ad.run_a2a_dispatch(
            "gitcode:test3790/r3790-direct", 0, "sre", {"payload": {}},
            skill_name="sre", issue_number="")
        assert out["status"] == "ok", out
        assert captured.get("pool_engine_source") == "scene_missing", \
            f"A2A direct 分支任务行来源丢失：{captured!r}"
        assert landed and landed[0] == "default", \
            f"direct 分支事件 payload 场景回填缺失：{landed!r}"

    def test_remote_branch_carries_scene_missing_and_scene(self, monkeypatch):
        import src.domains.runtime.a2a_dispatch as ad
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured = {}

        self._force_legacy(monkeypatch)
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 12)
        monkeypatch.setattr(svc, "runtime_execution_kind",
                            lambda rid: svc.EXEC_MODE_REMOTE)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)

        def _fake_enqueue(*a, **kw):
            captured.update(kw)
            return "t_3790_remote"

        monkeypatch.setattr(ep, "_enqueue_pipeline_task", _fake_enqueue)

        out = ad.run_a2a_dispatch(
            "gitcode:test3790/r3790-remote", 0, "sre", {"payload": {}},
            skill_name="sre", issue_number="")
        assert out["status"] == "ok", out
        assert captured.get("pool_engine_source") == "scene_missing", \
            f"A2A remote 分支入队来源丢失：{captured!r}"
        assert captured.get("scene_id") == "default", \
            f"A2A remote 分支未显式传场景：{captured!r}"

    def test_none_branch_uses_scene_missing_reason_and_payload(self, monkeypatch):
        import src.domains.runtime.a2a_dispatch as ad
        import src.domains.runtime.engine.engine_select as es
        import src.domains.runtime.pipeline.event_pipeline as ep

        captured, landed = {}, []

        self._force_legacy(monkeypatch)
        monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: None)
        monkeypatch.setattr(ep, "_land_scene_missing_payload",
                            lambda seq, repo_key, scene_id, agent: landed.append(scene_id) or True)
        monkeypatch.setattr(ep, "_fail_event",
                            lambda seq, reason, **kw: captured.update(
                                seq=seq, reason=reason, diag=kw.get("diag")))

        out = ad.run_a2a_dispatch(
            "gitcode:test3790/r3790-none", 0, "sre", {"payload": {}},
            skill_name="sre", issue_number="")
        assert out["status"] == "failed", out
        assert "scene_missing" in captured.get("reason", ""), \
            f"None 早退失败文案缺原因码：{captured!r}"
        assert landed and landed[0] == "default", \
            f"None 早退未回填场景 payload：{landed!r}"

    def test_direct_task_row_records_source(self, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep

        repo_key = _repo_key("direct3790")
        seq = 3790001
        try:
            tid = ep._create_direct_task(
                repo_key, seq, "sre", "opencode", "sre", skill_path="",
                engine_id=0, evt={"issue_id": "#3790"}, skip_event_config=True,
                pool_engine_source="scene_missing")
            assert tid, "direct 任务行必须创建成功"
            with db_lock:
                row = db.cursor().execute(
                    "SELECT pool_engine_source FROM agent_tasks WHERE id=?", (tid,)).fetchone()
            assert row and row[0] == "scene_missing", \
                f"direct 任务行来源丢失：{row!r}"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo_key,))
                c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo_key,))
                db.commit()
