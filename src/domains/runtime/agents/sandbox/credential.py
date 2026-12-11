from __future__ import annotations
from typing import Protocol


class CredentialStrategy(Protocol):

    def protect(self, env: dict, credentials: dict) -> dict:
        ...

    def resolve(self, sentinel: str, target_host: str) -> str | None:
        ...


class NullCredentialStrategy:

    def protect(self, env: dict, credentials: dict) -> dict:
        for key in credentials:
            env.pop(key, None)
        return env

    def resolve(self, sentinel: str, target_host: str) -> str | None:
        return None
