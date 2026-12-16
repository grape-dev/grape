"""Issue #1739：Issue 关闭/完成前的 QA 结论门禁。

背景：流水线 qa 阶段失败后，coding 提交/合入 PR 仍会把 Issue 置为 completed 并关闭
VCS Issue，未经验证的需求被误判为已解决。

设计：
- 统一从 events 表读取该 Issue 在同一流水线（同一 scene_id）中的最新 qa 结论；
- qa 事件 status=failed/cancelled 直接判失败；status=completed 时解析 result 结论文本，
  兼容 qa Agent 以 completed + “不通过/阻塞” 自报失败的实际形态；
- 流水线无 qa 节点、无 qa 事件、结论不可判定、查询异常 → 放行（fail-open，
  绝不误杀正常关闭链路）；
- 命中失败时在 Issue 发布可追溯评论（QA 结论 + 事件 seq + 关联 PR），best-effort。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict

from src.kernel.config import log
from src.kernel.issue_ident import (
    native_issue_number, is_actionable_issue_number,
)  # Issue #3055
from src.api.pipeline_constants import QA_VERDICT_INFRA_ERROR  # Issue #6133 单源

# 失败语义（顺序：显式否定优先于泛化的“失败”）
_QA_FAIL_TERMS = (
    "不通过", "未通过", "未达标", "不达标",
    "驳回", "被驳回", "打回",
    "整改", "需整改", "需要整改",
    "禁止合入", "禁止合并", "不可合并", "不能合入", "无法合入",
    "需人工复核", "需要人工复核", "待人工复核",
    "失败", "❌", "✗",
    # Issue #5334：中文「必修改 N 项」是 Required 的等价写法；零值形态会先被
    # 定量否定剔除（必修改 0 项），残留的正项/不可解析表述按保守 fail 处理。
    "必修改",
)

# 单独词项需先剔除否定语境（无阻塞 / 非阻塞 / 无 Critical / 0 Required / no failure）
_QA_FAIL_WORDS = ("阻塞", "阻断")
# 英文词按词边界匹配（避免 "criticality" 之类子串误命中）
_QA_FAIL_EN_WORD_RE = re.compile(r"\b(?:critical|required)\b", re.IGNORECASE)
_QA_NEGATION_RE = re.compile(
    r"(?:无|非|不|未|没有|没|不存在|未见|未发现|无需|不需要|no|not|without|zero|none|(?<![\d.])0(?![\d]))\s*"
    # Issue #5034：复审通过常见写法「无新增阻塞 / 无新增 Critical」——新增修饰词
    # 不得把否定语境截断成裸「阻塞」，否则 verdict 被误判 fail 导致重复派发 coding。
    r"(?:任何|新增的?|的|个|条|项)?\s*"
    r"(?:(?:阻塞|阻断|冲突|critical|required|必修改|硬违规|失败|不通过|未通过|未达标|不达标|"
    r"问题|缺陷|违规|违反|越界|超出范围|最差|驳回|打回|"
    r"failures?|fails?|issues?|problems?|bugs?|blockers?|blocking|fixes?|"
    r"整改|需修复|需要修复|待修复|修复)[\s、,，/和及:：]*)+",
    re.IGNORECASE,
)
# “critical: none / required: 0 / required fixes: none / blocking issues: none”
# 等否定收尾（否定词在后）。前置修饰词（required fixes / blocking issues）必须
# 连同量词一起剔除，否则残留的 required/critical 会命中英文失败词误判 fail。
_QA_NEG_TRAILING_RE = re.compile(
    r"\b(?:(?:critical|required|blocking|blocker|major|minor|any|all|"
    r"remaining|open|known)\s+)*"
    r"(?:critical|required|blockers?|blocking|failures?|fails?|issues?|fixes?|"
    r"problems?|bugs?|findings?|changes?)"
    r"\s*[:：=-]?\s*(?:none|zero|(?<![\d.])0(?![\d])|no)\b"
    # 英文后置定量否定：0/no tests failed / 0 failures（实际为全部通过，不能判失败）
    r"|\b(?:no|zero|(?<![\d.])0(?![\d]))\s+(?:\w+\s+){0,3}?(?:failures?|fails?|failed|errors?)\b",
    re.IGNORECASE,
)
# Issue #2429：量词结构 + 已闭环上下文豁免。"上轮 2 条 Required 均已闭环" /
# "N 条 Critical 已修复" / "Critical 1 项，Required 2 项，均已在上一轮闭环" 指代
# 已处理项，英文词不得计入失败词。允许量词在名词前后，并允许闭环短语共享。
_QA_CLOSED_CTX_RE = re.compile(
    r"(?:(?:上轮|上一轮|此前|本轮|之前|前轮|历史)\s*)?"
    r"(?:(?:\d+|若干|[Nn]|几)\s*(?:条|项|个)\s*)?"
    r"(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))?"
    r"(?:\s*(?:\d+|若干|[Nn]|几)\s*(?:条|项|个))?"
    # 共享闭环短语的间隔只允许列表连接词等中性字符；出现失败信号（需/未/待/违/缺/失/不）
    # 即视为该段包含真实失败项，不得整体豁免。
    r"[^。;；\n需未待违缺失不]{0,20}?"
    # Issue #5334：兼容「Required/Optional 全部闭合」列表形态（无「已」前缀），
    # 并补「闭合」动词，避免残留裸 required 命中英文失败词。
    r"(?:(?:均已|均已经|已经|已)\s*(?:全部)?\s*|全部\s*)"
    r"(?:(?:在|于)\s*(?:上一轮|上轮|此前|之前|本轮|历史)?)?\s*"
    r"(?:全部)?\s*(?:闭环|修复|处理|解决|关闭|完成|闭合)"
    # QA 第 3 轮：进行时尾缀（修复中/处理中/修复阶段/repairing）不算闭环。这条
    # 前括号必须挡住，否则无数量表述（"Required 多项已在修复中"）会在规则 5 整体
    # 豁免——规则 4c 只对带数量的句子生效，管不到这种形态。
    r"(?![^\S\n]*(?:中|之中|阶段|stage|ing\b))",
    re.IGNORECASE,
)
# Issue #2429：闭环词在名词之前（"已修复 2 条 Critical"）同样属已处理项豁免。
_QA_CLOSED_LEAD_RE = re.compile(
    r"(?:均已|均已经|已经|已)\s*(?:全部)?\s*(?:闭环|修复|处理|解决|关闭|完成|闭合)"
    r"(?![^\S\n]*(?:中|之中|阶段|stage|ing\b))\s*"
    r"(?:\d+|若干|[Nn]|几)?\s*(?:条|项|个)?\s*"
    r"(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))*",
    re.IGNORECASE,
)
# Issue #2429：显式“不存在未闭环项”是双重否定（无 + 未修复），须先剔除再做
# 未闭环判定，否则“无未处理项，结论通过”会被误判 fail。
_QA_NEGATED_UNRESOLVED_RE = re.compile(
    r"(?:无|没有|没|不存在|未见|未发现|无需|不需要|零|(?<![\d.])0(?![\d]))\s*"
    r"(?:任何|的|个|条|项|遗留|剩余)?\s*"
    # Issue #2429：否定与“未+闭环”之间可夹英文名词（无 Critical 未闭环 /
    # 没有 Required 未处理 / 未发现 Required 未修复）。只允许名词及其
    # 问题/项修饰与中性连接符，禁止数字和逗号——“无 Critical，2 条
    # Required 未修复”仍须命中未闭环判 fail。
    r"(?:(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))?"
    r"\s*(?:[/、和及与]|and)?\s*)*"
    r"未(?:被|全部|完全|能|曾|再)?\s*"
    r"(?:修复|闭环|闭合|处理|解决|关闭|完成)",
    re.IGNORECASE,
)
# Issue #2429：反向未闭环结构必须优先判 fail（未修复/未闭环/未处理…），
# 不能被上下文豁免或否定剔除吞掉。
_QA_UNRESOLVED_RE = re.compile(
    r"(?:尚未|未|没有|没)\s*(?:被|全部|完全|能)?\s*"
    r"(?:修复|闭环|闭合|处理|解决|关闭|完成)",
)
# Issue #2429：显式“不存在失败项”也属通过语义（无 Critical/Required、
# no blocking issues、0 failures），在失败语义之后放行。数字 0 需词边界，
# 避免“20 failures”里的 0 被当成“0 failures”放行。
_QA_ABSENCE_RE = re.compile(
    r"(?:无|没有|不存在|未见|未发现|无需|不需要|\bno\b|\bnot\b|\bwithout\b|"
    r"\bzero\b|\bnone\b|(?<![\d.])0(?![\d]))\s*"
    r"(?:任何|的|个|条|项)?\s*"
    r"(?:critical|required|必修改|阻塞|阻断|冲突|硬违规|失败|不通过|未通过|"
    r"failures?|fails?|issues?|problems?|bugs?|blockers?|blocking)",
    re.IGNORECASE,
)
# 中文后置否定（“阻塞为零 / 阻塞 0 / 阻断: 0 / 未通过项 0”）；动词须含闭环族，
# 否则“未处理 0 项 / 未闭环 0 项”无法被剔除，会落到规则 4b 误拦（QA 第 2 轮）。
_QA_NEG_CN_TRAILING_RE = re.compile(
    r"(?:阻塞|阻断|冲突|硬违规|失败|不通过|未通过|问题|缺陷|违规|整改|修复|闭环|闭合|必修改|处理|解决|关闭|完成)"
    r"\s*(?:的)?\s*(?:项|个|条|例|处|次|数量|数)?\s*(?:[:：=]|为|是)?\s*"
    r"(?:零|(?<![\d.])0(?![\d]))\s*(?:项|个|条|例|处|次)?",
)
# 中文前置定量否定（“0 项未修复 / 零项待处理”）：数量在动词之前，上面的后置式匹配不到。
_QA_NEG_CN_LEADING_RE = re.compile(
    r"(?:零|(?<![\d.])0(?![\d]))\s*(?:项|个|条|例|处|次)?\s*(?:的)?\s*"
    r"(?:尚未|未|没有|没)\s*(?:被|全部|完全|能)?\s*(?:修复|闭环|闭合|处理|解决|关闭|完成)",
)

# QA 第 2 轮：闭环豁免必须按项数对账，不能“命中即通过”。只对显式带正数量的
# Critical/Required 项计账（“required fixes: none” 这类无数量表述交给既有否定规则）：
#   - 闭环动词后跟 中/阶段/ing → 在修复中，不算闭环；
#   - 句内出现 只有/仅/部分/前者/后者/其中 → 无法证明全部闭环；
#   - “已修复 N 项” 少于声明总数 → 差额计入未闭环。
# Issue #5334：统一「需修改项计数」识别——兼容 N Required / Required N /
# 必修改 N 项，全角半角数字、冒号、量词（条/项/个）均可选。
_QA_ITEM_QTY_RE = re.compile(
    # 前置数量不得是标识符内数字（PR/Issue 编号如 #2815/#618、单词尾部数字），
    # 否则“PR #2815 Required 0”会把 2815 误计为 Required 项数（#5334 回归）。
    # 仅排除 ASCII 标识符字符，中文前导计数（如“共20 Required”）仍需识别。
    r"(?:(?<![#A-Za-z0-9_])(?P<n>\d+)\s*(?:条|项|个)?\s*(?:的)?\s*)?"
    r"(?:\b(?:critical|required)\b|必修改)"
    r"(?:\s*(?:问题|项|缺陷|items?|issues?|fix(?:es)?))?"
    r"(?:\s*[:：=]?\s*(?P<m>\d+)\s*(?:条|项|个)?)?",
    re.IGNORECASE)
_QA_CLOSED_VERB_RE = re.compile(
    r"(?:均已|均已经|已经|已)\s*(?:全部)?\s*"
    r"(?:(?:在|于)\s*(?:上一轮|上轮|此前|之前|本轮|历史)?)?\s*"
    r"(?:全部)?\s*(?:闭环|修复|处理|解决|关闭|完成|闭合)")
_QA_FIXED_QTY_RE = re.compile(
    r"(?:已|均已|已经)\s*(?:全部)?\s*(?:闭环|修复|处理|解决|关闭|完成|闭合)\s*(?:了)?\s*"
    r"(\d+)\s*(?:条|项|个)")
_QA_IN_PROGRESS_TAIL_RE = re.compile(r"(?:中|之中|阶段|stage|ing\b)")
_QA_PARTIAL_SCOPE_RE = re.compile(r"(?:只有|仅有|仅|部分|其余|前者|后者|其中)")


def _qa_unresolved_items(blob: str) -> int:
    """按句统计仍未闭环的 Critical/Required 项数（0 = 无残留项）。"""
    _unresolved = 0
    for _sent in re.split(r"[。;；\n]", blob or ""):
        _total = 0
        for _m in _QA_ITEM_QTY_RE.finditer(_sent):
            _qty = int(_m.group("n") or _m.group("m") or 0)
            if _qty > 0:
                _total += _qty
        if not _total:
            continue
        _closed = list(_QA_CLOSED_VERB_RE.finditer(_sent))
        if any(_QA_IN_PROGRESS_TAIL_RE.match(_sent[m.end():]) for m in _closed):
            _unresolved += _total
            continue
        if not _closed or _QA_PARTIAL_SCOPE_RE.search(_sent):
            _unresolved += _total
            continue
        _fixed = sum(int(_x) for _x in _QA_FIXED_QTY_RE.findall(_sent))
        if _fixed and _fixed < _total:
            _unresolved += _total - _fixed
    return _unresolved


def count_unresolved_required(text: str) -> int:
    """结论文本中仍未闭环的 Critical/Required 项数（0 = 无残留项）。

    供派发守卫判定「新结论是否携带新 Required」（Issue #6909）；与
    ``_classify_qa_text`` 规则 4c 共用同一计数口径，不另起文本匹配。
    """
    return _qa_unresolved_items(text or "")

# 英文失败/通过按词边界识别（避免 "ok" 命中 "broken"、"fail" 命中 "failsafe" 之类子串误判）
_QA_FAIL_EN_RE = re.compile(
    r"\b(?:fail|failed|fails|failure|failures|failing|errors?)\b", re.IGNORECASE)
_QA_PASS_EN_RE = re.compile(r"\b(?:pass|passed|ok)\b", re.IGNORECASE)

# 否定式“通过”= 实际未通过（“无法通过/没有通过/not passed”不能被下面的通过语义吞掉）。
# 否定词与通过词之间允许“全部/完全/达到/测试”等修饰语（未全部通过 / 未达到通过标准 /
# not all tests passed / not fully passed），但不能跨越无关子句（not required, tests
# passed 中的 not 不得命中后面的 passed）。
_QA_NEG_PASS_RE = re.compile(
    r"(?:无法|不能|不可|未能|未|没有|没|不会|no\s+way\s+to|"
    r"not\s+(?:be\s+)?able\s+to|unable\s+to|cannot|can't|"
    r"did\s+not|does\s+not|didn't|doesn't|never|not|"
    # 英文量词否定：none of the tests passed / no tests passed / 0 tests passed
    r"none|no|zero|(?<![\d.])0(?![\d]))\s*"
    r"(?:(?:全部|所有|全|完全|百分百|100%|能够|能|均|都|达到|达|满足|"
    r"all|every|any|fully|completely|entirely|be|been|"
    r"have|has|had|are|is|were|was|of|the|them|these|those|do|does|did)\s*)*"
    r"(?:(?:测试|用例|检查|项|tests?|checks?|cases?)\s*)*"
    # 测试名后允许助动词（not all tests have passed / tests are not passing）
    r"(?:(?:have|has|had|are|is|were|was|been|be|do|does|did)\s*)*"
    r"(?:通过|pass(?:ed)?|ok|succeed|approved|合并|合入)",
    re.IGNORECASE,
)
# 未达标语义（否定词可能在通过词之后）：通过率未达 100% / 未达到通过标准 /
# not reach the passing standard——这些都表示未通过，不能被“通过”一词吞成 pass。
_QA_UNMET_STANDARD_RE = re.compile(
    r"(?:通过率|合格率|达标率|pass\s+rate)\s*[^。;\n]{0,10}?"
    r"(?:未|没有|没|不)\s*(?:达到|达|到|满足|达标|符合)\s*"
    r"(?:100\s*%|百分之百|标准|要求|门槛|预期|目标)?"
    # 通过率 + 不是/不足/未满/低于/仅/只 + 数字%（通过率不是100% / 不足100% / 仅80%）
    r"|(?:通过率|合格率|达标率|pass\s+rate)\s*[^。;\n]{0,10}?"
    r"(?:不是|不足|不满|未满|低于|少于|不够|仅为?|只有?|仅|只)\s*"
    r"(?:\d+\s*%|百分之百|标准|要求|门槛|预期|目标)"
    r"|(?:未|没有|没|不|无法|未能)\s*(?:能)?\s*(?:达到|达|满足|符合|实现|到)\s*"
    r"[^，,。;；\n]{0,16}?(?:通过率|通过标准|达标率|合格率|验收标准|标准|要求|合格|达标)"
    r"|(?:未|没有|没|不)\s*(?:达到|达|满足|符合)\s*(?:通过|验收)?\s*(?:标准|要求|门槛)"
    r"|(?:not|did\s+not|does\s+not|failed\s+to)\s+(?:reach|meet|achieve|satisfy)\s+"
    r"(?:the\s+)?(?:pass(?:ing)?\s+)?(?:standard|criteria|threshold|requirement)",
    re.IGNORECASE,
)
# 部分通过 = 未全部通过（部分用例通过 / tests partially passed）。
_QA_PARTIAL_PASS_RE = re.compile(
    r"(?:partially|partly)\s*(?:pass(?:ed)?|succeed(?:ed)?|ok)"
    r"|(?:部分|部份)\s*(?:用例|测试|检查|项)?\s*(?:通过|合格)"
    r"|(?:some|only\s+some)\s+(?:tests?|checks?|cases?)\s+(?:pass(?:ed)?|succeed(?:ed)?)",
    re.IGNORECASE,
)

# 真实 qa 结论常见形态是“项数汇总”而非“不通过/失败”字样
# （Standards: 3 项…；Spec: 4 项需修复…）。Spec 轴报告的正向项数即代表未通过，
# 不能依赖“失败/不通过”字面，也不能被缺陷描述里出现的英文 “pass” 吞成通过。
_QA_SUMMARY_COUNT_RE = re.compile(
    r"(?<![A-Za-z])(?:Standards|Spec|规范|标准|规格|需求(?:评审|规格)?|验收(?:评审|标准)?)"
    r"(?![A-Za-z])\s*[:：]?\s*(?:发现|存在|共|有)?\s*([0-9]+)\s*(?:项|个|条)"
    r"|[1-9]\d*\s*(?:项|个|条)\s*(?:需|需要|待)\s*修复",
    re.IGNORECASE,
)
# 汇总中的硬失败语义（出现即按未通过处理，显式“结论：通过”也不能覆盖）。
_QA_SUMMARY_HARD_RE = re.compile(
    r"需修复|需要修复|待修复|硬违规|违反|越界|超出范围|最差|"
    r"不通过|未通过|未达标|不达标|阻塞|阻断|失败|漏判|误判|绕过|失效|缺陷|违规|"
    r"(?:中高|高)\s*[:：]"
)
# 仅属建议/低判断项的汇总项：项数 > 0 也不应视为失败（需结合显式通过结论）。
_QA_SUMMARY_SUGGEST_RE = re.compile(
    r"建议|判断项|可选|优化|低\s*[:：]|低\s*(?:严重|风险|优先)"
)
# 显式通过结论：用于放行“仅含建议/低判断项”的项数汇总。
_QA_EXPLICIT_PASS_RE = re.compile(
    r"结论\s*[:：]?\s*(?:为|是)?\s*(?:通过|pass(?:ed)?\b|✅)",
    re.IGNORECASE,
)
# 无轴标签的“N 项需修复”汇总（N > 0 即视为未通过）。
_QA_SUMMARY_FIX_RE = re.compile(
    r"[1-9]\d*\s*(?:项|个|条)\s*(?:需|需要|待)\s*修复"
)
# 汇总语义里的失败信号（在剔除否定语境后判定，避免“无违反/无需修复”误判）。
_QA_SUMMARY_KEYWORD_RE = re.compile(
    r"最差|违反|越界|超出范围|需修复|需要修复|待修复|未达(?!标)"
)
# 零失败率表示全量通过（失败率为 0 / 失败数为 0 / 0% 的失败率），
# 需在“失败”字面判定前归一为通过，且不影响同段其他真实失败信号。
_QA_ZERO_FAIL_RATE_RE = re.compile(
    r"(?:失败率|失败数|失败次数|未通过率|错误率|错误数)\s*"
    r"(?:[:：=]|为|是)?\s*(?:零|0)\s*(?:%|％|项|个|条|次)?"
    r"|(?:零|0)\s*(?:%|％)?\s*(?:的)?\s*(?:失败率|失败数|失败次数)"
)

# 通过语义（在失败语义之后判定）
_QA_PASS_TERMS = ("通过", "✅")

# Issue #6228：门禁三态（pass / skipped_degraded / fail）。仅 fail 阻断合入。
# 「自动合入跳过/降级」（如 pr-auto-merge G4 在 checks total_count=0、statuses
# unavailable 时无法判定而跳过）不是 QA 质量不合规，必须与 fail 解耦，否则会
# 与自动合入形成死锁：跳过 → 被读作 fail → 409 永久拦截。
SKIPPED_DEGRADED = "skipped_degraded"
SKIPPED_TERMINAL = "skipped_terminal"
_SKIPPED_STATUSES = ("skipped", "skipped_degraded", "degraded")
_SKIPPED_VERDICT_VALUES = ("skipped", "skipped_degraded", "degraded")
_SKIPPED_STRUCTURED_KEYS = ("skip_reason", "degraded_basis", "degrade_basis", "skip_reasons")
# 降级/跳过语汇（显式质量失败词优先于本组，见 classify_qa_conclusion 判定顺序）。
_SKIPPED_TERMS = (
    "跳过", "降级", "不可判定", "未合入", "skipped", "degraded",
    "checks_unavailable", "statuses_unavailable", "total_count=0",
    "checks total_count", "no checks", "无 checks", "ci_state_passed", "g4",
)
# Issue #6228：「未合入 / 未合并 / 未并入」是自动合入跳过（G4 无数据降级）的
# 等价形态，不是 QA 质量 fail。判文本前先剥离该字面量，真实质量失败词
# （不通过/未达标/阻塞等）仍由后续规则拦截。
_QA_NOT_MERGED_RE = re.compile(r"未(?:被)?\s*(?:合并|合入|并入)")
# Issue #6228：已终态 Issue 的历史 QA 结论不再参与拦截（保留补正/复核能力）。
_TERMINAL_ISSUE_STATUSES = ("completed", "cancelled", "canceled", "closed")

# Issue #5334：全角数字归一为半角，使零值否定/计数规则共用同一套字面量（0）。
_FULLWIDTH_DIGIT_MAP = str.maketrans("０１２３４５６７８９", "0123456789")

_QA_ANNOTATION_MARKER = "<!-- grape-qa-gate"
_ANNOTATED_MAX = 2048
# 进程内幂等缓存：仅作远程查询的快速前置（跨进程去重仍以远端评论标记为准）。
# 用 OrderedDict 实现 LRU，超限淘汰最久未命中项；并发 worker 共享同进程缓存，需加锁。
_annotated: OrderedDict[tuple[str, int, str], None] = OrderedDict()
_annotated_lock = threading.Lock()


def _remember_annotation(key: tuple[str, int, str]) -> None:
    """记录已标注键（LRU 淘汰，线程安全）。"""
    with _annotated_lock:
        _annotated[key] = None
        _annotated.move_to_end(key)
        while len(_annotated) > _ANNOTATED_MAX:
            _annotated.popitem(last=False)


def _is_annotated(key: tuple[str, int, str]) -> bool:
    """命中的键刷新 LRU 顺序，返回是否已标注。"""
    with _annotated_lock:
        if key not in _annotated:
            return False
        _annotated.move_to_end(key)
        return True


def _issue_tags(issue_number) -> tuple[str, str] | None:
    """归一 Issue 编号为 (#N, N) 两种历史 issue_id 形态。非法编号返回 None。"""
    _s = str(issue_number or "").strip().lstrip("#")
    if not is_actionable_issue_number(_s):
        return None
    return f"#{_s}", _s


def _issue_number_int(issue_number):
    """Issue 编号平台原生形态（数字→int，平台 ident→str）；非法返回 0。

    Issue #3055：原实现 int() 强转对 gitee IK* 抛 ValueError，标注/PR 关联全跳过。
    """
    _tags = _issue_tags(issue_number)
    return native_issue_number(_tags[1]) if _tags else 0


def _issue_scene_key(repo_key: str, issue_number) -> str | None:
    """该 Issue 当前流水线场景标识（与 events.scene_id 对齐；空场景归一 ``default``）。

    与 ``pipeline_has_qa_node`` 使用同一解析口径，保证“同一流水线”判定一致。
    非法编号或查询异常返回 ``None``——调用方须按“查询异常均放行”处理，
    不得退化为 ``default`` 流水线判定。
    """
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
    """该 Issue 所属流水线是否存在启用中的 qa 节点（无 qa 阶段 → 不启用门禁）。

    场景解析异常（含非法编号）→ False（放行，不按 default 流水线判定）。
    """
    try:
        from src.api.pipeline_config import get_pipeline_config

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
    """qa 事件载荷里的被审 head。

    取值同源：顶层 head 字段 → ``_env_extra.GRAPE_REVIEW_HEAD_SHA``（派发注入）
    → PR 对象 head。任一处缺失或非 sha → 空串（调用方按 stale-unknown 放行）。
    """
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
    """qa 事件载荷里的被审 PR 号（顶层 pr_number → PR/MR 对象 → object_attributes）。

    Issue #6530：门禁评论只关联该 QA 事件实际审查的 PR，因此取值只来自本事件
    载荷，不跨事件回溯。
    """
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
    """该 Issue 同一流水线最新一条 qa 事件（按 seq 最大）。无记录/异常返回 None。"""
    _tags = _issue_tags(issue_number)
    if not _tags:
        return None
    _scene_id = _issue_scene_key(repo_key, issue_number)
    if _scene_id is None:
        # 场景解析异常 → 放行，不按 default 流水线匹配历史事件
        log.info(f"qa gate: scene unresolved, skip latest event {repo_key}/#{issue_number}")
        return None
    # 仓库默认/未绑定场景：历史事件的 scene_id 可能为空串或 "default"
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
        # Issue #6133：扩展列 seq,status,result,summary,structured_output,
        # exit_code,duration,failure_info；旧库回退到 5/4 列时按长度兜底。
        _failure_info = _fail_info(_row[7]) if len(_row) > 7 and _row[7] else {}
        # Issue #6585：完整查询在末尾追加 payload，用于取被审 head；旧库回退查询
        # 无该列时留空，由合入门禁按 stale-unknown 放行。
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


def _qa_fail_by_terms(text: str) -> bool:
    return (any(_t in text for _t in _QA_FAIL_TERMS)
            or any(_w in text for _w in _QA_FAIL_WORDS)
            or bool(_QA_FAIL_EN_WORD_RE.search(text))
            or bool(_QA_FAIL_EN_RE.search(text)))


def _qa_pass_by_terms(text: str) -> bool:
    return (any(_t in text for _t in _QA_PASS_TERMS)
            or bool(_QA_PASS_EN_RE.search(text)))


def _qa_summary_verdict(blob: str) -> str | None:
    """项数汇总判定：区分硬失败项与建议/低判断项。

    - 任一轴存在硬失败项（需修复/违反/最差/阻塞/失败等）→ ``fail``；
    - 正项数未标注为建议/低判断项 → ``fail``（对齐历史“N 项即未通过”语义）；
    - 全部正项数均为建议/低判断项且含显式通过结论 → ``pass``；
    - 无正项数 / 无汇总标签 → ``None``（交由后续规则判定）。
    """
    _matches = list(_QA_SUMMARY_COUNT_RE.finditer(blob))
    _has_positive = False
    _suggestion_only = False
    for _i, _m in enumerate(_matches):
        if _m.group(1) is None:
            # 无轴标签的“N 项需修复”汇总是明确失败项。
            return "fail"
        _count = int(_m.group(1))
        if _count <= 0:
            continue
        _end = _matches[_i + 1].start() if _i + 1 < len(_matches) else len(blob)
        _seg = blob[_m.end():_end]
        if _QA_SUMMARY_HARD_RE.search(_seg):
            return "fail"
        _has_positive = True
        if not _QA_SUMMARY_SUGGEST_RE.search(_seg):
            # 未标注为建议/低判断项的正项数 → 视为失败项
            return "fail"
        _suggestion_only = True
    if not _has_positive:
        return "fail" if _QA_SUMMARY_FIX_RE.search(blob) else None
    # 全部正项数均为建议/低判断项：仅显式通过结论时才放行。
    if _suggestion_only and _QA_EXPLICIT_PASS_RE.search(blob):
        return "pass"
    return None


def _classify_qa_text(blob: str) -> str:
    """结论文本的有序规则判定。

    规则表按顺序命中即返回，显式表达优先级（复审：避免多组正则隐式依赖命中顺序）：
    1. 项数汇总（Standards/Spec N 项 / N 项需修复）→ 硬失败项 fail；仅建议/低判断项
       且显式“结论：通过”→ pass；
    2. 零失败率归一为“通过”（失败率为 0）；
    3. 剔除后置定量否定（0 tests failed / 未通过项 0）；
    4. 否定式通过 / 未达标 / 部分通过 / 反向未闭环 → fail；
    5. 剔除“量词 + 已闭环”上下文与否定语境（无违反 / 无阻塞 / no failures）；
    6. 汇总失败词 → fail；
    7. 失败语义 → fail，其次显式无失败/通过语义 → pass；
    8. 不可判定 → unknown（fail-open）。
    """
    # Issue #5334：全角数字统一半角，确保「０ Required / 必修改：０项」与半角同口径。
    blob = (blob or "").translate(_FULLWIDTH_DIGIT_MAP)
    # Issue #6228：先剥离「未合入/未合并」——自动合入跳过形态不是质量 fail。
    blob = _QA_NOT_MERGED_RE.sub("", blob)
    # Issue #6466：仅格式类 Required（prettier/printWidth/缩进等）不阻断整链，
    # 降级为 Consider；含功能/断言失败项时不降级，仍按原规则判 fail。
    try:
        from src.api.review_format_gate import is_format_only_review

        if is_format_only_review(blob):
            log.info("qa gate: format-only Required downgraded to Consider")
            return "pass"
    except Exception as _fmt_e:  # noqa: BLE001 - 判定失败走原规则
        log.warning(f"qa gate: format-only review check failed: {_fmt_e}")
    # 规则 1：真实 qa 失败结论多为项数汇总，不能依赖“失败/不通过”字面；
    # 但“仅建议/低判断项 + 显式通过”不应拦截正常关闭链路。
    _summary_verdict = _qa_summary_verdict(blob)
    if _summary_verdict is not None:
        return _summary_verdict
    # 规则 2：失败率/失败数为 0 表示全量通过。
    _normalized = _QA_ZERO_FAIL_RATE_RE.sub("通过", blob)
    # 规则 3：先剔除后置定量否定，否则“未通过 0 项”会被否定式通过误判。
    # 命中后置定量“零失败”表述即属显式无失败项。
    _before_trailing = _normalized
    _normalized = _QA_NEG_TRAILING_RE.sub("", _normalized)
    _normalized = _QA_NEG_CN_TRAILING_RE.sub("", _normalized)
    # QA 第 2 轮：前置定量否定（“0 项未修复”）与后置式同口径剔除，否则规则 4b 会误拦。
    _normalized = _QA_NEG_CN_LEADING_RE.sub("", _normalized)
    _zero_by_trailing = _normalized != _before_trailing
    # 规则 4：否定式通过/未达标/部分通过优先于泛化的“通过”词。
    if _QA_NEG_PASS_RE.search(_normalized):
        return "fail"
    if _QA_UNMET_STANDARD_RE.search(_normalized):
        return "fail"
    if _QA_PARTIAL_PASS_RE.search(_normalized):
        return "fail"
    # 规则 4b：先在剔除“无/没有 + 未修复/未闭环”双重否定后判定，避免
    # “无未处理项，结论通过”被反向未闭环规则误杀。QA 第 2 轮：改用
    # `_normalized`（已剔除后置/前置定量否定），否则“0 项未修复”会按原文命中。
    if _QA_UNRESOLVED_RE.search(_QA_NEGATED_UNRESOLVED_RE.sub("", _normalized)):
        return "fail"
    # 规则 4c：闭环豁免按项数对账——句内仍有未闭环的 Critical/Required 项即 fail。
    # 覆盖三类误放：在修复中（不是闭环）、只有后者已闭环（共享短语吞掉前项）、
    # 已修复 1 项 / 声明 2 项（部分修复）。
    if _qa_unresolved_items(blob) > 0:
        return "fail"
    # 规则 5：先剔除“量词/闭环 + 已闭环”豁免，再剔除否定语境，最后做失败/通过判定。
    _closed_context = bool(_QA_CLOSED_CTX_RE.search(_normalized)
                           or _QA_CLOSED_LEAD_RE.search(_normalized))
    _normalized = _QA_CLOSED_CTX_RE.sub("", _normalized)
    _normalized = _QA_CLOSED_LEAD_RE.sub("", _normalized)
    _normalized = _QA_NEGATION_RE.sub("", _normalized)
    # 规则 6：汇总失败词（最差/违反/越界/需修复/未达）→ fail。
    if _QA_SUMMARY_KEYWORD_RE.search(_normalized):
        return "fail"
    # 规则 7：失败语义优先于通过语义；已闭环上下文/显式无失败项也视为通过。
    if _qa_fail_by_terms(_normalized):
        return "fail"
    if _closed_context or _zero_by_trailing or _QA_ABSENCE_RE.search(blob):
        return "pass"
    if _qa_pass_by_terms(_normalized):
        return "pass"
    return "unknown"


_STRUCTURED_VERDICT_KEYS = ("verdict", "qa_verdict", "result_verdict")
_VERDICT_PASS_TOKENS = ("pass", "passed", "ok", "approve", "approved",
                        "success", "succeeded", "通过", "已通过")
_VERDICT_FAIL_TOKENS = ("fail", "failed", "failure", "reject", "rejected",
                        "block", "blocked", "不通过", "未通过", "失败", "驳回")
_VERDICT_SKIPPED_TOKENS = ("skipped", "skip", "cleared", "clear")

# Issue #6530：QA 结论正文里的显式 `verdict=PASS/FAIL` 是登记权威判据。
# 允许 `QA verdict=PASS` / `结论：verdict=PASS` 等前置修饰，且不因正文同时出现
# 「兼容/不支持/失败」等业务词而被文本否定词扫描推翻。
_QA_EXPLICIT_VERDICT_RE = re.compile(
    r"(?<![A-Za-z0-9_])verdict\s*[=:：]\s*"
    r"(?P<v>pass(?:ed)?|fail(?:ed)?|skipped|cleared|clear)(?![A-Za-z0-9_])",
    re.IGNORECASE)


def _explicit_text_verdict(text: str) -> tuple[str | None, str]:
    """取结论文本中第一处显式 ``verdict=...`` 标记，返回 ``(verdict, token)``。

    ``verdict`` ∈ ``pass`` / ``fail`` / ``skipped_degraded``；无标记返回 ``(None, "")``。
    """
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
    """把结构化显式 verdict 归一为 ``pass``/``fail``；无法识别返回 None。"""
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
                            structured: dict | None = None) -> tuple[str, str, str]:
    """单一取值入口：返回 ``(verdict, conclusion_text, source)``。

    事实源优先级（Issue #5442 + #6530）：
    1. 事件终态 status（failed/cancelled 等直接 fail；running 类 unknown）；
    2. 结论正文里的显式 ``verdict=PASS/FAIL/skipped`` 标记（Issue #6530：QA 自身
       给出的显式结论，优先于任何文本否定词扫描；允许 ``QA verdict=PASS`` 前置修饰）；
    3. 结构化显式 verdict（``verdict``/``qa_verdict``/``result_verdict``）；
    4. 结构化 conclusion 文本（缺失时回退 result 文本）的分类结果；
    5. 仅当 verdict 仍不可判定时，``next_step`` 才作兜底（a2a_coding → fail）。

    ``next_step`` 缺失/截断或与已判定的 verdict 语义冲突时一律以 verdict 为准，
    只记录告警，不改变结论。``conclusion_text`` 与 verdict 同源，供门评论正文引用，
    避免头体分别取值造成矛盾。``source`` 标记判定来源（status/explicit/structured/
    text/skipped/next_step/unknown），供门禁文案与审计对账。
    """
    _st = (status or "").strip().lower()
    _raw = (text or "").strip()
    if _st in ("failed", "failure", "error", "cancelled", "canceled"):
        return "fail", _raw, "status"
    if _st in _SKIPPED_STATUSES:
        return SKIPPED_DEGRADED, _raw, "status"
    if _st in ("running", "dispatched", "pending", "queued"):
        return "unknown", _raw, "status"
    if _st not in ("", "completed", "success", "succeeded"):
        return "unknown", _raw, "status"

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
        return _verdict, _explicit_text, _source

    _text_verdict = _classify_qa_text(_blob) if _blob else "unknown"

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
    return _verdict, _blob, _source


