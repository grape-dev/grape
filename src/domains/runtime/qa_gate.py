from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict

from src.kernel.config import log
from src.kernel.prompt_untrusted import is_policy_blocked
from src.kernel.issue_ident import (
    native_issue_number, is_actionable_issue_number,
)
from src.api.pipeline_constants import (
    QA_POLICY_BLOCKED_REASON,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    QA_VERDICT_POLICY_BLOCKED,
)

_QA_REWORK_WORDS = ("需整改", "需要整改", "被驳回", "打回", "驳回", "整改")
_QA_REWORK_TERMS = r"(?:" + "|".join(_QA_REWORK_WORDS) + r")"

_QA_FAIL_TERMS = (
    "不通过", "未通过", "未达标", "不达标",
    *_QA_REWORK_WORDS,
    "需修改", "需要修改",
    "禁止合入", "禁止合并", "不可合并", "不能合入", "无法合入",
    "需人工复核", "需要人工复核", "待人工复核",
    "失败", "❌", "✗",
    "必修改",
)
_QA_MODIFY_TERM_RE = re.compile(r"(?:需(?:要)?修改|(?<!等)待修改)")
_QA_MODIFY_NEG_RE = re.compile(
    r"(?:无|不|未|没有|没|非|不存在|未见|未发现|无需|不需要)\s*"
    r"(?:任何|的|个|条|项|新增|新|遗留|残留|剩余|现存|当前)?\s*"
    r"(?:需(?:要)?修改|(?<!等)待修改)")

_QA_FAIL_WORDS = ("阻塞", "阻断")
_QA_FAIL_EN_ROOTS = (
    "fail", "failure", "error", "bug", "defect", "problem", "block", "issue",
    "crash", "broke", "broken", "regress", "timeout", "exception", "missing",
    "critical", "required",
)
_QA_FAIL_EN_NEUTRAL_ROOTS = ("bug", "defect", "problem", "block", "issue")
_QA_FAIL_EN_ROOT_PAT = r"(?:" + "|".join(_QA_FAIL_EN_ROOTS) + r")\w*"
_QA_FAIL_EN_EVENT_PAT = r"(?:" + "|".join(
    _r for _r in _QA_FAIL_EN_ROOTS
    if _r not in _QA_FAIL_EN_NEUTRAL_ROOTS and _r not in ("critical", "required")
) + r")\w*"
_QA_NEGATION_RE = re.compile(
    r"(?:无|非|不|未|没有|没|不存在|未见|未发现|无需|不需要|no|not|without|zero|none|(?<![\d.])0(?![\d]))\s*"
    r"(?:任何|新增的?|的|个|条|项|items?)?\s*"
    r"(?:[（(]\s*)?"
    r"(?:(?:阻塞|阻断|冲突|critical|required|必修改|硬违规|失败|不通过|未通过|未达标|不达标|"
    r"问题|缺陷|违规|违反|越界|超出范围|最差|驳回|打回|"
    r"failures?|fails?|issues?|problems?|bugs?|blockers?|blocking|fixes?|"
    r"整改|需修复|需要修复|待修复|修复|需(?:要)?修改|待修改|"
    + _QA_FAIL_EN_ROOT_PAT + r")[\s、,，/和及:：]*)+"
    r"(?:\s*[）)])?",
    re.IGNORECASE,
)
_QA_NEG_TRAILING_RE = re.compile(
    r"\b(?:(?:critical|required|blocking|blocker|major|minor|any|all|"
    r"remaining|open|known)\s+)*"
    r"(?:critical|required|blockers?|blocking|failures?|fails?|issues?|fixes?|"
    r"problems?|bugs?|findings?|changes?|"
    + _QA_FAIL_EN_ROOT_PAT + r")"
    r"\s*[:：=-]?\s*(?:none|zero|(?<![\d.])0(?![\d])|no)\b"
    r"|\b(?:no|zero|(?<![\d.])0(?![\d]))\s+(?:\w+\s+){0,3}?"
    + _QA_FAIL_EN_EVENT_PAT + r"\b",
    re.IGNORECASE,
)
_QA_SIGNAL_ROOTS = (
    "违规", "缺失", "缺漏", "失败", "失效",
    "不符合", "不一致", "不通过", "不合格", "不满足",
)
_QA_FAILURE_SIGNAL_LEADS = "需未待" + "".join(dict.fromkeys(w[0] for w in _QA_SIGNAL_ROOTS))
_QA_CLOSED_BRIDGE_PAT = (
    r"由\s*[^。;；，,\n" + _QA_FAILURE_SIGNAL_LEADS + r"]{0,240}?\s*")
_QA_CLOSED_FAMILY = r"(?:修复|闭环|闭合|处理|解决|关闭|完成)"
_QA_CLOSED_MARKERS = ("均已经", "均已", "已经", "都已", "都", "已")
_QA_CLOSED_SCOPES = ("全部", "都", "均", "皆")
_QA_CLOSED_LEAD_ADVERB_PAT = (
    r"(?:(?:目前|当前|现在|如今|现阶段|当下|眼下|昨日|昨天|日前|随后|事后|"
    r"然后|接着|同时|并|且|也|又|则|现)\s*)?")
_QA_CLOSED_PREFIX_PAT = (
    _QA_CLOSED_LEAD_ADVERB_PAT
    + r"(?:(?:"
    + "|".join(_QA_CLOSED_SCOPES)
    + r")\s*(?:(?:"
    + "|".join(_QA_CLOSED_MARKERS)
    + r")\s*)?|(?:"
    + "|".join(_QA_CLOSED_MARKERS)
    + r")\s*(?:(?:"
    + "|".join(_QA_CLOSED_SCOPES)
    + r")\s*)?)"
    r"(?:(?:在|于)\s*(?:上一轮|上轮|此前|之前|本轮|历史)?)?\s*"
)
_QA_CLOSED_TAIL_PAT = r"\s*(?:了)?\s*(?:全部)?\s*(?:了)?"
_QA_CLOSED_INPROGRESS_GUARD = r"(?![^\S\n]*(?:中|之中|阶段|stage|ing\b))"
_QA_CLOSED_PENDING_ZH = (
    "将要", "将会", "将", "即将", "会", "应该", "应当", "应",
    "计划", "拟", "正在", "仍在", "还在", "尚在", "后续", "预计", "有望",
)
_QA_CLOSED_PENDING_GUARD = "".join(
    r"(?<!" + _w + r")" for _w in _QA_CLOSED_PENDING_ZH)
_QA_CLOSED_VERB_PAT = (
    _QA_CLOSED_PREFIX_PAT
    + r"(?:" + _QA_CLOSED_BRIDGE_PAT + r")?\s*"
    + _QA_CLOSED_FAMILY + _QA_CLOSED_TAIL_PAT
)
_QA_FAILURE_EN_LEADS = (
    r"(?!(?:" + "|".join(_QA_FAIL_EN_ROOTS) + r")[A-Za-z]*)")
_QA_CLOSED_GAP_PAT = (
    r"(?:" + _QA_FAILURE_EN_LEADS + r"[^。;；\n"
    + _QA_FAILURE_SIGNAL_LEADS + r"]){0,20}?")
_QA_CLOSED_CTX_RE = re.compile(
    r"(?:(?:上轮|上一轮|此前|本轮|之前|前轮|历史)\s*)?"
    r"(?:(?:\d+|若干|[Nn]|几)\s*(?:条|项|个)\s*)?"
    r"(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))?"
    r"(?:\s*(?:\d+|若干|[Nn]|几)\s*(?:条|项|个))?"
    r"[^。;；\n需未待违缺失不]{0,20}?"
    + _QA_CLOSED_PREFIX_PAT
    + _QA_CLOSED_FAMILY
    + _QA_CLOSED_INPROGRESS_GUARD,
    re.IGNORECASE,
)
_QA_CLOSED_LEAD_RE = re.compile(
    _QA_CLOSED_PREFIX_PAT
    + r"(?:" + _QA_CLOSED_BRIDGE_PAT + r")?\s*"
    + _QA_CLOSED_FAMILY
    + _QA_CLOSED_INPROGRESS_GUARD + r"\s*"
    r"(?:\d+|若干|[Nn]|几)?\s*(?:条|项|个)?\s*"
    r"(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))*",
    re.IGNORECASE,
)
_QA_DESCRIPTIVE_FAIL_RE = re.compile(
    r"(?:失败|错误|报错|异常)\s*(?:的\s*)?"
    r"(?:文案|提示|信息|描述|字样|措辞|原文|原因|日志|截图|记录|现象|消息|报文|"
    r"输出|文本|代码|内容|列表|报告)")
_QA_DESCRIPTIVE_FAIL_EN_RE = re.compile(
    r"\b(?:fail(?:ed|s|ures?)?|errors?)\s+"
    r"(?:messages?|logs?|output|text|prompt|reports?|screenshots?|records?|notes?)\b",
    re.IGNORECASE)
_QA_SUMMARY_LABEL_RE = re.compile(r"(?:最差|硬违规|违反|越界)\s*[:：]\s*")
_QA_ACQUIT_TERMS = ("通过", "放行", "准予合入", "可合入")
_QA_ACQUIT_PAT = r"(?:" + "|".join(_QA_ACQUIT_TERMS) + r")"
_QA_NEGATED_UNRESOLVED_RE = re.compile(
    r"(?:无|没有|没|不存在|未见|未发现|无需|不需要|零|(?<![\d.])0(?![\d]))\s*"
    r"(?:任何|的|个|条|项|遗留|剩余)?\s*"
    r"(?:(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))?"
    r"\s*(?:[/、和及与]|and)?\s*)*"
    r"未(?:被|全部|完全|能|曾|再)?\s*"
    + _QA_CLOSED_FAMILY,
    re.IGNORECASE,
)
_QA_CLOSED_REWORK_RE = re.compile(
    r"(?:(?:上轮|上一轮|此前|本轮|之前|前轮|历史)\s*)?"
    r"(?:(?:\d+|若干|[Nn]|几)\s*(?:条|项|个)\s*)?"
    + _QA_REWORK_TERMS +
    r"(?:\s*(?:问题|项|缺陷|意见|items?|issues?|fix(?:es)?))?"
    r"(?:\s*(?:\d+|若干|[Nn]|几)\s*(?:条|项|个))?"
    + _QA_CLOSED_GAP_PAT +
    _QA_CLOSED_PREFIX_PAT +
    _QA_CLOSED_GAP_PAT + r"\s*"
    + _QA_CLOSED_FAMILY + _QA_CLOSED_TAIL_PAT +
    _QA_CLOSED_INPROGRESS_GUARD,
    re.IGNORECASE,
)
_QA_PENDING_VERBS = r"(?:修复|修改|处理|整改|完善|解决|确认|调整)"
_QA_UNRESOLVED_CORE_PAT = (
    r"(?:尚未|未|没有|没)\s*(?:被|全部|完全|能)?\s*" + _QA_CLOSED_FAMILY)
_QA_SYNONYM_SIGNAL_PAT = (
    r"(?<!无)(?<!不)需(?:要)?\s*" + _QA_PENDING_VERBS +
    r"|待\s*(?:" + _QA_PENDING_VERBS + r"|办)" +
    r"|(?<!无)(?:" + "|".join(_QA_SIGNAL_ROOTS) + r")"
)
_QA_RESIDUAL_HINT_RE = re.compile(r"(?:仍|尚|剩余|尚未|未|没有|没|存在|待|需)")

_QA_UNRESOLVED_RE = re.compile(_QA_UNRESOLVED_CORE_PAT)
_QA_NEG_RELEASE_WORDS = (
    r"拒绝|禁止|严禁|反对|否决|不予|不批准|不准予|不准|不允许|不给|"
    r"暂缓|暂不|不同意|不推荐|不建议|不认可|不赞同")
_QA_ABSENCE_NEG_RELEASE_RE = re.compile(
    r"(?:无|没有|没|不存在|未见|未发现|未出现|未看到)\s*"
    r"(?:(?:发现|见到|看到|出现|存在|发生)\s*)?"
    r"(?:过|到)?\s*(?:任何\s*)?"
    r"(?:(?:发现|见到|看到|出现|存在|发生)\s*)?"
    r"(?:" + _QA_NEG_RELEASE_WORDS + r")\s*"
    r"(?:" + _QA_ACQUIT_PAT + r"|合入|合并)?",
    re.IGNORECASE,
)
_QA_ABSENCE_RE = re.compile(
    r"(?:无|没有|没|不存在|未见|未发现|未出现|未看到|无需|不需要|\bno\b|\bnot\b|\bwithout\b|"
    r"\bzero\b|\bnone\b|(?<![\d.])0(?![\d]))\s*"
    r"(?:(?:发现|见到|看到|出现|存在|发生)\s*)?"
    r"(?:任何|的|个|条|项|过|到)*\s*"
    r"(?:(?:发现|见到|看到|出现|存在|发生)\s*)?"
    r"(?:critical|required|必修改|阻塞|阻断|冲突|硬违规|失败|不通过|未通过|"
    + _QA_REWORK_TERMS + r"|" + _QA_NEG_RELEASE_WORDS + r"|"
    r"failures?|fails?|issues?|problems?|bugs?|blockers?|blocking)",
    re.IGNORECASE,
)
_QA_NEG_CN_TRAILING_RE = re.compile(
    r"(?:阻塞|阻断|冲突|硬违规|失败|不通过|未通过|问题|缺陷|违规|必修改|"
    + _QA_REWORK_TERMS + r"|" + _QA_CLOSED_FAMILY + r")"
    r"\s*(?:的)?\s*(?:项|个|条|例|处|次|数量|数)?\s*(?:[:：=]|为|是)?\s*"
    r"(?:零|(?<![\d.])0(?![\d]))\s*(?:项|个|条|例|处|次)?",
)
_QA_NEG_CN_LEADING_RE = re.compile(
    r"(?:零|(?<![\d.])0(?![\d]))\s*(?:项|个|条|例|处|次)?\s*(?:的)?\s*"
    r"(?:(?:尚未|未|没有|没)\s*(?:被|全部|完全|能)?\s*"
    + _QA_CLOSED_FAMILY
    + r"|" + _QA_REWORK_TERMS + r")",
)

_QA_SUMMARY_AXIS_PAT = (
    r"(?:Standards|Spec|规范|标准|规格|需求(?:评审|规格)?|验收(?:评审|标准)?)"
)
_QA_BRACKET_AXIS_PAT = (
    r"(?:critical|required|blockers?|major|minor|optional|"
    r"阻塞|阻断|必修|必改|违规|缺陷)"
)
_QA_ITEM_AXIS_PAT = r"(?:\b(?:critical|required)\b|必修改)"

_QA_QTY_RE_TEMPLATE = (
    r"(?:(?<![#A-Za-z0-9_])(?P<n>\d+)\s*(?:条|项|个)?\s*(?:的)?\s*)?"
    r"(?:{TERM})"
    r"(?:\s*(?:{NOUNS}))?"
    r"(?:\s*[:：=]?\s*(?P<m>\d+)\s*(?:条|项|个)?)?")
_QA_ITEM_QTY_RE = re.compile(
    _QA_QTY_RE_TEMPLATE.format(
        TERM=_QA_ITEM_AXIS_PAT,
        NOUNS=r"问题|项|缺陷|items?|issues?|fix(?:es)?"),
    re.IGNORECASE)
_QA_REWORK_QTY_RE = re.compile(
    _QA_QTY_RE_TEMPLATE.format(
        TERM=_QA_REWORK_TERMS,
        NOUNS=r"问题|项|缺陷|意见|items?|issues?|fix(?:es)?"),
    re.IGNORECASE)
_QA_CLOSED_VERB_RE = re.compile(
    _QA_CLOSED_VERB_PAT + _QA_CLOSED_INPROGRESS_GUARD)
_QA_QTY_EN = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
_QA_DEFECT_QTY = (
    r"(?:[1-9]\d*|[零一二三四五六七八九十百千两]+|若干|several|[Nn]|几|"
    + "|".join(_QA_QTY_EN) + r")")
_QA_FIXED_QTY_PREFIX_PAT = (
    r"(?:(?:(?:"
    + "|".join(_QA_CLOSED_MARKERS)
    + r"|只|仅)\s*(?:(?:"
    + "|".join(_QA_CLOSED_SCOPES)
    + r")\s*)?)|(?:(?:"
    + "|".join(_QA_CLOSED_SCOPES)
    + r")\s*)?)"
)
_QA_FIXED_QTY_PAT = (
    _QA_FIXED_QTY_PREFIX_PAT
    + r"(?:" + _QA_CLOSED_BRIDGE_PAT + r")?\s*"
    + _QA_CLOSED_FAMILY + _QA_CLOSED_TAIL_PAT
    + r"\s*(?P<fqty>" + _QA_DEFECT_QTY + r")\s*(?:个|处|项|条)")
