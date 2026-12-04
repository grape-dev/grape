"""analysis-qa semantic_batch_check 草案的证据强弱分层（Issue #6041）。

背景
----
analysis-qa 的 classify 草案会把「分类错误」样本以同等置信点名输出。run 990501
实测点名 17 条，QA 逐条原文复核后维持 8 条、撤回 9 条（集中在「纯权益抱怨/审美
诉求/纯对比」等类别边界）。问题不是点名本身，而是 strong（命中排除条件/核心关键词
原文）与 weak（类别边界推断）混在一起，QA 必须逐条重判才能发现过判。

本模块是草案输出契约的平台侧参考实现：为每条点名补齐 ``evidence_strength`` /
``evidence_ref``，把 weak 的默认状态改为「待复核」，并生成复核优先级（strong 优先
逐条核验、weak 批量抽检）。analysis-qa 技能的 ``semantic_batch_check.py`` 归属见
``docs/issue-6041/plan.md``；本模块不复制其分类规则，只消费草案已经给出的证据。

契约（输入草案）
----------------
``{"per_sample": [ {...}, ... ], "notes": <dict|str|None>}``

每条样本可携带：

- ``evidence_kind``：``exclusion`` / ``keyword``（strong）或 ``boundary``（weak）；
- 或直接给出 ``matched_exclusions`` / ``exclusion_condition`` / ``matched_keywords``
  / ``core_keywords`` 等命中原文（strong）；
- 或给出 ``boundary_reason`` / ``category_boundary``（weak）；
- ``evidence_ref``：可定位原文/条件；strong 必须给出，否则 fail-closed 降级为 weak。

输出在保留原字段的前提下新增：

- 每条：``evidence_strength``（strong/weak）、``evidence_ref``、``status``；
- 顶层：``review_priority``（strong 在前的有序样本 id）、
  ``review_priority_groups``（按强弱分组）、``evidence_strength_summary``；
- ``notes`` 同步补充强弱计数、待复核清单与优先级摘要。

状态口径：strong 点名维持 ``wrong``；weak 点名默认 ``pending_review``（「待复核」），
不再直接判 wrong。非点名样本原状态保持不变，不进入 review_priority。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

EVIDENCE_STRONG = "strong"
EVIDENCE_WEAK = "weak"

STATUS_WRONG = "wrong"
STATUS_PENDING_REVIEW = "pending_review"

#: 被视为「点名」的 verdict 写法（大小写/中文兼容）。
_WRONG_VERDICTS = {
    "wrong", "incorrect", "mismatch", "error", "false_positive",
    "误判", "错误", "分类错误",
}

#: 显式证据类型 → 强弱。
_STRONG_KINDS = {
    "exclusion", "exclusion_condition", "exclusion_rule", "exclusion_hit",
    "keyword", "core_keyword", "keyword_hit", "verbatim", "hard",
}
_WEAK_KINDS = {
    "boundary", "category_boundary", "boundary_inference", "inference",
    "guess", "heuristic",
}

#: 命中原文类字段：出现即视为 strong 证据（优先于类型推断）。
_STRONG_FIELDS = (
    "matched_exclusions", "exclusion_matches", "matched_exclusion",
    "exclusion_condition", "exclusion_hits", "exclusion_rules",
    "matched_keywords", "keyword_matches", "matched_keyword",
    "core_keywords", "core_keyword", "keyword_hits",
)
#: 类别边界推断字段：出现即视为 weak 证据。
_WEAK_FIELDS = (
    "boundary_reason", "category_boundary", "boundary_inference",
)

#: 证据原文为空时用于占位的说明（不伪造原文，只提示调用方补证据）。
_MISSING_REF_TEXT = "未提供可定位原文/条件（按 weak 待复核）"


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _is_wrong(entry: dict) -> bool:
    """判断该条是否被草案点名为「分类错误」。"""
    if entry.get("is_wrong") is True or entry.get("pointed") is True:
        return True
    verdict = _norm(entry.get("verdict") or entry.get("result") or entry.get("status"))
    return verdict in _WRONG_VERDICTS


def _texts(value: Any) -> list[str]:
    """把 str / list / dict 形式的证据字段收敛成非空文本列表（去重保序）。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            out.extend(_texts(item))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_texts(item))
        return out
    text = str(value).strip()
    return [text] if text else []


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _strong_ref(entry: dict) -> str:
    refs: list[str] = []
    for field in _STRONG_FIELDS:
        refs.extend(_texts(entry.get(field)))
    key = _norm(entry.get("evidence_kind") or entry.get("evidence_type"))
    if key in _STRONG_KINDS:
        refs.extend(_texts(entry.get("evidence_ref")))
        refs.extend(_texts(entry.get("evidence_text")))
    return "；".join(_unique(refs))


def _weak_ref(entry: dict) -> str:
    refs: list[str] = []
    for field in _WEAK_FIELDS:
        refs.extend(_texts(entry.get(field)))
    refs.extend(_texts(entry.get("evidence_ref")))
    refs.extend(_texts(entry.get("reason") or entry.get("note") or entry.get("notes")))
    return "；".join(_unique(refs))


