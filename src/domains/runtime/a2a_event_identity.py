"""Issue #6563：a2a_event 的身份契约——``source_agent`` 标识移交来源，``target_agent`` 标识交办目标。

防重复交办等消费方据 ``payload.target_agent`` 判「是否已交办到某阶段」，
据 ``payload.source_agent`` 追溯移交来源。写入侧统一补写身份键，
读取侧对缺字段的事件按 ``agent_type`` 兜底目标，来源不可判定时返回空串。
"""
from __future__ import annotations


def _text(value) -> str:
    return str(value or "").strip().lower()


def _positive_int(value) -> int:
    try:
        num = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def resolve_source_agent(repo_key: str, source_seq: int = 0) -> str:
    """按源事件 seq 取移交来源 agent（无源事件/读取失败返回空串）。"""
    seq = _positive_int(source_seq)
    if not seq or not repo_key:
        return ""
    try:
        from src.domains.runtime.event_store import find_event_by_seq
        row = find_event_by_seq(repo_key, seq) or {}
    except Exception:
        return ""
    return _text(row.get("agent_type"))


def annotate_a2a_identity(payload, target_agent, *, repo_key: str = "",
                          source_agent: str = "", source_seq: int = 0) -> dict:
    """返回补齐 ``source_agent``/``target_agent`` 的 payload 副本。

    来源优先级：显式入参 > payload.source_agent > 源事件（source_seq/ref_seq）的
    agent_type > 空串。目标恒等于本次派发的目标 agent（即 ``agent_type``）。
    """
    data = dict(payload) if isinstance(payload, dict) else {}
    target = _text(target_agent or data.get("target_agent"))
    source = _text(source_agent or data.get("source_agent"))
    if not source:
        source = resolve_source_agent(
            repo_key,
            _positive_int(source_seq or data.get("source_seq")
                          or data.get("ref_seq")))
    data["source_agent"] = source
    data["target_agent"] = target
    return data


def read_a2a_identity(payload, agent_type) -> tuple[str, str]:
    """读取侧口径：返回 ``(source_agent, target_agent)``。

    历史事件缺字段时以 ``agent_type`` 作为交办目标（写入侧恒维护
    target_agent==agent_type），来源不可判定时返回空串而非报错。
    """
    data = payload if isinstance(payload, dict) else {}
    target = _text(data.get("target_agent") or agent_type)
    source = _text(data.get("source_agent"))
    return source, target