_QA_FIXED_QTY_RE = re.compile(_QA_FIXED_QTY_PAT, re.IGNORECASE)
_QA_CLOSED_QTY_LEAD_RE = re.compile(
    r"(?P<n>" + _QA_DEFECT_QTY + r")\s*(?:个|处|项|条)\s*" + _QA_CLOSED_VERB_PAT,
    re.IGNORECASE)
_QA_IN_PROGRESS_TAIL_RE = re.compile(r"(?:中|之中|阶段|stage|ing\b)")
_QA_PARTIAL_SCOPE_RE = re.compile(r"(?:只有|仅有|仅|部分|其余|前者|后者|其中)")
_QA_UNRESOLVED_SIGNAL_RE = re.compile("(?:" + _QA_SYNONYM_SIGNAL_PAT + ")")
_QA_NEGATED_SIGNAL_RE = re.compile(
    r"(?:无|没有|没|不存在|未见|未发现|未出现)"
    r"\s*(?:任何|的|个|条|项|处)?\s*"
    r"(?:待|需|" + "|".join(_QA_SIGNAL_ROOTS) + r")"
)

_QA_ARROW_AXIS_PAT = (
    r"(?:(?<![A-Za-z])(?:"
    + _QA_SUMMARY_AXIS_PAT + r"|" + _QA_ITEM_AXIS_PAT + r"|" + _QA_BRACKET_AXIS_PAT
    + r")(?![A-Za-z]))"
)
_QA_ARROW_COUNT_RE = re.compile(
    r"(?P<axis>" + _QA_ARROW_AXIS_PAT + r")\s*[:：]?\s*"
    r"(?:发现|存在|共|有|剩余|遗留)?\s*(?:数量|项数|总数|数)?\s*"
    r"(?P<left>\d+)\s*(?:项|个|条)?\s*"
    r"(?:→|➔|➜|➝|⇒|->|=>|—>)\s*"
    r"(?P<right>零|\d+)\s*(?:项|个|条)?",
    re.IGNORECASE,
)


def _qa_normalize_arrow_convergence(blob: str) -> str:
    def _repl(_m: re.Match) -> str:
        _right = _m.group("right")
        if _right != "零" and int(_right) > 0:
            return _m.group(0)
        return f"{_m.group('axis')} 0 项"

    return _QA_ARROW_COUNT_RE.sub(_repl, blob or "")


def _qa_arrow_residual_hits(text: str) -> list[str]:
    _hits = []
    for _m in _QA_ARROW_COUNT_RE.finditer(text or ""):
        _right = _m.group("right")
        if _right == "零" or int(_right) <= 0:
            continue
        if _QA_SUMMARY_SUGGEST_RE.search(_m.group("axis")):
            continue
        _hits.append(_m.group(0).strip())
    return list(dict.fromkeys(_hits))


def _qa_unresolved_items_for(blob: str, qty_re) -> int:
    _unresolved = 0
    for _sent in re.split(r"[。;；\n]", _qa_normalize_arrow_convergence(blob)):
        _total = 0
        _total_spans: list[tuple[int, int]] = []
        for _m in qty_re.finditer(_sent):
            _qty = int(_m.group("n") or _m.group("m") or 0)
            if _qty > 0:
                _total += _qty
                _total_spans.append((_m.start(), _m.end()))
        if not _total:
            continue
        _closed = list(_QA_CLOSED_VERB_RE.finditer(_sent))
        if any(_QA_IN_PROGRESS_TAIL_RE.match(_sent[m.end():]) for m in _closed):
            _unresolved += _total
            continue
        if not _closed or _QA_PARTIAL_SCOPE_RE.search(_sent):
            _unresolved += _total
            continue
        _fixed = sum(_qa_qty_value(_m.group("fqty"))
                     for _m in _QA_FIXED_QTY_RE.finditer(_sent))
        _fixed += sum(
            _qa_qty_value(_m.group("n")) for _m in _QA_CLOSED_QTY_LEAD_RE.finditer(_sent)
            if not any(_m.start() < _e and _s < _m.end()
                       for _s, _e in _total_spans))
        if _fixed and _fixed < _total:
            _unresolved += _total - _fixed
            continue
        _signal_sent = _QA_NEGATED_SIGNAL_RE.sub("", _sent)
        if not _fixed and (
                _QA_UNRESOLVED_RE.search(
                    _QA_NEGATED_UNRESOLVED_RE.sub("", _sent))
                or (_QA_UNRESOLVED_SIGNAL_RE.search(_signal_sent)
                    and _QA_RESIDUAL_HINT_RE.search(_signal_sent))):
            _unresolved += _total
    return _unresolved


def _qa_unresolved_items(blob: str) -> int:
    return _qa_unresolved_items_for(blob, _QA_ITEM_QTY_RE)


def _qa_rework_unresolved_items(blob: str) -> int:
    return _qa_unresolved_items_for(blob, _QA_REWORK_QTY_RE)


def count_unresolved_required(blob: str) -> int:
    return _qa_unresolved_items(blob)


def summarize_unresolved_required(blob: str, max_len: int = 300) -> str:
    _parts = []
    for _sent in re.split(r"[。;；\n]", blob or ""):
        _sent = _sent.strip()
        if _sent and _qa_unresolved_items(_sent) > 0:
            _parts.append(_sent)
    _summary = "；".join(_parts)
    if len(_summary) > max_len:
        _summary = _summary[:max_len].rstrip() + "…"
    return _summary

_QA_FAIL_EN_RE = re.compile(
    r"\b(?:fail(?:ed|s|ure|ures|ing)?|errors?|critical|required)\b",
    re.IGNORECASE)
_QA_FAIL_EN_PREDICATE_RE = re.compile(
    r"\b(?:is|are|was|were|be|been|has|have|had)\s+"
    r"(?:(?:still|currently|already)\s+)?"
    r"(?:broken|failing|down|unstable|red)\b"
    r"|\b(?:tests?|build|ci|pipeline|deploys?|deployments?|prod|production|"
    r"service|server)\s+(?:is\s+|are\s+|was\s+|were\s+)?"
    r"(?:broken|fail(?:s|ed|ing)?|time[sd]?\s*out|down)\b",
    re.IGNORECASE)
_QA_PASS_EN_RE = re.compile(r"\b(?:pass|passed|ok)\b", re.IGNORECASE)

_QA_NEG_PASS_RE = re.compile(
    r"(?:无法|不能|不可|不予|不准予|不准|不给|不予以|不批准|不同意|不推荐|不建议|"
    r"并非|不是|(?<!无)(?<!没)(?<!并非)(?<!不是)不|"
    r"(?<!无)(?<!没)非(?!必|常|但|仅|只|阻塞|阻断|强制|核心|功能|典型|"
    r"人为|生产|本次|当前|空|零)|"
    r"拒绝|禁止|严禁|反对|否决|暂缓|暂不|未能|未|没有|没|不会|"
    r"no\s+way\s+to|"
    r"not\s+(?:be\s+)?able\s+to|unable\s+to|cannot|can't|"
    r"did\s+not|does\s+not|didn't|doesn't|never|not|"
    r"none|no|zero|(?<![\d.])0(?![\d]))\s*"
    r"(?:(?:全部|所有|全|完全|百分百|100%|能够|能|均|都|达到|达|满足|的|"
    r"建议|予以|给予|同意|批准|允许|推荐|支持|赞成|许可|给|决定|"
    r"得|经|准予|获准|得到|"
    r"(?:获|得到|经)[^，,。;；\n的]{0,4}?(?:批准|同意|允许|许可|准予|获准)|"
    r"适(?:合|宜|用)?(?:[^，,。;；\n的]{0,4}?)?|"
    r"(?:[宜应可该须必敢愿肯会要得当])(?:[^，,。;；\n的]{0,4}?)|"
    r"(?:即|就|便|后|之后|以后)(?:[^，,。;；\n的]{0,4}?)?|"
    r"all|every|any|fully|completely|entirely|be|been|"
    r"have|has|had|are|is|were|was|of|the|them|these|those|do|does|did)\s*)*"
    r"(?:(?:测试|用例|检查|项|tests?|checks?|cases?)\s*)*"
    r"(?:(?:have|has|had|are|is|were|was|been|be|do|does|did|"
    r"can|could|will|would|should|may|might|must)\s*)*"
    r"(?:(?:能够|能|可(?:以)?|会|得到|获得|被|获)\s*)*"
    r"(?:(?:已|已经|均|都|全|全部|了)\s*)*"
    r"(?:" + _QA_ACQUIT_PAT
    + r"|pass(?:ed)?|ok|succeed|approved|合并|合入)",
    re.IGNORECASE,
)
_QA_CONDITION_MODIFIER_PAT = r"(?:放行|合入|可合入|准入|验收|通过|关闭|发布|上线)"
_QA_CONDITION_NOUN_PAT = r"(?:条件|标准|要求|门槛)"
_QA_CONDITION_OBJECT_PAT = (
    r"(?:(?:(?:" + _QA_CONDITION_MODIFIER_PAT + r")\s*)?"
    + _QA_CONDITION_NOUN_PAT
    + r"|(?:验收|检查|必改|整改|待办|遗留)项(?:目)?"
    + r"|(?:(?:100\s*%|百分之百)\s*)?(?:通过率|达标率|合格率))")
_QA_CONDITION_ADVERB_PAT = (
    r"(?:(?:目前|当前|现在|如今|现阶段|当下|眼下|暂时|目下|现时|"
    r"尚|还|仍|并|且|完全|全部|所有|全|每(?:一)?(?:个|项|条)|"
    r"真正|充分|明显|根本|远|太|基本|已|已经|均|都)\s*)*")
_QA_CONDITION_NEG_PAT = (
    r"(?:尚未|还未|仍未|并未|未能|无法|并非|不是|未|没有|没|不|"
    r"非(?=\s*(?:全部|所有|全|完全|均|都|每|能|可|被|得到|获得|满足|"
    r"符合|达到|达标|就绪|通过|具备|成立)))")
_QA_CONDITION_SATISFY_PRED_PAT = r"(?:满足|符合)"
_QA_CONDITION_STATE_PRED_PAT = (
    r"(?:达到|达|达标|具备|成熟|成立|就绪|齐备|就位|通过|实现|"
    r"评估|确认|核实|验证|明确|确定|完善|合格|修复|闭环|解决|处理|关闭)")
_QA_CONDITION_PRED_PAT = (
    r"(?:" + _QA_CONDITION_SATISFY_PRED_PAT + r"|" + _QA_CONDITION_STATE_PRED_PAT + r")")
_QA_CONDITION_SAT_LEAD_PAT = (
    r"(?:(?:可(?:以)?|能(?:够)?|会|得到|得到了|获得|被|获|曾)\s*){0,2}")
_QA_CONDITION_PARTIAL_PAT = (
    r"(?:部分|部份|大部分|多数|少数|局部|基本(?:上)?|不完全|不完整|不充分|不够)")
_QA_CONDITION_POSITIVE_RE = re.compile(
    r"(?<![不未没非])" + _QA_CONDITION_SATISFY_PRED_PAT + r"\s*"
    + _QA_CONDITION_OBJECT_PAT)
_QA_UNMET_STANDARD_RE = re.compile(
    r"(?:通过率|合格率|达标率|pass\s+rate)\s*[^。;\n]{0,10}?"
    r"(?:未|没有|没|不)\s*(?:达到|达|到|满足|达标|符合)\s*"
    r"(?:100\s*%|百分之百|标准|要求|门槛|预期|目标)?"
    r"|(?:通过率|合格率|达标率|pass\s+rate)\s*[^。;\n]{0,10}?"
    r"(?:不是|不足|不满|未满|低于|少于|不够|仅为?|只有?|仅|只)\s*"
    r"(?:\d+\s*%|百分之百|标准|要求|门槛|预期|目标)"
    r"|" + _QA_CONDITION_OBJECT_PAT + r"\s*"
    + _QA_CONDITION_ADVERB_PAT
    + r"(?:" + _QA_CONDITION_NEG_PAT + r"\s*" + _QA_CONDITION_ADVERB_PAT
    + _QA_CONDITION_SAT_LEAD_PAT
    + _QA_CONDITION_PRED_PAT
    + r"|待(?:确认|评估|定|明确|验证|核实|完善|补充|满足|达到)"
    + r"|离[^，,。;；\n]{1,8}?差)"
    r"|(?<!发现)(?<!未见)(?<!存在)(?<!没有)(?<!没)(?<!无)"
    + r"(?:"
    + _QA_CONDITION_ADVERB_PAT + _QA_CONDITION_NEG_PAT + r"\s*"
    + _QA_CONDITION_ADVERB_PAT + _QA_CONDITION_SAT_LEAD_PAT
    + _QA_CONDITION_PRED_PAT + r"\s*"
    + _QA_CONDITION_ADVERB_PAT
    + _QA_CONDITION_OBJECT_PAT
    + r"|" + _QA_CONDITION_ADVERB_PAT + _QA_CONDITION_NEG_PAT + r"\s*"
    + _QA_CONDITION_ADVERB_PAT + _QA_CONDITION_OBJECT_PAT + r"\s*"
    + _QA_CONDITION_ADVERB_PAT + _QA_CONDITION_SAT_LEAD_PAT
    + _QA_CONDITION_PRED_PAT
    + r"|" + _QA_CONDITION_PARTIAL_PAT + r"\s*(?:地)?\s*"
    + _QA_CONDITION_PRED_PAT + r"\s*"
    + _QA_CONDITION_OBJECT_PAT
    + r"|(?:只|仅)\s*" + _QA_CONDITION_PRED_PAT + r"\s*"
    + r"(?:部分|部份|大部分)(?:的)?\s*"
    + _QA_CONDITION_OBJECT_PAT
    + r")"
    + r"|(?:并非|不是|非|未必|没有|没|未|不)\s*(?:所有|全部|全)\s*(?:的)?\s*"
    r"(?:测试|用例|检查|验收|必改|整改|待办|遗留)?(?:项(?:目)?)?\s*"
    r"(?:都|均|已经|已|会|能够|能|可|得到|获得)*\s*"
    r"(?:满足|符合)\s*"
    r"(?:要求|条件|标准|门槛|放行条件|验收要求|验收标准)?"
    + r"|(?:not|did\s+not|does\s+not|failed\s+to)\s+(?:reach|meet|achieve|satisfy)\s+"
    r"(?:the\s+)?(?:pass(?:ing)?\s+)?(?:standard|criteria|threshold|requirement)",
    re.IGNORECASE,
)
_QA_UNMET_ITEM_TAIL_RE = re.compile(
    r"\s*(?:的\s*[^\s，,；;。！!？?\n]{1,12}|(?:问题|项|缺陷|事项|内容|条目|需求|规格|问题项))")
_QA_UNMET_CLOSED_ITEM_RE = re.compile(
    _QA_CLOSED_PREFIX_PAT
    + r"(?:" + _QA_CLOSED_BRIDGE_PAT + r")?\s*"
    + r"(?:" + _QA_CLOSED_FAMILY
    + r"|移除|删除|下线|清理|清除|清退|剔除|排除|去除|除去|撤销|取消|废弃)"
    + _QA_CLOSED_TAIL_PAT + _QA_CLOSED_INPROGRESS_GUARD)
_QA_UNMET_DISCOVERY_NEG_RE = re.compile(
    r"(?:未发现|未见|未出现|不存在|没有|没|无)[^，,。;；\n]{0,6}$")
_QA_UNMET_CLAUSE_SEP_RE = re.compile(r"[，,；;。\n]")
_QA_PENDING_VERIFY_RE = re.compile(
    r"(?:尚未|还未|未|没有|没|未经|未获|(?<!无)(?<!不)须(?:要)?)\s*"
    r"(?:被|全部|完全|能|经)?\s*"
    r"(?:验证|验|确认|核实|评估|明确|证实|检验|复核|复查)"
    r"|(?<!无)(?<!不)需(?:要)?\s*"
    r"(?:进一步|继续|再次|重新|再|补充|等待)?\s*"
    r"(?:验证|验|确认|核实|评估|明确|证实|检验|复核|复查)"
    r"|待\s*(?:重新|再次|进一步)?\s*"
    r"(?:验证|验|确认|核实|评估|明确|证实|检验|复核|复查|补充|完成|进一步)"
)
_QA_CONCLUSION_MARK_RE = re.compile(r"结论\s*[:：]|verdict\s*[=:：]", re.IGNORECASE)
_QA_STATEMENT_END_RE = re.compile(r"[。\n]|\.(?=\s|$)")


