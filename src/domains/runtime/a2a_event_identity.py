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
    data = payload if isinstance(payload, dict) else {}
    target = _text(data.get("target_agent") or agent_type)
    source = _text(data.get("source_agent"))
    return source, target
