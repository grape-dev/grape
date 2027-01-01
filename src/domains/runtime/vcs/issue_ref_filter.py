import re

_FENCED_RE = re.compile(r"(?:```|~~~).*?(?:```|~~~)", re.DOTALL)
_INLINE_RE = re.compile(r"`+[^`\n]*`+")
_QUOTE_RE = re.compile(r"^\s*>.*$", re.MULTILINE)
_ISSUE_REF_RE = re.compile(r"#(\d+)")
_EXPLICIT_REF_RE = re.compile(r"(?:closes|related|关联)\s*#(\d+)", re.IGNORECASE)
# Issue #6585：合入门禁只认声明式关联。「参照/参见/见 #N」等引用性提及是背景引用，
# 不能据此把其他 Issue 的历史结论带进当前 PR 的门禁。
# Issue #7145：声明式关键字要有词边界并排除否定。`unfixed #5` / `prefixes #5` 的
# `fix` 前是字母；`does not fix #282` / `won't fix #5` 的否定词紧邻关键字，均非关联。
# 中文否定词（不/未/没/没有）紧邻关键字同样排除，否则「不修复 #5」「没有关闭 #5」
# 会被当作显式关联。
# 约定式提交前缀 `fix: #N` 的冒号是类型分隔符而非声明式关键字，裸 `fix` 后紧跟冒号
# （含中文全角冒号）不视为关联；`fixes #N` / `fix #N` 仍按声明式识别。
_DECLARATIVE_REF_RE = re.compile(
    r"(?<![A-Za-z])(?<!not\s)(?<!never\s)(?<!n't\s)"
    r"(?<!不)(?<!未)(?<!没)(?<!没有)"
    r"(?:fix(?!\s*[:：])(?:es|ed)?|close[sd]?|resolve[sd]?|related|关联|修复|关闭)"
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
    """从 PR 结构化字段解析关联 Issue 号（不读正文/标题）。

    结构化信号取并集，而非按来源短路：``issues``（平台原生 PR↔Issue 关联）、
    ``inner_issue_nums``（GitCode 关联编码）、PR 源分支名 ``issue-N``（结构化 head.ref，
    开发分支即闭环目标）。并集交给唯一性判定：任一来源指向不同 Issue 即歧义，不猜。

    标题与正文中的声明式关联、``/issues/N`` 由 ``extract_pr_issue_nums`` 叠加；
    裸 ``#N`` 只是引用文本，不能作为对账派发依据。
    """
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


def _append_unique(nums: list, candidates) -> None:
    for number in candidates:
        if number not in nums:
            nums.append(number)


def extract_pr_comment_issue_nums(comments) -> list:
    """从 PR 评论列表提取显式关联 Issue 号（声明式关键字 + ``/issues/N`` 链接）。

    平台评论项为含 ``body`` 的字典列表；裸 ``#N`` 背景提及不参与，代码块/引用块内的
    内容由上下文过滤剥离。
    """
    if not isinstance(comments, (list, tuple)):
        return []
    nums: list[int] = []
    for item in comments:
        if not isinstance(item, dict):
            continue
        _append_unique(nums, extract_explicit_issue_nums(str(item.get("body") or "")))
    return nums


def extract_pr_issue_nums(pr_detail: dict, comments=None) -> list:
    """PR ↔ Issue 关联全集：结构化信号、标题、描述显式关联与评论显式关联。

    结构化信号（``issues``/``inner_issue_nums``/源分支 ``issue-N``）、声明式关联与
    ``/issues/N`` 链接即使与 PR 自身同号也保留（PR/Issue 号段独立）；仅标题中的
    裸 ``#N`` 自引用按弱信号排除。描述/评论中的裸 ``#N`` 背景提及不参与。
    评论显式关联只由调用方通过 ``comments`` 参数传入，不从 ``pr_detail`` 隐式读取；
    待合入扫描不拉取评论，405 回退显式传入读取到的评论，两者共用本函数解析口径。
    """
    nums = extract_structured_pr_issue_nums(pr_detail)
    if not isinstance(pr_detail, dict):
        _append_unique(nums, extract_pr_comment_issue_nums(comments))
        return nums
    try:
        own = int(pr_detail.get("number") or 0)
    except (TypeError, ValueError):
        own = 0
    title = str(pr_detail.get("title") or "")
    _append_unique(nums, extract_explicit_issue_nums(title))
    _append_unique(nums, [
        number for number in extract_related_issue_nums(title)
        if number != own
    ])
    body = pr_detail.get("body") or pr_detail.get("description") or ""
    _append_unique(nums, extract_explicit_issue_nums(str(body)))
    _append_unique(nums, extract_pr_comment_issue_nums(comments))
    return nums


def unique_linked_issue(pr_detail: dict, comments=None) -> int | None:
    """唯一可确定的关联 Issue 号；零或多个候选 → None（歧义一律 fail-closed）。"""
    numbers = extract_pr_issue_nums(pr_detail, comments)
    return numbers[0] if len(numbers) == 1 else None


def _fallback_linked_issue(pr_detail: dict, comments=None,
                           source_issue=None) -> int | None:
    """405 回退专用：分级优先级解析唯一关联 Issue。

    优先级：显式合法 source_issue > 结构化硬证据 > 标题/正文/评论引用。
    source_issue 仅在正整数、不等于 PR 自身号、且属于结构化硬证据时才采信；
    否则忽略并按硬证据→文本回退，同级多候选判歧义（None）。
    仅供 _resolve_pull_linked_issue 使用，不改变 extract_pr_issue_nums /
    unique_linked_issue 的公共语义。
    """
    if not isinstance(pr_detail, dict):
        return None
    try:
        own = int(pr_detail.get("number") or 0)
    except (TypeError, ValueError):
        own = 0
    structured = [n for n in extract_structured_pr_issue_nums(pr_detail) if n != own]
    try:
        explicit = int(str(source_issue).strip().lstrip("#"))
    except (TypeError, ValueError):
        explicit = 0
    if explicit > 0 and explicit != own and explicit in structured:
        return explicit
    if len(structured) == 1:
        return structured[0]
    if len(structured) > 1:
        return None
    numbers = extract_pr_issue_nums(pr_detail, comments)
    return numbers[0] if len(numbers) == 1 else None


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