def _qa_verify_guard_scope(text: str, start: int) -> str:
    _marker = _QA_CONCLUSION_MARK_RE.search(text, start)
    if not _marker:
        return text[start:]
    _end = _QA_STATEMENT_END_RE.search(text, _marker.end())
    return text[start:_end.start() if _end else len(text)]


def _qa_clause_bounds(text: str, match: re.Match) -> tuple[int, int, str]:
    _left = 0
    for _sep in _QA_UNMET_CLAUSE_SEP_RE.finditer(text, 0, match.start()):
        _left = _sep.end()
    _right_m = _QA_UNMET_CLAUSE_SEP_RE.search(text, match.end())
    _right = _right_m.start() if _right_m else len(text)
    return _left, _right, text[_left:_right]


def _qa_unmet_match_exempt(text: str, match: re.Match) -> bool:
    _left, _right, _clause = _qa_clause_bounds(text, match)
    _prefix = text[_left:match.start()]
    _tail = text[match.end():_right]
    if not _QA_UNMET_ITEM_TAIL_RE.match(_tail):
        return False
    if _QA_UNMET_DISCOVERY_NEG_RE.search(_prefix):
        return True
    return bool(_QA_UNMET_CLOSED_ITEM_RE.search(_clause))


def _qa_unmet_standard_hits(text: str) -> list[str]:
    _text = text or ""
    _hits: list[str] = []
    for _m in _QA_UNMET_STANDARD_RE.finditer(_text):
        if _qa_unmet_match_exempt(_text, _m):
            continue
        _hits.append(_m.group(0).strip())
    return list(dict.fromkeys(_h for _h in _hits if _h))


def _qa_neg_pass_exempt(text: str, match: re.Match) -> bool:
    _left, _right, _clause = _qa_clause_bounds(text, match)
    if _QA_PENDING_VERIFY_RE.search(_qa_verify_guard_scope(text, match.end())):
        return False
    if _QA_UNMET_DISCOVERY_NEG_RE.search(text[_left:match.start()]):
        return True
    return bool(_QA_UNMET_CLOSED_ITEM_RE.search(_clause))


def _qa_neg_pass_hits(text: str) -> list[str]:
    _hits: list[str] = []
    for _m in _QA_NEG_PASS_RE.finditer(text or ""):
        if _qa_neg_pass_exempt(text, _m):
            continue
        _hits.append(_m.group(0).strip())
    return list(dict.fromkeys(_h for _h in _hits if _h))


def _qa_summary_keyword_hits(text: str) -> list[str]:
    _text = text or ""
    _condition_matches = [
        _m for _m in _QA_UNMET_STANDARD_RE.finditer(_text)
        if _qa_unmet_match_exempt(_text, _m)]
    _hits: list[str] = []
    for _m in _QA_SUMMARY_KEYWORD_RE.finditer(_text):
        if any(_c.start() <= _m.start() < _c.end() for _c in _condition_matches):
            continue
        _hits.append(_m.group(0).strip())
    return list(dict.fromkeys(_h for _h in _hits if _h))


_QA_PARTIAL_PASS_RE = re.compile(
    r"(?:partially|partly)\s*(?:pass(?:ed)?|succeed(?:ed)?|ok|approv(?:ed)?|accepted)"
    r"|(?:部分|部份)\s*(?:用例|测试|检查|项)?\s*(?:通过|合格|放行|合入)"
    r"|(?:some|only\s+some)\s+(?:tests?|checks?|cases?)\s+(?:pass(?:ed)?|succeed(?:ed)?)",
    re.IGNORECASE,
)

_QA_SUMMARY_COUNT_RE = re.compile(
    r"(?<![A-Za-z])" + _QA_SUMMARY_AXIS_PAT + r"(?![A-Za-z])"
    r"\s*[:：]?\s*(?:发现|存在|共|有)?\s*([0-9]+)\s*(?:项|个|条)"
    r"|[1-9]\d*\s*(?:项|个|条)\s*(?:需|需要|待)\s*修复",
    re.IGNORECASE,
)
_QA_BRACKET_COUNT_RE = re.compile(
    r"(?<![#A-Za-z0-9_])(?P<n>\d+)\s*(?:项|个|条|items?)\s*[（(]\s*"
    + _QA_BRACKET_AXIS_PAT
    + r"(?:\s*[/、,，&和及]\s*" + _QA_BRACKET_AXIS_PAT + r")*\s*[）)]",
    re.IGNORECASE,
)
_QA_SUMMARY_HARD_RE = re.compile(
    r"需修复|需要修复|待修复|硬违规|违反|越界|超出范围|最差|"
    r"不通过|未通过|未达标|不达标|阻塞|阻断|失败|漏判|误判|绕过|失效|缺陷|违规|"
    r"(?:中高|高)\s*[:：]"
)
_QA_SUMMARY_SUGGEST_RE = re.compile(
    r"建议|判断项|可选|优化|低\s*[:：]|低\s*(?:严重|风险|优先)"
    r"|optional|minor|suggestion",
    re.IGNORECASE,
)
_QA_EXPLICIT_PASS_RE = re.compile(
    r"结论\s*[:：]?\s*(?:为|是)?\s*(?:" + _QA_ACQUIT_PAT + r"|pass(?:ed)?\b|✅)",
    re.IGNORECASE,
)
_QA_SUMMARY_FIX_RE = re.compile(
    r"[1-9]\d*\s*(?:项|个|条)\s*(?:需|需要|待)\s*修复"
)
_QA_RESIDUAL_POSITIVE_RE = re.compile(
    r"(?:需|需要|待)\s*修复\s*[1-9]\d*\s*(?:项|个|条)"
    r"|[1-9]\d*\s*(?:项|个|条)\s*(?:需|需要|待)\s*修复"
    r"|[1-9]\d*\s*(?:项|个|条|items?)\s*[（(]\s*"
    r"(?:critical|required|blockers?|major|minor|"
    r"阻塞|阻断|必修|必改|违规|缺陷)"
    r"|\b(?:remaining|left)\b\s*[1-9]\d*\s*(?:fix(?:es)?|items?|issues?)"
    r"|\b[1-9]\d*\s+(?:fix(?:es)?|items?|issues?)\s+(?:remaining|left)\b"
    r"|\b[1-9]\d*\s+(?:remaining|left)\s+(?:fix(?:es)?|items?|issues?)\b",
    re.IGNORECASE,
)
_QA_ZERO_FIX_TAIL_RE = re.compile(r"\s*(?:需|需要|待)\s*修复")
_QA_POSITIVE_COUNT_FOLLOW_RE = re.compile(
    r"[\s：:]*[1-9]\d*\s*(?:项|个|条|items?|issues?|fix(?:es)?)"
    r"|\s*(?:remaining|left)\s+[1-9]\d*\s*(?:fix(?:es)?|items?|issues?)",
    re.IGNORECASE,
)
_QA_CLAUSE_SEP_RE = re.compile(r"([，,；;。.\n])")
_QA_SUMMARY_KEYWORD_RE = re.compile(
    r"最差|违反|越界|超出范围|需修复|需要修复|待修复|未达(?!标)"
)
_QA_ZERO_FAIL_RATE_RE = re.compile(
    r"(?:失败率|失败数|失败次数|未通过率|错误率|错误数)\s*"
    r"(?:[:：=]|为|是)?\s*(?:零|0)\s*(?:%|％|项|个|条|次)?"
    r"|(?:零|0)\s*(?:%|％)?\s*(?:的)?\s*(?:失败率|失败数|失败次数)"
)

_QA_DEFECT_EN_NOUN_FORMS = {
    "bug": "bugs?",
    "defect": "defects?",
    "problem": "problems?",
    "error": "errors?",
    "fail": "fails?",
    "failure": "failures?",
    "crash": "crash(?:es)?",
    "exception": "exceptions?",
    "timeout": "timeouts?",
    "regress": "regressions?",
    "missing": "missing",
}
_QA_DEFECT_EN_NOUNS = tuple(
    _r for _r in _QA_FAIL_EN_ROOTS if _r in _QA_DEFECT_EN_NOUN_FORMS)
_QA_DEFECT_ZH_NOUNS = (
    "缺陷", "漏洞", "问题", "故障", "异常",
) + tuple(_r for _r in _QA_SIGNAL_ROOTS if _r in ("缺失", "失败"))
_QA_EN_ARTIFACT_NOUNS_PAT = (
    r"(?:tests?|testing|cases?|suites?|scenarios?|configs?|configurations?|logs?|"
    r"reports?|messages?|docs?|documents?|fix(?:es)?|patch(?:es)?|scripts?|plans?|"
    r"reviews?|checks?|runs?|results?|outputs?|handlers?|features?|builds?|"
    r"coverage|files?|templates?|warnings?|metrics?|notifications?|examples?|"
    r"samples?|fixtures?|mocks?|benchmarks?|datasets?|records?|entries?|tables?|"
    r"maps?|fields?|labels?|tags?|values?|counts?|rates?|tools?|modules?|"
    r"components?|utilities?|packages?|libraries|plugins?|frameworks?|systems?|"
    r"services?|pipelines?|jobs?)(?!\w)")
_QA_EN_NOUN_HEAD_GUARD = r"(?!\s+" + _QA_EN_ARTIFACT_NOUNS_PAT + r")"
_QA_ZH_ARTIFACT_NOUNS_PAT = (
    r"(?:测试|用例|案例|场景|配置|日志|报告|消息|文档|修复|补丁|脚本|计划|"
    r"评审|检查|运行|结果|输出|处理|功能|构建|覆盖|文件|模板|告警|警告|指标|"
    r"通知|示例|样例|夹具|基准|数据集|记录|条目|字段|标签|数值|计数|速率)")
_QA_ZH_NOUN_HEAD_GUARD = r"(?!" + _QA_ZH_ARTIFACT_NOUNS_PAT + r")"
_QA_DEFECT_EN_NOUNS_PAT = (
    r"(?:"
    + "|".join(_QA_DEFECT_EN_NOUN_FORMS[_r] for _r in _QA_DEFECT_EN_NOUNS)
    + r")(?!\w)" + _QA_EN_NOUN_HEAD_GUARD
)
_QA_DEFECT_ZH_NOUNS_PAT = (
    r"(?:" + "|".join(_QA_DEFECT_ZH_NOUNS) + r")" + _QA_ZH_NOUN_HEAD_GUARD)
_QA_DEFECT_NOUNS_PAT = (
    r"(?:" + _QA_DEFECT_ZH_NOUNS_PAT + r"|" + _QA_DEFECT_EN_NOUNS_PAT + r")"
)
_QA_RESIDUE_EN_NOUN_FORMS = {
    "item": "items?",
    "issue": "issues?",
    **_QA_DEFECT_EN_NOUN_FORMS,
}
_QA_RESIDUE_EN_NOUNS = ("item", "issue") + _QA_DEFECT_EN_NOUNS
_QA_RESIDUE_EN_NOUNS_PAT = (
    r"(?:"
    + "|".join(_QA_RESIDUE_EN_NOUN_FORMS[_r] for _r in _QA_RESIDUE_EN_NOUNS)
    + r")(?!\w)" + _QA_EN_NOUN_HEAD_GUARD
)
_QA_DEFECT_ADJ_PAT = (
    r"\s*(?:(?:new|known|open|severe|serious|outstanding|remaining|"
    r"新增|新|严重|重大|遗留|未修复的?)\s*)*")
_QA_DEFECT_COUNT_PAT = (
    _QA_DEFECT_QTY + r"\s*(?:个|处|项|条|类)?" + _QA_DEFECT_ADJ_PAT
    + _QA_DEFECT_NOUNS_PAT)
_QA_RESIDUAL_DEFECT_RE = re.compile(
    _QA_DEFECT_NOUNS_PAT + r"\s*" + _QA_DEFECT_QTY + r"\s*(?:个|处|项|条|类)?"
    r"|" + _QA_DEFECT_COUNT_PAT,
    re.IGNORECASE,
)
_QA_NONFAIL_QUALIFIERS = (
    r"不阻塞|不阻断|不阻挡|非阻塞|未阻塞|无阻塞|"
    r"为预期|属预期|符合预期|预期行为|预期内|"
    r"as\s+expected|expected\s+behavio(?:u)?r|by\s+design|acceptable|可接受|"
    r"误报|误判|可忽略|已忽略|已排除")
_QA_RESIDUAL_QUALIFIER_RE = re.compile(
    _QA_SUMMARY_SUGGEST_RE.pattern + r"|" + _QA_NONFAIL_QUALIFIERS,
    re.IGNORECASE,
)
_QA_NEXT_CLAUSE_ANCHOR_RE = re.compile(
    r"\s*(?:均|都|全部|皆|均属|均为|均不|均可|均未|这些|上述|以上|该|其|这"
    r"|" + _QA_NONFAIL_QUALIFIERS + r"|" + _QA_SUMMARY_SUGGEST_RE.pattern + r")",
    re.IGNORECASE,
)
_QA_CLOSED_EN = r"(?:fixed|closed|resolved|addressed|handled|done)"
_QA_CLOSED_PENDING_EN = (
    "will", "would", "shall", "should", "can", "could", "may", "might",
    "must", "need", "needs", "remain", "remains", "remaining",
    "expected", "scheduled", "being", "to", "get", "getting",
)
_QA_CLOSED_NEG_PAT = (
    r"(?:\b(?:not|never|none|neither|nothing|no|zero)\b|\byet\b"
    r"|un(?:fixed|resolved|closed|addressed|handled)\b"
    r"|\b(?:have|has|had|is|are|was|were|do|does|did|ca|could|would|should|wo|ai)n['’]t\b"
    r"|\bcannot\b"
    r"|必须|须(?:要)?|要求"
    r"|(?<!主)(?<!只)要"
    + "|" + "|".join(_QA_CLOSED_PENDING_ZH)
    + r"|\b(?:" + "|".join(_QA_CLOSED_PENDING_EN) + r")\b"
    r"|无法|没法|没能|没有|没|不能|不曾|尚未|未(?:能|曾)?)")
_QA_CLOSED_EN_AUX_WORDS = ("have", "has", "had", "been", "is", "are", "were", "was", "be")
_QA_CLOSED_EN_BOUNDARY = (
    "".join(r"(?<!\b" + _w + r"\s)" for _w in (
        _QA_CLOSED_EN_AUX_WORDS + ("not", "never") + _QA_CLOSED_PENDING_EN))
    + r"(?<![A-Za-z])")
_QA_CLOSED_EN_SCOPE_WORDS = (
    "all", "both", "each", "every", "now", "already", "finally", "subsequently",
)
_QA_CLOSED_EN_SCOPE = r"(?:" + "|".join(_QA_CLOSED_EN_SCOPE_WORDS) + r")\b"
_QA_CLOSED_EN_AUX = (
    r"(?:(?:(?:" + "|".join(_QA_CLOSED_EN_AUX_WORDS) + r")\b|"
    + _QA_CLOSED_EN_SCOPE + r")\s+)*")
_QA_CLOSED_EN_AUX_LEAD = (
    r"(?:" + _QA_CLOSED_EN_SCOPE + r"\s+)*"
    r"(?:" + "|".join(_QA_CLOSED_EN_AUX_WORDS) + r")\b\s+"
    r"(?:(?:(?:" + "|".join(_QA_CLOSED_EN_AUX_WORDS) + r")\b|"
    + _QA_CLOSED_EN_SCOPE + r")\s+)*")
_QA_CLOSED_EN_PAT = _QA_CLOSED_EN_BOUNDARY + _QA_CLOSED_EN_AUX + _QA_CLOSED_EN
_QA_CLOSED_EN_PASSIVE_PAT = (
    _QA_CLOSED_EN_BOUNDARY + _QA_CLOSED_EN_AUX_LEAD + _QA_CLOSED_EN)
_QA_EN_TOTAL_REF_OBJECT = (
    r"(?:them\s+(?:all|both)"
    r"|all\s+of\s+(?:them|which|these|those)"
    r"|both\s+of\s+(?:them|which|these|those)"
    r"|each\s+of\s+(?:them|which|these|those)"
    r"|every\s+(?:one|of\s+(?:them|which|these|those))"
    r"|all|both|each|them)(?![\w-])(?!\s+(?:of|all|both|each|every)\b)")
_QA_DEFECT_CLOSED_OBJECT_GUARD = (
    r"(?!\s+(?:the|a|an|this|that|these|those|its|their|our|my|your|his|her|"
    r"some|any|each|every)\s+[A-Za-z])")
_QA_DEFECT_CLOSED_OBJECT_ACTION = (
    _QA_CLOSED_EN_BOUNDARY + _QA_CLOSED_EN_AUX + _QA_CLOSED_EN
    + r"\s+" + _QA_EN_TOTAL_REF_OBJECT)