def classify_evidence(entry: dict) -> tuple[str, str]:
    """返回单条样本的 ``(evidence_strength, evidence_ref)``。

    判定顺序（fail-closed，宁可 weak 也不把类别边界推断当 strong）：

    1. 调用方显式给了 ``evidence_strength`` → 以此为准，但 strong 无原文时降级 weak；
    2. 命中排除条件/核心关键词原文 → strong；
    3. 显式 ``evidence_kind=boundary`` 或类别边界推断说明 → weak；
    4. 只有 ``evidence_ref`` 但无法证明是原文 → weak；
    5. 无任何证据 → weak（evidence_ref 给出占位说明）。
    """
    explicit = _norm(entry.get("evidence_strength"))
    strong_ref = _strong_ref(entry)
    weak_ref = _weak_ref(entry)

    if explicit == EVIDENCE_STRONG:
        if strong_ref:
            return EVIDENCE_STRONG, strong_ref
        return EVIDENCE_WEAK, weak_ref or _MISSING_REF_TEXT
    if explicit == EVIDENCE_WEAK:
        return EVIDENCE_WEAK, weak_ref or _MISSING_REF_TEXT

    if strong_ref:
        return EVIDENCE_STRONG, strong_ref

    key = _norm(entry.get("evidence_kind") or entry.get("evidence_type"))
    if key in _WEAK_KINDS:
        return EVIDENCE_WEAK, weak_ref or _MISSING_REF_TEXT
    if weak_ref:
        return EVIDENCE_WEAK, weak_ref
    return EVIDENCE_WEAK, _MISSING_REF_TEXT


def _sample_key(entry: dict, index: int) -> Any:
    """样本在 review_priority 中的标识：优先显式 id，缺失退回 1-based 序号。"""
    for field in ("sample_id", "id", "name", "index"):
        value = entry.get(field)
        if value not in (None, ""):
            return value
    return index + 1


def _annotate_notes(notes: Any, counts: dict, groups: dict, pending: list) -> Any:
    summary = (
        f"证据强弱分层：strong={counts[EVIDENCE_STRONG]}（优先逐条核验），"
        f"weak={counts[EVIDENCE_WEAK]}（默认待复核/批量抽检）"
    )
    if isinstance(notes, dict):
        out = deepcopy(notes)
        out["evidence_strength_counts"] = dict(counts)
        out["pending_review"] = list(pending)
        out["review_priority"] = list(groups[EVIDENCE_STRONG] + groups[EVIDENCE_WEAK])
        out["summary"] = summary
        return out
    if isinstance(notes, str) and notes.strip():
        return f"{notes.rstrip()}\n{summary}"
    return {
        "evidence_strength_counts": dict(counts),
        "pending_review": list(pending),
        "review_priority": list(groups[EVIDENCE_STRONG] + groups[EVIDENCE_WEAK]),
        "summary": summary,
    }


def annotate_semantic_batch_check(draft: dict) -> dict:
    """为 semantic_batch_check 草案补齐证据强弱、默认状态与复核优先级。

    不修改入参（返回深拷贝），便于调用方在原始草案上重试/对比。
    """
    if not isinstance(draft, dict):
        raise TypeError("semantic_batch_check draft must be a dict")

    out = deepcopy(draft)
    samples = out.get("per_sample")
    if not isinstance(samples, list):
        samples = []

    counts = {EVIDENCE_STRONG: 0, EVIDENCE_WEAK: 0}
    groups: dict[str, list] = {EVIDENCE_STRONG: [], EVIDENCE_WEAK: []}
    pending: list = []

    for index, entry in enumerate(samples):
        if not isinstance(entry, dict):
            continue
        pointed = _is_wrong(entry)
        key = _sample_key(entry, index)
        if not pointed:
            # 非点名样本保持原状态，不参与复核优先级。
            continue

        strength, ref = classify_evidence(entry)
        entry["evidence_strength"] = strength
        entry["evidence_ref"] = ref
        if strength == EVIDENCE_STRONG:
            entry["status"] = STATUS_WRONG
            groups[EVIDENCE_STRONG].append(key)
        else:
            entry["status"] = STATUS_PENDING_REVIEW
            groups[EVIDENCE_WEAK].append(key)
            pending.append(key)
        counts[strength] += 1

    out["per_sample"] = samples
    out["evidence_strength_summary"] = dict(counts)
    out["review_priority_groups"] = {
        EVIDENCE_STRONG: list(groups[EVIDENCE_STRONG]),
        EVIDENCE_WEAK: list(groups[EVIDENCE_WEAK]),
    }
    out["review_priority"] = list(groups[EVIDENCE_STRONG] + groups[EVIDENCE_WEAK])
    out["notes"] = _annotate_notes(out.get("notes"), counts, groups, pending)
    return out


#: 语义别名：调用方按「构建/规范化草案」理解时也可用该入口。
build_draft = annotate_semantic_batch_check