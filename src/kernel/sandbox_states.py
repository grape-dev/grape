from __future__ import annotations

LIVE_SANDBOX_STATES = frozenset({"creating", "running"})

KILL_RETRY_SANDBOX_STATES = frozenset({"kill_failed"})

RECLAIMABLE_SANDBOX_STATES = frozenset(LIVE_SANDBOX_STATES | KILL_RETRY_SANDBOX_STATES)

TERMINAL_SANDBOX_STATES = frozenset({"killed", "lost", "stale", "orphaned", "setup_failed"})

ABNORMAL_TERMINAL_SANDBOX_STATES = frozenset({"killed", "lost"})

ACTIONABLE_TERMINAL_SANDBOX_STATES = frozenset(
    ABNORMAL_TERMINAL_SANDBOX_STATES | KILL_RETRY_SANDBOX_STATES)