_QA_DEFECT_CLOSED_ACTION = (
    r"(?:"
    + _QA_CLOSED_VERB_PAT + _QA_CLOSED_INPROGRESS_GUARD
    + r"|" + _QA_CLOSED_PENDING_GUARD + _QA_CLOSED_FAMILY
    + _QA_CLOSED_TAIL_PAT + _QA_CLOSED_INPROGRESS_GUARD
    + r"|" + _QA_CLOSED_EN_PAT
    + r")" + _QA_DEFECT_CLOSED_OBJECT_GUARD)
_QA_EXCEPTION_QTY_NOUN_PAT = (
    _QA_DEFECT_QTY + r"\s*(?:个|处|项|条|类)?"
    + _QA_DEFECT_ADJ_PAT
    + r"(?:" + _QA_RESIDUE_EN_NOUNS_PAT + r"|" + _QA_DEFECT_NOUNS_PAT + r")?")
_QA_CLOSED_EXCEPTION_EN_LEADS = r"(?:except(?:\s+for)?|apart\s+from|other\s+than)"
_QA_CLOSED_EXCEPTION_ZH_MARK = r"(?:外|以外|之外|除外|例外)"
_QA_CLOSED_EXCEPTION_ZH_LEAD = (
    r"(?<![\u4e00-\u9fff])(?:(?:但是?|不过|只是|唯有|只有|甚至|而)\s*)?")
_QA_BUT_RESIDUE_PAT = (
    _QA_DEFECT_QTY + r"\s*(?:个|处|项|条|类)?"
    + _QA_DEFECT_ADJ_PAT + _QA_DEFECT_NOUNS_PAT)
_QA_CLOSED_EXCEPTION_PAT = (
    r"(?:(?:" + _QA_CLOSED_EXCEPTION_EN_LEADS + r"\s+"
    + r"(?:(?:the|a|an)\s+" + _QA_DEFECT_ADJ_PAT + r"[A-Za-z]+"
    + r"|" + _QA_EXCEPTION_QTY_NOUN_PAT + r"))"
    + r"|\bsave\s+" + _QA_DEFECT_QTY
    + r"|\bbut\s+" + _QA_BUT_RESIDUE_PAT
    + r"|" + _QA_CLOSED_EXCEPTION_ZH_LEAD + r"除了\s*" + _QA_EXCEPTION_QTY_NOUN_PAT
    + r"(?:\s*" + _QA_CLOSED_EXCEPTION_ZH_MARK + r")?"
    + r"|" + _QA_CLOSED_EXCEPTION_ZH_LEAD + r"除(?:去)?\s*" + _QA_EXCEPTION_QTY_NOUN_PAT
    + r"(?:\s*" + _QA_CLOSED_EXCEPTION_ZH_MARK
    + r"|\s*(?=[，,；;。.！!？?\n]|$))"
    + r"|(?:只有|仅有|仅剩|只剩|只剩下?|唯独)\s*" + _QA_EXCEPTION_QTY_NOUN_PAT
    + r"\s*" + _QA_CLOSED_EXCEPTION_ZH_MARK
    + r")")
_QA_DEFECT_RESIDUE_EVENT_ZH = (
    r"(?:引入|新增(?!的)|遗留|剩余|导致|产生|带来|出现|"
    r"仍有|尚有|还有|仍存在|仍然存在|依然存在)"
)
_QA_DEFECT_CLOSED_GAP_BODY = (
    r"(?:(?!" + _QA_CLOSED_NEG_PAT + r")"
    r"(?!" + _QA_DEFECT_RESIDUE_EVENT_ZH + r")"
    r"[^。.；;，,\n0-9" + _QA_FAILURE_SIGNAL_LEADS + r"]){0,%d}?")
_QA_DEFECT_CLOSED_TAIL_GAP = _QA_DEFECT_CLOSED_GAP_BODY % 40
_QA_DEFECT_CLOSED_LEAD_GAP = _QA_DEFECT_CLOSED_GAP_BODY % 16
_QA_DEFECT_CLOSED_LEAD_RE = re.compile(
    _QA_DEFECT_CLOSED_ACTION + _QA_DEFECT_CLOSED_LEAD_GAP + r"$",
    re.IGNORECASE,
)
_QA_EN_BATCH_SUBJECT = (
    r"(?:both|all|each|every)\b(?:\s+(?:the\s+)?" + _QA_DEFECT_ADJ_PAT
    + _QA_RESIDUE_EN_NOUNS_PAT + r")?")
_QA_EN_REF_OBJECT = (
    r"(?:which|whom|them|these|those|the(?:\s+" + _QA_DEFECT_ADJ_PAT
    + _QA_RESIDUE_EN_NOUNS_PAT + r")?)")
_QA_EN_REF_SUBJECT = (
    r"(?:(?:both|all|each|every)\s+of\s+" + _QA_EN_REF_OBJECT
    + r"|(?:they['’]ve|they['’]re|it['’]s|that['’]s|which['’]s|"
    + r"they|them|these|those|it|which|that)\b)")
_QA_EN_CONTRACTED_REF_SUBJECT = r"(?:they['’]re|it['’]s|that['’]s|which['’]s)\b"
_QA_CLOSED_EN_CONTRACTED_PAT = (
    _QA_CLOSED_EN_BOUNDARY
    + r"(?:" + _QA_CLOSED_EN_SCOPE + r"\s+)*" + _QA_CLOSED_EN)
_QA_ZERO_RESIDUE_PAT = (
    r"(?:none|neither|no|zero|nothing|(?<![\d.])0(?![\d]))\s+"
    r"(?:of\s+)?(?:(?:them|these|those|the|which)\s+)?(?:" + _QA_DEFECT_QTY + r"\s+)?"
    r"(?:" + _QA_DEFECT_ADJ_PAT + _QA_RESIDUE_EN_NOUNS_PAT + r"\s+)?"
    r"(?:(?:are|is|were|was|been|be)\s+)?"
    r"(?:still\s+|yet\s+)?"
    r"(?:remain(?:s|ing)?|unresolved|unfixed|pending|open|outstanding|left)\b"
)
_QA_PERIOD_CLOSED_ZH = (
    _QA_CLOSED_LEAD_ADVERB_PAT
    + r"(?:已\s*)?(?:" + "|".join(_QA_CLOSED_SCOPES) + r")\s*(?:已\s*)?"
    + _QA_CLOSED_FAMILY + _QA_CLOSED_TAIL_PAT
    + _QA_CLOSED_INPROGRESS_GUARD
    + _QA_DEFECT_CLOSED_OBJECT_GUARD)
_QA_TAIL_CONJ_TEMPLATE = (
    r"(?:{punct}\s*(?:\b(?:and|then)\b\s*)?|\b(?:and|then)\b\s+)")
_QA_CLOSED_TAIL_CONJ = _QA_TAIL_CONJ_TEMPLATE.format(punct=r"[,，;；]")
_QA_ZERO_RESIDUE_CONJ = _QA_TAIL_CONJ_TEMPLATE.format(punct=r"[,，;；.。]")
_QA_DEFECT_CLOSED_TAIL_RE = re.compile(
    r"^\s*" + _QA_DEFECT_CLOSED_TAIL_GAP + r"\s*(?:"
    r"(?:[,，]\s*)?(?:" + _QA_EN_BATCH_SUBJECT + r"\s+)?"
    + _QA_DEFECT_CLOSED_ACTION
    + r"|" + _QA_CLOSED_TAIL_CONJ + _QA_EN_BATCH_SUBJECT + r"\s+"
    + _QA_DEFECT_CLOSED_ACTION
    + r"|" + _QA_CLOSED_TAIL_CONJ + _QA_EN_REF_SUBJECT + r"\s+"
    + _QA_CLOSED_EN_PASSIVE_PAT
    + r"|" + _QA_CLOSED_TAIL_CONJ + _QA_EN_CONTRACTED_REF_SUBJECT + r"\s+"
    + _QA_CLOSED_EN_CONTRACTED_PAT
    + r"|" + _QA_CLOSED_TAIL_CONJ + _QA_DEFECT_CLOSED_OBJECT_ACTION
    + r"|[.。]\s*(?:" + _QA_EN_BATCH_SUBJECT + r"\s+" + _QA_DEFECT_CLOSED_ACTION
    + r"|" + _QA_EN_REF_SUBJECT + r"\s+" + _QA_CLOSED_EN_PASSIVE_PAT
    + r"|" + _QA_EN_CONTRACTED_REF_SUBJECT + r"\s+" + _QA_CLOSED_EN_CONTRACTED_PAT
    + r"|" + _QA_DEFECT_CLOSED_OBJECT_ACTION
    + r"|" + _QA_PERIOD_CLOSED_ZH
    + r")"
    + r"|" + _QA_ZERO_RESIDUE_CONJ + r"(?:" + _QA_ZERO_RESIDUE_PAT + r")"
    + r")(?!\s*[,，]?\s*" + _QA_CLOSED_EXCEPTION_PAT + r")",
    re.IGNORECASE,
)
_QA_CLOSED_QTY_EN_RE = re.compile(
    r"(?<![#A-Za-z0-9_])(?P<n>" + _QA_DEFECT_QTY + r")\s*(?:个|处|项|条|类)?\s*"
    r"(?:" + _QA_DEFECT_EN_NOUNS_PAT + r"\s+)?" + _QA_CLOSED_EN_PAT,
    re.IGNORECASE,
)
_QA_PARTIAL_OF_QTY_RE = re.compile(
    r"(?P<n>" + _QA_DEFECT_QTY + r")\s+(?:of|out\s+of)\s+(?:the\s+)?$",
    re.IGNORECASE,
)
_QA_RESIDUE_COPULA = r"(?:(?:are|is|were|was|be|been)\s+)?"
_QA_RESIDUE_OF = (
    r"(?:of\s+(?:(?:them|these|those|the)\s+)?(?:" + _QA_DEFECT_QTY + r"\s+)?)")
_QA_RESIDUE_POSITIVE_QTY = _QA_DEFECT_QTY.replace("零", "")
_QA_RESIDUE_QTY_PAT = (
    r"\b" + _QA_DEFECT_QTY + r"\s+" + _QA_DEFECT_ADJ_PAT + _QA_RESIDUE_OF + r"?\s*(?:"
    + _QA_RESIDUE_EN_NOUNS_PAT + r"\s+)?" + _QA_RESIDUE_COPULA
    + r"(?:still\s+|yet\s+)?"
    r"(?:remain(?:s|ing)?|unresolved|unfixed|pending)\b"
    r"|\b" + _QA_DEFECT_QTY + r"\s+" + _QA_DEFECT_ADJ_PAT + r"(?:"
    + _QA_RESIDUE_EN_NOUNS_PAT + r"\s+" + _QA_RESIDUE_COPULA + r"(?:still\s+)?open"
    r"|still\s+open"
    r"|(?:are|is|were|was|be|been)\s+(?:still\s+)?open"
    r")\b"
    r"|\b" + _QA_DEFECT_QTY + r"\s+(?:open|outstanding|unresolved|unfixed|pending|left)\s+"
    + _QA_RESIDUE_EN_NOUNS_PAT
    + r"|\b(?:the|a|an)\s+" + _QA_DEFECT_ADJ_PAT + _QA_RESIDUE_EN_NOUNS_PAT
    + r"\s+" + _QA_RESIDUE_COPULA
    + r"(?:still\s+|yet\s+)?"
    r"(?:remain(?:s|ing)?|unresolved|unfixed|pending)\b"
    r"|\b" + _QA_RESIDUE_POSITIVE_QTY + r"\s+(?:outstanding|left)\b"
    r"(?=\s*(?:[,，;；。.\n]|$))"
    r"|" + _QA_RESIDUE_POSITIVE_QTY + r"\s*(?:个|处|项|条)\s*(?:仍|尚|还)?\s*"
    r"(?:待处理|待办|未处理|未解决|未修复|遗留|未闭环|待修复|待整改)(?!的)"
    r"|(?:剩余|还有|还剩|还剩下|剩下|余下|仍有|尚有)\s*"
    + _QA_RESIDUE_POSITIVE_QTY + r"\s*(?:个|处|项|条)?"
    r"\s*(?=\s*(?:[，,；;。.\n]|$))"
)
_QA_EN_LY_NON_ADVERBS = (
    "anomaly", "early", "family", "supply", "assembly", "reply", "ally", "belly", "jelly",
    "lily", "monopoly", "penalty", "colony", "rally", "tally", "bully", "dolly",
    "holly", "folly", "ply", "fly", "butterfly", "july", "italy", "sicily",
    "friendly", "costly", "lively", "lovely", "ugly", "silly", "deadly", "elderly",
    "lonely", "timely", "daily", "weekly", "monthly", "yearly", "curly", "chilly",
    "holy", "orderly",
)
_QA_EN_LY_WORD = (
    r"(?!(?:" + "|".join(_QA_EN_LY_NON_ADVERBS) + r")\b)[A-Za-z]+ly")
_QA_EN_GRAMMAR_WORDS = (
    r"(?:" + "|".join(dict.fromkeys((
        "of", "in", "on", "at", "to", "for", "from", "with", "without",
        "during", "after", "before", "under", "over", "into", "onto", "upon",
        "against", "about", "across", "around", "through", "between", "among",
        "within", "by", "as", "than", "like", "via", "per", "since", "until",
        "despite", "except", "including", "that", "which", "who", "whom",
        "whose", "where", "when", "while", "whereas", "because", "if", "unless",
        "though", "although", "whether", "then", "do", "does", "did", "not",
        "no", "never",
        *_QA_CLOSED_EN_AUX_WORDS,
        *_QA_CLOSED_PENDING_EN,
    ))) + r")"
)
_QA_EN_DETERMINER_WORDS = (
    r"(?:a|an|the|this|that|these|those|some|any|no|many|much|more|most|few|"
    r"fewer|several|multiple|numerous|each|every|another|other|such|lots|tons|"
    r"plenty|all|both|half)"
)
_QA_EN_ADVERB_WORDS = (
    r"(?:everywhere|anywhere|somewhere|nowhere|here|"
    r"there|again|too|already|often|always|soon|now|later|together|downstream|"
    r"upstream|instead|otherwise|meanwhile|anyway|however|therefore|thus|hence|"
    r"still|also|just|even|ever|yet|yesterday|today|tonight|tomorrow|overnight|"
    r"twice|once|thrice|earlier|sometimes|sometime|overall|afterwards|afterward|"
    r"beforehand|onward|onwards|backward|backwards|forward|forwards|upward|"
    r"upwards|downward|downwards|inward|inwards|outward|outwards|abroad|ahead|"
    r"behind|apart|alone|away|back|home|inside|outside|upstairs|downstairs|"
    r"recently|lately|formerly|previously|finally|eventually|immediately|"
    r"suddenly|gradually|constantly|continuously|frequently|occasionally|"
    r"rarely|seldom|usually|normally|typically|generally|basically|actually|"
    r"really|truly|simply|merely|only|exactly|entirely|fully|completely|mostly|"
    r"largely|partly|slightly|almost|nearly|perhaps|maybe|probably|certainly|"
    r"definitely|especially|temporarily|permanently|separately|automatically|"
    r"manually|explicitly|implicitly|unexpectedly|correctly|properly|safely|"
    r"quickly|slowly|silently|very|quite|rather|somewhat|fairly|pretty|"
    r"enough|less|least|so|"
    r"time\s+and\s+again|over\s+and\s+over|again\s+and\s+again|"
    r"now\s+and\s+then|from\s+time\s+to\s+time)"
)
_QA_EN_PHRASE_VERBS = (
    r"(?:remain(?:s|ed|ing)?|exist(?:s|ed|ing)?|persist(?:s|ed|ing)?|"
    r"occur(?:s|red|ring)?|appear(?:s|ed|ing)?|seem(?:s|ed|ing)?)"
)
_QA_EN_BASE_STOP = (
    r"(?:" + _QA_EN_GRAMMAR_WORDS + r"|" + _QA_EN_ADVERB_WORDS
    + r"|" + _QA_EN_DETERMINER_WORDS + r"|" + _QA_EN_PHRASE_VERBS + r")"
)
_QA_EN_LY_ADVERB_STOP = _QA_EN_LY_WORD
_QA_EN_PHRASE_STOP = (
    r"(?:" + _QA_EN_BASE_STOP + r"|" + _QA_EN_LY_ADVERB_STOP + r")"
)
_QA_DEFECT_COORD_SEP = r"(?:\s*[,，]\s*|\s+(?:and|or)\s+)"
_QA_DEFECT_COORD_MODIFIER = (
    r"(?:(?:the|a|an|some)\s+)?" + _QA_DEFECT_ADJ_PAT + _QA_DEFECT_EN_NOUNS_PAT)
