"""Issue #7688：运行域三处状态袋的显式契约门禁。

event_pipeline 十阶段、executor 五段、a2a 业务端点均以 slotted 状态/依赖容器
传递数据；未声明字段访问必须直接报错，``locals()`` 快照与 ``**extra`` 兜底消失。
"""
from __future__ import annotations

import inspect

import pytest


def test_pipeline_state_rejects_undeclared_field():
    from src.domains.runtime.pipeline.event_pipeline import PipelineState

    state = PipelineState(evt={"type": "issue_opened"})
    assert state.evt == {"type": "issue_opened"}
    with pytest.raises(AttributeError):
        state.not_a_declared_field = 1
    assert len(PipelineState.__slots__) == len(PipelineState.__annotations__) > 0


def test_pipeline_stages_accept_single_state_and_no_snapshot():
    from src.domains.runtime.pipeline import event_pipeline as ep

    for name in ("_stage_normalize", "_stage_admit", "_stage_route",
                 "_stage_guard", "_stage_dispatch"):
        params = list(inspect.signature(getattr(ep, name)).parameters)
        assert params == ["state"], f"{name} 应以单个 typed state 入参，实际 {params}"
    src = inspect.getsource(ep)
    assert "_pipeline_snap" not in src
    assert "_pipeline_extra_ns" not in src


def test_execution_context_rejects_undeclared_field():
    from src.domains.runtime.agents.executor import ExecutionContext

    ctx = ExecutionContext(backend="codearts", cwd="/tmp")
    assert ctx.backend == "codearts" and ctx.cwd == "/tmp"
    with pytest.raises(AttributeError):
        ctx.not_a_declared_field = 1
    assert len(ExecutionContext.__slots__) == len(ExecutionContext.__annotations__) > 0


def test_executor_segments_accept_single_context():
    from src.domains.runtime.agents import executor as ex

    for name in ("_run_once_env", "_run_once_start", "_run_once_stream",
                 "_run_once_stream_2", "_run_once_terminal"):
        params = list(inspect.signature(getattr(ex, name)).parameters)
        assert params == ["ctx"], f"{name} 应以单个 ExecutionContext 入参，实际 {params}"
    src = inspect.getsource(ex)
    assert "_ro_snap" not in src and "_ro_extra_ns" not in src


def test_a2a_deps_container_and_signature():
    from src.domains.runtime import a2a_dispatch as ad

    marker = object()
    deps = ad.A2ADispatchDeps(_a2a_http_error=marker)
    assert deps._a2a_http_error is marker
    assert deps.run_a2a_dispatch is None
    with pytest.raises(AttributeError):
        deps.not_a_declared_field = 1
    params = list(inspect.signature(ad.a2a_endpoint).parameters)
    assert params == ["request", "body", "user", "deps"]