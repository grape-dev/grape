"""webhook 归一化声明位的默认值（Issue #5302 F-C 单一真源）。

canonical 出口（读侧兜底）与平台卡 Builder（建卡默认）共用这一份，避免两处各自
维护「正文回退链 / 内容键路径 / 对象族路径」的默认值而相互漂移。

本模块只放常量，不 import 任何业务模块（无循环依赖）。
"""
from __future__ import annotations

#: 正文回显位置的有序回退链（GitCode/GitLab: object_attributes.description；
#: GitHub: issue.body / changes.body）
DEFAULT_BODY_PATHS = (
    "object_attributes.description",
    "issue.body",
    "changes.body.from",
    "changes.body.to",
)

#: 内容键路径（评论 id / 对象 id）
DEFAULT_CONTENT_KEY_PATHS = (
    "comment.id",
    "object_attributes.id",
)

#: 对象族判定路径（默认不声明：未声明的平台按事件类型兜底）
DEFAULT_OBJECT_FAMILY_PATHS = ()

#: webhook 载荷入审计/日志前要打码的字段名（脱敏键）。消费点在 C2 批次接线，
#: 本批只做声明位与落卡默认；建卡侧不得再写字面量，统一引用本常量。
DEFAULT_REDACT_KEYS = ("password", "hook_password", "webhook_password")

#: event_types.py 未登记、但归一化结果里合法出现的占位值（集中具名，
#: 避免散落魔法字符串；改 event_types 时只需同步这里）。
NON_EVENT_TYPE_VALUES = frozenset({"ping", "tag_push", "unknown"})

__all__ = [
    "DEFAULT_BODY_PATHS",
    "DEFAULT_CONTENT_KEY_PATHS",
    "DEFAULT_OBJECT_FAMILY_PATHS",
    "DEFAULT_REDACT_KEYS",
    "NON_EVENT_TYPE_VALUES",
]
