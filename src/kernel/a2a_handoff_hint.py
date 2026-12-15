"""跨流水线交办的可复制样例与 mgmt 重定向指引（Issue #6438）。

mgmt 进程不承载 ``POST /api/pipeline/handoff``——权威实现是 event 进程 webhook
路由（与 ``POST /api/a2a`` 同一实现，仅要求 ``payload.target_scene_id``）。请求落到
mgmt 时必须回结构化、可直接改道的 a2a 指引，而不是一段裸 405 文本。

样例形状由本模块单点维护：event 侧 400/409 错误信封与 mgmt 侧 405 重定向引用同一
份常量，避免两处各写 target_scene_id / target_node / carried_context 而漂移。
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

PIPELINE_HANDOFF_REQUIRED_FIELDS: tuple[str, str] = ("target_scene_id", "target_node")

MGMT_PIPELINE_HANDOFF_ERROR_CODE = "A2A_PIPELINE_HANDOFF_NOT_ROUTED"


def build_mgmt_pipeline_handoff_redirect() -> dict[str, Any]:
    """mgmt 命中 ``POST /api/pipeline/handoff`` 时的结构化 405 响应体。

    保留 405 语义（该 POST 由 event 进程承载），同时给出字段名与可复制样例，调用方
    无需猜测即可改走 ``POST /api/a2a``；网关补齐 event 上游后同一路径直接生效。
    """
    return {
        "code": 405,
        "error_code": MGMT_PIPELINE_HANDOFF_ERROR_CODE,
        "error_message": (
            "跨流水线 handoff 在 event 进程处理，当前 mgmt 进程未路由该 POST"
            "（网关缺少 /api/pipeline/handoff 的 event 上游配置）"),
        "message": "pipeline handoff is served by the event process, not mgmt",
        "missing_fields": list(PIPELINE_HANDOFF_REQUIRED_FIELDS),
        "hint": (
            "改用 POST /api/a2a 并在 payload 同时提供 target_scene_id 与 target_node"
            "（跨场景上下文放 carried_context）；或由运维把 /api/pipeline/handoff 的 "
            "nginx location 指向 event 进程"),
        "alternative": "POST /api/a2a with payload.target_scene_id + payload.target_node",
        "example": CROSS_PIPELINE_HANDOFF_EXAMPLE,
    }