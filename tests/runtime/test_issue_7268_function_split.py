"""Issue #7268：巨型函数拆分后的行数守卫与段函数最小接口契约。"""
from __future__ import annotations

import inspect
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


def test_a2a_short_circuits_on_missing_agent():
    from src.domains.runtime import a2a_dispatch

    body = SimpleNamespace(agent="", payload={}, source_event_seq=0, workspace_strict="")

    def _bad_request(status, **kwargs):
        raise RuntimeError(kwargs.get("reason_code"))

    with pytest.raises(RuntimeError, match="missing_agent"):
        import asyncio
        asyncio.run(a2a_dispatch.a2a_endpoint(
            None, body, None,
            _a2a_compensation_intent=lambda payload, seq: (int(seq), ""),
            _a2a_http_error=_bad_request,
        ))


def test_run_once_env_short_circuits_on_startup_failure():
    from src.domains.runtime.agents import executor as ex

    class _Backend:
        name = "codearts"

        def pre_exec(self, cwd="", env=None):
            raise RuntimeError("serve missing")

    events = list(ex._run_once_env(
        {}, backend=_Backend(), cwd="", env={}, invocation_prompt="x",
        label="", use_session_id="sid"))
    assert len(events) == 1 and events[0][0] == "done"
    assert events[0][1]["exit_code"] == -1
    assert "engine startup failed" in events[0][1]["errors"][0]
