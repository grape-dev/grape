"""Issue #6041：semantic_batch_check 草案证据强弱分层与复核优先级。

回归样本对齐 run 990501：classify 草案点名 17 条 wrong，QA 原文复核后维持 8 条、
撤回 9 条。本文件锁住：
- strong（命中排除条件/核心关键词原文）→ 状态 wrong，优先核验；
- weak（类别边界推断，如纯权益抱怨/审美诉求/纯对比）→ 默认待复核，不直接判 wrong；
- review_priority 按 strong 在前排序，weak 进入批量抽检；
- 证据不足/无原文时 fail-closed 降级为 weak，不伪判 strong。
"""
from __future__ import annotations

import copy

import pytest

from src.kernel.semantic_batch_check import (
    EVIDENCE_STRONG,
    EVIDENCE_WEAK,
    STATUS_PENDING_REVIEW,
    STATUS_WRONG,
    annotate_semantic_batch_check,
    classify_evidence,
)


def _strong_sample(sid: str, *, keyword: str = "") -> dict:
    # 8 条维持项：草案命中排除条件或核心关键词原文，QA 只做机械核验即可维持。
    return {
        "sample_id": sid,
        "verdict": "wrong",
        "reason": "命中分类错误条件",
        "evidence_kind": "keyword",
        "evidence_text": keyword or "报错原文：ImportError: cannot import name branch_guard",
        "evidence_ref": "log:line-42",
    }


def _weak_sample(sid: str, boundary: str) -> dict:
    # 9 条撤回项：纯权益抱怨/审美诉求/纯对比等类别边界推断。
    return {
        "sample_id": sid,
        "verdict": "wrong",
        "reason": "疑似分类错误",
        "evidence_kind": "boundary",
        "boundary_reason": boundary,
    }


def _run_990501_like_draft() -> dict:
    strong = [
        _strong_sample(f"keep-{i}", keyword=f"报错原文：{kw}")
        for i, kw in enumerate(
            [
                "Traceback: ImportError distributed_locks",
                "HTTP 500: branch_guard rejected",
                "命令行 --state 参数不存在",
                "actual=No module named src.user",
                "Evidence: 表名 grape_t_feedback_issue_quota 拼写错误",
                "repro: git worktree add 已存在路径",
                "error_code=workspace_unavailable",
                "命中排除条件：证据为可定位原文",
            ],
            1,
        )
    ]
    weak = [
        _weak_sample(f"withdraw-{i}", reason)
        for i, reason in enumerate(
            [
                "纯权益抱怨：用户只是表达对额度不满，未指向功能缺陷",
                "纯审美诉求：认为页面配色不好看，属于产品偏好而非分类错误",
                "纯对比：与竞品对比后表达期望，未命中错误条件",
                "类别边界：需求建议与缺陷的边界",
                "类别边界：体验优化与 bug 的边界",
                "类别边界：文档描述不清与功能错误的边界",
                "类别边界：主观评价，无可定位原文",
                "类别边界：期望行为未在 Spec 明确定义",
                "类别边界：同类问题归并口径存在争议",
            ],
            1,
        )
    ]
    return {"per_sample": strong + weak, "notes": {"run": "990501"}}


def test_run_990501_like_split_and_default_status():
    draft = _run_990501_like_draft()
    out = annotate_semantic_batch_check(draft)

    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 8, EVIDENCE_WEAK: 9}
    strong_ids = out["review_priority_groups"][EVIDENCE_STRONG]
    weak_ids = out["review_priority_groups"][EVIDENCE_WEAK]
    assert len(strong_ids) == 8
    assert len(weak_ids) == 9
    # strong 优先核验，weak 批量抽检；排序必须 strong 全在前。
    assert out["review_priority"] == strong_ids + weak_ids
    assert out["notes"]["pending_review"] == weak_ids
    assert out["notes"]["evidence_strength_counts"] == {EVIDENCE_STRONG: 8, EVIDENCE_WEAK: 9}
    assert "strong=8" in out["notes"]["evidence_strength_summary"]
    assert "weak=9" in out["notes"]["evidence_strength_summary"]
    # 上游 notes 原有字段不被覆盖。
    assert out["notes"]["run"] == "990501"

    by_id = {s["sample_id"]: s for s in out["per_sample"]}
    for sid in strong_ids:
        assert by_id[sid]["evidence_strength"] == EVIDENCE_STRONG
        assert by_id[sid]["status"] == STATUS_WRONG
        assert by_id[sid]["evidence_ref_kind"] == "verbatim"
        assert by_id[sid]["evidence_locatable"] is True
    for sid in weak_ids:
        assert by_id[sid]["evidence_strength"] == EVIDENCE_WEAK
        assert by_id[sid]["status"] == STATUS_PENDING_REVIEW
        assert by_id[sid]["status"] != STATUS_WRONG
        assert by_id[sid]["evidence_ref"]
        assert by_id[sid]["evidence_ref_kind"] == "boundary_condition"
        assert by_id[sid]["evidence_locatable"] is True


