"""A2A 重复派发刷新字段名（Issue #3964）。

派发刷新模块写入与 prompt 渲染读取同一组 payload 键，集中在此保持单一来源。
"""
from __future__ import annotations

REDISPATCH_FIELD = "redispatch"
STALE_FIELD = "stale"
SNAPSHOT_AT_FIELD = "snapshot_at"
REFRESH_HEAD_SHA_FIELD = "refresh_head_sha"

PREVIOUS_EVENT_SEQ_FIELD = "previous_event_seq"
PREVIOUS_HEAD_SHA_FIELD = "previous_head_sha"
DISPATCHED_AT_FIELD = "dispatched_at"
REQUEST_CONTEXT_FIELD = "request_context"
