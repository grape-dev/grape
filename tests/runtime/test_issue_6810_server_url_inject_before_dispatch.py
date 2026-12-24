"""Issue #6810：GRAPE_SERVER_URL 注入失败在 dispatched 之前阻断。

覆盖：
- `_resolve_business_base` 在空基址分支回填真实的失败分支（无候选 / 候选全被拒）；
- `resolve_task_server_env` 对空基址每次注入只计一次注入失败指标；
- `block_task_env_inject_failure` 对漏注入（空基址且无 degraded 标记）阻断建 task，
  对 degraded 空基址与正常基址放行，且不重复计数；
- 真实 `resolve_task_server_env` → `engine.service.enqueue_task` 单点：调用方没带
  `GRAPE_SERVER_URL` 时补注入（不再落 server_url_missing）；补注入后仍漏基址则
  不建 agent_tasks 行、事件置 failed（不桩 resolve）。
"""
from unittest.mock import patch

import pytest
from prometheus_client import CollectorRegistry

from src.kernel import business_api_probe_metrics as bm
from src.kernel import prompt_builder as pb

BIZ = "https://api.grape.example.com"
RT = "https://worker.grape.example.com"


@pytest.fixture()
def registry():
    reg = CollectorRegistry()
    old = (bm._PROBE, bm._FALLBACK, bm._INJECT_FAIL, bm._INSTALL_REGISTRY)
    bm._PROBE = bm._FALLBACK = bm._INJECT_FAIL = bm._INSTALL_REGISTRY = None
    bm.install(reg)
    pb._clear_business_probe_cache()
    yield reg
    bm._PROBE, bm._FALLBACK, bm._INJECT_FAIL, bm._INSTALL_REGISTRY = old
    pb._clear_business_probe_cache()


def _value(reg, reason):
    return reg.get_sample_value(
        "grape_business_api_task_env_inject_fail_total", {"reason": reason}) or 0.0


def _chain_patches(explicit="", server="", worker=""):
    return (
        patch("src.domains.mgmt.user.db.get_business_api_url_explicit", return_value=explicit),
        patch("src.domains.mgmt.user.db.get_server_base_url", return_value=server),
        patch("src.domains.mgmt.user.db.get_worker_connect_url", return_value=worker),
        patch.object(pb, "_runtime_is_local", return_value=False),
    )


def _resolve(probe):
    out = {}
    patches = _chain_patches(explicit=BIZ, server="")
    for p in patches:
        p.start()
    try:
        with patch.object(pb, "_probe_business_api", return_value=probe):
            url, source = pb._resolve_business_base(7, out)
    finally:
        for p in reversed(patches):
            p.stop()
    return url, source, out


class TestResolveFailReason:
    def test_no_candidate_when_chain_empty(self):
        out = {}
        patches = _chain_patches()
        for p in patches:
            p.start()
        try:
            with patch.object(pb, "_business_api_guard_mode", return_value="warn"):
                url, _source = pb._resolve_business_base(7, out)
        finally:
            for p in reversed(patches):
                p.stop()
        assert url == ""
        assert out["reason"] == bm.REASON_NO_CANDIDATE

    def test_candidates_rejected_when_chain_nonempty(self):
        with patch.object(pb, "_business_api_guard_mode", return_value="warn"):
            url, source, out = _resolve(probe=False)
        assert (url, source) == ("", "degraded")
        assert out["reason"] == bm.REASON_CANDIDATES_REJECTED


class TestResolveCountsInjectionFailure:
    def test_degraded_resolution_counted_once(self, registry):
        service = {"GRAPE_VCS_BASE_URL": "", "GRAPE_ISSUE_BASE_URL": "",
                   "GRAPE_A2A_BASE_URL": RT, "GRAPE_BASE_URL_SOURCES": "{}"}

        def _fake_resolve(runtime_id, fail_out=None):
            if fail_out is not None:
                fail_out["reason"] = bm.REASON_CANDIDATES_REJECTED
            return "", "degraded"

        with patch.object(pb, "_resolve_business_base", side_effect=_fake_resolve), \
             patch.object(pb, "_resolve_server_url", return_value=RT), \
             patch.object(pb, "_build_service_base_env", return_value=service):
            env = pb.resolve_task_server_env(7)
        assert env["GRAPE_SERVER_URL"] == ""
        assert env[pb.SERVER_URL_DEGRADED_ENV] == "1"
        assert _value(registry, bm.REASON_CANDIDATES_REJECTED) == 1.0

    def test_reachable_resolution_not_counted(self, registry):
        service = {"GRAPE_VCS_BASE_URL": BIZ, "GRAPE_ISSUE_BASE_URL": BIZ,
                   "GRAPE_A2A_BASE_URL": RT, "GRAPE_BASE_URL_SOURCES": "{}"}
        with patch.object(pb, "_resolve_business_base", return_value=(BIZ, "server_base_url")), \
             patch.object(pb, "_resolve_server_url", return_value=RT), \
             patch.object(pb, "_build_service_base_env", return_value=service):
            env = pb.resolve_task_server_env(7)
        assert env["GRAPE_SERVER_URL"] == BIZ
        assert _value(registry, bm.REASON_CANDIDATES_REJECTED) == 0.0
        assert _value(registry, bm.REASON_NO_CANDIDATE) == 0.0