_QA_DEFECT_COORD_HEAD = (
    _QA_DEFECT_COORD_SEP + _QA_DEFECT_COORD_MODIFIER
    + r"(?:" + _QA_DEFECT_COORD_SEP + _QA_DEFECT_COORD_MODIFIER + r")*"
    + r"\s+(?!" + _QA_EN_PHRASE_STOP + r"\b)[A-Za-z]+"
)
_QA_EN_DIRECTIONAL_PARTICLES = (
    r"(?:away|back|down|up|out|off|on|over|around|through|apart|ahead|behind|"
    r"inside|outside|home|abroad|forward|backward|upward|downward|inward|outward)"
)
_QA_EN_PHRASE_STRUCTURE = (
    r"(?<=s)\s+(?=[A-Za-z])"
    r"|\s+(?=(?:[A-Za-z]+less|[A-Za-z]+s\s+of)\b)"
    r"|\s+(?=[A-Za-z]+\s+" + _QA_EN_DIRECTIONAL_PARTICLES + r"\b)"
    r"|\s+(?=[A-Za-z]{3,}ing\s+(?!(?:" + _QA_EN_ARTIFACT_NOUNS_PAT
    + r"|" + _QA_EN_PHRASE_STOP + r"\b))[A-Za-z]+)"
)
_QA_EN_PHRASE_BREAK = (
    r"(?=(?:"
    r"\s*(?:[;；:：。.!?！？]|$)"
    r"|(?!" + _QA_DEFECT_COORD_HEAD + r")"
    r"(?:\s*[,，]|\s+(?:and|or|but|so|yet)\b)"
    r"|\s+(?=(?P<rep>[A-Za-z]+)\s+(?:after|upon|by|and)\s+(?P=rep)\b)"
    r"|" + _QA_EN_PHRASE_STRUCTURE
    + r"|\s+" + _QA_EN_PHRASE_STOP + r"\b"
    + r"))"
)
_QA_RESIDUE_EN_PREDICATE_PAT = (
    r"\b(?:introduc(?:e[sd]?|ing)|caus(?:e[sd]?|ing)|creat(?:e[sd]?|ing)|"
    r"produc(?:e[sd]?|ing)|add(?:s|ed|ing)?|leav(?:e[sd]?|ing)|"
    r"has|have|had|contain(?:s|ed|ing)?)\s+"
    r"(?:(?:a|an|the|some)\s+)?"
    + _QA_DEFECT_ADJ_PAT + _QA_RESIDUE_EN_NOUNS_PAT + _QA_EN_PHRASE_BREAK)
_QA_RESIDUE_EN_PREDICATE_RE = re.compile(
    _QA_RESIDUE_EN_PREDICATE_PAT, re.IGNORECASE)
_QA_RESIDUE_POST_CLOSURE_LEAD = (
    r"(?:[\s,，;；]|"
    r"(?:now|already|finally|subsequently|and|then|it)\b)*")
_QA_RESIDUE_POST_CLOSURE_RE = re.compile(
    r"^" + _QA_RESIDUE_POST_CLOSURE_LEAD + r"(?:"
    r"(?:" + _QA_EN_BATCH_SUBJECT + r"\s+)?"
    + _QA_CLOSED_EN_PAT
    + r"|" + _QA_EN_REF_SUBJECT + r"\s+"
    + _QA_CLOSED_EN_PASSIVE_PAT
    + r"|" + _QA_EN_CONTRACTED_REF_SUBJECT + r"\s+"
    + _QA_CLOSED_EN_CONTRACTED_PAT
    + r")(?!\s*[,，]?\s*" + _QA_CLOSED_EXCEPTION_PAT + r")",
    re.IGNORECASE)
_QA_DEFECT_UNRESOLVED_RE = re.compile(
    _QA_UNRESOLVED_CORE_PAT
    + r"|(?:尚未|未|没有|没)\s*(?:被|全部|完全|能|经)?\s*(?:验证|验|确认|核实)"
    + r"|" + _QA_RESIDUE_QTY_PAT
    + r"|" + _QA_RESIDUE_EN_PREDICATE_PAT
    + r"|\bstill\s+(?:remain(?:s|ing)?|unresolved|unfixed|pending|open)\b",
    re.IGNORECASE,
)
_QA_DEFECT_STANDALONE_OTHER_RE = re.compile(
    _QA_RESIDUE_QTY_PAT + r"|" + _QA_CLOSED_EXCEPTION_PAT, re.IGNORECASE)
_QA_SINGLE_DEFECT_CLOSED_RE = re.compile(
    r"\b(?:the|a|an)\s+" + _QA_DEFECT_EN_NOUNS_PAT + r"\s+" + _QA_CLOSED_EN_PAT,
    re.IGNORECASE)
_QA_NEGATED_VERIFY_RE = re.compile(
    r"(?:无|没有|没|不存在|未见|未发现|(?<![\d.])0(?![\d]))\s*"
    r"(?:任何|的|个|条|项|处)?\s*(?:未\s*)?(?:验证|验|确认|核实)"
    r"|" + _QA_ZERO_RESIDUE_PAT,
    re.IGNORECASE,
)
_QA_ZH_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}
_QA_ZH_UNITS = {"十": 10, "百": 100, "千": 1000}

_QA_PASS_TERMS = (*_QA_ACQUIT_TERMS, "✅", "其余正常")

SKIPPED_DEGRADED = "skipped_degraded"
SKIPPED_TERMINAL = "skipped_terminal"
_SKIPPED_STATUSES = ("skipped", "skipped_degraded", "degraded")
_SKIPPED_VERDICT_VALUES = ("skipped", "skipped_degraded", "degraded")
_SKIPPED_STRUCTURED_KEYS = ("skip_reason", "degraded_basis", "degrade_basis", "skip_reasons")
_SKIPPED_TERMS = (
    "跳过", "降级", "不可判定", "未合入", "skipped", "degraded",
    "checks_unavailable", "statuses_unavailable", "total_count=0",
    "checks total_count", "no checks", "无 checks", "ci_state_passed", "g4",
)
_QA_NOT_MERGED_RE = re.compile(r"未(?:被)?\s*(?:合并|合入|并入)")
_TERMINAL_ISSUE_STATUSES = ("completed", "cancelled", "canceled", "closed")

_FULLWIDTH_DIGIT_MAP = str.maketrans("０１２３４５６７８９", "0123456789")

_QA_ANNOTATION_MARKER = "<!-- grape-qa-gate"
_ANNOTATED_MAX = 2048
_annotated: OrderedDict[tuple[str, int, str], None] = OrderedDict()
_annotated_lock = threading.Lock()


def _remember_annotation(key: tuple[str, int, str]) -> None:
    with _annotated_lock:
        _annotated[key] = None
        _annotated.move_to_end(key)
        while len(_annotated) > _ANNOTATED_MAX:
            _annotated.popitem(last=False)


def _is_annotated(key: tuple[str, int, str]) -> bool:
    with _annotated_lock:
        if key not in _annotated:
            return False
        _annotated.move_to_end(key)
        return True


def _issue_tags(issue_number) -> tuple[str, str] | None:
    _s = str(issue_number or "").strip().lstrip("#")
    if not is_actionable_issue_number(_s):
        return None
    return f"#{_s}", _s


def _issue_number_int(issue_number):
    _tags = _issue_tags(issue_number)
    return native_issue_number(_tags[1]) if _tags else 0


def _issue_scene_key(repo_key: str, issue_number) -> str | None:
    _tags = _issue_tags(issue_number)
    if not _tags:
        return None
    try:
        from src.api.session_store import get_issue_scene

        _scene = get_issue_scene(repo_key, _tags[0])
        return (_scene[0] if _scene and _scene[0] else "") or "default"
    except Exception as _e:
        log.warning(f"qa gate: issue scene resolve failed {repo_key}/#{issue_number}: {_e}")
        return None


def pipeline_has_qa_node(repo_key: str, issue_number) -> bool:
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config

        _scene_key = _issue_scene_key(repo_key, issue_number)
        if _scene_key is None:
            log.info(f"qa gate: scene unresolved, skip gate {repo_key}/#{issue_number}")
            return False
        _nodes = (get_pipeline_config(_scene_key, repo_key=repo_key) or {}).get("nodes") or []
        for _n in _nodes:
            _nid = str(_n.get("id") or _n.get("tag") or "").strip().lower()
            if _nid == "qa" and _n.get("enabled", True):
                return True
        return False
    except Exception as _e:
        log.warning(f"qa gate: pipeline qa node check failed {repo_key}/#{issue_number}: {_e}")
        return False


_HEAD_PAYLOAD_FIELDS = ("delivery_sha", "_review_head_sha", "review_head_sha",
                        "head_sha", "_qa_verdict_head_sha", "reviewed_head_sha",
                        "_reviewed_head_sha")


def _qa_event_reviewed_head(payload) -> str:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return ""
    if not isinstance(payload, dict):
        return ""
    from src.kernel.sha_snapshot import MIN_SHA_LEN as _min

    for _key in _HEAD_PAYLOAD_FIELDS:
        _val = str(payload.get(_key) or "").strip().lower()
        if len(_val) >= _min:
            return _val
    _ext = payload.get("_env_extra")
    if isinstance(_ext, dict):
        _val = str(_ext.get("GRAPE_REVIEW_HEAD_SHA") or "").strip().lower()
        if len(_val) >= _min:
            return _val
    _pr = payload.get("pull_request") or payload.get("merge_request") or {}
    if isinstance(_pr, dict):
        _head = _pr.get("head") if isinstance(_pr.get("head"), dict) else {}
        _val = str(_head.get("sha") or _pr.get("sha") or "").strip().lower()
        if len(_val) >= _min:
            return _val
    return ""


def _qa_event_pr_number(payload) -> int:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return 0
    if not isinstance(payload, dict):
        return 0
    _candidates = [payload.get("pr_number")]
    for _key in ("pull_request", "merge_request", "object_attributes"):
        _obj = payload.get(_key)
        if isinstance(_obj, dict):
            _candidates.extend((_obj.get("number"), _obj.get("iid")))
    for _v in _candidates:
        _s = str(_v or "").strip().lstrip("#")
        if _s.isdigit() and int(_s) > 0:
            return int(_s)
    return 0


def latest_qa_event(repo_key: str, issue_number) -> dict | None:
    _tags = _issue_tags(issue_number)
    if not _tags:
        return None
    _scene_id = _issue_scene_key(repo_key, issue_number)
    if _scene_id is None:
        log.info(f"qa gate: scene unresolved, skip latest event {repo_key}/#{issue_number}")
        return None
    _default_scene = _scene_id == "default"
    try:
        from src.domains.runtime import public as _runtime_public

        _row = _runtime_public.qa_gate_latest_event_any(
            repo_key, _tags, _scene_id, default_scene=_default_scene)
        if not _row:
            return None
        _structured = None
        if len(_row) > 4 and _row[4]:
            try:
                _parsed = json.loads(_row[4])
                _structured = _parsed if isinstance(_parsed, dict) else None
            except Exception:
                _structured = None
        _failure_info = _fail_info(_row[7]) if len(_row) > 7 and _row[7] else {}
        if _failure_info and str(_row[1] or "").strip().lower() not in (
                "failed", "terminated"):
            from src.domains.runtime.agents.failure_info import (
                failure_info_for_status)
            _failure_info = failure_info_for_status(_row[1], _row[7])
        _reviewed_head = ""
        _pr_number = 0
        if len(_row) > 8 and _row[8]:
            _reviewed_head = _qa_event_reviewed_head(_row[8])
            _pr_number = _qa_event_pr_number(_row[8])
        return {"seq": int(_row[0] or 0), "status": (_row[1] or "").strip(),
                "result": _row[2] or "", "summary": _row[3] or "",
                "structured": _structured,
                "exit_code": _row[5] if len(_row) > 5 else None,
                "duration": _row[6] if len(_row) > 6 else None,
                "failure_info": _failure_info,
                "reviewed_head": _reviewed_head,
                "pr_number": _pr_number}
    except Exception as _e:
        log.warning(f"qa gate: latest qa event query failed {repo_key}/#{issue_number}: {_e}")
        return None


def _qa_strip_descriptive(text: str) -> str:
    text = _QA_DESCRIPTIVE_FAIL_RE.sub("", text)
    return _QA_DESCRIPTIVE_FAIL_EN_RE.sub("", text)


def _qa_regex_hits(pattern, text: str) -> list[str]:
    return list(dict.fromkeys(
        _m.group(0).strip() for _m in pattern.finditer(text) if _m.group(0).strip()))


def _qa_fail_hits(text: str) -> list[str]:
    _hits: list[str] = []
    _hits.extend(_t for _t in _QA_FAIL_TERMS if _t in text)
    _hits.extend(_m.group(0) for _m in _QA_MODIFY_TERM_RE.finditer(text))
    _hits.extend(_w for _w in _QA_FAIL_WORDS if _w in text)
    _hits.extend(_m.group(0).lower() for _m in _QA_FAIL_EN_RE.finditer(text))
    return list(dict.fromkeys(_hits))


_QA_CLAUSE_BOUNDARY_RE = re.compile(r"[，,；;。.\n]")


def _qa_zh_qty(token: str) -> int:
    _section = 0
    _digit = 0
    for _ch in token:
        if _ch in _QA_ZH_DIGITS:
            _digit = _QA_ZH_DIGITS[_ch]
        elif _ch in _QA_ZH_UNITS:
            _section += (_digit or 1) * _QA_ZH_UNITS[_ch]
            _digit = 0
    return _section + _digit


def _qa_qty_value(matched: str) -> int:
    _digits = re.search(r"\d+", matched)
    if _digits:
        return int(_digits.group(0))
    _en = re.search(r"[A-Za-z]+", matched)
    if _en:
        return _QA_QTY_EN.get(_en.group(0).lower(), 1)
    _zh = re.search(r"[零一二三四五六七八九十百千两]+", matched)
    if _zh:
        return _qa_zh_qty(_zh.group(0))
    return 1


def _qa_count_qualified(text: str, match: re.Match) -> bool:
    _lead = _QA_CLAUSE_BOUNDARY_RE.split(text[:match.start()])[-1]
    _rest = _QA_CLAUSE_BOUNDARY_RE.split(text[match.end():])
    _tail = _rest[0]
    if _QA_RESIDUAL_QUALIFIER_RE.search(_lead + _tail):
        return True
    _next = _rest[1] if len(_rest) > 1 else ""
    return bool(
        _next and not _QA_RESIDUAL_DEFECT_RE.search(_next)
        and _QA_NEXT_CLAUSE_ANCHOR_RE.match(_next)
        and _QA_RESIDUAL_QUALIFIER_RE.search(_next))


def _qa_strip_negated_residue(text: str) -> str:
    return _QA_NEGATED_VERIFY_RE.sub(
        "", _QA_NEGATED_UNRESOLVED_RE.sub("", text or ""))


def _qa_span_overlaps(spans: list[tuple[int, int]], match: re.Match) -> bool:
    return any(_s < match.end() and match.start() < _e for _s, _e in spans)


def _qa_defect_closure_qty(sentence: str, match: re.Match) -> int | None:
    _tail = sentence[match.end():]
    _m = _QA_FIXED_QTY_RE.search(_tail)
    if _m:
        return _qa_qty_value(_m.group("fqty"))
    _m = _QA_CLOSED_QTY_LEAD_RE.search(_tail)
    if _m:
        return _qa_qty_value(_m.group("n"))
    _m = _QA_CLOSED_QTY_EN_RE.search(_tail)
    if _m:
        return _qa_qty_value(_m.group("n"))
    return None


def _qa_defect_balance(sentence: str) -> tuple[list[re.Match], int]:
    _neg_spans = [m.span() for m in _QA_NEGATED_VERIFY_RE.finditer(sentence)]
    _counts = [m for m in _QA_RESIDUAL_DEFECT_RE.finditer(sentence)
               if not _qa_count_qualified(sentence, m)
               and not _qa_span_overlaps(_neg_spans, m)]
    if not _counts:
        return _counts, 0
    _residual = 0
    for _m in _counts:
        _qty = _qa_qty_value(_m.group(0))
        _fixed = _qa_defect_closure_qty(sentence, _m)
        _partial = _QA_PARTIAL_OF_QTY_RE.search(sentence[:_m.start()])
        if _partial and (_fixed is not None
                         or _QA_DEFECT_CLOSED_LEAD_RE.search(sentence[:_m.start()])
                         or _QA_DEFECT_CLOSED_TAIL_RE.search(sentence[_m.end():])):
            _residual += max(0, _qty - _qa_qty_value(_partial.group("n")))
            continue
        if _fixed is not None:
            _residual += max(0, _qty - _fixed)
            continue
        if (_QA_DEFECT_CLOSED_LEAD_RE.search(sentence[:_m.start()])
                or _QA_DEFECT_CLOSED_TAIL_RE.search(sentence[_m.end():])):
            continue
        _residual += _qty
    if _residual <= 0:
        _neg_spans = _neg_spans + [
            m.span() for m in _QA_NEGATED_UNRESOLVED_RE.finditer(sentence)]
        _count_spans = [m.span() for m in _counts]
        if any(
            not _qa_span_overlaps(_count_spans, m)
            and not _qa_span_overlaps(_neg_spans, m)
            for m in _QA_DEFECT_UNRESOLVED_RE.finditer(sentence)
        ):
            _residual = 1
    return _counts, _residual


