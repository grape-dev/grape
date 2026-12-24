"""派发时刻刷新 A2A 对象的 head 与最新结论（Issue #3964）。

队列里的 a2a_event 在入队时冻结了 context；真正派发时 PR head 可能已前进、
审查结论可能已更新。此时把冻结的旧摘要直接下发，下游会按旧 head 重复实现。

本模块在 ``run_a2a_dispatch`` 真正交付前按 PR 重新读取实时 head 与最近一次
审查结论，重写 context，并显式标注这是一次重复派发（上一轮 seq / head /
派发时点）。读取失败时保留可用快照，但写 ``stale=true`` 与快照时间，不静默
沿用旧值。首次派发（没有同 Issue+Agent 的历史 a2a_event）原样返回，行为不变。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from src.kernel.a2a_redispatch_fields import (
    DISPATCHED_AT_FIELD,
    PREVIOUS_EVENT_SEQ_FIELD,
    PREVIOUS_HEAD_SHA_FIELD,
    REDISPATCH_FIELD,
    REFRESH_HEAD_SHA_FIELD,
    REQUEST_CONTEXT_FIELD,
    SNAPSHOT_AT_FIELD,
    STALE_FIELD,
)

# context 里出现的提交号（短 sha 允许 7 位）用于校验 sha 形态。
_SHA_TOKEN_RE = re.compile(r"\b[0-9a-f]{7,64}\b", re.IGNORECASE)
_HEAD_FIELDS = ("delivery_sha", "_review_head_sha", "review_head_sha",
                "reviewed_head_sha", "_reviewed_head_sha",
                "head_sha", "_head_sha", REFRESH_HEAD_SHA_FIELD)


@dataclass(frozen=True)
class PreviousDispatch:
    seq: int = 0
    head_sha: str = ""
    lookup_error: str = ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_payload(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        from src.kernel.config import log
        log.warning(f"A2A #3964: malformed previous dispatch payload: {exc}")
        return {}
    if not isinstance(parsed, dict):
        from src.kernel.config import log
        log.warning("A2A #3964: previous dispatch payload is not a JSON object")
        return {}
    return parsed


def _valid_sha(value) -> str:
    text = str(value or "").strip().lower()
    return text if len(text) >= 7 and _SHA_TOKEN_RE.fullmatch(text) else ""


def _payload_head_sha(payload: dict) -> str:
    for key in _HEAD_FIELDS:
        sha = _valid_sha(payload.get(key))
        if sha:
            return sha
    return ""


def _issue_ref(payload: dict, evt: dict) -> str:
    issue = str(payload.get("issue_number") or "").strip().lstrip("#")
    if issue.isdigit():
        return f"#{issue}"
    evt_issue = str((evt or {}).get("issue_id") or "").strip()
    if evt_issue:
        return evt_issue
    pr = str(payload.get("pr_number") or "").strip().lstrip("#")
    return f"#pr_{pr}" if pr.isdigit() and pr != "0" else ""


def _default_rows_reader(repo_key: str, issue_ref: str, agent_name: str,
                         before_seq: int):
    from src.domains.runtime import public as _runtime_public
    return _runtime_public.a2a_previous_event_row(
        repo_key, issue_ref, agent_name, before_seq)


def _previous_from_row(row) -> PreviousDispatch:
    if not row:
        return PreviousDispatch()
    seq = int(row[0] or 0)
    payload = _load_payload(row[1] if len(row) > 1 else None)
    return PreviousDispatch(seq=seq, head_sha=_payload_head_sha(payload))


def find_previous_dispatch(repo_key: str, issue_ref: str, agent_name: str,
                           exclude_seq=0, rows_reader=None) -> PreviousDispatch:
    """同 Issue + 同 Agent 严格早于当前 seq 的最近一条 a2a_event。

    返回空 ``PreviousDispatch(seq=0)`` 表示首次派发。
    """
    if not repo_key or not issue_ref:
        return PreviousDispatch()
    try:
        current = int(exclude_seq or 0)
    except (TypeError, ValueError):
        current = 0
    if current <= 0:
        return PreviousDispatch()
    reader = rows_reader or _default_rows_reader
    try:
        row = reader(repo_key, issue_ref, agent_name, current)
    except Exception as exc:  # noqa: BLE001
        from src.kernel.config import log
        log.warning(f"A2A #3964: previous dispatch lookup failed "
                    f"repo={repo_key} issue={issue_ref} agent={agent_name}: {exc}")
        return PreviousDispatch(lookup_error=f"{type(exc).__name__}: {exc}")
    previous = _previous_from_row(row)
    if previous.seq <= 0 or previous.seq >= current:
        return PreviousDispatch()
    return previous


def _conclusion_lines(pr_number: str, live_head: str, verdict: dict) -> list:
    conclusion = str((verdict or {}).get("conclusion") or "").strip()
    if not conclusion:
        return [f"PR #{pr_number} 暂无审查结论，请以实时 PR 状态为准。"]
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        build_fresh_coding_context)
    return [build_fresh_coding_context(verdict, live_head)]


def build_refresh_fields(pr_number: str, original_context: str,
                         previous: PreviousDispatch, *,
                         live_head: str = "", live_error: str = "",
                         conclusion_error: str = "", verdict: dict | None = None,
                         now: str = "", snapshot_time: str = "",
                         previous_error: str = "") -> dict:
    """构造刷新字段；首次派发不由本函数处理（调用方已短路）。"""
    dispatched_at = now or _now_iso()
    snapshot_at = str(snapshot_time or dispatched_at)
    redispatch = {
        PREVIOUS_EVENT_SEQ_FIELD: int(previous.seq or 0),
        PREVIOUS_HEAD_SHA_FIELD: str(previous.head_sha or ""),
        DISPATCHED_AT_FIELD: dispatched_at,
        REQUEST_CONTEXT_FIELD: str(original_context or ""),
    }
    live = _valid_sha(live_head)
    if previous_error:
        subject = "读取历史派发记录失败"
        failure = previous_error
    elif not pr_number:
        subject = "缺少 PR 编号，无法刷新实时 head 与最新审查结论"
        failure = live_error or "no_pr_number"
    elif not live:
        subject = "读取实时 head 失败"
        failure = live_error
    elif conclusion_error:
        subject = "读取最新审查结论失败"
        failure = conclusion_error
    else:
        subject = ""
        failure = ""
    if subject:
        pr_label = f"PR #{pr_number} " if pr_number else ""
        banner = (
            f"[stale] {pr_label}派发时{subject}"
            f"（{failure or 'unknown'}），以下为保留的派发前上下文"
            f"（快照时间 {snapshot_at}），派发前请重新核对 PR head。")
        context = f"{banner}\n{original_context}".strip()
        return {
            REDISPATCH_FIELD: redispatch,
            "context": context,
            STALE_FIELD: True,
            SNAPSHOT_AT_FIELD: snapshot_at,
            REFRESH_HEAD_SHA_FIELD: "",
        }
    marker = (
        f"重复派发：上一轮派发 seq={int(previous.seq or 0)}"
        f"（派发时刻 {dispatched_at}），以下为本次派发刷新后的上下文。")
    lines = [
        marker,
        f"PR #{pr_number} 派发时刷新上下文（{dispatched_at}）："
        f"实时 head_sha={live}。",
    ]
    lines.extend(_conclusion_lines(pr_number, live, verdict or {}))
    return {
        REDISPATCH_FIELD: redispatch,
        "context": "\n".join(lines),
        STALE_FIELD: False,
        SNAPSHOT_AT_FIELD: dispatched_at,
        REFRESH_HEAD_SHA_FIELD: live,
    }


def _resolve_live_context(repo_key: str, pr_number: str, issue_ref: str,
                          *, live_head: str = "", head_reader=None,
                          verdict_reader=None) -> tuple[str, str, dict, str]:
    live = _valid_sha(live_head)
    live_error = ""
    if not live:
        reader = head_reader
        if reader is None:
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                resolve_live_pr_head)
            reader = resolve_live_pr_head
        try:
            live, live_error = reader(repo_key, pr_number)
            live = _valid_sha(live)
        except Exception as exc:  # noqa: BLE001 - 读取失败走 stale 降级
            live, live_error = "", f"{type(exc).__name__}: {exc}"
        if not live and not live_error:
            live_error = "empty_head"
    verdict = {}
    verdict_error = ""
    if not live_error:
        reader = verdict_reader
        if reader is None:
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                read_latest_qa_verdict)
            reader = read_latest_qa_verdict
        try:
            result = reader(
                repo_key, pr_number, issue_number=issue_ref.lstrip("#"))
        except Exception as exc:  # noqa: BLE001 - 读取失败交给 stale 降级
            result = ({}, f"{type(exc).__name__}: {exc}")
        if isinstance(result, tuple) and len(result) == 2:
            raw_verdict, raw_error = result
            verdict = raw_verdict if isinstance(raw_verdict, dict) else {}
            verdict_error = str(raw_error or "")
        elif isinstance(result, dict):
            verdict = result
        else:
            verdict_error = "invalid verdict reader result"
        if verdict_error:
            from src.kernel.config import log
            log.warning(
                f"A2A #3964: latest conclusion read failed pr=#{pr_number}: "
                f"{verdict_error}")
    return live, live_error, verdict, verdict_error


def _write_refresh_fields(seq: int, evt: dict, payload: dict,
                          fields: dict) -> None:
    payload.update(fields)
    if isinstance(evt, dict):
        evt_payload = evt.get("payload")
        if isinstance(evt_payload, dict):
            evt_payload.update(fields)
        evt["_a2a_context"] = fields["context"]
    if int(seq or 0) > 0:
        try:
            from src.domains.runtime.event_store import merge_event_payload
            merge_event_payload(int(seq), fields)
        except Exception:  # noqa: BLE001 - 回显落库失败不阻断派发
            from src.kernel.config import log
            log.warning(f"A2A dispatch refresh: merge payload failed seq={seq}")


def apply_a2a_dispatch_refresh(repo_key: str, seq: int, agent_name: str,
                               evt: dict, payload: dict, *,
                               live_head: str = "", rows_reader=None,
                               head_reader=None, verdict_reader=None) -> dict:
    """在派发前刷新 payload 的 head/结论并写入 redispatch 标记。

    仅对「同 Issue + 同 Agent 已有更早 a2a_event」的重复派发生效；首次派发原样
    返回。``live_head`` 由调用方传入时复用上游已解析的交付 sha，避免重复外呼。
    无 PR 编号的重复派发不刷新 head/结论，仍写标记并降级为 stale。返回写回的
    字段，无改动返回 ``{}``；任何读取/写库失败都降级为 stale 标注。
    """
    if not isinstance(payload, dict):
        return {}
    from src.kernel.pr_scope import normalize_pr_number
    pr_number = normalize_pr_number(payload.get("pr_number"))
    issue_ref = _issue_ref(payload, evt)
    previous = find_previous_dispatch(
        repo_key, issue_ref, agent_name, exclude_seq=seq,
        rows_reader=rows_reader)
    if not previous.seq and not previous.lookup_error:
        return {}
    existing = payload.get(REDISPATCH_FIELD)
    if isinstance(existing, dict) and REQUEST_CONTEXT_FIELD in existing:
        original_context = str(existing.get(REQUEST_CONTEXT_FIELD) or "")
    else:
        original_context = str(payload.get("context") or "")
    snapshot_time = str(
        payload.get("context_generated_at")
        or payload.get("context_sha_generated_at") or "")
    if previous.lookup_error:
        fields = build_refresh_fields(
            pr_number, original_context, previous,
            previous_error=previous.lookup_error, snapshot_time=snapshot_time)
        _write_refresh_fields(seq, evt, payload, fields)
        return fields
    if pr_number:
        live, live_error, verdict, conclusion_error = _resolve_live_context(
            repo_key, pr_number, issue_ref, live_head=live_head,
            head_reader=head_reader, verdict_reader=verdict_reader)
    else:
        live, live_error, verdict, conclusion_error = "", "", {}, ""
    fields = build_refresh_fields(
        pr_number, original_context, previous,
        live_head=live, live_error=live_error,
        conclusion_error=conclusion_error, verdict=verdict,
        snapshot_time=snapshot_time)
    _write_refresh_fields(seq, evt, payload, fields)
    return fields