def test_input_draft_not_mutated():
    draft = _run_990501_like_draft()
    snapshot = copy.deepcopy(draft)
    annotate_semantic_batch_check(draft)
    assert draft == snapshot


def test_exclusion_condition_counts_as_strong():
    entry = {
        "sample_id": "s1",
        "verdict": "wrong",
        "exclusion_condition": "排除条件：日志中已出现完整 traceback",
    }
    strength, ref = classify_evidence(entry)
    assert strength == EVIDENCE_STRONG
    assert "完整 traceback" in ref


def test_core_keyword_verbatim_counts_as_strong():
    entry = {
        "sample_id": "s2",
        "verdict": "wrong",
        "core_keywords": ["ImportError", "branch_guard"],
    }
    strength, ref = classify_evidence(entry)
    assert strength == EVIDENCE_STRONG
    assert "ImportError" in ref and "branch_guard" in ref


def test_strong_without_ref_fails_closed_to_weak():
    entry = {
        "sample_id": "s3",
        "verdict": "wrong",
        "evidence_strength": "strong",
    }
    strength, ref = classify_evidence(entry)
    assert strength == EVIDENCE_WEAK
    assert ref  # 给出「未提供可定位原文」的提示，而不是伪造原文


def test_keyword_kind_without_verbatim_ref_fails_closed_to_weak():
    strength, ref = classify_evidence({
        "sample_id": "s3b",
        "verdict": "wrong",
        "evidence_kind": "keyword",
        "reason": "看起来像关键词命中，但没有原文",
    })
    assert strength == EVIDENCE_WEAK
    assert "没有原文" in ref


def test_keyword_kind_with_arbitrary_ref_does_not_earn_strong():
    # evidence_kind=keyword + 任意引用（非原文）不能直接判 strong。
    strength, ref = classify_evidence({
        "sample_id": "s3c",
        "verdict": "wrong",
        "evidence_kind": "keyword",
        "evidence_ref": "我觉得像关键词命中，但无原文可定位",
    })
    assert strength == EVIDENCE_WEAK
    assert "我觉得像" in ref


def test_boundary_evidence_overrides_stray_strong_fields():
    # 边界样本带杂散 strong 字段时仍按 weak，避免被翻成 wrong。
    out = annotate_semantic_batch_check(
        {"per_sample": [{
            "sample_id": "s5",
            "verdict": "wrong",
            "evidence_kind": "boundary",
            "boundary_reason": "纯对比：与竞品对比后表达期望",
            "core_keywords": ["foo"],
        }]}
    )
    entry = out["per_sample"][0]
    assert entry["evidence_strength"] == EVIDENCE_WEAK
    assert entry["status"] == STATUS_PENDING_REVIEW
    assert entry["evidence_ref_kind"] == "boundary_condition"
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 0, EVIDENCE_WEAK: 1}


def test_weak_reason_fallback_marked_not_locatable():
    out = annotate_semantic_batch_check(
        {"per_sample": [{
            "sample_id": "s6",
            "verdict": "wrong",
            "reason": "疑似分类错误",
        }]}
    )
    entry = out["per_sample"][0]
    assert entry["evidence_strength"] == EVIDENCE_WEAK
    assert entry["evidence_ref_kind"] == "reason"
    assert entry["evidence_locatable"] is False
    assert entry["evidence_ref"] == "疑似分类错误"


def test_boundary_inference_is_weak_pending_review():
    out = annotate_semantic_batch_check(
        {"per_sample": [{
            "sample_id": "s4",
            "verdict": "wrong",
            "category_boundary": "纯对比诉求与缺陷的类别边界",
        }]}
    )
    entry = out["per_sample"][0]
    assert entry["evidence_strength"] == EVIDENCE_WEAK
    assert entry["status"] == STATUS_PENDING_REVIEW
    assert "类别边界" in entry["evidence_ref"]
    assert out["review_priority"] == ["s4"]


def test_non_pointed_sample_kept_out_of_priority():
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": "ok-1", "verdict": "ok", "status": "ok"},
            {"sample_id": "wrong-1", "verdict": "wrong", "core_keyword": "ImportError"},
        ]}
    )
    by_id = {s["sample_id"]: s for s in out["per_sample"]}
    # 非点名样本原状态保持不变，也不补 evidence_strength。
    assert by_id["ok-1"]["status"] == "ok"
    assert "evidence_strength" not in by_id["ok-1"]
    assert out["review_priority"] == ["wrong-1"]
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 1, EVIDENCE_WEAK: 0}


