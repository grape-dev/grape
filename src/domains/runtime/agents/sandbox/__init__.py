from .api import Sandbox, SandboxProvider
from .types import SandboxMode, AlertSeverity, WhitelistRule, CompiledRule
from .errors import SandboxUnavailableError, SandboxProviderUnavailable
from .manager import SandboxManager
from .alert import (
    AlertEngine, NullAlertEngine, Alert, SecurityCircuitBreaker,
    AlertStreamHub, get_alert_stream_hub, wrap_streaming_audit,
    command_security_event, revoke_task_credentials,
)
from .redact import RedactEngine, NullRedactEngine, RedactResult
from .whitelist import (
    normalize_path, match_path_prefix, match_whitelist,
    compile_rules, get_rules, invalidate_cache, load_rules_from_db,
    RuleCache,
)

sandbox_manager = SandboxManager()

__all__ = [
    "sandbox_manager", "SandboxManager",
    "Sandbox", "SandboxProvider",
    "SandboxMode", "SandboxUnavailableError", "SandboxProviderUnavailable",
    "AlertSeverity", "AlertEngine", "NullAlertEngine", "Alert",
    "SecurityCircuitBreaker", "AlertStreamHub", "get_alert_stream_hub",
    "wrap_streaming_audit", "command_security_event", "revoke_task_credentials",
    "RedactEngine", "NullRedactEngine", "RedactResult",
    "WhitelistRule", "CompiledRule", "RuleCache",
    "normalize_path", "match_path_prefix", "match_whitelist",
    "compile_rules", "get_rules", "invalidate_cache",
]


def sandbox_enabled(engine_type: str = "") -> bool:
    from src.domains.runtime.agents.sandbox._compat_module import sandbox_enabled as _f
    return _f(engine_type)


def build_bwrap_cmd(cwd: str, backend_name: str = ""):
    from src.domains.runtime.agents.sandbox._compat_module import build_bwrap_cmd as _f
    return _f(cwd, backend_name=backend_name)
