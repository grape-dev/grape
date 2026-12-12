import re

# fenced code block：``` 开闭围栏（含 ~~~ 围栏），跨行
_FENCED_RE = re.compile(r"(?:```|~~~).*?(?:```|~~~)", re.DOTALL)
_INLINE_RE = re.compile(r"`+[^`\n]*`+")
_QUOTE_RE = re.compile(r"^\s*>.*$", re.MULTILINE)
_ISSUE_REF_RE = re.compile(r"#(\d+)")
_EXPLICIT_REF_RE = re.compile(r"(?:closes|related|关联)\s*#(\d+)", re.IGNORECASE)
# Issue #6585：合入门禁只认声明式关联。「参照/参见/见 #N」等引用性提及是背景引用，
# 不能据此把其他 Issue 的历史结论带进当前 PR 的门禁。
_DECLARATIVE_REF_RE = re.compile(
    r"(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?|related|关联|修复|关闭)"
    r"\s*(?:issues?\s*)?#(\d+)",
    re.IGNORECASE,
)


def strip_nonsemantic_context(text: str) -> str:
    if not text:
        return ""
    cleaned = _FENCED_RE.sub(" ", text)
    cleaned = _QUOTE_RE.sub(" ", cleaned)
    cleaned = _INLINE_RE.sub(" ", cleaned)
    return cleaned


def extract_related_issue_nums(text: str, strict: bool = False) -> list:
    cleaned = strip_nonsemantic_context(text or "")
    if not cleaned:
        return []
    pattern = _EXPLICIT_REF_RE if strict else _ISSUE_REF_RE
    nums = []
    for m in pattern.finditer(cleaned):
        n = int(m.group(1))
        if n != 0 and n not in nums:
            nums.append(n)
    return nums


def extract_declarative_issue_nums(text: str) -> list:
    """仅提取声明式关联 Issue 号（fixes/closes/修复/关联/关闭 #N）。

    引用性提及（参照 #N / 参见 #N / 见 #N）属背景引用，不进入关联集合。
    """
    cleaned = strip_nonsemantic_context(text or "")
    if not cleaned:
        return []
    nums = []
    for m in _DECLARATIVE_REF_RE.finditer(cleaned):
        n = int(m.group(1))
        if n != 0 and n not in nums:
            nums.append(n)
    return nums