class TestBlockGate:
    def test_missing_injection_blocks_before_enqueue(self, registry):
        from src.domains.runtime.pipeline import event_pipeline as ep
        with patch.object(ep, "_fail_event") as fail_ev, \
             patch.object(ep, "_observe_create_task_failure") as obs:
            blocked = ep.block_task_env_inject_failure(
                123, "gitcode:o/r", {"RUNTIME_SERVER_URL": RT})
        assert blocked is True
        assert fail_ev.called
        assert fail_ev.call_args.kwargs["diag"]["code"] == pb.SERVER_URL_MISSING_CODE
        assert obs.called

    def test_degraded_empty_base_passes_to_executor(self, registry):
        from src.domains.runtime.pipeline import event_pipeline as ep
        with patch.object(ep, "_fail_event") as fail_ev:
            blocked = ep.block_task_env_inject_failure(
                125, "gitcode:o/r", {pb.SERVER_URL_DEGRADED_ENV: "1",
                                     "GRAPE_SERVER_URL": ""})
        assert blocked is False
        assert not fail_ev.called

    def test_injected_base_passes(self, registry):
        from src.domains.runtime.pipeline import event_pipeline as ep
        with patch.object(ep, "_fail_event") as fail_ev:
            blocked = ep.block_task_env_inject_failure(
                124, "gitcode:o/r", {"GRAPE_SERVER_URL": BIZ})
        assert blocked is False
        assert not fail_ev.called


_REPO = "gitcode:test/issue6810"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session",
                  "issue_agent_session"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'gitcode:test/issue6810%'")
            except Exception:
                pass
        db.commit()


