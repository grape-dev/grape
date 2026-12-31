"""Capability protocol: backends that can materialize through the Grape Git proxy.

Kept in a neutral module (not a shared base class) so the executor can depend on
a narrow abstraction instead of guessing string attributes:

    if isinstance(sandbox, GitProxyRepoConfigurer):
        sandbox.configure_git_proxy(proxy_base, credential)

Backends that clone directly simply do not implement it.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class GitProxyRepoConfigurer(Protocol):
    """Backend accepts a one-shot Grape Git-proxy credential."""

    def configure_git_proxy(self, proxy_base: str, credential: str) -> None:
        ...
