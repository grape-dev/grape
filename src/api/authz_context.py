
from contextvars import ContextVar

current_capability: ContextVar[str] = ContextVar("authz_current_capability", default="")


def set_current(capability: str):
    return current_capability.set(capability or "")


def reset_current(token) -> None:
    current_capability.reset(token)
