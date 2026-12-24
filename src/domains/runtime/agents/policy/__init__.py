import logging
import os
import threading

from .manager import PolicyManager
from .types import Decision, InputDecision
from .errors import TaskBlocked, CommandBlocked

policy_manager = PolicyManager()
_policy_init_lock = threading.Lock()
_policy_audit_lock = threading.Lock()


def configure_policy_manager(*, detector=None, guard=None, audit=None):
    """Install a real (non-Null) policy manager for this process.

    Startup paths must call this (or ensure_policy_manager) before accepting
    tasks; execution paths use ensure_policy_manager as a defensive fallback.
    """
    from .guard.prompt_injection import RuleBasedDetector
    from .guard.command_guard import RegexCommandGuard

    global policy_manager
    policy_manager = PolicyManager(
        detector=detector if detector is not None else RuleBasedDetector(),
        guard=guard if guard is not None else RegexCommandGuard(),
        audit=audit if audit is not None else get_policy_audit_logger(),
    )
    return policy_manager


_policy_audit_logger = None


def get_policy_audit_logger():
    """Return a cached local policy audit logger; never block task execution.

    Path is configurable via GRAPE_POLICY_AUDIT_PATH. If the audit file cannot
    be initialized we log a warning and fall back to NullAuditLogger so logging
    availability never changes normal task outcomes.
    """
    global _policy_audit_logger
    if _policy_audit_logger is not None:
        return _policy_audit_logger
    with _policy_audit_lock:
        if _policy_audit_logger is not None:
            return _policy_audit_logger
        log = logging.getLogger("devops-bot")
        try:
            from src.domains.runtime.agents.sandbox.audit import FileAuditLogger
            explicit = (os.environ.get("GRAPE_POLICY_AUDIT_PATH") or "").strip()
            candidates = [explicit] if explicit else []
            try:
                from src.kernel.config import LOG_DIR
                candidates.append(os.path.join(LOG_DIR, "policy-audit.jsonl"))
            except Exception as exc:
                log.debug("policy audit LOG_DIR unavailable (%s); trying home fallback", type(exc).__name__)
            # Do not fall back to a shared world-writable temp directory; the
            # local audit file stays under the user's home and is created 0700.
            _home_fallback = os.path.join(
                os.path.expanduser("~"), ".grape", "policy-audit", "policy-audit.jsonl")
            try:
                os.makedirs(os.path.dirname(_home_fallback), mode=0o700, exist_ok=True)
            except Exception as exc:
                log.debug("policy audit home dir unavailable (%s)", type(exc).__name__)
            candidates.append(_home_fallback)
            last_err = None
            for path in candidates:
                if not path:
                    continue
                try:
                    _policy_audit_logger = FileAuditLogger(path)
                    return _policy_audit_logger
                except Exception as exc:
                    last_err = type(exc).__name__
            log.warning("policy audit logger init failed (%s); using Null", last_err or "unknown")
        except Exception as exc:
            log.warning("policy audit logger unavailable (%s); using Null", type(exc).__name__)
        from src.domains.runtime.agents.common.audit import NullAuditLogger
        _policy_audit_logger = NullAuditLogger()
        return _policy_audit_logger


def ensure_policy_manager():
    """Return a real policy manager, upgrading the default Null manager once.

    Test doubles without ``is_null`` are preserved.
    """
    global policy_manager
    if not getattr(policy_manager, "is_null", False):
        return policy_manager
    with _policy_init_lock:
        if not getattr(policy_manager, "is_null", False):
            return policy_manager
        return configure_policy_manager()


__all__ = [
    "policy_manager", "PolicyManager",
    "configure_policy_manager", "ensure_policy_manager", "get_policy_audit_logger",
    "Decision", "InputDecision",
    "TaskBlocked", "CommandBlocked",
]
