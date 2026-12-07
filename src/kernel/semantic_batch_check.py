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
- ``evidence_kind=exclusion/keyword`` 只有在同时给出 ``evidence_text``（可定位原文）
  或 ``evidence_verbatim=True`` 时才判 strong；仅有 ``evidence_ref`` 的引用不算
  原文证据，fail-closed 降级为 weak；
- 显式 ``boundary`` / ``boundary_reason`` 等类别边界证据优先于 strong 字段：同一条
  同时带非空 strong 字段与边界证据时按 weak 处理，避免杂散字段把边界样本翻成 wrong；
- ``evidence_ref``：可定位原文/条件；strong 必须可机械核验，否则降级 weak。

输出在保留原字段的前提下新增：

- 每条：``evidence_strength``（strong/weak）、``evidence_ref``、
  ``evidence_ref_kind``（verbatim/boundary_condition/reference/reason/placeholder）、
  ``evidence_locatable``（是否可定位原文/条件）、``status``；
- 顶层：``review_priority``（strong 在前的有序样本 id）、
  ``review_priority_groups``（按强弱分组）、``evidence_strength_summary``；
- ``notes`` 同步补充强弱计数、待复核清单与优先级摘要；若上游 ``notes`` 已有
  ``summary`` 则原样保留，强弱摘要写入 ``evidence_strength_summary``。

状态口径：strong 点名维持 ``wrong``；weak 点名默认 ``pending_review``（「待复核」），
不再直接判 wrong。重复的显式 ``sample_id``/``id``（按字符串归一，``1`` 与 ``"1"``
视为同一样本）先按 id 汇总再整体处理：只要同一样本任一条目被点名，该样本的全部条目
都统一分类与状态，且采用**确定性聚合**——任一点名条目判 weak（含类别边界/证据不足）
即整组 fail-closed 为 weak；仅当全部点名条目都能机械核验为 strong 时才判 strong，
结果与条目顺序无关。只有全部条目都非点名时才保持各自原状态、不进入
review_priority。每个样本只计数/分组一次，保证 ``per_sample`` 单条标注与
``evidence_strength_summary``/``review_priority_groups`` 同口径。缺显式 id 的样本
彼此独立、不参与去重；其展示键使用 ``index:<1-based 序号>`` 前缀，并在分配时对全部
显式 id 做命名空间检测（冲突时追加后缀），避免与显式字符串 id（如 ``"index:1"``）
撞键导致 ``review_priority`` 出现重复键。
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

#: evidence_ref 可定位（机械原文或明确边界条件）的来源类型。
_LOCATABLE_REF_KINDS = {"verbatim", "boundary_condition"}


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
    if isinstance(value, (list, tuple)):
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


def _evidence_kind(entry: dict) -> str:
    return _norm(entry.get("evidence_kind") or entry.get("evidence_type"))


def _weak_fields(entry: dict) -> list[str]:
    refs: list[str] = []
    for field in _WEAK_FIELDS:
        refs.extend(_texts(entry.get(field)))
    return _unique(refs)


def _strong_ref(entry: dict, kind: str) -> str:
    """收集 strong 证据。仅引用 ``evidence_ref`` 不算原文，须有 verbatim 标记。"""
    refs: list[str] = []
    for field in _STRONG_FIELDS:
        refs.extend(_texts(entry.get(field)))
    evidence_text = _texts(entry.get("evidence_text"))
    refs.extend(evidence_text)
    verbatim = entry.get("evidence_verbatim") is True or bool(evidence_text)
    if verbatim and kind in _STRONG_KINDS:
        refs.extend(_texts(entry.get("evidence_ref")))
    return "；".join(_unique(refs))


def _weak_ref(entry: dict) -> str:
    refs: list[str] = list(_weak_fields(entry))
    refs.extend(_texts(entry.get("evidence_ref")))
    refs.extend(_texts(entry.get("reason") or entry.get("note") or entry.get("notes")))
    return "；".join(_unique(refs))


def _weak_ref_kind(entry: dict) -> str:
    """区分 weak 的 evidence_ref 来源：调用方引用 / 普通理由。"""
    return "reference" if _texts(entry.get("evidence_ref")) else "reason"


