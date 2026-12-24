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

    def test_issues_num_from_issue_id_delegates(self):
        import src.domains.runtime.routes.issues as issues_mod
        from src.kernel.issue_ident import normalize_issue_ident
        for raw in ("#252", "252", "#pr_7", "pr_7", "IKW28R", "IKXR3A", "", None):
            assert issues_mod._num_from_issue_id(raw) == normalize_issue_ident(raw)

    def test_events_list_does_not_inline_normalization(self):
        import src.domains.runtime.routes.events as events_mod
        src = inspect.getsource(events_mod.list_events)
        assert 'lstrip("#")' not in src
        assert "src.kernel.issue_ident" in inspect.getsource(events_mod)

    def test_issues_grouping_does_not_inline_normalization(self):
        import src.domains.runtime.routes.issues as issues_mod
        src = inspect.getsource(issues_mod._group_events_by_issue)
        assert 'f"#{_n}"' not in src
