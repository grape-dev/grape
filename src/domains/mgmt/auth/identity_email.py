from __future__ import annotations

import re

_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

PRIVATE_EMAIL_DOMAINS: tuple[str, ...] = (
    "noreply.gitcode.com",
    "no-reply.gitcode.com",
    "noreply.github.com",
    "noreply.gitee.com",
    "noreply.gitlab.com",
    "noreply.gitee.io",
    "privaterelay.appleid.com",
)

_PRIVATE_LOCAL_HINTS: tuple[str, ...] = ("noreply", "no-reply", "users.noreply")


class ProviderEmailPolicy:

    PRIVATE_DOMAINS = PRIVATE_EMAIL_DOMAINS

    @classmethod
    def is_private(cls, email: str | None) -> bool:
        e = (email or "").strip().lower()
        if not e:
            return False
        if not _EMAIL_SHAPE.match(e):
            return True
        domain = e.rsplit("@", 1)[1]
        if any(domain == d or domain.endswith("." + d) or domain.endswith(d) for d in cls.PRIVATE_DOMAINS):
            return True
        return False

    @classmethod
    def for_storage(cls, email: str | None) -> tuple[str | None, int]:
        e = (email or "").strip().lower()
        if not e:
            return None, 1
        if not _EMAIL_SHAPE.match(e):
            return None, 1
        if cls.is_private(e):
            return None, 1
        return e, 0

    @classmethod
    def is_conflict_eligible(cls, email: str) -> bool:
        return cls.for_storage(email)[1] == 0

    @classmethod
    def is_valid(cls, email: str | None) -> bool:
        e = (email or "").strip().lower()
        return bool(_EMAIL_SHAPE.match(e))

    @classmethod
    def is_deliverable(cls, email: str | None) -> bool:
        e = (email or "").strip().lower()
        if not e:
            return False
        return bool(_EMAIL_SHAPE.match(e)) and not cls.is_private(e)
