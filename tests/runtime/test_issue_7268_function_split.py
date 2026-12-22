"""Issue #7268：巨型函数拆分后的行数守卫与段函数最小接口契约。"""
from __future__ import annotations

import inspect
import json
from types import SimpleNamespace

import pytest


def _src_lines(fn) -> int:
    src = inspect.getsource(fn)
    return len(src.splitlines())


def test_function_line_limits():
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.routes import webhook
    from src.domains.runtime.agents import executor as ex

    assert _src_lines(ep.run_pipeline) <= 300, "run_pipeline 编排壳超过 300 行"
    for stage in ep.PIPELINE_STAGE_FUNCS:
        assert _src_lines(stage) <= 400, f"{stage.__name__} 超过 400 行"
    assert _src_lines(webhook.a2a_endpoint) <= 100, "a2a_endpoint 路由层超过 100 行"
    for name in ("_run_once_impl", "_run_once_env", "_run_once_start",
                 "_run_once_stream", "_run_once_stream_2", "_run_once_terminal"):
        assert _src_lines(getattr(ex, name)) <= 400, f"{name} 超过 400 行"


def test_a2a_dispatch_module_has_no_routes_import():
    from src.domains.runtime import a2a_dispatch

    src = inspect.getsource(a2a_dispatch)
    assert "routes.webhook" not in src
    assert "from src.domains.runtime.routes" not in src


def test_a2a_legacy_skill_fallback_path_stays_unresolved():
    """搬移不得因模块深度变化复活 legacy 默认技能回退（#7268 R2 纯移动）。"""
    import os
    from src.domains.runtime import a2a_dispatch

    # 该表达式解析到不存在的 src/configs，回退因此在 base 与 head 都不命中。
    path = os.path.join(os.path.dirname(a2a_dispatch.__file__),
                        "..", "..", "configs", "agent-skill-mapping.json")
    assert not os.path.exists(path), "legacy 默认技能回退不应在搬移后命中"


def test_a2a_dispatch_only_touches_mgmt_public_boundary():
    """跨域依赖只经 mgmt 域 owner public，不直连 mgmt 内部模块。"""
    from src.domains.runtime import a2a_dispatch

    for line in inspect.getsource(a2a_dispatch).splitlines():
        if "src.domains.mgmt" not in line or "import" not in line:
            continue
        assert ("src.domains.mgmt.public" in line
                or "from src.domains.mgmt import public" in line), line.strip()


def test_a2a_endpoint_uses_typed_deps_container():
    """a2a 业务端点收敛为显式 ``A2ADispatchDeps`` 容器，不再用注入表/globals().get。"""
    from src.domains.runtime import a2a_dispatch
    from src.domains.runtime.routes import webhook

    sig = inspect.signature(a2a_dispatch.a2a_endpoint)
    assert len(sig.parameters) <= 15, f"a2a_endpoint 参数过多：{len(sig.parameters)}"
    assert [p.name for p in sig.parameters.values()] == ["request", "body", "user", "deps"]
    assert hasattr(a2a_dispatch, "A2ADispatchDeps")
    assert not hasattr(webhook, "_A2A_DISPATCH_PARAMS")
    src = inspect.getsource(webhook)
    assert "globals().get(_n)" not in src and "_A2A_DISPATCH_PARAMS" not in src


def test_a2a_short_circuits_on_missing_agent():
    from src.domains.runtime import a2a_dispatch

    body = SimpleNamespace(agent="", payload={}, source_event_seq=0, workspace_strict="")

    def _bad_request(status, **kwargs):
        raise RuntimeError(kwargs.get("reason_code"))

    deps_values = {name: (lambda *a, **kw: None)
                   for name in a2a_dispatch.A2ADispatchDeps.__slots__}
    deps_values.update(
        _a2a_compensation_intent=lambda payload, seq: (int(seq), ""),
        _a2a_http_error=_bad_request,
    )
    deps = a2a_dispatch.A2ADispatchDeps(**deps_values)
    with pytest.raises(RuntimeError, match="missing_agent"):
        import asyncio
        asyncio.run(a2a_dispatch.a2a_endpoint(None, body, None, deps))


def test_run_once_env_short_circuits_on_startup_failure():
    from src.domains.runtime.agents import executor as ex

    class _Backend:
        name = "codearts"

        def pre_exec(self, cwd="", env=None):
            raise RuntimeError("serve missing")

    ctx = ex.ExecutionContext(
        backend=_Backend(), cwd="", env={}, invocation_prompt="x",
        label="", use_session_id="sid")
    events = list(ex._run_once_env(ctx))
    assert len(events) == 1 and events[0][0] == "done"
    assert events[0][1]["exit_code"] == -1
    assert "engine startup failed" in events[0][1]["errors"][0]