class TestRealResolveBlockedAtEnqueueCollectionPoint:
    """真实 resolve → engine.service.enqueue_task 单点闸门（不桩 resolve_task_server_env）。

    远端 runtime + `GRAPE_BUSINESS_API_GUARD=off` + 无任何基址候选时，真实
    `_resolve_business_base` 返回「空基址、无 degraded 标记」——即事故的
    `server_url_missing` 形态。派发链此时必须在落库前阻断：不建 agent_tasks 行、
    事件置 failed。
    """

    def test_missing_injection_never_creates_task(self, monkeypatch, tmp_path):
        from src.api import session_store as ss
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime import event_store as evs
        from src.domains.runtime.engine import instances as inst
        from src.domains.runtime.pipeline import event_pipeline as ep

        _clean()
        seq = append_event(
            repo_key=_REPO, event_type="a2a_event", title="issue6810",
            issue_id="#6810", source="a2a", agent_type="coding", actor="tester",
            summary="issue6810", payload={}, status="running")
        try:
            monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
            monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
            monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(tmp_path))
            monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **k: "")
            monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
            monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
            monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
            monkeypatch.setattr(inst, "runtime_instance_name", lambda *a, **k: "coding-test")
            monkeypatch.setattr(ss, "get_or_create_agent_session",
                                lambda *a, **k: {"id": "sess-6810"})
            monkeypatch.setattr(ss, "get_or_create_issue_session",
                                lambda *a, **k: {"id": "isess-6810"})
            monkeypatch.setattr(ss, "guard_issue_session_pointer", lambda *a, **k: "")
            monkeypatch.setattr(evs, "update_event_config", lambda *a, **k: None)
            monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "prompt-6810")
            monkeypatch.setattr("src.api.event_archive.init_event_json", lambda *a, **k: None)
            # 让真实 resolve 走到「远端 runtime + guard=off + 无候选」→ 空基址无 degraded。
            monkeypatch.setattr(pb, "_business_api_guard_mode", lambda: "off")
            monkeypatch.setattr(pb, "_runtime_is_local", lambda *a, **k: False)
            monkeypatch.setattr(pb, "_resolve_server_url", lambda *a, **k: RT)
            monkeypatch.setattr(
                pb, "_build_service_base_env",
                lambda *a, **k: {"GRAPE_VCS_BASE_URL": "", "GRAPE_ISSUE_BASE_URL": "",
                                 "GRAPE_A2A_BASE_URL": RT, "GRAPE_BASE_URL_SOURCES": "{}"})
            monkeypatch.setattr(pb._tokens, "get_business_api_url_explicit", lambda: "")
            monkeypatch.setattr(pb._tokens, "get_business_api_url", lambda: "")
            monkeypatch.setattr(pb._tokens, "get_server_base_url", lambda: "")
            monkeypatch.setattr(pb._tokens, "get_worker_connect_url", lambda: "")

            tid = ep._enqueue_pipeline_task(
                _REPO, seq, "coding", "opencode", "", {"type": "a2a_event"},
                skill_id=0, skill_path="", runtime_id=1, issue_id="#6810")
            assert tid == ""

            from src.kernel.session_manager import db, db_lock
            with db_lock:
                tasks = db.cursor().execute(
                    "SELECT COUNT(*) FROM agent_tasks WHERE repo_key=?", (_REPO,)).fetchone()[0]
                row = db.cursor().execute(
                    "SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()
            assert tasks == 0, "漏注入不得建 agent_tasks 行"
            assert row[0] == "failed"
            assert row[1].startswith(f"[{pb.SERVER_URL_MISSING_CODE}]")
        finally:
            _clean()

    def test_absent_key_is_injected_at_collection_point(self, monkeypatch):
        """调用方没带 GRAPE_SERVER_URL 时，enqueue_task 补解析注入，不留 server_url_missing。

        候选全失败的 degrade 分支带显式标记（交执行侧 fail-closed，#6672 承接），
        任务照常创建——区别只是签名从缺失变为 degraded。
        """
        from src.domains.runtime.engine import service as svc

        _clean()
        try:
            monkeypatch.setattr(pb, "_business_api_guard_mode", lambda: "warn")
            monkeypatch.setattr(pb, "_runtime_is_local", lambda *a, **k: False)
            monkeypatch.setattr(pb, "_resolve_server_url", lambda *a, **k: RT)
            monkeypatch.setattr(
                pb, "_build_service_base_env",
                lambda *a, **k: {"GRAPE_VCS_BASE_URL": "", "GRAPE_ISSUE_BASE_URL": "",
                                 "GRAPE_A2A_BASE_URL": RT, "GRAPE_BASE_URL_SOURCES": "{}"})
            monkeypatch.setattr(pb._tokens, "get_business_api_url_explicit", lambda: "")
            monkeypatch.setattr(pb._tokens, "get_business_api_url", lambda: "")
            monkeypatch.setattr(pb._tokens, "get_server_base_url", lambda: "")
            monkeypatch.setattr(pb._tokens, "get_worker_connect_url", lambda: "")

            tid = svc.enqueue_task(
                agent_session_id="sess-6810i", runtime_id=1, prompt="p",
                repo_key=_REPO, agent_type="chat", env_extra={})
            assert tid
            env = svc.get_task(tid).get("env_extra") or {}
            assert env.get("GRAPE_SERVER_URL") == ""
            assert env.get(pb.SERVER_URL_DEGRADED_ENV) == "1"
        finally:
            _clean()

class TestDirectPathSharesGate:
    """`_create_direct_task` 不经 enqueue_task，同样须过注入闸门。

    env 装配失败（`build_task_env` 抛错）或补注入后仍无 `GRAPE_SERVER_URL` 且无 degraded
    标记时，direct 入口不得落 agent_tasks 行——否则 scheduler autopilot / a2a direct /
    pr_merged_sre_retry 仍会产出无基址任务。失败快照（status=failed）不在此列：它是重派
    复用参数的唯一快照来源（#3905），不参与派发，重派仍经 enqueue_task 闸门。
    """

    def _seed_event(self):
        from src.domains.runtime.event_store import append_event
        return append_event(
            repo_key=_REPO, event_type="a2a_event", title="issue6810direct",
            issue_id="#6810", source="a2a", agent_type="coding", actor="tester",
            summary="issue6810direct", payload={}, status="running")

    def _task_count(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT COUNT(*) FROM agent_tasks WHERE repo_key=?", (_REPO,)).fetchone()[0]

    def test_direct_task_blocked_without_server_url(self, monkeypatch, tmp_path):
        from src.api import session_store as ss
        from src.domains.runtime import event_store as evs
        from src.domains.runtime.engine import instances as inst
        from src.domains.runtime.engine import service as svc
        from src.domains.runtime.pipeline import event_pipeline as ep

        _clean()
        seq = self._seed_event()
        try:
            monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: None)
            monkeypatch.setattr(ep, "_dispatch_ident", lambda *a, **k: ("", "", ""))
            # 模拟装配失败：build_task_env 抛错 → _snapshot_env 退为空，无基址无 degraded。
            monkeypatch.setattr(ep, "build_task_env",
                                lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
            monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
            monkeypatch.setattr(inst, "runtime_instance_name", lambda *a, **k: "coding-test")
            monkeypatch.setattr(ss, "get_or_create_agent_session",
                                lambda *a, **k: {"id": "sess-6810d"})
            monkeypatch.setattr(evs, "update_event_config", lambda *a, **k: None)
            monkeypatch.setattr(svc, "acquire_repo_dispatch_lease", lambda *a, **k: ("", None))
            monkeypatch.setattr("src.kernel.lock.release_lock", lambda *a, **k: None)

            tid = ep._create_direct_task(
                _REPO, seq, "coding", "opencode", "", "", 1,
                {"type": "a2a_event"}, issue_id="#6810")
            assert tid == ""
            assert self._task_count() == 0, "direct 漏注入不得建 agent_tasks 行"
        finally:
            _clean()
