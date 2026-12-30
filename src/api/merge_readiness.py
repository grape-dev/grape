from __future__ import annotations

from src.kernel.sha_snapshot import evaluate_conflict, evaluate_non_ff

READY = "ready"
PENDING_REVIEW = "pending_review"
NOT_MERGEABLE = "not_mergeable"
UNKNOWN = "unknown"
MERGED = "merged"
CLOSED = "closed"
TERMINAL_VERDICTS = (MERGED, CLOSED)
BLOCKING_VERDICTS = (PENDING_REVIEW, NOT_MERGEABLE, MERGED, CLOSED)

_LABEL_READY = "可合入"
_LABEL_BLOCKED = "待评审/不可合入"
_LABEL_UNKNOWN = "无法判定"
_LABEL_MERGED = "已合并"
_LABEL_CLOSED = "已关闭"

_SUPPORTED_PROVIDER = "gitcode"
_MISSING_MERGEABLE_CODES = {"mergeable", "can_merge_check", "base_sha_mismatch",
                            "non_ff_base_snapshot"}


def _empty(warnings: list[str]) -> dict:
    return {"ready": False, "verdict": UNKNOWN, "label": _LABEL_UNKNOWN, "summary": "",
            "missing": [], "warnings": list(warnings), "fields": {}}


def _item(code: str, message: str, *, warning: bool = False) -> dict:
    return {"code": code, "message": message, "warning": warning}


def _bool_missing(code: str, value, value_false_message: str) -> dict:
    if value is None:
        return _item(code, f"{code} 字段缺失（无法确认合并条件）", warning=True)
    return _item(code, value_false_message)