def test_notes_string_gets_summary_appended():
    out = annotate_semantic_batch_check(
        {"per_sample": [{"sample_id": "w", "verdict": "wrong", "boundary_reason": "边界"}],
         "notes": "原始备注"}
    )
    assert isinstance(out["notes"], str)
    assert out["notes"].startswith("原始备注")
    assert "strong=0" in out["notes"] and "weak=1" in out["notes"]


def test_notes_dict_keeps_upstream_summary():
    out = annotate_semantic_batch_check(
        {"per_sample": [{"sample_id": "w", "verdict": "wrong", "boundary_reason": "边界"}],
         "notes": {"summary": "上游原始结论", "run": "990501"}}
    )
    assert out["notes"]["summary"] == "上游原始结论"
    assert out["notes"]["run"] == "990501"
    assert "weak=1" in out["notes"]["evidence_strength_summary"]


def test_duplicate_sample_id_deduped_in_review_priority():
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": "dup", "verdict": "wrong", "core_keyword": "ImportError"},
            {"sample_id": "dup", "verdict": "wrong", "boundary_reason": "边界"},
            {"sample_id": "other", "verdict": "wrong", "boundary_reason": "边界"},
        ]}
    )
    assert out["review_priority"] == ["dup", "other"]
    # 同步本内证据冲突（strong + weak）：任一条 boundary 即整组 fail-closed 为 weak。
    assert out["review_priority_groups"][EVIDENCE_STRONG] == []
    assert out["review_priority_groups"][EVIDENCE_WEAK] == ["dup", "other"]
    assert out["notes"]["pending_review"] == ["dup", "other"]
    # 重复 sample_id 只在首条计数：摘要总数必须与复核优先级一致。
    counts = out["evidence_strength_summary"]
    assert counts == {EVIDENCE_STRONG: 0, EVIDENCE_WEAK: 2}
    assert sum(counts.values()) == len(out["review_priority"])
    assert out["notes"]["evidence_strength_counts"] == counts

    # per_sample 中重复项必须复用整组分类，单条状态与 summary/priority 同口径。
    dup_entries = [s for s in out["per_sample"] if s["sample_id"] == "dup"]
    assert len(dup_entries) == 2
    assert {s["evidence_strength"] for s in dup_entries} == {EVIDENCE_WEAK}
    assert {s["status"] for s in dup_entries} == {STATUS_PENDING_REVIEW}
    assert out["review_priority_groups"][EVIDENCE_WEAK] == ["dup", "other"]


def test_index_fallback_does_not_dedupe_against_explicit_numeric_id():
    # 缺 id 样本的序号回退键不得与显式数字 sample_id 撞键：两条必须独立分类。
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"verdict": "wrong", "boundary_reason": "类别边界"},
            {"sample_id": 1, "verdict": "wrong", "core_keyword": "ImportError"},
        ]}
    )
    first, second = out["per_sample"]
    assert first["evidence_strength"] == EVIDENCE_WEAK
    assert first["status"] == STATUS_PENDING_REVIEW
    assert second["evidence_strength"] == EVIDENCE_STRONG
    assert second["status"] == STATUS_WRONG
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 1, EVIDENCE_WEAK: 1}
    assert sum(out["evidence_strength_summary"].values()) == 2


def test_sample_id_types_normalized_for_dedupe():
    # 1 与 "1" 视为同一样本，只计数一次；同步本内 strong+weak 冲突按 fail-closed weak。
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": 1, "verdict": "wrong", "core_keyword": "ImportError"},
            {"sample_id": "1", "verdict": "wrong", "boundary_reason": "边界"},
        ]}
    )
    entries = out["per_sample"]
    assert {s["evidence_strength"] for s in entries} == {EVIDENCE_WEAK}
    assert {s["status"] for s in entries} == {STATUS_PENDING_REVIEW}
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 0, EVIDENCE_WEAK: 1}
    assert out["review_priority"] == [1]


def test_non_pointed_duplicate_aligns_with_pointed_first_entry():
    # 同一显式 id 先点名后非点名时，非点名条目对齐首条状态，避免单条状态冲突。
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": "dup", "verdict": "wrong", "core_keyword": "ImportError"},
            {"sample_id": "dup", "verdict": "ok", "status": "ok"},
        ]}
    )
    entries = out["per_sample"]
    assert {s["status"] for s in entries} == {STATUS_WRONG}
    assert {s["evidence_strength"] for s in entries} == {EVIDENCE_STRONG}
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 1, EVIDENCE_WEAK: 0}
    assert out["review_priority"] == ["dup"]