def _qa_predicate_residue_closed(sentence: str, end: int) -> bool:
    _tail = sentence[end:]
    if _QA_NEGATED_VERIFY_RE.search(_tail):
        return True
    return bool(_QA_RESIDUE_POST_CLOSURE_RE.match(_tail))


def _qa_defect_residual(text: str) -> tuple[list[str], bool]:
    _hits: list[str] = []
    _closed = False
    for _sent in re.split(r"\n", text or ""):
        _counts, _residual = _qa_defect_balance(_sent)
        if _residual > 0:
            _hits.extend(_m.group(0).strip() for _m in _counts)
        elif _counts or _QA_NEGATED_VERIFY_RE.search(_sent):
            _closed = True
        for _clause_m in re.finditer(r"[^;；]+", _sent):
            _clause = _clause_m.group(0)
            if _QA_RESIDUAL_DEFECT_RE.search(_clause):
                continue
            _neg_spans = [m.span() for m in _QA_NEGATED_VERIFY_RE.finditer(_clause)]
            _neg_spans += [
                m.span() for m in _QA_NEGATED_UNRESOLVED_RE.finditer(_clause)]
            _standalone = next(
                (m for m in _QA_DEFECT_STANDALONE_OTHER_RE.finditer(_clause)
                 if not _qa_span_overlaps(_neg_spans, m)), None)
            _found = False
            if _standalone:
                _stale_tail = _clause[_standalone.end():]
                _later = _sent[_clause_m.end():]
                if (_QA_NEGATED_VERIFY_RE.search(_stale_tail)
                        or _QA_RESIDUE_POST_CLOSURE_RE.match(_stale_tail)
                        or _QA_DEFECT_CLOSED_TAIL_RE.match(_stale_tail)
                        or _QA_DEFECT_CLOSED_TAIL_RE.match(_later)):
                    _closed = True
                else:
                    _hits.append(_standalone.group(0).strip())
                    _found = True
            for _pm in _QA_RESIDUE_EN_PREDICATE_RE.finditer(_clause):
                if _qa_predicate_residue_closed(_sent, _clause_m.start() + _pm.end()):
                    _closed = True
                else:
                    _hits.append(_pm.group(0).strip())
                    _found = True
            if not _found and _QA_SINGLE_DEFECT_CLOSED_RE.search(_clause):
                _closed = True
    return list(dict.fromkeys(_h for _h in _hits if _h)), _closed


def _qa_strip_closed_defects(text: str) -> str:
    _spans: list[tuple[int, int]] = []
    for _sent_m in re.finditer(r"[^。\n]+", text or ""):
        _sent = _sent_m.group(0)
        _counts, _residual = _qa_defect_balance(_sent)
        if _residual > 0:
            continue
        _spans.extend((_sent_m.start() + _m.start(), _sent_m.start() + _m.end())
                      for _m in _counts)
    if not _spans:
        return text
    _out: list[str] = []
    _last = 0
    for _start, _end in _spans:
        _out.append(text[_last:_start])
        _last = _end
    _out.append(text[_last:])
    return "".join(_out)


def _qa_status_fail_hits(status: str, text: str) -> list[str]:
    return _qa_fail_hits(_qa_strip_descriptive(text or "")) or [status]


def _qa_pass_by_terms(text: str) -> bool:
    return (any(_t in text for _t in _QA_PASS_TERMS)
            or bool(_QA_CONDITION_POSITIVE_RE.search(text))
            or bool(_QA_PASS_EN_RE.search(text)))


def _qa_real_fail_hits(text: str) -> list[str]:
    _hits = _qa_fail_hits(text)
    _hits.extend(_qa_unmet_standard_hits(text))
    _hits.extend(_qa_regex_hits(_QA_PARTIAL_PASS_RE, text))
    _hits.extend(_qa_regex_hits(_QA_FAIL_EN_PREDICATE_RE, text))
    return list(dict.fromkeys(_hits))


def _qa_summary_segment_hits(seg: str, count_text: str) -> list[str]:
    _out = (_qa_regex_hits(_QA_SUMMARY_HARD_RE, seg)
            + _qa_regex_hits(_QA_SUMMARY_FIX_RE, seg))
    return _out or ([count_text] if count_text else [])


def _qa_negation_strip_by_clause(text: str) -> str:
    _parts = _QA_CLAUSE_SEP_RE.split(text)
    _out: list[str] = []
    for _i, _p in enumerate(_parts):
        if _i % 2 == 0:
            _out.append(_QA_NEGATION_RE.sub("", _p))
        else:
            _out.append(_p)
    return "".join(_out)


def _qa_zero_count_residual_verdict(blob: str, zero_spans: list[tuple[int, int]]
                                    ) -> tuple[str, list[str]]:
    _merged: list[tuple[int, int]] = []
    for _s, _e in sorted(zero_spans):
        if _merged and _s <= _merged[-1][1]:
            _merged[-1] = (_merged[-1][0], max(_merged[-1][1], _e))
        else:
            _merged.append((_s, _e))
    _rest = blob
    for _s, _e in reversed(_merged):
        _rest = _rest[:_s] + _rest[_e:]
    _pos_hits = _qa_regex_hits(_QA_RESIDUAL_POSITIVE_RE, _rest)
    if _pos_hits:
        return "fail", _pos_hits
    _unresolved_rest = _QA_NEGATED_UNRESOLVED_RE.sub("", _rest)
    _unresolved_hits = _qa_regex_hits(_QA_UNRESOLVED_RE, _unresolved_rest)
    if _unresolved_hits:
        return "fail", _unresolved_hits
    _rest = _qa_negation_strip_by_clause(_rest)
    _rest, _ = _normalize_qa_text(_rest)
    _rest = _qa_strip_descriptive(_rest)
    _rest = _QA_SUMMARY_LABEL_RE.sub("", _rest)
    _rest_hits = _qa_real_fail_hits(_rest)
    if not _rest_hits:
        _rest_hits = _qa_regex_hits(_QA_SUMMARY_HARD_RE, _rest)
    if not _rest_hits:
        return "pass", []
    return "fail", _rest_hits


def _qa_summary_verdict(blob: str) -> tuple[str | None, list[str]]:
    _events: list[tuple[int, int, int | None]] = []
    for _m in _QA_SUMMARY_COUNT_RE.finditer(blob):
        _events.append((_m.start(), _m.end(),
                        int(_m.group(1)) if _m.group(1) is not None else None))
    for _m in _QA_BRACKET_COUNT_RE.finditer(blob):
        _events.append((_m.start(), _m.end(), int(_m.group("n"))))
    _events.sort(key=lambda _e: _e[0])
    _has_positive = False
    _suggestion_only = False
    _descriptive_exempt = False
    _zero_spans: list[tuple[int, int]] = []

    _pass_scoped = _QA_NEG_PASS_RE.sub("", _qa_strip_descriptive(blob))
    for _i, (_start, _end, _count) in enumerate(_events):
        _count_text = blob[_start:_end].strip()
        if _count is None:
            return "fail", _qa_summary_segment_hits(blob, _count_text)
        if _count <= 0:
            _tail = _QA_ZERO_FIX_TAIL_RE.match(blob, _end)
            if _tail and not _QA_POSITIVE_COUNT_FOLLOW_RE.match(blob, _tail.end()):
                _end = _tail.end()
            _zero_spans.append((_start, _end))
            continue
        _next = _events[_i + 1][0] if _i + 1 < len(_events) else len(blob)
        _seg = blob[_end:_next]
        _seg_wo_desc = _qa_strip_descriptive(_seg)
        _has_desc = _seg_wo_desc != _seg
        if _has_desc:
            _seg_wo_desc = _QA_SUMMARY_LABEL_RE.sub("", _seg_wo_desc)
        if _QA_SUMMARY_HARD_RE.search(_seg_wo_desc):
            return "fail", _qa_summary_segment_hits(_seg_wo_desc, _count_text)
        _seg_real_fail = _qa_real_fail_hits(_seg_wo_desc)
        if _seg_real_fail:
            return "fail", _seg_real_fail
        _has_positive = True
        if _QA_SUMMARY_SUGGEST_RE.search(_seg) or _QA_SUMMARY_SUGGEST_RE.search(_count_text):
            _suggestion_only = True
            continue
        if _has_desc and _qa_pass_by_terms(_pass_scoped):
            _descriptive_exempt = True
            continue
        return "fail", _qa_summary_segment_hits(_seg_wo_desc, _count_text)
    if not _has_positive:
        if _QA_SUMMARY_FIX_RE.search(blob):
            return "fail", _qa_summary_segment_hits(blob, "")
        if _zero_spans:
            return _qa_zero_count_residual_verdict(blob, _zero_spans)
        return None, []
    if _zero_spans:
        _zv, _zh = _qa_zero_count_residual_verdict(blob, _zero_spans)
        if _zv == "fail":
            return "fail", _zh
    return _qa_suggestion_only_verdict(blob, _pass_scoped,
                                       _suggestion_only, _descriptive_exempt)


def _qa_suggestion_only_verdict(blob: str, pass_scoped: str,
                                suggestion_only: bool,
                                descriptive_exempt: bool
                                ) -> tuple[str | None, list[str]]:
    if suggestion_only and _QA_EXPLICIT_PASS_RE.search(blob):
        return "pass", []
    if descriptive_exempt and not suggestion_only and _qa_pass_by_terms(pass_scoped):
        return "pass", []
    return None, []


def _normalize_qa_text(blob: str) -> tuple[str, bool]:
    _normalized = _QA_ZERO_FAIL_RATE_RE.sub("通过", blob)
    _normalized = _QA_ABSENCE_NEG_RELEASE_RE.sub("", _normalized)
    _before_trailing = _normalized
    _normalized = _QA_NEG_TRAILING_RE.sub("", _normalized)
    _normalized = _QA_NEG_CN_TRAILING_RE.sub("", _normalized)
    _normalized = _QA_NEG_CN_LEADING_RE.sub("", _normalized)
    return _normalized, _normalized != _before_trailing


def _check_early_fail_rules(normalized: str, stripped_blob: str) -> tuple[str, list[str]] | None:
    _neg_pass_hits = _qa_neg_pass_hits(normalized)
    if _neg_pass_hits:
        return "fail", _neg_pass_hits
    _unmet_hits = _qa_unmet_standard_hits(normalized)
    if _unmet_hits:
        return "fail", _unmet_hits
    if _QA_PARTIAL_PASS_RE.search(normalized):
        return "fail", _qa_regex_hits(_QA_PARTIAL_PASS_RE, normalized)
    if _QA_FAIL_EN_PREDICATE_RE.search(normalized):
        return "fail", _qa_regex_hits(_QA_FAIL_EN_PREDICATE_RE, normalized)
    _unresolved_text = _QA_NEGATED_UNRESOLVED_RE.sub("", normalized)
    if _QA_UNRESOLVED_RE.search(_unresolved_text):
        return "fail", _qa_regex_hits(_QA_UNRESOLVED_RE, _unresolved_text)
    if _qa_unresolved_items(stripped_blob) > 0:
        return "fail", ["未闭环"]
    if _qa_rework_unresolved_items(stripped_blob) > 0:
        return "fail", ["未闭环"]
    _arrow_hits = _qa_arrow_residual_hits(stripped_blob)
    if _arrow_hits:
        return "fail", _arrow_hits
    return None


def _strip_closed_and_negation(normalized: str) -> tuple[str, bool]:
    _closed_context = bool(_QA_CLOSED_CTX_RE.search(normalized)
                           or _QA_CLOSED_LEAD_RE.search(normalized)
                           or _QA_CLOSED_REWORK_RE.search(normalized))
    _normalized = _QA_CLOSED_CTX_RE.sub("", normalized)
    _normalized = _QA_CLOSED_LEAD_RE.sub("", _normalized)
    _normalized = _QA_CLOSED_REWORK_RE.sub("", _normalized)
    _normalized = _QA_NEGATION_RE.sub("", _normalized)
    return _normalized, _closed_context


def _classify_qa_text_detail(blob: str) -> tuple[str, list[str]]:
    blob = (blob or "").translate(_FULLWIDTH_DIGIT_MAP)
    blob = _qa_normalize_arrow_convergence(blob)
    blob = _QA_NOT_MERGED_RE.sub("", blob)
    try:
        from src.api.review_format_gate import is_format_only_review

        if is_format_only_review(blob):
            log.info("qa gate: format-only Required downgraded to Consider")
            return "pass", []
    except Exception as _fmt_e:
        log.warning(f"qa gate: format-only review check failed: {_fmt_e}")
    _arrow_hits = _qa_arrow_residual_hits(blob)
    if _arrow_hits:
        return "fail", _arrow_hits
    _summary_verdict, _summary_hits = _qa_summary_verdict(blob)
    if _summary_verdict is not None:
        return _summary_verdict, (_summary_hits if _summary_verdict == "fail" else [])
    if _QA_MODIFY_TERM_RE.search(_QA_MODIFY_NEG_RE.sub("", blob)):
        return "fail", ["需修改"]
    blob = _qa_strip_descriptive(blob)
    _normalized, _zero_by_trailing = _normalize_qa_text(blob)
    _early = _check_early_fail_rules(_normalized, blob)
    if _early is not None:
        return _early
    _pre_strip = _normalized
    _normalized, _closed_context = _strip_closed_and_negation(_normalized)
    _keyword_hits = _qa_summary_keyword_hits(_normalized)
    if _keyword_hits:
        return "fail", _keyword_hits
    _fail_hits = _qa_fail_hits(
        _qa_strip_closed_defects(_qa_strip_negated_residue(_normalized)))
    if _fail_hits:
        return "fail", _fail_hits
    _residual_hits, _defect_closed = _qa_defect_residual(_pre_strip)
    _closed_context = _closed_context or _defect_closed
    if _residual_hits:
        return "fail", _residual_hits
    if _closed_context or _zero_by_trailing or _QA_ABSENCE_RE.search(blob):
        return "pass", []
    if _qa_pass_by_terms(_normalized):
        return "pass", []
    return "unknown", []


def _classify_qa_text(blob: str) -> str:
    return _classify_qa_text_detail(blob)[0]


_STRUCTURED_VERDICT_KEYS = ("verdict", "qa_verdict", "result_verdict")
_VERDICT_PASS_TOKENS = ("pass", "passed", "ok", "approve", "approved",
                        "success", "succeeded", "通过", "已通过")
_VERDICT_FAIL_TOKENS = ("fail", "failed", "failure", "reject", "rejected",
                        "block", "blocked", "不通过", "未通过", "失败", "驳回")
_VERDICT_SKIPPED_TOKENS = ("skipped", "skip", "cleared", "clear")

_QA_EXPLICIT_VERDICT_RE = re.compile(
    r"(?<![A-Za-z0-9_])verdict\s*[=:：]\s*"
    r"(?P<v>pass(?:ed)?|fail(?:ed)?|skipped|cleared|clear)(?![A-Za-z0-9_])",
    re.IGNORECASE)


def _explicit_text_verdict(text: str) -> tuple[str | None, str]:
    _m = _QA_EXPLICIT_VERDICT_RE.search(text or "")
    if not _m:
        return None, ""
    _tok = (_m.group("v") or "").strip().lower()
    if _tok.startswith("pass"):
        return "pass", _tok
    if _tok.startswith("fail"):
        return "fail", _tok
    return SKIPPED_DEGRADED, _tok


def _normalize_verdict_token(value) -> str | None:
    _s = str(value or "").strip().lower()
    if not _s:
        return None
    if _s in _VERDICT_PASS_TOKENS:
        return "pass"
    if _s in _VERDICT_FAIL_TOKENS:
        return "fail"
    if _s in _VERDICT_SKIPPED_TOKENS:
        return SKIPPED_DEGRADED
    return None


