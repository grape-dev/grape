"""Issue #4162 切片⑥：issue 引用归一化收敛为内核唯一实现（QA P3-2）。

QA 复审（PR #2081 note_id=203285990）判定：`events.py` 内联
`strip().lstrip("#")` 归一化与 `issues.py::_num_from_issue_id` 并行且语义分叉
（`#pr_7` 一处透传、一处返回空）。本切片把归一化收敛到 `src/kernel/issue_ident.py`，
两处调用点只做消费，不再各自复制规则。

Seam（内核公开函数，供 routes 层消费）：
- `canonical_issue_ref`：`n` / `#n` / `##n` → `#n`；`#pr_<n>` 原样；空 → `""`
- `issue_id_candidates`：`#N` → `['#N', 'N']`（兼容历史裸数字行）；`#pr_n` → `['#pr_n']`
- `issue_number_of`：issues 视图分组编号（`#pr_*` → `""`、数字 → 数字、平台 ident → 原样）
- `is_pr_subscription_ref`：PR 订阅伪 id 判据（Issue #252 同号不同实体）

回归断言：routes 层不得再内联归一化（禁止规则回潮）。
"""
import inspect
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)


class TestCanonicalIssueRef:
    def test_plain_number_normalized_to_hash_form(self):
        from src.kernel.issue_ident import canonical_issue_ref
        assert canonical_issue_ref("123") == "#123"

    def test_hash_form_is_stable(self):
        from src.kernel.issue_ident import canonical_issue_ref
        assert canonical_issue_ref("#123") == "#123"

    def test_extra_hashes_collapsed(self):
        from src.kernel.issue_ident import canonical_issue_ref
        assert canonical_issue_ref("##123") == "#123"
        assert canonical_issue_ref(" ###123 ") == "#123"

    def test_pr_subscription_ref_passthrough(self):
        from src.kernel.issue_ident import canonical_issue_ref
        assert canonical_issue_ref("#pr_7") == "#pr_7"
        assert canonical_issue_ref("pr_7") == "#pr_7"

    def test_empty_and_none(self):
        from src.kernel.issue_ident import canonical_issue_ref
        assert canonical_issue_ref("") == ""
        assert canonical_issue_ref("   ") == ""
        assert canonical_issue_ref(None) == ""

    def test_platform_ident(self):
        from src.kernel.issue_ident import canonical_issue_ref
        assert canonical_issue_ref("IKW28R") == "#IKW28R"


class TestIssueIdCandidates:
    def test_numeric_ref_has_bare_history_form(self):
        from src.kernel.issue_ident import issue_id_candidates
        assert issue_id_candidates("#123") == ["#123", "123"]
        assert issue_id_candidates("123") == ["#123", "123"]

    def test_pr_subscription_ref_has_single_form(self):
        from src.kernel.issue_ident import issue_id_candidates
        assert issue_id_candidates("#pr_7") == ["#pr_7"]

    def test_empty_has_no_candidates(self):
        from src.kernel.issue_ident import issue_id_candidates
        assert issue_id_candidates("") == []
        assert issue_id_candidates(None) == []


class TestIssueNumberOf:
    def test_numeric(self):
        from src.kernel.issue_ident import issue_number_of
        assert issue_number_of("#252") == "252"
        assert issue_number_of("252") == "252"
        assert issue_number_of("  #252  ") == "252"

    def test_pr_subscription_excluded(self):
        from src.kernel.issue_ident import issue_number_of
        assert issue_number_of("#pr_7") == ""
        assert issue_number_of("pr_7") == ""

    def test_platform_ident_kept(self):
        from src.kernel.issue_ident import issue_number_of
        assert issue_number_of("IKUDWW") == "IKUDWW"
        assert issue_number_of("#IKUDWW") == "IKUDWW"

    def test_platform_ident_with_digits_keeps_legacy_extraction(self):
        # 锁定现状防误改：含数字的平台 ident 仍按历史「先取数字段」处理
        # （Issue #3055 改造未覆盖该形态；本单只做归一口径收敛，不改分组口径）。
        from src.kernel.issue_ident import issue_number_of
        assert issue_number_of("#IKW28R") == "28"

    def test_empty(self):
        from src.kernel.issue_ident import issue_number_of
        assert issue_number_of("") == ""
        assert issue_number_of(None) == ""


class TestIsPrSubscriptionRef:
    def test_pr_ref(self):
        from src.kernel.issue_ident import is_pr_subscription_ref
        assert is_pr_subscription_ref("#pr_7") is True
        assert is_pr_subscription_ref("pr_7") is True

    def test_issue_ref(self):
        from src.kernel.issue_ident import is_pr_subscription_ref
        assert is_pr_subscription_ref("#7") is False
        assert is_pr_subscription_ref("7") is False
        assert is_pr_subscription_ref("") is False


class TestRoutesDelegateToKernel:
    """两个历史调用点必须共用同一实现（语义分叉即红）。"""

    def test_issues_num_from_issue_id_delegates(self):
        # QA round-16：归组键保持完整 ident（#4341 门禁语义——IKXR3A/B/C 独立
        # 分桶）；delegation 断言改为「normalize 逻辑只在内核」，不再与
        # issue_number_of（含数字 ident 取数字段的编号语义）强等——两者语义
        # 有意不同：归组≠编号。
        import src.domains.runtime.routes.issues as issues_mod
        from src.kernel.issue_ident import normalize_issue_ident
        for raw in ("#252", "252", "#pr_7", "pr_7", "IKW28R", "IKXR3A", "", None):
            assert issues_mod._num_from_issue_id(raw) == normalize_issue_ident(raw)

    def test_events_list_does_not_inline_normalization(self):
        import src.domains.runtime.routes.events as events_mod
        src = inspect.getsource(events_mod.list_events)
        # 规则只在内核：路由层再出现 # 归一化字面量即回潮
        assert 'lstrip("#")' not in src
        assert "src.kernel.issue_ident" in inspect.getsource(events_mod)

    def test_issues_grouping_does_not_inline_normalization(self):
        import src.domains.runtime.routes.issues as issues_mod
        src = inspect.getsource(issues_mod._group_events_by_issue)
        assert 'f"#{_n}"' not in src