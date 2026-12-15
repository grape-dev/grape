from typing import Generator, AsyncGenerator
from src.domains.runtime.agents.executor import (
    _redact, _terminate_proc, _safe_terminate, _BACKENDS,
    stream_agent, stream_chat_agent, stream_devops_agent,
    stream_opencode, consume_stream_async,
    register_backend, get_backend, discover_backends,
    _track_proc, _untrack_proc, _active_procs, _active_procs_lock,
    _StderrTailBuffer, _stderr_tail_bytes_for,
    terminate_active_agents,
)
from .registry import register_runtime, get_runtime, discover_runtimes
from .base import AgentRuntime

_RUNTIMES = _BACKENDS


def stream_runtime(*args, **kwargs) -> Generator:
    yield from stream_agent(*args, **kwargs)
