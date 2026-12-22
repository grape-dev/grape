"""Issue #7688：运行域三处状态袋的显式契约门禁。

event_pipeline 十阶段、executor 五段、a2a 业务端点均以 slotted 状态/依赖容器
传递数据；未声明字段访问必须直接报错，拼错的构造关键字不得被静默丢弃，
``locals()`` 快照与 ``**extra`` 兜底消失。
"""
from __future__ import annotations

import inspect
import typing

import pytest


def test_pipeline_state_rejects_undeclared_field():
    from src.domains.runtime.pipeline.event_pipeline import PipelineState

    state = PipelineState(raw_body=b"{}", headers={}, evt={"type": "issue_opened"})
    assert state.evt == {"type": "issue_opened"}
    with pytest.raises(AttributeError):
        state.not_a_declared_field = 1
    with pytest.raises(TypeError):
        PipelineState(raw_body=b"{}", headers={}, e_vt={})


def test_pipeline_state_rejects_missing_required_field():
    from src.domains.runtime.pipeline.event_pipeline import PipelineState

    with pytest.raises(TypeError, match="raw_body"):
        PipelineState(headers={})
    with pytest.raises(TypeError, match="headers"):
        PipelineState(raw_body=b"{}")


def test_pipeline_stages_accept_single_state_and_no_snapshot():
    from src.domains.runtime.pipeline import event_pipeline as ep

    _assert_single_arg_stages(
        ep, names=(
            "_stage_normalize", "_stage_admit", "_stage_admit_2",
            "_stage_admit_3", "_stage_route", "_stage_guard", "_stage_dispatch",
            "_stage_dispatch_2", "_stage_dispatch_3", "_stage_dispatch_4",
        ), arg="state")
    src = inspect.getsource(ep)
    assert "_pipeline_snap" not in src
    assert "_pipeline_extra_ns" not in src


def test_execution_context_rejects_undeclared_field():
    from src.domains.runtime.agents.executor import ExecutionContext

    ctx = ExecutionContext(invocation_prompt="run", use_session_id="sid",
                           backend="codearts", cwd="/tmp")
    assert ctx.backend == "codearts" and ctx.cwd == "/tmp"
    with pytest.raises(AttributeError):
        ctx.not_a_declared_field = 1
    with pytest.raises(TypeError):
        ExecutionContext(invocation_prompt="run", use_session_id="sid",
                         bwckend="codearts")


def test_execution_context_rejects_missing_required_field():
    from src.domains.runtime.agents.executor import ExecutionContext

    with pytest.raises(TypeError, match="invocation_prompt"):
        ExecutionContext(use_session_id="sid")
    with pytest.raises(TypeError, match="use_session_id"):
        ExecutionContext(invocation_prompt="run")


def test_executor_segments_accept_single_context():
    from src.domains.runtime.agents import executor as ex

    _assert_single_arg_stages(
        ex, names=("_run_once_env", "_run_once_start", "_run_once_stream",
                   "_run_once_stream_2", "_run_once_terminal"), arg="ctx")
    src = inspect.getsource(ex)
    assert "_ro_snap" not in src and "_ro_extra_ns" not in src


def test_a2a_deps_rejects_unknown_field_and_is_reflectable():
    from src.domains.runtime import a2a_dispatch as ad

    marker = object()
    deps = _full_a2a_deps(ad, _a2a_http_error=marker)
    assert deps._a2a_http_error is marker
    with pytest.raises(AttributeError):
        deps.not_a_declared_field = 1
    with pytest.raises(TypeError):
        _full_a2a_deps(ad, _a2a_http_eror=marker)
    params = list(inspect.signature(ad.a2a_endpoint).parameters)
    assert params == ["request", "body", "user", "deps"]


def test_a2a_deps_rejects_missing_required_field():
    from src.domains.runtime import a2a_dispatch as ad

    with pytest.raises(TypeError, match="missing required field"):
        ad.A2ADispatchDeps(_a2a_http_error=object())


def _full_a2a_deps(ad, **overrides):
    """构造完整依赖容器：所有字段先填 stub，再由 ``overrides`` 覆盖。"""
    stub = lambda *args, **kwargs: None
    values = {name: stub for name in ad.A2ADispatchDeps.__slots__}
    values.update(overrides)
    return ad.A2ADispatchDeps(**values)


def _assert_single_arg_stages(module, names, arg):
    for name in names:
        params = list(inspect.signature(getattr(module, name)).parameters.values())
        assert [p.name for p in params] == [arg], \
            f"{name} 应以单个 {arg} 入参，实际 {[p.name for p in params]}"
        assert params[0].default is inspect.Parameter.empty, \
            f"{name} 的 {arg} 不应带默认值"


@pytest.mark.parametrize("module,cls", [
    ("src.domains.runtime.a2a_dispatch", "A2ADispatchDeps"),
    ("src.domains.runtime.agents.executor", "ExecutionContext"),
    ("src.domains.runtime.pipeline.event_pipeline", "PipelineState"),
])
def test_container_annotations_are_reflectable(module, cls):
    import importlib

    target = getattr(importlib.import_module(module), cls)
    hints = typing.get_type_hints(target)
    assert set(hints) == set(target.__slots__)
