"""v1 数字 id 认领 POST 在 mgmt 上的改道提示（Issue #7000）。

mgmt 进程只注册 runtime 只读端点（``grape_server.py`` 的
``include_selected(runtime.router, methods={"GET"})``），v1 认领 POST 由 worker 进程
承载。网关把认领分流到 mgmt 时，Starlette 的裸 405（31 字节
``{"detail":"Method Not Allowed"}``）让旧 worker 静默空转：认领全失败、却既没有告警
也没有可改道的指引，线上持续数小时才发现。

本模块维护「哪些路径属 v1 认领」与「命中后回什么」，让 mgmt 兜底、网关模板、
路由契约探针引用同一份路径清单，不再各写一套。
"""
from __future__ import annotations

import os
from typing import Any

# 4 条 v1 数字 id 认领路径：claim 与 claim-by-tag 是旧 worker 的实际调用，
# claim-bound / claim-by-tag-bound 是同族变体（#520 引入），漏一条就是同一类故障。
V1_CLAIM_ROUTES: tuple[str, ...] = (
    "/api/runtime/runtimes/{runtime_id}/tasks/claim",
    "/api/runtime/runtimes/{runtime_id}/tasks/claim-bound",
    "/api/runtime/runtimes/{runtime_id}/tasks/claim-by-tag/{tag}",
    "/api/runtime/runtimes/{runtime_id}/tasks/claim-by-tag-bound/{tag}",
)

MGMT_RUNTIME_CLAIM_ERROR_CODE = "RUNTIME_CLAIM_NOT_ROUTED"

# worker 进程的默认直连地址，取路由契约探针的生产端口口径（worker=8083）。
# 网关模板 deploy/nginx-grape*.conf 的 worker upstream 是本机测试端口（38082/38083），
# 与实际部署端口不一致时由 GRAPE_WORKER_URL 指定，缺省值只对得上生产口径。
DEFAULT_WORKER_URL = "http://127.0.0.1:8083"


def worker_base_url() -> str:
    return (os.environ.get("GRAPE_WORKER_URL", "").strip().rstrip("/")
            or DEFAULT_WORKER_URL)


def build_mgmt_runtime_claim_redirect(requested_path: str) -> dict[str, Any]:
    """mgmt 命中 v1 认领 POST 时的结构化 405 响应体。

    保留 405 语义（端点由 worker 进程承载），同时给出 worker 上游地址与 v2 替代入口，
    调用方无需猜测即可改道；网关补齐认领规则后同一路径直接生效。
    """
    worker = worker_base_url()
    return {
        "code": 405,
        "error_code": MGMT_RUNTIME_CLAIM_ERROR_CODE,
        "error_message": (
            "v1 认领端点由 worker 进程承载，当前 mgmt 进程未路由该 POST"
            "（网关缺少 /api/runtime/runtimes/{id}/tasks/claim* 的 worker 上游规则）"),
        "message": "v1 runtime claim is served by the worker process, not mgmt",
        "requested_path": requested_path,
        "worker_upstream": worker,
        "hint": (
            "把该路径的 nginx location 指向 worker 上游（见 deploy/nginx-grape.conf "
            "「C 进程：v1 数字 id 认领」块，4 条路径显式列全并锚定）"),
        "alternative": (
            "POST /api/runtime/runtimes/uid/{engine_uid}/tasks/claim"
            "（v2 uid 协议，同样由 worker 进程承载）"),
    }