def _qa_verdict_source(status: str, text: str,
                       structured: dict | None = None) -> tuple[str, str]:
    """兼容入口：返回 ``(verdict, conclusion_text)``（来源见 ``_qa_verdict_with_source``）。"""
    _verdict, _blob, _source = _qa_verdict_with_source(status, text, structured)
    return _verdict, _blob


def _qa_skipped_degraded(blob: str, structured: dict | None) -> bool:
    """判定结论是否为「自动合入跳过/降级」而非质量不合规（Issue #6228）。

    ``structured`` 显式携带 ``skip_reason``/``degraded_basis`` 或 ``verdict`` 为
    跳过/降级值时即命中；纯文本按降级语汇判定（显式质量失败词在调用方先行）。
    """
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


def _issue_terminal_status(repo_key: str, issue_number) -> str:
    """读取 Issue 生命周期状态；已 closed/completed 时返回该状态，否则空串。

    查询异常或非法编号 → 空串（fail-open，不误杀）。仅用于门禁过滤终态历史结论。
    """
    _tags = _issue_tags(issue_number)
    if not _tags:
        return ""
    try:
        from src.api.session_store import get_issue_status
        _st = str(get_issue_status(repo_key, _tags[0]) or "").strip().lower()
    except Exception as _e:
        log.warning(f"qa gate: terminal status read failed "
                    f"{repo_key}/#{issue_number}: {_e}")
        return ""
    return _st if _st in _TERMINAL_ISSUE_STATUSES else ""