def _qa_verdict_with_source(status: str, text: str,
                            structured: dict | None = None
                            ) -> tuple[str, str, str, list[str]]:
    _st = (status or "").strip().lower()
    _raw = (text or "").strip()
    if _st in ("failed", "failure", "error", "cancelled", "canceled"):
        return "fail", _raw, "status", _qa_status_fail_hits(_st, _raw)
    if _st in _SKIPPED_STATUSES:
        return SKIPPED_DEGRADED, _raw, "status", []
    if _st in ("running", "dispatched", "pending", "queued"):
        return "unknown", _raw, "status", []
    if _st not in ("", "completed", "success", "succeeded"):
        return "unknown", _raw, "status", []

    _structured_conclusion = ""
    _next_step = ""
    _explicit = None
    if isinstance(structured, dict):
        _structured_conclusion = str(structured.get("conclusion") or "").strip()
        _next_step = str(structured.get("next_step") or "").strip().lower()
        for _key in _STRUCTURED_VERDICT_KEYS:
            _explicit = _normalize_verdict_token(structured.get(_key))
            if _explicit:
                break

    _blob = _structured_conclusion or _raw
    _explicit_text = _raw
    _text_explicit, _text_token = _explicit_text_verdict(_raw)
    if not _text_explicit and _structured_conclusion:
        _text_explicit, _text_token = _explicit_text_verdict(_structured_conclusion)
        if _text_explicit:
            _explicit_text = _structured_conclusion

    if _text_explicit:
        _verdict = _text_explicit
        _source = "explicit"
        if _explicit and _explicit != _text_explicit:
            log.warning(f"qa gate: text verdict={_text_token} conflicts with "
                        f"structured verdict {_explicit}; explicit text wins")
        _explicit_hits: list[str] = []
        if _verdict == "fail":
            _, _text_hits = _classify_qa_text_detail(_blob) if _blob else ("unknown", [])
            _explicit_hits = list(_text_hits) or [_text_token]
        return _verdict, _explicit_text, _source, _explicit_hits

    _text_verdict, _hits = (_classify_qa_text_detail(_blob) if _blob
                            else ("unknown", []))

    if _explicit:
        _verdict = _explicit
        _source = "structured"
        if _text_verdict in ("pass", "fail") and _text_verdict != _explicit:
            log.warning(f"qa gate: structured verdict {_explicit} conflicts with "
                        f"conclusion text ({_text_verdict}); verdict wins")
    elif _text_verdict != "unknown":
        _verdict = _text_verdict
        _source = "text"
    elif _qa_skipped_degraded(_blob, structured):
        _verdict = SKIPPED_DEGRADED
        _source = "skipped"
    elif _next_step.startswith("a2a_coding"):
        _verdict = "fail"
        _source = "next_step"
    else:
        _verdict = "unknown"
        _source = "unknown"

    if (_verdict in ("pass", "fail") and _next_step.startswith("a2a_coding")
            and _verdict == "pass"):
        log.warning("qa gate: next_step suggests a2a_coding but verdict is pass; "
                    "verdict wins (next_step ignored)")
    if _verdict == "fail" and not _hits:
        _hits = _qa_fail_hits(_qa_strip_descriptive(_blob))
    if _verdict == "fail" and not _hits:
        _hits = [_next_step] if _source == "next_step" else [_source or "fail"]
    return _verdict, _blob, _source, _hits


def _qa_verdict_source(status: str, text: str,
                       structured: dict | None = None) -> tuple[str, str]:
    _verdict, _blob, _source, _hits = _qa_verdict_with_source(
        status, text, structured)
    return _verdict, _blob


def _qa_skipped_degraded(blob: str, structured: dict | None) -> bool:
    if isinstance(structured, dict):
        for _k in _SKIPPED_STRUCTURED_KEYS:
            if structured.get(_k):
                return True
        _v = str(structured.get("verdict") or structured.get("verdict_state")
                 or "").strip().lower()
        if _v in _SKIPPED_VERDICT_VALUES:
            return True
    _low = (blob or "").lower()
    return any(_t in _low for _t in _SKIPPED_TERMS)


def _issue_gate_state(repo_key: str, issue_number) -> tuple[str, str, str] | None:
    _tags = _issue_tags(issue_number)
    if not _tags:
        return None
    try:
        from src.api.session_store import _issue_num_or_ident
        from src.domains.runtime import public as _runtime_public

        _num = _issue_num_or_ident(_tags[1])
        if not _num:
            return None
        _row = _runtime_public.read_one_any("issue_gate_state_row", (repo_key, _num))
        if not _row:
            return None
        return (str(_row[0] or "").strip().lower(),
                str(_row[1] or "").strip().lower(),
                str(_row[2] or "").strip())
    except Exception as _e:
        log.warning(f"qa gate: issue state read failed "
                    f"{repo_key}/#{issue_number}: {_e}")
        return None


def _issue_terminal_status(repo_key: str, issue_number) -> str:
    _state = _issue_gate_state(repo_key, issue_number)
    if not _state:
        return ""
    _st, _stage, _ = _state
    if _st in _TERMINAL_ISSUE_STATUSES or _st == "done":
        return _st
    if _stage == "done":
        return "done"
    return ""


def _qa_event_created_at(seq) -> str:
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return ""
    if _seq <= 0:
        return ""
    try:
        from src.domains.runtime import public as _runtime_public
        _row = _runtime_public.read_one_any("qa_gate_event_created_at", (_seq,))
        return str(_row[0] or "").strip() if _row else ""
    except Exception as _e:
        log.warning(f"qa gate: qa event time read failed seq={_seq}: {_e}")
        return ""


def _time_le(left, right) -> bool:
    try:
        from src.kernel.time_utils import parse_event_time
        return parse_event_time(left) <= parse_event_time(right)
    except Exception:
        return str(left or "").strip() <= str(right or "").strip()


_INFRA_CAUSE_LABELS = frozenset(("sandbox_evict", "engine_crash", "daemon_shutdown"))
_INFRA_SIGNAL_RE = re.compile(r"\b(SIGHUP|SIGKILL|SIGTERM)\b", re.IGNORECASE)
_INFRA_CAUSE_RE = re.compile(r"cause=([a-z_]+)", re.IGNORECASE)
_INFRA_DURATION_RE = re.compile(
    r"duration\s*[=:≈~]?\s*([0-9]+(?:\.[0-9]+)?)\s*s?", re.IGNORECASE)
_INFRA_TEXT_STRIP_RES = (
    re.compile(r"^\s*(?:failed|failure|error|cancelled|canceled)\b", re.IGNORECASE),
    re.compile(r"任务失败|执行失败"),
    re.compile(r"exit_code\s*[=:]\s*-?\d+", re.IGNORECASE),
    re.compile(r"killed_by\s*=\s*\w+", re.IGNORECASE),
    re.compile(r"cause\s*=\s*[a-z_]+", re.IGNORECASE),
    re.compile(r"duration\s*[=:≈~]?\s*[0-9.]+\s*s?", re.IGNORECASE),
    re.compile(r"\b(?:SIGHUP|SIGKILL|SIGTERM)\b", re.IGNORECASE),
    re.compile(r"agent\s*=\s*[^\s)]+", re.IGNORECASE),
    re.compile(r"signal\s*\(?-?\d+\)?", re.IGNORECASE),
    re.compile(r"(?:任务被)?系统重启\s*/\s*停机中断[^。\n|]*", re.IGNORECASE),
    re.compile(r"server\s+shutdown\s*/\s*restart", re.IGNORECASE),
    re.compile(r"请(?:人工确认后)?重派(?:（redispatch）)?", re.IGNORECASE),
    re.compile(r"可能未完成(?:或有部分产出)?", re.IGNORECASE),
)


