from __future__ import annotations

from copy import deepcopy
from typing import Any

EVIDENCE_STRONG = "strong"
EVIDENCE_WEAK = "weak"

STATUS_WRONG = "wrong"
STATUS_PENDING_REVIEW = "pending_review"

_WRONG_VERDICTS = {
    "wrong", "incorrect", "mismatch", "error", "false_positive",
    "误判", "错误", "分类错误",
}

_STRONG_KINDS = {
    "exclusion", "exclusion_condition", "exclusion_rule", "exclusion_hit",
    "keyword", "core_keyword", "keyword_hit", "verbatim", "hard",
}
_WEAK_KINDS = {
    "boundary", "category_boundary", "boundary_inference", "inference",
    "guess", "heuristic",
}

_STRONG_FIELDS = (
    "matched_exclusions", "exclusion_matches", "matched_exclusion",
    "exclusion_condition", "exclusion_hits", "exclusion_rules",
    "matched_keywords", "keyword_matches", "matched_keyword",
    "core_keywords", "core_keyword", "keyword_hits",
)
_WEAK_FIELDS = (
    "boundary_reason", "category_boundary", "boundary_inference",
)

_MISSING_REF_TEXT = "未提供可定位原文/条件（按 weak 待复核）"

_LOCATABLE_REF_KINDS = {"verbatim", "boundary_condition"}


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _is_wrong(entry: dict) -> bool:
    if entry.get("is_wrong") is True or entry.get("pointed") is True:
        return True
    verdict = _norm(entry.get("verdict") or entry.get("result") or entry.get("status"))
    return verdict in _WRONG_VERDICTS


def _texts(value: Any) -> list[str]:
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
    return "reference" if _texts(entry.get("evidence_ref")) else "reason"


def _classify(entry: dict) -> tuple[str, str, str]:
    kind = _evidence_kind(entry)
    explicit = _norm(entry.get("evidence_strength"))
    strong_ref = _strong_ref(entry, kind)
    weak_fields = _weak_fields(entry)
    weak_ref = _weak_ref(entry)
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
    strength, ref, _ = _classify(entry)
    return strength, ref


def _sample_key(entry: dict) -> tuple[str | None, Any]:
    for field in ("sample_id", "id"):
        value = entry.get(field)
        if value not in (None, ""):
            return str(value).strip(), value
    return None, None


def _allocate_missing_display_key(index: int, taken: set[str]) -> str:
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

    counted_keys: set[str] = set()
    for record in records:
        entry = record["entry"]
        key = record["dedupe_key"]
        if key is None:
            if not record["pointed"]:
                continue
            strength, ref, ref_kind = _classify(entry)
            _apply(entry, strength, ref, ref_kind)
            _record(record["display_key"], strength)
            continue
        if key not in group_classification:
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