# Issue #6133：QA 会话被基础设施中断（沙箱驱逐 SIGHUP / cause=sandbox_evict /
# 失败哨兵 exit_code=-1）时，环境终止不是审查结论。归一化层须先识别该信号，
# 落 ``infra_error``（可重试）而非 ``verdict=fail``，避免下游按「审查不通过」
# 发起 coding 整改式重派。信号集合严格限定，真实 review finding 优先。
# ``QA_VERDICT_INFRA_ERROR`` 单源定义于 src.api.pipeline_constants。
_INFRA_CAUSE_LABELS = frozenset(("sandbox_evict", "engine_crash", "daemon_shutdown"))
_INFRA_SIGNAL_RE = re.compile(r"\b(SIGHUP|SIGKILL|SIGTERM)\b", re.IGNORECASE)
_INFRA_CAUSE_RE = re.compile(r"cause=([a-z_]+)", re.IGNORECASE)
_INFRA_DURATION_RE = re.compile(
    r"duration\s*[=:≈~]?\s*([0-9]+(?:\.[0-9]+)?)\s*s?", re.IGNORECASE)
# 剥离终止语料后再判定是否存在真实审查结论（避免 "任务失败" 被当 finding）。
# QA 复审：只剥离基础设施终止语料，保留 "2 tests failed" 这类真实 finding 词；
# 服务端停机文案（executor._SHUTDOWN_EVENT_REASON）须一并剥离，否则“未完成”
# 会命中未闭环规则被误判为 review finding。
_INFRA_TEXT_STRIP_RES = (
    # 结果开头的状态标签（如 "failed (exit_code=-1)"），仅剥离开头，保留 finding。
    re.compile(r"^\s*(?:failed|failure|error|cancelled|canceled)\b", re.IGNORECASE),
    re.compile(r"任务失败|执行失败"),
    re.compile(r"exit_code\s*[=:]\s*-?\d+", re.IGNORECASE),
    re.compile(r"killed_by\s*=\s*\w+", re.IGNORECASE),
    re.compile(r"cause\s*=\s*[a-z_]+", re.IGNORECASE),
    re.compile(r"duration\s*[=:≈~]?\s*[0-9.]+\s*s?", re.IGNORECASE),
    re.compile(r"\b(?:SIGHUP|SIGKILL|SIGTERM)\b", re.IGNORECASE),
    re.compile(r"agent\s*=\s*[^\s)]+", re.IGNORECASE),
    re.compile(r"signal\s*\(?-?\d+\)?", re.IGNORECASE),
    # 服务端停机/重启兜底文案（daemon_shutdown）：整句剥除，不残留“未完成”。
    re.compile(r"(?:任务被)?系统重启\s*/\s*停机中断[^。\n|]*", re.IGNORECASE),
    re.compile(r"server\s+shutdown\s*/\s*restart", re.IGNORECASE),
    re.compile(r"请(?:人工确认后)?重派(?:（redispatch）)?", re.IGNORECASE),
    re.compile(r"可能未完成(?:或有部分产出)?", re.IGNORECASE),
)