def _classify(entry: dict) -> tuple[str, str, str]:
    """返回 ``(strength, ref, ref_kind)``。"""
    kind = _evidence_kind(entry)
    explicit = _norm(entry.get("evidence_strength"))
    strong_ref = _strong_ref(entry, kind)
    weak_fields = _weak_fields(entry)
    weak_ref = _weak_ref(entry)
    # 显式 boundary / 边界理由优先：与 strong 字段冲突时按 weak 处理。
    has_boundary = kind in _WEAK_KINDS or bool(weak_fields)

    if has_boundary:
        if weak_fields:
            return EVIDENCE_WEAK, weak_ref, "boundary_condition"
        if weak_ref:
            return EVIDENCE_WEAK, weak_ref, "reference"
        return EVIDENCE_WEAK, _MISSING_REF_TEXT, "placeholder"
    if explicit == EVIDENCE_STRONG:
        if strong_ref:
            return EVIDENCE_STRONG, strong_ref, "verbatim"
        if weak_ref:
            return EVIDENCE_WEAK, weak_ref, "reason"
        return EVIDENCE_WEAK, _MISSING_REF_TEXT, "placeholder"
    if explicit == EVIDENCE_WEAK:
        if weak_ref:
            return EVIDENCE_WEAK, weak_ref, _weak_ref_kind(entry)
        return EVIDENCE_WEAK, _MISSING_REF_TEXT, "placeholder"
    if strong_ref:
        return EVIDENCE_STRONG, strong_ref, "verbatim"
    if weak_ref:
        return EVIDENCE_WEAK, weak_ref, _weak_ref_kind(entry)
    return EVIDENCE_WEAK, _MISSING_REF_TEXT, "placeholder"


def classify_evidence(entry: dict) -> tuple[str, str]:
    """返回单条样本的 ``(evidence_strength, evidence_ref)``。

    判定顺序（fail-closed，宁可 weak 也不把类别边界推断当 strong）：

    1. 显式 ``evidence_kind=boundary`` 或类别边界理由 → weak（优先于 strong 字段）；
    2. 调用方显式给了 ``evidence_strength`` → 以此为准，但 strong 无原文时降级 weak；
    3. 命中排除条件/核心关键词原文（或 ``evidence_text``/``evidence_verbatim``）→ strong；
    4. 只有 ``evidence_ref`` 但无法证明是原文 → weak；
    5. 无任何证据 → weak（evidence_ref 给出占位说明）。
    """
    strength, ref, _ = _classify(entry)
    return strength, ref


def _sample_key(entry: dict) -> tuple[str | None, Any]:
    """返回 ``(dedupe_key, display_key)``。

    - ``dedupe_key``：仅显式 ``sample_id``/``id`` 才有；按字符串归一并去空白，
      使 ``1`` 与 ``"1"`` 视为同一样本。缺显式 id 时为 ``None``，表示不参与去重。
    - ``display_key``：显式 id 的原值；缺显式 id 时为 ``None``，由调用方在命名空间
      检测后分配展示键，保证与所有显式 id 不撞值。
    """
    for field in ("sample_id", "id"):
        value = entry.get(field)
        if value not in (None, ""):
            return str(value).strip(), value
    return None, None


