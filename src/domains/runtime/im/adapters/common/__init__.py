"""IM 渠道适配器共享实现（Issue #7360）。"""

from .outbound import redact_payload, retry_after_seconds

__all__ = ["redact_payload", "retry_after_seconds"]