def _fail_info(raw) -> dict:
    """把 dict / JSON 字符串归一为失败归因 dict（无效输入空 dict）。"""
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
    """识别 QA 会话的基础设施终止信号（Issue #6133）。

    返回 ``{infra, cause, signal, duration, reason_code}``。只在 failed/error
    终态、且命中严格信号集合（cause=sandbox_evict/engine_crash/daemon_shutdown、
    SIGHUP/SIGKILL/SIGTERM、或负数 exit_code）时置 ``infra=True``；工作区/仓库
    状态类失败不在此列（Issue #5380/#6045 口径）。
    """
    out = {"infra": False, "cause": "", "signal": "", "duration": None,
           "reason_code": ""}
    _st = (status or "").strip().lower()
    if _st not in ("failed", "failure", "error"):
        return out
    _struct = structured if isinstance(structured, dict) else {}
    info = _fail_info(failure_info)
    # 结构化产出携带的失败归因/信号作为顶层入参缺省时的补充来源。
    _struct_info = _fail_info(_struct.get("failure_info"))
    for _k, _v in _struct_info.items():
        info.setdefault(_k, _v)
    for _k in ("cause", "signal", "exit_code", "duration", "message", "error_type"):
        if info.get(_k) is None and _struct.get(_k) is not None:
            info[_k] = _struct.get(_k)
    # 工作区/仓库归档属前置或外部状态故障，不按设备驱逐归一（#5380/#6045）。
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
    """infra 终止语料之外是否仍有真实审查结论（有则优先按审查结论归一）。"""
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
    """一次判定 QA 结论并返回明细：``{verdict, infra}``（Issue #6133）。

    ``infra`` 为 ``detect_qa_infra_termination`` 的完整明细（仅 verdict 为
    ``infra_error`` 时非空）。非 infra 分支复用 ``_qa_verdict_source`` 的单源
    取值（Issue #5442：显式 verdict / conclusion 文本 / next_step 兜底），
    保持门评论头体与正文一致。
    """
    _st = (status or "").strip().lower()
    if _st in ("failed", "failure", "error"):
        _infra = detect_qa_infra_termination(
            status, text, structured=structured, failure_info=failure_info,
            exit_code=exit_code, duration=duration)
        if _infra.get("infra") and not _qa_has_review_finding(structured, text):
            return {"verdict": QA_VERDICT_INFRA_ERROR, "infra": _infra,
                    "source": "infra"}
        return {"verdict": "fail", "infra": None, "source": "status"}
    _verdict, _blob, _source = _qa_verdict_with_source(
        status, text, structured=structured)
    return {"verdict": _verdict, "infra": None, "source": _source}


