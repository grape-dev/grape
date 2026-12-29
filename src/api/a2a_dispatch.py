"""Compatibility shim: a2a_dispatch moved to src.domains.runtime."""
from src.domains.runtime.a2a_dispatch import *  # noqa: F401,F403
from src.domains.runtime.a2a_dispatch import (  # noqa: F401
    __name__ as _orig_name,
)