def _allocate_missing_display_key(index: int, taken: set[str]) -> str:
    """为缺 id 样本分配不与任何已占用展示键冲突的 ``index:<序号>`` 键。"""
    base = f"index:{index + 1}"
    candidate = base
    suffix = 1
    while candidate in taken:
        suffix += 1
        candidate = f"{base}:{suffix}"
    return candidate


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
        # 保留上游 summary，强弱摘要写入独立键，避免覆盖上游结论。
        out["evidence_strength_summary"] = summary
        return out
    if isinstance(notes, str) and notes.strip():
        return f"{notes.rstrip()}\n{summary}"
    return {
        "evidence_strength_counts": dict(counts),
        "pending_review": list(pending),
        "review_priority": list(groups[EVIDENCE_STRONG] + groups[EVIDENCE_WEAK]),
        "evidence_strength_summary": summary,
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

    def _apply(entry: dict, strength: str, ref: str, ref_kind: str) -> None:
        entry["evidence_strength"] = strength
        entry["evidence_ref"] = ref
        entry["evidence_ref_kind"] = ref_kind
        entry["evidence_locatable"] = ref_kind in _LOCATABLE_REF_KINDS
        entry["status"] = (
            STATUS_WRONG if strength == EVIDENCE_STRONG else STATUS_PENDING_REVIEW
        )

    def _record(display_key: Any, strength: str) -> None:
        counts[strength] += 1
        groups[strength].append(display_key)
        if strength == EVIDENCE_WEAK:
            pending.append(display_key)

    #: 逐条预扫描，保留原始顺序用于最终应用与计数。缺 id 样本的展示键需先对
    #: 全部显式 id 做命名空间检测，避免与显式字符串 id（如 ``"index:1"``）撞键。
    explicit_display = {
        str(value).strip()
        for entry in samples
        if isinstance(entry, dict)
        for value in (entry.get("sample_id"), entry.get("id"))
        if value not in (None, "")
    }
    taken_display: set[str] = set(explicit_display)

    records: list[dict] = []
    for index, entry in enumerate(samples):
        if not isinstance(entry, dict):
            continue
        dedupe_key, display_key = _sample_key(entry)
        if dedupe_key is None:
            display_key = _allocate_missing_display_key(index, taken_display)
            taken_display.add(display_key)
        records.append(
            {
                "entry": entry,
                "dedupe_key": dedupe_key,
                "display_key": display_key,
                "pointed": _is_wrong(entry),
            }
        )

    #: 按显式 id 汇总点名条目并做确定性聚合：任一点名条目 weak
    #: （类别边界/证据不足）即整组 fail-closed 为 weak；仅当全部点名条目都可机械
    #: 核验为 strong 时才判 strong，结果与条目顺序无关。同强弱的多条证据按
    #: ``(evidence_ref_kind, evidence_ref)`` 排序取首条，进一步消除顺序依赖。
    group_classifications: dict[str, list[tuple[str, str, str]]] = {}
    group_display: dict[str, Any] = {}
    for record in records:
        key = record["dedupe_key"]
        if key is None or not record["pointed"]:
            continue
        group_classifications.setdefault(key, []).append(_classify(record["entry"]))
        group_display.setdefault(key, record["display_key"])

    group_classification: dict[str, tuple[str, str, str]] = {}
    for key, classifications in group_classifications.items():
        strengths = {classif[0] for classif in classifications}
        if EVIDENCE_WEAK in strengths:
            candidates = [c for c in classifications if c[0] == EVIDENCE_WEAK]
        else:
            candidates = classifications
        group_classification[key] = sorted(
            candidates, key=lambda classif: (classif[2], classif[1])
        )[0]

    #: 已计入 summary/priority 的显式 id（每个样本只计一次）。
    counted_keys: set[str] = set()
    for record in records:
        entry = record["entry"]
        key = record["dedupe_key"]
        if key is None:
            # 缺显式 id：展示键独立分类，不参与去重。
            if not record["pointed"]:
                continue
            strength, ref, ref_kind = _classify(entry)
            _apply(entry, strength, ref, ref_kind)
            _record(record["display_key"], strength)
            continue
        if key not in group_classification:
            # 该显式 id 全部条目均非点名：保持各自原状态，不进入复核优先级。
            continue
        strength, ref, ref_kind = group_classification[key]
        _apply(entry, strength, ref, ref_kind)
        if key not in counted_keys:
            counted_keys.add(key)
            _record(group_display[key], strength)

    out["per_sample"] = samples
    out["evidence_strength_summary"] = dict(counts)
    out["review_priority_groups"] = {
        EVIDENCE_STRONG: list(groups[EVIDENCE_STRONG]),
        EVIDENCE_WEAK: list(groups[EVIDENCE_WEAK]),
    }
    out["review_priority"] = list(groups[EVIDENCE_STRONG] + groups[EVIDENCE_WEAK])
    out["notes"] = _annotate_notes(out.get("notes"), counts, groups, pending)
    return out