def _verdict_consistent_reason(verdict: str, text: str) -> str:
    """把正文引用文本收敛到与 verdict 一致，避免“结论=未通过 而措辞=通过”。

    若引用文本自身的分类与权威 verdict 相反（典型：result 前置为“复审通过”但
    整体被判 fail，或 next_step 截断导致误读），回退到 verdict 权威措辞并告警，
    保证门评论头部结论与正文结论始终同向（Issue #5442 一致性兜底）。
    """
    _t = " ".join((text or "").split())
    if verdict not in ("pass", "fail"):
        return _t
    if not _t:
        return "通过" if verdict == "pass" else "未通过"
    _excerpt = _t[:300]
    # Issue #6530：正文含显式 verdict 标记时以其为准，跳过文本否定词扫描。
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
    """判定 QA 结论：``fail`` / ``pass`` / ``unknown`` / ``infra_error``。

    兼容入口，语义见 :func:`evaluate_qa_conclusion`；需要 infra 明细的调用方
    应直接使用后者，避免重复检测。
    """
    return evaluate_qa_conclusion(
        status, text, structured=structured, failure_info=failure_info,
        exit_code=exit_code, duration=duration).get("verdict") or "unknown"

def qa_gate_check(repo_key: str, issue_number) -> dict:
    """关闭/完成前置校验。

    返回 ``{blocked, qa_present, event_seq, status, conclusion, conclusion_text,
    verdict, verdict_source, reason, reason_code, infra_cause, duration, terminal,
    skip_reason, reviewed_head, pr_number}``。

    三态语义（Issue #6228）：``fail`` 才 ``blocked=True``；
    ``skipped_degraded``（自动合入跳过/降级）与 ``skipped_terminal``（已终态
    Issue 历史结论）均放行并显式留痕。无 qa 节点 / 无 qa 事件 / 结论 unknown /
    infra_error / 查询异常 → ``blocked=False``（infra 中断可重试，不按审查失败
    拦截关闭）。
    """
    _result = {"blocked": False, "qa_present": False, "event_seq": 0,
               "status": "", "conclusion": "", "conclusion_text": "",
               "verdict": "", "verdict_source": "", "reason": "", "reason_code": "",
               "infra_cause": "", "duration": None, "terminal": False,
               "skip_reason": "", "reviewed_head": "", "pr_number": 0}
    try:
        if not _issue_tags(issue_number):
            return _result
        _result["qa_present"] = pipeline_has_qa_node(repo_key, issue_number)
        # Issue #6228：已 closed/completed 的 Issue 旧 fail 结论不再参与拦截，
        # 避免跨引已交付 Issue 的历史 QA 失败永久死锁后续合入。
        _terminal = _issue_terminal_status(repo_key, issue_number)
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
        # Issue #6133：一次检测同时拿到 verdict 与 infra 明细，结构化列
        # exit_code/duration/failure_info 一并参与归一，避免只靠 result 文本；
        # Issue #5442：正文引用仍与 verdict 同源单次取值，保证头体一致。
        _eval = evaluate_qa_conclusion(
            _result["status"], _evt.get("result") or "",
            structured=_evt.get("structured"),
            failure_info=_evt.get("failure_info"),
            exit_code=_evt.get("exit_code"), duration=_evt.get("duration"))
        _verdict = _eval.get("verdict") or "unknown"
        _conclusion_text = _qa_verdict_source(
            _result["status"], _evt.get("result") or "",
            structured=_evt.get("structured"))[1]
        _result["conclusion"] = _verdict
        _result["conclusion_text"] = _conclusion_text
        _result["verdict_source"] = _eval.get("source") or ""
        if _verdict == QA_VERDICT_INFRA_ERROR:
            _infra = _eval.get("infra") or {}
            _result.update(reason_code=_infra.get("reason_code") or "",
                           infra_cause=_infra.get("cause") or "",
                           duration=_infra.get("duration"))
            log.info(f"qa gate: infra_error (retryable) "
                     f"{repo_key}/#{issue_number} seq={_result['event_seq']} "
                     f"reason_code={_result['reason_code'] or '-'}")
        _result["verdict"] = _verdict
        if _verdict == "fail":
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
    """统一门禁入口：校验 QA 结论，命中 fail 时写入 Issue 标注，返回校验结果。

    各关闭/合入判定点复用此函数，避免 `qa_gate_check → annotate_qa_failure`
    样板散落多处（Issue #1739 审查：门禁策略变更需多点同步）。自身不抛异常。

    ``node_failure``：流水线节点失败分支（如 qa 节点 status=failed）使用的
    节点失败语义。即使结论文本不可判定，也按节点失败标注，避免该分支自行手写
    门禁样板。
    """
    _info = qa_gate_check(repo_key, issue_number)
    _annotate_info = None
    if node_failure:
        if str(_info.get("conclusion") or "") == QA_VERDICT_INFRA_ERROR:
            # Issue #6133：节点失败若属 infra 中断（SIGHUP/sandbox_evict），
            # 不是审查不通过，不落「QA 未通过」标注、不触发整改语义。
            log.info(f"qa gate: node failure is infra_error (retryable), "
                     f"skip fail annotation {repo_key}/#{issue_number} "
                     f"reason_code={_info.get('reason_code') or '-'}")
            return _info
        _annotate_info = dict(_info or {})
        # 节点失败语义本身就是失败；verdict 与正文一并归一到 fail，避免头体矛盾。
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


