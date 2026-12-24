from src.domains.runtime.agents.executor import (
    _BACKENDS as _RUNTIMES,
    register_backend as register_runtime,
    get_backend as get_runtime,
    discover_backends as discover_runtimes,
)
from .base import AgentRuntime


def validate_registration_model(engine_name: str, config_path: str | None = None,
                                env: dict | None = None, fetch=None,
                                timeout: float = 3.0) -> dict:
    from .engine_model import validate_engine_model

    return validate_engine_model(engine_name, config_path=config_path, env=env,
                                 fetch=fetch, timeout=timeout)
