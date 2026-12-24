"""跨流水线交办的可复制样例与端点提示（Issue #6438 / #6986）。

跨流水线 handoff 的权威实现是 event 进程的 ``POST /api/pipeline/handoff``（与
``POST /api/a2a`` 同一实现，仅额外要求 ``payload.target_scene_id``）。mgmt 进程对该
路径做反向代理：把请求透传给 event 并回传其状态码，代理不可达时返回带
``available_endpoint`` 的 502 结构化信封，调用方据此改道到 event 侧入口。

样例形状由本模块单点维护：event 侧 400 错误信封与 mgmt 侧代理失败信封引用同一份
常量，避免两处各写 target_scene_id / target_node / carried_context 而漂移。
"""
from __future__ import annotations

from typing import Any

# 跨场景交办的可复制样例：target_scene_id 与 target_node 必填，carried_context 透传。
CROSS_PIPELINE_HANDOFF_EXAMPLE: dict[str, Any] = {
    "agent": "coding",
    "payload": {
        "repository": "owner/repo",
        "issue_number": "5",
        "target_scene_id": "custom-696e35a0",
        "target_node": "coding",
        "carried_context": {},
    },
}

PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE = "A2A_PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE"

#: 跨流水线交办的权威路径（event 进程承载）。端点提示字段在 mgmt 代理失败与
#: event 侧 400/409 错误信封里共用同一份，调用方据此定位可直达的入口。
PIPELINE_HANDOFF_PATH = "/api/pipeline/handoff"


def build_handoff_endpoint_hint(*, available_endpoint: str,
                                reason: str = "") -> dict[str, Any]:
    """统一「可用端点提示」字段（Issue #6986）。

    mgmt 代理不可用与 event 侧跨流水线字段校验失败共用本构造函数，字段口径对齐
    可排队冲突提示（action / params / expected_result），调用方一次读到的
    ``available_endpoint`` + ``retry_hint`` + ``reason`` 即构成改道依据。
    """
    return {
        "available_endpoint": available_endpoint,
        "retry_hint": {
            "action": "retry_available_endpoint",
            "method": "POST",
            "url": available_endpoint,
            "params": {"target_scene_id": "<target scene id>",
                       "target_node": "<target node>"},
            "expected_result": "handoff dispatched against the event process",
        },
        "reason": reason,
    }


def build_mgmt_pipeline_handoff_unavailable(event_base_url: str, *,
                                            detail: str = "") -> dict[str, Any]:
    """mgmt 反向代理 event 失败时的结构化 502 响应体（Issue #6986）。

    代理不可达/超时时不再裸 502：``available_endpoint`` 给出 event 侧可直达基址，
    ``retry_hint`` 给出改道样例，调用方按字段重试即可闭环。event 基址本身解析不出时
    不伪造相对端点，改给不可解析的原因与配置指引。
    """
    _base = (event_base_url or "").rstrip("/")
    if not _base:
        return {
            "code": 502,
            "error_code": PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE,
            "error_message": (
                "mgmt 无法解析 event 进程入口"
                + (f"（{detail}）" if detail else "")),
            "message": ("pipeline handoff upstream (event process) endpoint "
                        "could not be resolved"),
            "available_endpoint": None,
            "retry_hint": {
                "action": "resolve_event_endpoint",
                "method": "POST",
                "params": {"target_scene_id": "<target scene id>",
                           "target_node": "<target node>"},
                "expected_result": "handoff dispatched against the event process",
                "guidance": ("set GRAPE_EVENT_URL to the event process base URL "
                             "or register the event service in GSB, then retry"),
            },
            "reason": "event_endpoint_unresolved",
            "example": CROSS_PIPELINE_HANDOFF_EXAMPLE,
        }
    _hint = build_handoff_endpoint_hint(
        available_endpoint=f"{_base}{PIPELINE_HANDOFF_PATH}",
        reason="event_upstream_unavailable")
    _hint["retry_hint"]["headers"] = "keep the original Authorization header"
    return {
        "code": 502,
        "error_code": PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE,
        "error_message": (
            "mgmt 无法把跨流水线 handoff 转发到 event 进程"
            + (f"（{detail}）" if detail else "")),
        "message": "pipeline handoff upstream (event process) is unavailable",
        **_hint,
        "example": CROSS_PIPELINE_HANDOFF_EXAMPLE,
    }