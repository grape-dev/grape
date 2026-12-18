"""复审格式类退回判定（Issue #6466）。

复审轮 ``needs_changes`` 中若只剩格式类 Required（prettier/printWidth/缩进等），
链路不应被 needs-human 终态折叠，也不必让整条流水线停在人工闸门：本模块给出
同一份「仅格式类」判定，供 A2A 终态守卫放行 coding 退回、供 QA 门禁把结论
降级为 Consider。

判定保守：同时命中复审退回语义与格式词，且不含功能性失败项才算仅格式类；
任一功能/断言/测试失败项存在即返回 False，维持原有拦截。
"""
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

# 「功能/断言/测试全过」是格式项旁边的对照陈述，不是失败项；判定前先剔除。
# gap 捕获功能词与通过词之间的连接文字，命中否定式（未/不/没有/未能/无法/not）
# 时保留原句，交给 _FUNCTIONAL_RE 判为失败。
_FUNCTION_PASSED_RE = re.compile(
    r"(?:功能|行为|逻辑|断言|测试用例|测试|用例|functionality|behavior|logic|"
    r"assertions?|tests?|test\s+cases?)"
    r"(?P<gap>[^。;；\n]{0,16}?)"
    r"(?:全过|全部通过|均通过|通过|passed|pass|all\s+green)",
    re.IGNORECASE)
_PASSED_NEGATION_RE = re.compile(r"[未不没无]|not\b", re.IGNORECASE)


def _strip_passed_statements(segment: str) -> str:
    """剔除「功能/断言/测试全过」对照陈述，否定式通过保持原样。"""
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
    """复审文本是否只剩格式类修改项。

    ``True`` 需同时满足：存在复审退回语义、至少一个格式项、且没有任何功能性
    失败项。空文本、纯通过结论、格式词出现在「已修复」上下文（无退回语义）均
    返回 ``False``。
    """
    body = str(text or "").strip()
    if not body or not _RETURN_RE.search(body):
        return False
    format_seen = False
    # 列表项可能不带 required 字样（如「1) prettier」），退回语义已在正文出现，
    # 每个分句都按内容参与格式/功能判定。
    for segment in _segments(body):
        normalized = _strip_passed_statements(segment)
        has_format = bool(_FORMAT_RE.search(normalized))
        has_functional = bool(_FUNCTIONAL_RE.search(normalized))
        if has_format:
            format_seen = True
        if has_functional and not has_format:
            return False
        if has_functional and has_format:
            # 同一项同时含格式与功能失败：不能按格式降级。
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
    """从 A2A 载荷中提取复审文本（context/carried_context/评论正文等）。"""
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
    # 去重保序，限制总量，避免把整段会话流水带进正则。
    seen: set[str] = set()
    kept: list[str] = []
    for part in parts:
        if part and part not in seen:
            seen.add(part)
            kept.append(part)
    return "\n".join(kept)[:20000]


def format_only_review_return(payload, target_agent: str = "coding") -> bool:
    """A2A 载荷是否为「仅格式类的复审退回」。"""
    if str(target_agent or "").strip().lower() != "coding":
        return False
    return is_format_only_review(review_text_from_payload(payload))