def _fail_info(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _duration_from_text(text) -> float | None:
    m = _INFRA_DURATION_RE.search(str(text or ""))
    if not m:
        return None
    try:
        return float(m.group(1))
    except (TypeError, ValueError):
        return None


def detect_qa_infra_termination(status: str, text: str = "",
                                structured: dict | None = None,
                                failure_info: dict | None = None,
                                exit_code=None, duration=None) -> dict:
    out = {"infra": False, "policy_blocked": False, "cause": "", "signal": "",
           "duration": None, "reason_code": ""}
    _st = (status or "").strip().lower()
    if _st not in ("failed", "failure", "error"):
        return out
    _struct = structured if isinstance(structured, dict) else {}
    info = _fail_info(failure_info)
    _struct_info = _fail_info(_struct.get("failure_info"))
    for _k, _v in _struct_info.items():
        info.setdefault(_k, _v)
    for _k in ("cause", "signal", "exit_code", "duration", "message", "error_type"):
        if info.get(_k) is None and _struct.get(_k) is not None:
            info[_k] = _struct.get(_k)
    if is_policy_blocked(
            text, info.get("error_code"), info.get("message"),
            info.get("error_type"), _struct.get("error_code"),
            _struct.get("message"), _struct.get("error_type")):
        out["policy_blocked"] = True
        return out
    if (str(info.get("error_type") or "") == "WorkspaceSetupError"
            or str(info.get("phase") or "") == "workspace"
            or info.get("repo_state_fault")
            or str(info.get("failure_category") or "") == "repo_state"):
        return out
    cause = str(info.get("cause") or "").strip().lower()
    if cause not in _INFRA_CAUSE_LABELS:
        cause = ""
    for chunk in (text, info.get("message"), info.get("error_type"),
                  _struct.get("message"), _struct.get("error_type")):
        if cause:
            break
        m = _INFRA_CAUSE_RE.search(str(chunk or ""))
        if m and m.group(1).lower() in _INFRA_CAUSE_LABELS:
            cause = m.group(1).lower()
    signal = ""
    for chunk in (text, info.get("message"), info.get("error_type"),
                  _struct.get("message"), _struct.get("error_type")):
        m = _INFRA_SIGNAL_RE.search(str(chunk or ""))
        if m:
            signal = m.group(1).upper()
            break
    ec = info.get("exit_code")
    if ec is None:
        ec = exit_code
    negative = False
    try:
        negative = ec is not None and int(ec) < 0
    except (TypeError, ValueError):
        negative = False
    if not (cause or signal or negative):
        return out
    if cause:
        reason_code = f"infra.{cause}"
    elif signal:
        reason_code = f"infra.signal.{signal.lower()}"
    else:
        reason_code = f"infra.exit_code.{int(ec)}"
    dur = duration
    if dur is None:
        dur = info.get("duration")
    if dur is None:
        dur = _duration_from_text(text)
    out.update(infra=True, cause=cause, signal=signal, duration=dur,
               reason_code=reason_code)
    return out


def _qa_has_review_finding(structured: dict | None, text: str) -> bool:
    if isinstance(structured, dict):
        if str(structured.get("conclusion") or "").strip():
            return True
        if str(structured.get("next_step") or "").strip().lower().startswith("a2a_coding"):
            return True
    cleaned = str(text or "")
    for _pat in _INFRA_TEXT_STRIP_RES:
        cleaned = _pat.sub(" ", cleaned)
    cleaned = cleaned.strip(" \t\r\n;；,，.。|()（）[]【】")
    if not cleaned:
        return False
    try:
        return _classify_qa_text(cleaned) != "unknown"
    except Exception:
        return False


def evaluate_qa_conclusion(status: str, text: str,
                           structured: dict | None = None,
                           failure_info: dict | None = None,
                           exit_code=None, duration=None) -> dict:
    _st = (status or "").strip().lower()
    if _st in ("failed", "failure", "error"):
        _infra = detect_qa_infra_termination(
            status, text, structured=structured, failure_info=failure_info,
            exit_code=exit_code, duration=duration)
        if _infra.get("policy_blocked"):
            return {"verdict": QA_VERDICT_POLICY_BLOCKED, "infra": None,
                    "source": "policy", "hit_terms": [],
                    "mustfix_unresolved": 0, "mustfix_summary": ""}
        if _infra.get("infra") and not _qa_has_review_finding(structured, text):
            return {"verdict": QA_VERDICT_INFRA_ERROR, "infra": _infra,
                    "source": "infra", "hit_terms": [],
                    "mustfix_unresolved": 0, "mustfix_summary": ""}
        return {"verdict": "fail", "infra": None, "source": "status",
                "hit_terms": _qa_status_fail_hits(_st, text),
                "mustfix_unresolved": count_unresolved_required(text),
                "mustfix_summary": summarize_unresolved_required(text)}
    _verdict, _blob, _source, _hits = _qa_verdict_with_source(
        status, text, structured=structured)
    _mustfix = count_unresolved_required(_blob)
    _mustfix_summary = summarize_unresolved_required(_blob) if _mustfix else ""
    if _verdict == "pass" and _mustfix > 0:
        _verdict = QA_VERDICT_PASS_WITH_MUSTFIX
    return {"verdict": _verdict, "infra": None, "source": _source,
            "hit_terms": _hits,
            "mustfix_unresolved": _mustfix, "mustfix_summary": _mustfix_summary}


_QA_DISPATCH_CONCLUSIVE_STATUSES = frozenset(
    {"completed", "success", "succeeded", *_SKIPPED_STATUSES})
_QA_DISPATCH_FAILURE_STATUSES = frozenset(
    {"failed", "failure", "error", "cancelled", "canceled", "superseded",
     "terminated", "timeout_failed"})
_QA_DISPATCH_TERMINAL_STATUSES = (_QA_DISPATCH_CONCLUSIVE_STATUSES
                                  | _QA_DISPATCH_FAILURE_STATUSES)


def _structured_verdict_of(structured) -> str:
    if not isinstance(structured, dict):
        return ""
    for _key in _STRUCTURED_VERDICT_KEYS:
        _verdict = _normalize_verdict_token(structured.get(_key))
        if _verdict:
            return _verdict
    return ""


def evaluate_dispatch_qa_conclusion(status: str, text: str,
                                    structured: dict | None = None,
                                    failure_info: dict | None = None,
                                    exit_code=None, duration=None) -> dict:
    _st = (status or "").strip().lower()
    if _st not in _QA_DISPATCH_TERMINAL_STATUSES:
        return {"verdict": "unknown", "infra": None, "source": "status",
                "hit_terms": [], "mustfix_unresolved": 0, "mustfix_summary": "",
                "conclusive": False,
                "basis": f"status={_st or '-'} is not a terminal QA event"}
    if _st in _QA_DISPATCH_FAILURE_STATUSES:
        _verdict = _structured_verdict_of(structured)
        if _verdict:
            return {"verdict": _verdict, "infra": None, "source": "structured",
                    "hit_terms": [], "mustfix_unresolved": 0,
                    "mustfix_summary": "", "conclusive": True, "basis": ""}
        _infra = detect_qa_infra_termination(
            status, "", structured=structured, failure_info=failure_info,
            exit_code=exit_code, duration=duration)
        if _infra.get("policy_blocked"):
            return {"verdict": QA_VERDICT_POLICY_BLOCKED, "infra": None,
                    "source": "policy", "hit_terms": [],
                    "mustfix_unresolved": 0, "mustfix_summary": "",
                    "conclusive": True, "basis": ""}
        if _infra.get("infra") and not _qa_has_review_finding(structured, ""):
            return {"verdict": QA_VERDICT_INFRA_ERROR, "infra": _infra,
                    "source": "infra", "hit_terms": [],
                    "mustfix_unresolved": 0, "mustfix_summary": "",
                    "conclusive": True, "basis": ""}
        return {"verdict": "unknown", "infra": None,
                "source": "no_structured_verdict", "hit_terms": [],
                "mustfix_unresolved": 0, "mustfix_summary": "",
                "conclusive": False,
                "basis": (f"status={_st} terminal failure session has no "
                          "structured verdict")}
    _result = evaluate_qa_conclusion(
        status, text, structured=structured, failure_info=failure_info,
        exit_code=exit_code, duration=duration)
    _result.update(conclusive=True, basis="")
    return _result


def _verdict_consistent_reason(verdict: str, text: str) -> str:
    _t = " ".join((text or "").split())
    if verdict not in ("pass", "fail"):
        return _t
    if not _t:
        return "通过" if verdict == "pass" else "未通过"
    _excerpt = _t[:300]
    _explicit, _ = _explicit_text_verdict(_excerpt)
    _text_verdict = _explicit or _classify_qa_text(_excerpt)
    if _explicit and _explicit == verdict:
        return _excerpt
    if _text_verdict in ("pass", "fail") and _text_verdict != verdict:
        log.warning(f"qa gate: body/verdict mismatch (verdict={verdict}, "
                    f"text={_text_verdict}); fall back to verdict authoritative value")
        return "通过（详见 QA 事件原文）" if verdict == "pass" else "未通过（详见 QA 事件原文）"
    return _excerpt


def classify_qa_conclusion(status: str, text: str,
                           structured: dict | None = None,
                           failure_info: dict | None = None,
                           exit_code=None, duration=None) -> str:
    return evaluate_qa_conclusion(
        status, text, structured=structured, failure_info=failure_info,
        exit_code=exit_code, duration=duration).get("verdict") or "unknown"

def qa_gate_check(repo_key: str, issue_number) -> dict:
    _result = {"blocked": False, "qa_present": False, "event_seq": 0,
               "policy_blocked": False, "status": "", "conclusion": "",
               "conclusion_text": "", "verdict": "", "verdict_source": "",
               "reason": "", "reason_code": "",
               "infra_cause": "", "duration": None, "terminal": False,
               "skip_reason": "", "reviewed_head": "", "pr_number": 0,
               "hit_terms": [], "mustfix_unresolved": 0, "mustfix_summary": ""}
    try:
        if not _issue_tags(issue_number):
            return _result
        _result["qa_present"] = pipeline_has_qa_node(repo_key, issue_number)
        _state = _issue_gate_state(repo_key, issue_number)
        _completed_at = _state[2] if _state else ""
        _terminal = ""
        if _state:
            _row_status, _row_stage, _ = _state
            if _row_status in _TERMINAL_ISSUE_STATUSES or _row_status == "done":
                _terminal = _row_status
            elif _row_stage == "done":
                _terminal = "done"
        if _terminal:
            _result["terminal"] = True
            _result["conclusion"] = _result["verdict"] = SKIPPED_TERMINAL
            _result["skip_reason"] = f"issue status={_terminal}"
            log.info(f"qa gate: skip terminal issue {repo_key}/#{issue_number} "
                     f"(status={_terminal})")
            return _result
        if not _result["qa_present"]:
            return _result
        _evt = latest_qa_event(repo_key, issue_number)
        if not _evt:
            return _result
        _result.update(event_seq=_evt.get("seq") or 0, status=_evt.get("status") or "",
                       reviewed_head=_evt.get("reviewed_head") or "",
                       pr_number=_evt.get("pr_number") or 0)
        if _completed_at:
            _qa_created = _qa_event_created_at(_result["event_seq"])
            if _qa_created and _time_le(_qa_created, _completed_at):
                _result["reason"] = (f"latest qa event older than issue completion "
                                     f"(qa={_qa_created}, completed={_completed_at})")
                log.info(f"qa gate: stale qa event skipped {repo_key}/#{issue_number} "
                         f"(seq={_result['event_seq']})")
                return _result
        _eval = evaluate_qa_conclusion(
            _result["status"], _evt.get("result") or "",
            structured=_evt.get("structured"),
            failure_info=_evt.get("failure_info"),
            exit_code=_evt.get("exit_code"), duration=_evt.get("duration"))
        _verdict = _eval.get("verdict") or "unknown"
        _result["mustfix_unresolved"] = int(_eval.get("mustfix_unresolved") or 0)
        _result["mustfix_summary"] = str(_eval.get("mustfix_summary") or "")
        _conclusion_text = _qa_verdict_source(
            _result["status"], _evt.get("result") or "",
            structured=_evt.get("structured"))[1]
        _result["conclusion"] = _verdict
        _result["conclusion_text"] = _conclusion_text
        _result["verdict_source"] = _eval.get("source") or ""
        _result["hit_terms"] = list(_eval.get("hit_terms") or [])
        if _verdict == QA_VERDICT_INFRA_ERROR:
            _infra = _eval.get("infra") or {}
            _result.update(reason_code=_infra.get("reason_code") or "",
                           infra_cause=_infra.get("cause") or "",
                           duration=_infra.get("duration"))
            log.info(f"qa gate: infra_error (retryable) "
                     f"{repo_key}/#{issue_number} seq={_result['event_seq']} "
                     f"reason_code={_result['reason_code'] or '-'}")
        _result["verdict"] = _verdict
        if _verdict == QA_VERDICT_POLICY_BLOCKED:
            _result["policy_blocked"] = True
            _result["reason_code"] = QA_POLICY_BLOCKED_REASON
            _result["reason"] = "platform policy blocked (not a QA review finding)"
            log.info(f"qa gate: policy_blocked (not QA fail) "
                     f"{repo_key}/#{issue_number} seq={_result['event_seq']}")
        elif _verdict == "fail":
            _reason = _verdict_consistent_reason(_verdict, _conclusion_text)
            _result["blocked"] = True
            _result["reason"] = _reason or f"qa {_result['status']}"
            log.info(f"qa gate: blocked {repo_key}/#{issue_number} "
                     f"(seq={_result['event_seq']}, status={_result['status']})")
        elif _verdict == SKIPPED_DEGRADED:
            _structured = _evt.get("structured") if isinstance(_evt.get("structured"), dict) else {}
            _basis = (_structured.get("degraded_basis")
                      or _structured.get("skip_reason")
                      or " ".join((_evt.get("result") or "").split()))
            _result["skip_reason"] = str(_basis or "")[:300]
            log.info(f"qa gate: skipped_degraded (not blocked) "
                     f"{repo_key}/#{issue_number} basis={_result['skip_reason'][:60]}")
        return _result
    except Exception as _e:
        log.warning(f"qa gate: check failed (fail-open) {repo_key}/#{issue_number}: {_e}")
        return _result


def gate_or_annotate(repo_key: str, issue_number, pr_number: int = 0,
                     node_failure: dict | None = None) -> dict:
    _info = qa_gate_check(repo_key, issue_number)
    _annotate_info = None
    if node_failure:
        if str(_info.get("conclusion") or "") in (
                QA_VERDICT_INFRA_ERROR, QA_VERDICT_POLICY_BLOCKED):
            _why = ("infra_error (retryable)"
                    if str(_info.get("conclusion") or "") == QA_VERDICT_INFRA_ERROR
                    else "policy_blocked (not a review finding)")
            log.info(f"qa gate: node failure is {_why}, "
                     f"skip fail annotation {repo_key}/#{issue_number} "
                     f"reason_code={_info.get('reason_code') or '-'}")
            return _info
        _annotate_info = dict(_info or {})
        _annotate_info["conclusion"] = "fail"
        if not _annotate_info.get("reason"):
            _annotate_info["reason"] = (node_failure.get("reason")
                                        or "qa 节点失败")
        _annotate_info["reason"] = _verdict_consistent_reason(
            "fail", _annotate_info.get("reason") or "qa 节点失败")
        if not _annotate_info.get("status"):
            _annotate_info["status"] = node_failure.get("status") or ""
    elif _info.get("blocked"):
        _annotate_info = _info
    if _annotate_info is not None:
        try:
            annotate_qa_failure(repo_key, issue_number, _annotate_info,
                                pr_number=pr_number)
        except Exception as _e:
            log.warning(f"qa gate: annotate via guard failed "
                        f"{repo_key}/#{issue_number}: {_e}")
    return _info


def collect_qa_gate_blockers(repo_key: str, issue_numbers) -> dict:
    _failures: list[dict] = []
    _blocks: list[dict] = []
    for _num in issue_numbers or []:
        try:
            _info = qa_gate_check(repo_key, _num)
        except Exception as _e:
            log.warning(f"qa gate: collect gate check failed (fail-open) "
                        f"{repo_key}/#{_num}: {_e}")
            continue
        if _info.get("blocked"):
            _failures.append({"issue": _num, "info": _info})
        if _info.get("policy_blocked"):
            _blocks.append({"issue": _num, "info": _info})
    return {"failures": _failures, "policy_blocks": _blocks}


def collect_qa_failures(repo_key: str, issue_numbers) -> list[dict]:
    return collect_qa_gate_blockers(repo_key, issue_numbers)["failures"]


def collect_qa_policy_blocks(repo_key: str, issue_numbers) -> list[dict]:
    return collect_qa_gate_blockers(repo_key, issue_numbers)["policy_blocks"]


def annotate_qa_failures(repo_key: str, failures, pr_number: int = 0) -> None:
    for _f in failures or []:
        try:
            annotate_qa_failure(repo_key, _f.get("issue"), _f.get("info") or {},
                                pr_number=pr_number)
        except Exception as _e:
            log.warning(f"qa gate: annotate batch failed "
                        f"{repo_key}/#{_f.get('issue')}: {_e}")


def _pr_head_sha(pr: dict) -> str:
    if not isinstance(pr, dict):
        return ""
    _head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    return str(_head.get("sha") or pr.get("head_sha") or "").strip().lower()


def _issue_inflight_pr(repo_key: str, issue_number, head_sha: str = "") -> int:
    _num = _issue_number_int(issue_number)
    if not _num:
        return 0
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import VcsApiClient
        from src.domains.runtime.vcs.issue_ref_filter import extract_pr_issue_nums
        from src.domains.mgmt.user.db import get_repo_token_for

        _provider, _owner, _repo = parse_repo_key(repo_key)
        if not _owner or not _repo:
            return 0
        _token = get_repo_token_for(repo_key=repo_key) or ""
        if not _token:
            return 0
        _prs = VcsApiClient(_provider, _token, _owner, _repo).list_prs(state="open")
        if isinstance(_prs, dict) or not isinstance(_prs, list):
            return 0
        _matches = []
        for _p in _prs:
            if isinstance(_p, dict) and _num in extract_pr_issue_nums(_p):
                _matches.append(_p)
        if not _matches:
            return 0
        if head_sha:
            _head = str(head_sha or "").strip().lower()
            _by_head = [_p for _p in _matches
                        if _pr_head_sha(_p) and (
                            _pr_head_sha(_p).startswith(_head)
                            or _head.startswith(_pr_head_sha(_p)))]
            if len(_by_head) == 1:
                _matches = _by_head
        if len(_matches) != 1:
            return 0
        for _v in (_matches[0].get("number"), _matches[0].get("iid")):
            _s = str(_v or "").strip().lstrip("#")
            if _s.isdigit() and int(_s) > 0:
                return int(_s)
        return 0
    except (TypeError, ValueError, KeyError, IndexError) as _e:
        log.warning(f"qa gate: inflight pr resolve skipped {repo_key}/#{issue_number}: {_e}")
        return 0


def _pr_link(repo_key: str, pr_number: int) -> str:
    if not pr_number:
        return ""
    from src.kernel.repo_key import pr_web_url
    try:
        return pr_web_url(repo_key, pr_number)
    except Exception:
        return ""


def _annotation_token(seq: int, status: str, reason: str) -> str:
    _h = hashlib.md5(f"{status}|{reason}".encode("utf-8")).hexdigest()[:8]
    return f"{_QA_ANNOTATION_MARKER} seq={seq} hash={_h} -->"


def _annotation_exists(client, issue_number: int, token: str) -> bool:
    try:
        _comments = client.list_issue_comments(issue_number)
    except Exception as _e:
        log.info(f"qa gate: list comments failed, skip remote dedupe: {_e}")
        return False
    if not isinstance(_comments, list):
        return False
    for _c in _comments:
        _body = _c.get("body") if isinstance(_c, dict) else ""
        if _body and token in str(_body):
            return True
    return False


_MANUAL_OVERRIDE_ACTIONS = {
    "pass": ("completed", "verdict=PASS"),
    "fail": ("completed", "verdict=FAIL"),
    "clear": ("completed", "verdict=SKIPPED"),
}
MANUAL_QA_VERDICTS = frozenset(_MANUAL_OVERRIDE_ACTIONS)


def override_qa_conclusion(repo_key: str, issue_number, verdict: str,
                           reason: str = "", actor: str = "",
                           pr_number: int = 0) -> dict:
    _tags = _issue_tags(issue_number)
    _action = (verdict or "").strip().lower()
    if not _tags or _action not in _MANUAL_OVERRIDE_ACTIONS:
        return {"ok": False, "seq": 0, "reason": "invalid_argument"}
    _reason = (reason or "").strip()
    if not _reason:
        return {"ok": False, "seq": 0, "reason": "reason_required"}
    _status, _marker = _MANUAL_OVERRIDE_ACTIONS[_action]
    _scene = _issue_scene_key(repo_key, issue_number) or ""
    _actor = (actor or "manual").strip()
    _pr = int(pr_number or 0)
    _text = (f"{_marker}（人工{_action} QA 结论）actor={_actor} "
             f"reason={_reason}")
    _payload = {"issue_number": _tags[1], "manual_qa_override": True,
                "override_action": _action, "actor": _actor, "reason": _reason}
    if _pr:
        _payload["pr_number"] = _pr
    try:
        from src.domains.runtime.event_store import append_event
        _seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=f"manual qa verdict {_action}",
            issue_id=_tags[0], agent_type="qa", source="manual", actor=_actor,
            summary=f"QA 结论人工{_action}", payload=_payload, status=_status,
            result=_text, scene_id=_scene, entity_type="issue")
    except Exception as _e:
        log.warning(f"qa gate: override persist failed {repo_key}/#{issue_number}: {_e}")
        return {"ok": False, "seq": 0, "reason": "persist_failed"}
    _seq = abs(int(_seq or 0))
    if _seq <= 0:
        return {"ok": False, "seq": 0, "reason": "persist_failed"}
    log.info(f"qa gate: manual override {_action} {repo_key}/#{issue_number} "
             f"seq={_seq} actor={_actor}")
    return {"ok": True, "seq": _seq, "action": _action, "actor": _actor,
            "issue_number": _tags[1], "pr_number": _pr}


def annotate_qa_failure(repo_key: str, issue_number, qa_info: dict,
                        pr_number: int = 0) -> str:
    try:
        _num = _issue_number_int(issue_number)
        _seq = int((qa_info or {}).get("event_seq") or 0)
        if not _num:
            return "skipped"
        _verdict = str((qa_info or {}).get("conclusion") or "").strip().lower()
        if _verdict not in ("pass", "fail"):
            _verdict = "fail"
        _reason = _verdict_consistent_reason(
            _verdict,
            (qa_info or {}).get("reason")
            or ("通过" if _verdict == "pass" else "qa 未通过"))
        _status = (qa_info or {}).get("status") or ""
        _token = _annotation_token(_seq, _status, _reason)
        _key = (repo_key, _num, _token)
        if _is_annotated(_key):
            return "skipped"
        _pr = int(pr_number or 0) or int((qa_info or {}).get("pr_number") or 0)
        if not _pr:
            _pr = _issue_inflight_pr(repo_key, _num,
                                     (qa_info or {}).get("reviewed_head") or "")
        if _verdict == "pass":
            _header = "[Grape QA Gate] ✅ QA 已通过，Issue 可按原逻辑自动关闭。"
        else:
            _header = "[Grape QA Gate] ⚠️ QA 未通过，Issue 暂不自动关闭。"
        _lines = [
            _header,
            "",
            f"- QA 结论：{_reason}",
            f"- QA 事件：seq {_seq}（status={_status or 'unknown'}）",
        ]
        if _pr:
            _link = _pr_link(repo_key, _pr)
            _lines.append(f"- 关联 PR：#{_pr}" + (f"（{_link}）" if _link else ""))
        else:
            _lines.append("- 关联 PR：未关联（当前 Issue 无唯一在途 PR）")
        _lines.append("")
        if _verdict == "pass":
            _lines.append("QA 已通过，按原逻辑自动关闭。")
        else:
            _lines.append("请完成整改并重新通过 QA 验证；QA 通过后将按原逻辑自动关闭。")
        _lines.append(_token)
        _body = "\n".join(_lines)
        return _post_issue_comment(repo_key, _num, _body, _key)
    except Exception as _e:
        log.warning(f"qa gate: annotate failed {repo_key}/#{issue_number}: {_e}")
        return "failed"


def _post_issue_comment(repo_key: str, issue_number: int, body: str,
                        key: tuple[str, int, str]) -> str:
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.domains.runtime.vcs.api_client import VcsApiClient

        _provider, _owner, _repo = parse_repo_key(repo_key)
        if not _owner or not _repo:
            return "skipped"
        from src.domains.mgmt.user.db import get_repo_token_for as _get_token
        _token = _get_token(repo_key=repo_key) or ""
        if not _token:
            log.info(f"qa gate: no bot token for {repo_key}, skip annotation")
            return "skipped"
        _client = VcsApiClient(_provider, _token, _owner, _repo)
        if _annotation_exists(_client, issue_number, key[2]):
            _remember_annotation(key)
            log.info(f"qa gate: annotation already present {repo_key}/#{issue_number}")
            return "skipped"
        _resp = _client.post_issue_comment(issue_number, body)
        if isinstance(_resp, dict) and "error" not in _resp:
            _remember_annotation(key)
            log.info(f"qa gate: annotated {repo_key}/#{issue_number}")
            return "success"
        log.warning(f"qa gate: annotate {repo_key}/#{issue_number} -> {_resp}")
        return "failed"
    except Exception as _e:
        log.warning(f"qa gate: post annotation failed {repo_key}/#{issue_number}: {_e}")
        return "failed"