def collect_qa_failures(repo_key: str, issue_numbers) -> list[dict]:
    """批量校验多个关联 Issue，返回全部 qa fail 项（``[{issue, info}]``）。

    PR 建单/合入都是“多 Issue 一并判定”，此处统一收集逻辑，调用方不再各自
    手写 check→收集循环（Issue #1739 审查：门禁样板重复）。
    """
    _failures: list[dict] = []
    for _num in issue_numbers or []:
        try:
            _info = qa_gate_check(repo_key, _num)
        except Exception as _e:
            log.warning(f"qa gate: collect check failed (fail-open) "
                        f"{repo_key}/#{_num}: {_e}")
            continue
        if _info.get("blocked"):
            _failures.append({"issue": _num, "info": _info})
    return _failures


def annotate_qa_failures(repo_key: str, failures, pr_number: int = 0) -> None:
    """批量标注 qa fail 的 Issue（best-effort，不抛异常，不因首个失败中断）。"""
    for _f in failures or []:
        try:
            annotate_qa_failure(repo_key, _f.get("issue"), _f.get("info") or {},
                                pr_number=pr_number)
        except Exception as _e:
            log.warning(f"qa gate: annotate batch failed "
                        f"{repo_key}/#{_f.get('issue')}: {_e}")


def _pr_head_sha(pr: dict) -> str:
    """PR 的 head sha（兼容顶层 head_sha / head.sha）。"""
    if not isinstance(pr, dict):
        return ""
    _head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    return str(_head.get("sha") or pr.get("head_sha") or "").strip().lower()


