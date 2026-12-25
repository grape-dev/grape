import re

_FENCED_RE = re.compile(r"(?:```|~~~).*?(?:```|~~~)", re.DOTALL)
_INLINE_RE = re.compile(r"`+[^`\n]*`+")
_QUOTE_RE = re.compile(r"^\s*>.*$", re.MULTILINE)
_ISSUE_REF_RE = re.compile(r"#(\d+)")
_EXPLICIT_REF_RE = re.compile(r"(?:closes|related|关联)\s*#(\d+)", re.IGNORECASE)
_DECLARATIVE_REF_RE = re.compile(
    r"(?<![A-Za-z])(?<!not\s)(?<!never\s)(?<!n't\s)"
    r"(?<!不)(?<!未)(?<!没)(?<!没有)"
    r"(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?|related|关联|修复|关闭)"
    r"\s*[:：]?\s*(?:for\s+)?(?:issues?\s*)?#(\d+)",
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


_REF_CANDIDATE_RE = re.compile(r"#([A-Za-z0-9]+)")


def extract_related_issue_refs(text: str) -> list:
    from src.kernel.issue_ident import native_issue_number, normalize_issue_ident

    cleaned = strip_nonsemantic_context(text or "")
    if not cleaned:
        return []
    refs: list = []
    for match in _REF_CANDIDATE_RE.finditer(cleaned):
        norm = normalize_issue_ident(match.group(1))
        if not norm or norm == "0":
            continue
        ref = native_issue_number(norm)
        if ref not in refs:
            refs.append(ref)
    return refs


def extract_declarative_issue_nums(text: str) -> list:
    cleaned = strip_nonsemantic_context(text or "")
    if not cleaned:
        return []
    nums = []
    for m in _DECLARATIVE_REF_RE.finditer(cleaned):
        n = int(m.group(1))
        if n != 0 and n not in nums:
            nums.append(n)
    return nums


def extract_e2e_issue_nums(items) -> list:
    nums: list[int] = []
    _keys = ("number", "issue_num", "iid", "issue_link", "web_url", "url")
    for item in items or []:
        raws = [item.get(k) for k in _keys] if isinstance(item, dict) else [item]
        number = 0
        for raw in raws:
            if raw is None or raw == "":
                continue
            if isinstance(raw, int):
                number = raw
                break
            match = re.search(r"(\d+)\s*$", str(raw).strip())
            if match:
                number = int(match.group(1))
                break
        if number > 0 and number not in nums:
            nums.append(number)
    return nums


_ISSUE_URL_RE = re.compile(r"/issues/(\d+)")

_BRANCH_ISSUE_RE = re.compile(r"issue[-_](\d+)", re.IGNORECASE)


def extract_explicit_issue_nums(text: str) -> list:
    cleaned = strip_nonsemantic_context(text or "")
    if not cleaned:
        return []
    nums: list[int] = extract_declarative_issue_nums(cleaned)
    for m in _ISSUE_URL_RE.finditer(cleaned):
        n = int(m.group(1))
        if n != 0 and n not in nums:
            nums.append(n)
    return nums


def parse_inner_issue_nums(inner) -> list:
    numbers: list[int] = []
    if isinstance(inner, (list, tuple)):
        for item in inner:
            raw = item.get("number", item.get("iid")) if isinstance(item, dict) else item
            try:
                number = int(str(raw).strip().lstrip("#").rsplit("#", 1)[-1])
            except (TypeError, ValueError):
                number = 0
            if number > 0 and number not in numbers:
                numbers.append(number)
    elif isinstance(inner, str):
        for match in re.finditer(r"#(\d+)", inner):
            number = int(match.group(1))
            if number > 0 and number not in numbers:
                numbers.append(number)
    return numbers


def extract_structured_pr_issue_nums(pr_detail: dict) -> list:
    numbers = []
    if isinstance(pr_detail, dict):
        linked = pr_detail.get("issues")
        if isinstance(linked, list):
            for item in linked:
                number = item.get("number") if isinstance(item, dict) else None
                try:
                    number = int(number)
                except (TypeError, ValueError):
                    number = 0
                if number > 0:
                    numbers.append(number)
        inner = pr_detail.get("inner_issue_nums")
        numbers.extend(parse_inner_issue_nums(inner))
        branch = pr_detail.get("source_branch") or ""
        if not branch and isinstance(pr_detail.get("head"), dict):
            branch = (pr_detail.get("head") or {}).get("ref") or ""
        match = _BRANCH_ISSUE_RE.search(str(branch))
        if match and int(match.group(1)) > 0:
            numbers.append(int(match.group(1)))
    return list(dict.fromkeys(numbers))


def parse_inner_issue_refs(inner) -> list:
    from src.kernel.issue_ident import native_issue_number, normalize_issue_ident

    refs: list = []
    if isinstance(inner, (list, tuple)):
        for item in inner:
            raw = item.get("number", item.get("iid")) if isinstance(item, dict) else item
            norm = normalize_issue_ident(raw)
            if not norm or norm == "0":
                continue
            ref = native_issue_number(norm)
            if ref not in refs:
                refs.append(ref)
    elif isinstance(inner, str):
        refs.extend(extract_related_issue_refs(inner))
    return refs


def extract_structured_pr_issue_refs(pr_detail: dict) -> list:
    from src.kernel.issue_ident import native_issue_number, normalize_issue_ident

    refs: list = []
    if not isinstance(pr_detail, dict):
        return refs
    linked = pr_detail.get("issues")
    if isinstance(linked, list):
        for item in linked:
            raw = item.get("number") if isinstance(item, dict) else None
            norm = normalize_issue_ident(raw)
            if not norm or norm == "0":
                continue
            ref = native_issue_number(norm)
            if ref not in refs:
                refs.append(ref)
    for ref in parse_inner_issue_refs(pr_detail.get("inner_issue_nums")):
        if ref not in refs:
            refs.append(ref)
    branch = pr_detail.get("source_branch") or ""
    if not branch and isinstance(pr_detail.get("head"), dict):
        branch = (pr_detail.get("head") or {}).get("ref") or ""
    match = _BRANCH_ISSUE_RE.search(str(branch))
    if match:
        ref = native_issue_number(match.group(1))
        if ref not in refs:
            refs.append(ref)
    return refs


def extract_pr_issue_nums(pr_detail: dict) -> list:
    structured = extract_structured_pr_issue_nums(pr_detail)
    nums = list(structured)
    if not isinstance(pr_detail, dict):
        return nums
    for number in extract_related_issue_nums(str(pr_detail.get("title") or "")):
        if number not in nums:
            nums.append(number)
    try:
        own = int(pr_detail.get("number") or 0)
    except (TypeError, ValueError):
        own = 0
    return [number for number in nums if number != own or number in structured]


def unique_linked_issue(pr_detail: dict) -> int | None:
    numbers = extract_pr_issue_nums(pr_detail)
    return numbers[0] if len(numbers) == 1 else None