def test_stage_normalize_normal_path_returns_go_and_snapshot():
    from src.domains.runtime.pipeline import event_pipeline as ep

    payload = {
        "object_kind": "issue",
        "project": {"path_with_namespace": "owner/i7268"},
        "object_attributes": {"iid": 1, "number": 1, "title": "t",
                              "description": "d", "action": "open", "id": 1},
        "user": {"username": "grape_bot"},
    }
    state = ep.PipelineState(
        raw_body=json.dumps(payload).encode(),
        headers={"X-GitCode-Event": "Issue Hook"},
        account="owner/i7268", repo_key_override="gitcode:owner/i7268")
    tag, state = ep._stage_normalize(state)
    assert tag is ep._PIPELINE_GO
    assert isinstance(state, ep.PipelineState)
    assert state.event_type == "issue_opened"
    assert state.repo_key == "gitcode:owner/i7268"


def test_stage_guard_normal_and_short_circuit(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.api.session_store as session_store

    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo, agent: True)
    state = ep.PipelineState(raw_body=b"{}", headers={},
                             repo_key="gitcode:owner/i7268", agent_type="coding",
                             event_type="issue_opened", result={"ok": True})
    tag, state = ep._stage_guard(state)
    assert tag is ep._PIPELINE_GO and isinstance(state, ep.PipelineState)

    monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo, agent: False)
    monkeypatch.setattr("src.api.event_store.append_skipped_event",
                        lambda *a, **kw: None)
    state = ep.PipelineState(raw_body=b"{}", headers={},
                             repo_key="gitcode:owner/i7268", agent_type="coding",
                             event_type="issue_opened", result={"ok": False})
    tag, state = ep._stage_guard(state)
    assert tag is ep._PIPELINE_STOP and state.result == {"ok": False}


def test_run_pipeline_invokes_five_stages_in_execution_order(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep

    calls = []

    def _make(name):
        def _stage(state):
            calls.append(name)
            state.result = {"ok": True}
            return ep._PIPELINE_GO, state
        return _stage

    expected = ["_stage_normalize", "_stage_admit", "_stage_route",
                "_stage_guard", "_stage_dispatch"]
    for name in expected:
        monkeypatch.setattr(ep, name, _make(name))

    result = ep.run_pipeline(b"{}", {})
    assert calls == expected
    assert result == {"ok": True}


def test_run_pipeline_short_circuits_on_stage_stop(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep

    calls = []

    def _normalize(state):
        calls.append("_stage_normalize")
        state.result = {}
        return ep._PIPELINE_GO, state

    def _admit(state):
        calls.append("_stage_admit")
        state.result = {"skipped": "early"}
        return ep._PIPELINE_STOP, state

    def _later(state):
        calls.append("later")
        return ep._PIPELINE_GO, state

    monkeypatch.setattr(ep, "_stage_normalize", _normalize)
    monkeypatch.setattr(ep, "_stage_admit", _admit)
    for name in ("_stage_route", "_stage_guard", "_stage_dispatch"):
        monkeypatch.setattr(ep, name, _later)

    result = ep.run_pipeline(b"{}", {})
    assert calls == ["_stage_normalize", "_stage_admit"]
    assert result == {"skipped": "early"}


def test_run_once_impl_invokes_segments_in_order(monkeypatch):
    from src.domains.runtime.agents import executor as ex

    calls = []

    def _make(name):
        def _seg(ctx):
            calls.append(name)
            yield ("event", name)
        return _seg

    expected = ["_run_once_env", "_run_once_start", "_run_once_stream",
                "_run_once_stream_2", "_run_once_terminal"]
    for name in expected:
        monkeypatch.setattr(ex, name, _make(name))

    events = list(ex._run_once_impl("sid", "prompt"))
    assert calls == expected
    assert [e[1] for e in events] == expected


def test_run_once_impl_short_circuits_on_segment_halt(monkeypatch):
    from src.domains.runtime.agents import executor as ex

    calls = []

    def _env(ctx):
        calls.append("_run_once_env")
        yield ("event", "env")

    def _start(ctx):
        calls.append("_run_once_start")
        ctx._halt = True
        yield ("event", "start")

    def _later(ctx):
        calls.append("later")
        yield ("event", "later")

    monkeypatch.setattr(ex, "_run_once_env", _env)
    monkeypatch.setattr(ex, "_run_once_start", _start)
    for name in ("_run_once_stream", "_run_once_stream_2", "_run_once_terminal"):
        monkeypatch.setattr(ex, name, _later)

    events = list(ex._run_once_impl("sid", "prompt"))
    assert calls == ["_run_once_env", "_run_once_start"]
    assert [e[1] for e in events] == ["env", "start"]