def _issue_inflight_pr(repo_key: str, issue_number, head_sha: str = "") -> int:
    """当前 Issue 唯一在途（open）PR 编号；无法唯一确定返回 0（调用方标注未关联）。

    Issue #6530：门禁评论只认 open PR 的结构化关联（``issues`` 数组 /
    ``inner_issue_nums`` / 源分支 ``issue-N``），并用 QA 事件的被审 head 交叉
    校验；多个候选且无法用 head 收敛 → 0，不任取一个。
    """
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


# PR/MR 网页路径段：provider 模块能力位 PR_WEB_PATH（gitcode=merge_requests /
# gitee=pulls / github=pull / gitlab=merge_requests），业务侧零平台判断。
def _pr_web_path(provider: str) -> str:
    from src.domains.runtime.vcs.providers import _MODULES
    _m = _MODULES.get(provider or "")
    return getattr(_m, "PR_WEB_PATH", "pull") or "pull"


def _pr_link(repo_key: str, pr_number: int) -> str:
    if not pr_number:
        return ""
    from src.kernel.repo_key import parse_repo_key

    _provider, _owner, _repo = parse_repo_key(repo_key)
    if not _owner or not _repo:
        return ""
    # Issue #1739：host 与 PR 路径均按 repo_key 平台派生（此前非 github 一律拼
    # gitcode.com/merge_requests —— gitee/gitlab 的 host+路径双错）。
    # 平台卡 host 优先（无卡回退 repo_key 的存量映射），PR 路径见 _PR_WEB_PATH。
    try:
        from src.domains.runtime.vcs.platform_card import host_for_repo_key
        _host = host_for_repo_key(repo_key)
    except Exception:
        _host = ""
    if not _host:
        return ""
    return f"https://{_host}/{_owner}/{_repo}/{_pr_web_path(_provider)}/{pr_number}"


