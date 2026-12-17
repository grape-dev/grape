"""Request-scoped capability for repo guards.

The global middleware knows the capability of the matched route. Repo access
helpers are called deep in handlers without that information; this context
lets an API key be checked against the actual route capability instead of
falling back to "skip".
"""

from contextvars import ContextVar

current_capability: ContextVar[str] = ContextVar("authz_current_capability", default="")


def set_current(capability: str):
    return current_capability.set(capability or "")


def reset_current(token) -> None:
    current_capability.reset(token)