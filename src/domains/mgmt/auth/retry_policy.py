
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:

    attempts: int = 3
    backoff_base: float = 1.0
    backoff_factor: float = 2.0
    server_error_floor: int = 500
    server_error_attempts: int = 2

    transient_exceptions: tuple = (
        "Timeout",
        "ConnectTimeout",
        "ReadTimeout",
        "ConnectionError",
        "ChunkedEncodingError",
        "ContentDecodingError",
    )

    def should_retry_exception(self, exc: BaseException) -> bool:
        names = {cls.__name__ for cls in type(exc).__mro__}
        return bool(names & set(self.transient_exceptions))

    def should_retry_status(self, status: int) -> bool:
        return int(status or 0) >= self.server_error_floor

    def should_retry_server_error(self, attempt: int) -> bool:
        return attempt + 1 < min(self.attempts, self.server_error_attempts)

    def is_last_attempt(self, attempt: int) -> bool:
        return attempt >= self.attempts - 1

    def delay_for(self, attempt: int) -> float:
        return self.backoff_base * (self.backoff_factor ** attempt)


DEFAULT_TOKEN_RETRY = RetryPolicy()