def _annotation_token(seq: int, status: str, reason: str) -> str:
    """幂等标记：seq + 结论指纹，避免 seq=0 时不同失败被折叠成一条评论。"""
    _h = hashlib.md5(f"{status}|{reason}".encode("utf-8")).hexdigest()[:8]
    return f"{_QA_ANNOTATION_MARKER} seq={seq} hash={_h} -->"


def _annotation_exists(client, issue_number: int, token: str) -> bool:
    """best-effort：查询 Issue 已有评论是否包含相同幂等标记（跨进程/重启去重）。

    查询失败或返回结构异常 → False（宁可重复一次，也不漏标注）。
    """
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
# 人工 QA 裁决合法值单一来源：路由校验与事件写入共用同一集合。
MANUAL_QA_VERDICTS = frozenset(_MANUAL_OVERRIDE_ACTIONS)


def override_qa_conclusion(repo_key: str, issue_number, verdict: str,
                           reason: str = "", actor: str = "",
                           pr_number: int = 0) -> dict:
    """QA/maintainer 重登记或解除某 Issue 的 QA 结论（Issue #6530）。

    写入一条 ``agent_type=qa`` 的终态事件，使同一流水线的最新 QA 结论更新为本次
    人工裁决；``verdict=SKIPPED``（``action=clear``）表示解除结论，门禁不再据此
    阻断合入。事件本身即审计留痕（actor / 理由 / 被审 PR）。返回 ``{ok, seq, ...}``。
    """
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
    # 同一人工裁决可纠正后再次登记；每次登记写入独立事件，渲染按最新事件取值。
    log.info(f"qa gate: manual override {_action} {repo_key}/#{issue_number} "
             f"seq={_seq} actor={_actor}")
    return {"ok": True, "seq": _seq, "action": _action, "actor": _actor,
            "issue_number": _tags[1], "pr_number": _pr}


def annotate_qa_failure(repo_key: str, issue_number, qa_info: dict,
                        pr_number: int = 0) -> str:
    """在 Issue 上标注 QA 失败原因与关联 PR（best-effort，返回 success/skipped/failed）。"""
    try:
        _num = _issue_number_int(issue_number)
        _seq = int((qa_info or {}).get("event_seq") or 0)
        if not _num:
            return "skipped"
        # Issue #5442：头部结论与正文引用均由同一权威 verdict 派生，单处渲染；
        # 只有失败语义入口（未传结论时默认 fail），但若传入 verdict=pass 也不得
        # 渲染出“未通过+整改”的矛盾文案。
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
        # Issue #6530：优先用调用方显式 PR / QA 事件实际被审 PR；都缺失时才解析
        # 当前 Issue 的唯一在途 PR，解析不到唯一值则标注「未关联」，不任取最近 PR。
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
        # 2026-11-13 if/else 收口：统一入口按 repo_key 前缀派发（github=
        # 策略链+D32-补丁回落，其余=TokenResolver 统一链），零平台分叉。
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
