from __future__ import annotations

import re

from src.kernel.failure_terms import FAILURE_WORDS_EN, FAILURE_WORDS_ZH

_RETURN_RE = re.compile(
    r"needs?[\s_-]*changes?|review[\s_-]*reject|需修改|需要修改|必修改|整改|"
    r"打回|退回|返工|required",
    re.IGNORECASE)

_FORMAT_RE = re.compile(
    r"prettier|print[\s_-]?width|行宽|eslint|stylelint|format|格式|缩进|indent|"
    r"分号|semicolon|引号|quote|行尾|trailing[\s_-]?comma|换行|line[\s_-]?break|"
    r"lint|pre[\s_-]?commit|排版|空白",
    re.IGNORECASE)

_FUNCTIONAL_RE = re.compile(
    r"\b(?:" + FAILURE_WORDS_EN + r"|security|performance|assert(?:ion)?s?|tests?)\b|"
    + FAILURE_WORDS_ZH +
    r"|功能|行为|逻辑|数据|接口|api|不通过|未通过|未能|失效|安全|性能",
    re.IGNORECASE)

_FUNCTION_PASSED_RE = re.compile(
    r"(?:功能|行为|逻辑|断言|测试用例|测试|用例|functionality|behavior|logic|"
    r"assertions?|tests?|test\s+cases?)"
    r"(?P<gap>[^。;；\n]{0,16}?)"
    r"(?:全过|全部通过|均通过|通过|passed|pass|all\s+green)",
    re.IGNORECASE)
_PASSED_NEGATION_RE = re.compile(r"[未不没无]|not\b", re.IGNORECASE)


def _strip_passed_statements(segment: str) -> str:
    def _replace(match: re.Match) -> str:
        if _PASSED_NEGATION_RE.search(match.group("gap") or ""):
            return match.group(0)
        return ""

    return _FUNCTION_PASSED_RE.sub(_replace, segment)

_SENTENCE_SPLIT_RE = re.compile(r"[。;；\n]+")
_LIST_SPLIT_RE = re.compile(r"(?:^|\s)[-*•]\s+|(?:^|\s)\d+[.)、]\s+")


def _segments(text: str) -> list[str]:
    out: list[str] = []
    for sentence in _SENTENCE_SPLIT_RE.split(text or ""):
        for item in _LIST_SPLIT_RE.split(sentence):
            item = item.strip()
            if item:
                out.append(item)
    return out


def is_format_only_review(text) -> bool:
    body = str(text or "").strip()
    if not body or not _RETURN_RE.search(body):
        return False
    format_seen = False
    for segment in _segments(body):
        normalized = _strip_passed_statements(segment)
        has_format = bool(_FORMAT_RE.search(normalized))
        has_functional = bool(_FUNCTIONAL_RE.search(normalized))
        if has_format:
            format_seen = True
        if has_functional and not has_format:
            return False
        if has_functional and has_format:
            return False
    return format_seen


def _collect_text(value, depth: int = 0) -> list[str]:
    if depth > 4 or value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            if (str(key).lower() in ("payload", "evt", "event", "meta")
                    or isinstance(item, (str, dict, list, tuple))):
                out.extend(_collect_text(item, depth + 1))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_collect_text(item, depth + 1))
        return out
    return []


def review_text_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    for key in ("context", "carried_context", "summary", "title", "body",
                "result", "conclusion", "message", "review", "review_comments",
                "findings", "comments"):
        if key in payload:
            parts.extend(_collect_text(payload.get(key)))
    if not parts:
        parts = _collect_text(payload)
    seen: set[str] = set()
    kept: list[str] = []
    for part in parts:
        if part and part not in seen:
            seen.add(part)
            kept.append(part)
    return "\n".join(kept)[:20000]


def format_only_review_return(payload, target_agent: str = "coding") -> bool:
    if str(target_agent or "").strip().lower() != "coding":
        return False
    return is_format_only_review(review_text_from_payload(payload))
