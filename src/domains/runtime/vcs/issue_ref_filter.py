import re

# fenced code block：``` 开闭围栏（含 ~~~ 围栏），跨行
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
    """关联编号全集：纯数字 → ``int``，平台大写 ident（gitee ``#IL2G9R``）→ ``str``。

    与 ``extract_related_issue_nums`` 共用围栏/引用过滤（代码块内编号不算）；
    ident 的字符域与长度判据统一走内核 ``issue_ident.normalize_issue_ident``，
    本模块不复制第二套正则。返回保序去重，``0`` 占位号不计入。
    """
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


def extract_e2e_issue_nums(items) -> list:
    """从平台 PR 响应 ``e2e_issues`` 提取 Issue 号。

    上游形态不固定：``number``/``issue_num``（如 ``issue4951``）承载编号，
    ``issue_link``/``web_url`` 只提供 URL。``issue_id`` 是平台内部主键，不能当编号。
    """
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
    """事件路由的关联 Issue 号：声明式关键字与 ``/issues/N`` 链接。

    裸 ``#N`` 只是文本引用，PR 与 Issue 同号时无法判定归属；``/pulls/N`` 与
    ``/merge_requests/N`` 属 PR 编号空间，一律不计入 Issue 关联。
    """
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
    """解析 ``inner_issue_nums`` 字段为 Issue 号列表（CS1-14 跨模块共享）。

    支持三种形态：
    - ``list[dict]``：每项取 ``number`` / ``iid``；
    - ``list[int]``：纯整数列表；
    - ``str``：含 ``#N`` 的文本。

    返回去重后的 ``list[int]``（保持首次出现顺序）。
    """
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

    正文里的 `#N` 只是引用文本：会混入被巡检关闭的旧 PR 号与同号 PR/Issue，不能作为
    对账派发依据。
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


def parse_inner_issue_refs(inner) -> list:
    """``inner_issue_nums`` 的 ``int | str`` 形态（纯数字号 + 平台 ident）。

    与 ``parse_inner_issue_nums`` 同源：``list[dict]`` 取 ``number``/``iid``，
    ``list[int]`` 直接归一，``str`` 走 ``extract_related_issue_refs``。数字平台
    结果与旧函数一致；gitee 编码串里的 ``#IL2G9R`` 保留为 str。
    """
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
    """PR 结构化字段的关联编号（``int | str``），不读标题/正文。

    信号口径与 ``extract_structured_pr_issue_nums`` 一致：``issues``、
    ``inner_issue_nums``、源分支 ``issue-N`` 取并集；gitee 的
    ``issues[*].number`` 是字符串 ident 时保留原生形态，不强行 int 化。
    """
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
    """PR ↔ Issue 关联全集：结构化信号并集 + PR 标题 `#N`，排除 PR 自身编号。

    标题经 `extract_related_issue_nums` 的 Issue #728 上下文过滤（代码块内不算）。
    标题里的自身编号不构成关联；结构化信号指向同号 Issue 时保留。PR 正文不参与。
    待合入扫描与 405 回退共用本函数，避免口径分叉。
    """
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
    """唯一可确定的关联 Issue 号；零或多个候选 → None（歧义一律 fail-closed）。"""
    numbers = extract_pr_issue_nums(pr_detail)
    return numbers[0] if len(numbers) == 1 else None
