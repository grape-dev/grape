"""审计事件模型：六要素 + trace 三元组。

谁(who)       actor.id / actor.type
何时(when)    ts_utc
何地(where)   ip / request_id / trace_id / span_id
何事(what)    event_type / method / route / operation_id
对象(object)  target.type / target.id / repo_key
结果(result)  result / status / duration_ms / error_code
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Literal

RESULT_VALUES = ("success", "failed", "denied", "error", "skipped")


def result_from_status(status: int, error: bool = False) -> str:
    """HTTP 状态码 → 结果语义；显式 result 优先于此映射。"""
    if error:
        return "error"
    if status in (401, 403):
        return "denied"
    if 200 <= status < 400:
        return "success"
    if status >= 500:
        return "error"
    return "failed"


def now_utc() -> str:
    """UTC ISO8601（毫秒），跨时区可判定。"""
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


@dataclass(frozen=True)
class Actor:
    id: str = ""
    type: str = ""          # user / admin / api_key / session / takeover / agent / worker / system
    username: str = ""       # 仅内存/脱敏后落库


@dataclass(frozen=True)
class Target:
    type: str = ""           # repo / issue / event / task / scene / skill / credential / org / runtime / user ...
    id: str = ""


@dataclass
class AuditEvent:
    event_type: str
    actor: Actor = field(default_factory=Actor)
    subject_id: str = ""
    target: Target = field(default_factory=Target)
    repo_key: str = ""
    result: str = "success"
    detail: dict[str, Any] = field(default_factory=dict)
    ip: str = ""
    method: str = ""
    route: str = ""
    operation_id: str = ""
    status: int = 0
    duration_ms: int = 0
    error_code: str = ""
    trace_id: str = ""
    span_id: str = ""
    request_id: str = ""
    user_agent: str = ""
    source: str = ""
    domain: str = ""          # mgmt / runtime / insight（动作发生在哪个域的接口）
    op_type: str = ""         # create/update/delete/action/upload/login/write（接口类型）
    ts_utc: str = field(default_factory=now_utc)
    event_uid: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        if self.result not in RESULT_VALUES:
            raise ValueError(f"invalid result: {self.result!r}")
        if not self.event_type:
            raise ValueError("event_type is required")

    def to_row(self) -> dict[str, Any]:
        """落库形状（不含哈希列）。detail 已脱敏由调用方保证。"""
        return {
            "event_type": self.event_type,
            "user_id": self.subject_id or "0",
            "operator_id": self.actor.id or "0",
            "ip": self.ip,
            "detail": self.detail,
            "created_at": _local_ts(),
            "ts_utc": self.ts_utc,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "request_id": self.request_id,
            "method": self.method,
            "route": self.route,
            "operation_id": self.operation_id,
            "status": int(self.status or 0),
            "result": self.result,
            "duration_ms": int(self.duration_ms or 0),
            "actor_type": self.actor.type,
            "actor_id": self.actor.id,
            "subject_id": self.subject_id,
            "target_type": self.target.type,
            "target_id": self.target.id,
            "repo_key": self.repo_key,
            "error_code": self.error_code,
            "source": self.source,
            "event_uid": self.event_uid,
            "user_agent": self.user_agent,
            "domain": self.domain,
            "op_type": self.op_type,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "AuditEvent":
        """从队列/落库形状还原事件（还原隐私字段明文，保留 event_uid 做幂等键）。"""
        from .privacy import unprotect_row

        row = unprotect_row(row)
        detail = row.get("detail") or {}
        if isinstance(detail, str):
            import json
            try:
                detail = json.loads(detail)
            except ValueError:
                detail = {"detail": detail}
        if not isinstance(detail, dict):
            detail = {"detail": detail}
        return cls(
            event_type=str(row.get("event_type") or ""),
            actor=Actor(id=str(row.get("actor_id") or ""),
                        type=str(row.get("actor_type") or "")),
            subject_id=str(row.get("subject_id") or ""),
            target=Target(type=str(row.get("target_type") or ""),
                          id=str(row.get("target_id") or "")),
            repo_key=str(row.get("repo_key") or ""),
            result=str(row.get("result") or "success"),
            detail=detail,
            ip=str(row.get("ip") or ""),
            method=str(row.get("method") or ""),
            route=str(row.get("route") or ""),
            operation_id=str(row.get("operation_id") or ""),
            status=int(row.get("status") or 0),
            duration_ms=int(row.get("duration_ms") or 0),
            error_code=str(row.get("error_code") or ""),
            trace_id=str(row.get("trace_id") or ""),
            span_id=str(row.get("span_id") or ""),
            request_id=str(row.get("request_id") or ""),
            user_agent=str(row.get("user_agent") or ""),
            source=str(row.get("source") or ""),
            domain=str(row.get("domain") or ""),
            op_type=str(row.get("op_type") or ""),
            ts_utc=str(row.get("ts_utc") or now_utc()),
            event_uid=str(row.get("event_uid") or uuid.uuid4().hex),
        )


def _local_ts() -> str:
    """沿用 grape 旧格式（本地时间字符串），旧查询/清理/测试依赖它。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def dump(event: AuditEvent) -> dict[str, Any]:
    row = event.to_row()
    row["detail"] = dict(row["detail"] or {})
    return row