def test_missing_id_display_key_does_not_collide_with_explicit_numeric_id():
    # 缺 id 样本的展示键不得与显式数字 sample_id 撞值：strong/weak 两组必须可区分。
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"verdict": "wrong", "boundary_reason": "类别边界"},
            {"sample_id": 1, "verdict": "wrong", "core_keyword": "ImportError"},
        ]}
    )
    strong_ids = out["review_priority_groups"][EVIDENCE_STRONG]
    weak_ids = out["review_priority_groups"][EVIDENCE_WEAK]
    assert strong_ids == [1]
    assert weak_ids != [1]
    assert weak_ids[0] != 1
    assert set(map(repr, strong_ids)).isdisjoint(map(repr, weak_ids))
    assert out["review_priority"] == strong_ids + weak_ids
    assert out["notes"]["pending_review"] == weak_ids


def test_duplicate_sample_id_pointed_anywhere_is_order_independent():
    # 同 id 任一条目点名即整体分类，正反顺序结果一致（无冲突证据时保持 strong）。
    forward = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": "dup", "verdict": "wrong", "core_keyword": "ImportError"},
            {"sample_id": "dup", "verdict": "ok", "status": "ok"},
        ]}
    )
    reverse = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": "dup", "verdict": "ok", "status": "ok"},
            {"sample_id": "dup", "verdict": "wrong", "core_keyword": "ImportError"},
        ]}
    )
    for out in (forward, reverse):
        entries = out["per_sample"]
        assert {s["status"] for s in entries} == {STATUS_WRONG}
        assert {s["evidence_strength"] for s in entries} == {EVIDENCE_STRONG}
        assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 1, EVIDENCE_WEAK: 0}
        assert out["review_priority"] == ["dup"]
        assert out["notes"]["pending_review"] == []


def test_duplicate_sample_id_conflicting_evidence_fail_closed_order_independent():
    # 同一 sample_id 多条均点名且证据冲突（strong vs boundary）：任一条 boundary
    # 即整组 fail-closed 为 weak，正反两种条目顺序必须得到同一结果。
    strong = {"sample_id": "dup", "verdict": "wrong", "core_keyword": "ImportError"}
    weak = {"sample_id": "dup", "verdict": "wrong", "boundary_reason": "类别边界"}

    forward = annotate_semantic_batch_check({"per_sample": [strong, weak]})
    reverse = annotate_semantic_batch_check({"per_sample": [weak, strong]})

    results = []
    for out in (forward, reverse):
        entries = out["per_sample"]
        assert {s["evidence_strength"] for s in entries} == {EVIDENCE_WEAK}
        assert {s["status"] for s in entries} == {STATUS_PENDING_REVIEW}
        assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 0, EVIDENCE_WEAK: 1}
        assert out["review_priority_groups"][EVIDENCE_STRONG] == []
        assert out["review_priority_groups"][EVIDENCE_WEAK] == ["dup"]
        assert out["review_priority"] == ["dup"]
        assert out["notes"]["pending_review"] == ["dup"]
        results.append(
            (
                entries[0]["evidence_ref"],
                entries[0]["evidence_ref_kind"],
                entries[0]["evidence_locatable"],
            )
        )

    # 聚合后的证据选择也与顺序无关，不能只靠交换顺序碰巧一致。
    assert results[0] == results[1]


def test_missing_id_display_key_avoids_explicit_index_like_id_collision():
    # 缺 id 样本的 ``index:N`` 展示键不得与显式字符串 id（如 "index:1"）撞键，
    # 否则 review_priority 会出现重复键。
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"verdict": "wrong", "boundary_reason": "类别边界"},
            {"sample_id": "index:1", "verdict": "wrong", "core_keyword": "ImportError"},
        ]}
    )

    strong_ids = out["review_priority_groups"][EVIDENCE_STRONG]
    weak_ids = out["review_priority_groups"][EVIDENCE_WEAK]
    assert strong_ids == ["index:1"]
    assert weak_ids != ["index:1"]
    assert "index:1" not in weak_ids
    assert out["review_priority"] == strong_ids + weak_ids
    # 整条优先级列表必须没有重复键。
    assert len(out["review_priority"]) == len(set(map(str, out["review_priority"])))
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 1, EVIDENCE_WEAK: 1}


def test_duplicate_sample_id_all_non_pointed_keeps_original_status():
    # 全部条目非点名时保持原状态，不补证据、不进入复核优先级。
    out = annotate_semantic_batch_check(
        {"per_sample": [
            {"sample_id": "dup", "verdict": "ok", "status": "ok"},
            {"sample_id": "dup", "verdict": "ok", "status": "ok"},
        ]}
    )
    assert {s["status"] for s in out["per_sample"]} == {"ok"}
    assert all("evidence_strength" not in s for s in out["per_sample"])
    assert out["evidence_strength_summary"] == {EVIDENCE_STRONG: 0, EVIDENCE_WEAK: 0}
    assert out["review_priority"] == []


def test_rejects_non_dict_draft():
    with pytest.raises(TypeError):
        annotate_semantic_batch_check(None)  # type: ignore[arg-type]