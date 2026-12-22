from __future__ import annotations


class GrapeContextError(Exception):
    pass


class ValidationError(GrapeContextError):
    pass


class NotFoundError(GrapeContextError):
    pass


class TransientError(GrapeContextError):
    pass


class ConflictError(GrapeContextError):
    pass


class AssetFetchError(GrapeContextError):
    def __init__(self, url: str, reason: str, *, retryable: bool = False):
        super().__init__(f"{url}: {reason}")
        self.url = url
        self.reason = reason
        self.retryable = retryable