def _nonempty(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _terminal_verdict(detail: dict) -> str:
    state = str(detail.get("state") or "").strip().lower()
    if (state == MERGED or detail.get("merged") is True
            or _nonempty(detail.get("merged_at"))
            or _nonempty(detail.get("merged_by"))):
        return MERGED
    if state == CLOSED:
        return CLOSED
    return ""


def _terminal_result(verdict: str, fields: dict) -> dict:
    if verdict == MERGED:
        ready, label, summary = True, _LABEL_MERGED, "已合并（PR 已合入）"
    else:
        ready, label, summary = False, _LABEL_CLOSED, "已关闭（PR 未合入）"
    return {"ready": ready, "verdict": verdict, "label": label,
            "summary": summary, "missing": [], "warnings": [],
            "fields": fields}


def evaluate_merge_readiness(detail, provider: str = _SUPPORTED_PROVIDER,
                             target_base_sha: str = "") -> dict:
    if not provider or str(provider).lower() != _SUPPORTED_PROVIDER:
        return _empty([f"provider={provider} 不在合并判定覆盖范围（仅 {_SUPPORTED_PROVIDER}）"])
    if not isinstance(detail, dict):
        return _empty(["PR 详情不可用，无法判定合并就绪度"])

    _state = detail.get("mergeable_state")
    _state = _state if isinstance(_state, dict) else {}
    _switch = _state.get("merge_request_switch")
    _switch = _switch if isinstance(_switch, dict) else {}

    _fields = {
        "mergeable": detail.get("mergeable"),
        "can_merge_check": detail.get("can_merge_check"),
        "approval_reviewers_required_passed": _state.get(
            "approval_reviewers_required_passed"),
        "approval_required_reviewers_count": _switch.get(
            "approval_required_reviewers_count"),
        "approval_reviewers": detail.get("approval_reviewers"),
    }

    _terminal = _terminal_verdict(detail)
    if _terminal:
        return _terminal_result(_terminal, _fields)

    _missing: list[dict] = []
    _warnings: list[str] = []

    if _fields["mergeable"] is not True:
        _missing.append(_bool_missing(
            "mergeable", _fields["mergeable"],
            "mergeable=false（PR 不可合并，存在冲突或未满足合并条件）"))
    if _fields["can_merge_check"] is not True:
        _missing.append(_bool_missing(
            "can_merge_check", _fields["can_merge_check"],
            "can_merge_check 未通过（合并前检查未完成）"))

    _count = _fields["approval_required_reviewers_count"]
    _count_int = None
    if _count is None:
        _missing.append(_item(
            "approval_required_reviewers_count",
            "approval_required_reviewers_count 字段缺失（无法确认仓库评审人要求）",
            warning=True))
    elif isinstance(_count, bool) or not isinstance(_count, int):
        _missing.append(_item(
            "approval_required_reviewers_count",
            f"approval_required_reviewers_count 取值非法：{_count!r}（应为整数）",
            warning=True))
    else:
        _count_int = _count

    if _count_int is not None and _count_int >= 1:
        _reviewers_passed = _fields["approval_reviewers_required_passed"]
        if _reviewers_passed is not True:
            _missing.append(_bool_missing(
                "approval_reviewers_required_passed", _reviewers_passed,
                "approval_reviewers_required_passed 未通过（必需评审人未满足）"))

        _reviewers = detail.get("approval_reviewers")
        if not isinstance(_reviewers, list):
            _missing.append(_item(
                "approval_reviewers",
                "approval_reviewers 字段缺失（无法确认已指定评审人）",
                warning=True))
        elif not _reviewers:
            _missing.append(_item(
                "reviewers_not_assigned",
                "approval_reviewers 为空（待指定评审人）"))

    for _it in _missing:
        if _it.get("warning"):
            _warnings.append(_it["message"])

    _fields["approval_reviewers"] = detail.get("approval_reviewers")

    _snapshot_base = str(target_base_sha or "").strip()
    _base_obj = detail.get("base") if isinstance(detail.get("base"), dict) else {}
    _live_base = str(_base_obj.get("sha") or detail.get("base_sha") or "").strip()
    _fields["target_base_sha"] = _snapshot_base
    _fields["live_base_sha"] = _live_base
    _conflict = evaluate_conflict(_snapshot_base, _live_base)
    _fields["base_sha_basis"] = _conflict["basis"]
    if _conflict["mismatch"]:
        _missing.append(_item(
            "base_sha_mismatch",
            f"目标 base sha 失配：派发快照 {_snapshot_base[:12]}，实时 tip "
            f"{_live_base[:12]}；请按新快照重派后再合入（Issue #5514）"))
    _head_obj = detail.get("head") if isinstance(detail.get("head"), dict) else {}
    _head_sha = str(_head_obj.get("sha") or detail.get("head_sha") or "").strip()
    _non_ff_flag = _state.get("non_ff_passed")
    if _snapshot_base and _head_sha and isinstance(_non_ff_flag, bool):
        _non_ff = evaluate_non_ff(
            _snapshot_base, _head_sha, lambda _b, _h, _flag=_non_ff_flag: _flag)
        _fields["non_ff"] = _non_ff
        if _non_ff["passed"] is False:
            _missing.append(_item(
                "non_ff_base_snapshot",
                f"非快进校验未通过：head {_head_sha[:12]} 不是派发快照 base "
                f"{_snapshot_base[:12]} 的后代；请按新快照重派（Issue #5514）"))

    if not _missing:
        return {
            "ready": True,
            "verdict": READY,
            "label": _LABEL_READY,
            "summary": "可合入（mergeable && can_merge_check && 评审人要求已满足）",
            "missing": [],
            "warnings": _warnings,
            "fields": _fields,
        }

    _verdict = NOT_MERGEABLE if any(
        _it["code"] in _MISSING_MERGEABLE_CODES for _it in _missing) else PENDING_REVIEW
    _messages = "；".join(_it["message"] for _it in _missing)
    return {
        "ready": False,
        "verdict": _verdict,
        "label": _LABEL_BLOCKED,
        "summary": f"{_LABEL_BLOCKED}：{_messages}",
        "missing": _missing,
        "warnings": _warnings,
        "fields": _fields,
    }
