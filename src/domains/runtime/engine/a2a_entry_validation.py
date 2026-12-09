"""A2A handoff 入口必填字段校验（Issue #6003）。

背景：dispatch 阶段失败后事件置 failed 但无补偿，交办静默丢失。本模块只做
**建事件之前**的 payload 必填字段校验，把缺字段错误同步、按字段定位返回给
调用方，避免「事件创建成功、异步派发才失败」的半成品终态污染 pipeline。

字段语义（单一校验点）：
- ``agent``：body 顶层目标角色；
- ``repository`` / ``issue_number``：存在性复核（格式校验仍由端点执行）；
- ``account``：payload.account 或已解析出的触发人账号（Issue #1668 解析后复核）；
- ``context``：字符串/对象/数组均可（复用 ``kernel.a2a_context._ctx_text`` 归一）。

端点分两阶段调用同一 helper：建事件前先复核 agent/repository/issue_number/context，
account 解析完成后再复核 account；两阶段共用 ``missing_required_fields`` 信封。

返回结构统一为 ``{"field": <字段名>, "reason": <可读原因>}`` 列表，端点据此
组装 400 响应；空列表表示通过。
"""
from __future__ import annotations

from typing import Any

from src.kernel.a2a_context import _ctx_text

REQUIRED_AGENT = "agent"
REQUIRED_REPOSITORY = "repository"
REQUIRED_ACCOUNT = "account"
REQUIRED_ISSUE_NUMBER = "issue_number"
REQUIRED_CONTEXT = "context"

REQUIRED_A2A_FIELDS = (
    REQUIRED_AGENT,
    REQUIRED_REPOSITORY,
    REQUIRED_ACCOUNT,
    REQUIRED_ISSUE_NUMBER,
    REQUIRED_CONTEXT,
)

# A13 观测接入（架构守护终审 2026-12-08）：入口校验缺字段计数。
# 注册失败降级 None 不阻断校验路径；重导入经 registry 锚点复用同一实例（模式对齐
# a2a_sha_authority.py / stale_uid.py 的 _obs_counter，避免 DuplicateTimeseries）。
_A2A_ENTRY_VALIDATION_ANCHOR = "_grape_runtime_a2a_entry_validation_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception:  # noqa: BLE001
        pass
    return _counter


_a2a_entry_validation_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _a2a_entry_validation_total = _obs_counter(
        _A2A_ENTRY_VALIDATION_ANCHOR,
        "grape_runtime_a2a_entry_validation_total",
        "a2a entry validation missing required fields by field (issue #6003)",
        ["field"])
except Exception as _e:  # noqa: BLE001
    _a2a_entry_validation_total = None
    from src.kernel.config import log as _cfg_log
    _cfg_log.warning(f"a2a entry validation counter unavailable: "
                     f"{type(_e).__name__}: {_e}")


def _metrics_validation_inc(field: str) -> None:
    """埋点失败不改变校验判定（Metrics 不可用 = 降级观测）。"""
    if _a2a_entry_validation_total is not None:
        try:
            _a2a_entry_validation_total.labels(field=field).inc()
        except Exception:  # noqa: BLE001
            pass


def _missing(field: str, reason: str) -> dict:
    _metrics_validation_inc(field)
    return {"field": field, "reason": reason}


def missing_required_fields(agent: str = "", payload: dict | None = None,
                            account: str = "",
                            account_declared: bool | None = None,
                            fields: tuple[str, ...] | None = None) -> list[dict]:
    """返回 payload 缺失的必填字段（字段定位 + 原因），按固定顺序追加。

    ``account`` 是端点解析后的最终账号（payload.account → 认证调用方 → Issue
    creator）；传空串表示该链未解析出账号。``payload`` 非 dict 时按空 dict 处理。
    ``fields`` 限定本次校验的子集（端点分两阶段调用：先身份字段、再 account/context）。
    """
    body = payload if isinstance(payload, dict) else {}
    wanted = set(fields) if fields is not None else set(REQUIRED_A2A_FIELDS)
    missing: list[dict] = []
    if REQUIRED_AGENT in wanted and not str(agent or "").strip():
        missing.append(_missing(REQUIRED_AGENT,
                                "缺失 agent：需指定目标角色（如 issue/coding/qa）"))
    if REQUIRED_REPOSITORY in wanted and not str(body.get("repository") or "").strip():
        missing.append(_missing(REQUIRED_REPOSITORY,
                                "缺失 repository：需为完整 'owner/repo' 格式"))
    # account 兼容既有 #1668/#1819 语义：payload 显式提供 account 键（含空串/非法值）
    # 时保留原「解析链 + ACCOUNT_MISSING 告警」行为；只有**完全未声明** account 且
    # 解析链也没得到账号时才按缺字段拒绝，避免历史合法 payload 被一刀切拦死。
    _declared = (("account" in body) if account_declared is None else bool(account_declared))
    if REQUIRED_ACCOUNT in wanted and not _declared and not str(account or "").strip():
        missing.append(_missing(REQUIRED_ACCOUNT,
                                "缺失 account：请提供 payload.account 或可解析的调用方账号"))
    if REQUIRED_ISSUE_NUMBER in wanted and not str(body.get("issue_number") or "").strip():
        missing.append(_missing(REQUIRED_ISSUE_NUMBER,
                                "缺失 issue_number：所有 A2A 事件必须关联一个 Issue"))
    if REQUIRED_CONTEXT in wanted and not _ctx_text(body.get("context")):
        missing.append(_missing(REQUIRED_CONTEXT,
                                "缺失 context：需携带交办上下文（字符串或对象/数组）"))
    return missing


def field_error_message(missing: list[dict]) -> str:
    """把字段级缺失列表渲染成可读错误文案。"""
    if not missing:
        return ""
    details = "; ".join(f"{m.get('field')}: {m.get('reason')}" for m in missing)
    fields = ", ".join(str(m.get("field")) for m in missing)
    return f"missing required A2A field(s) [{fields}]: {details}"
