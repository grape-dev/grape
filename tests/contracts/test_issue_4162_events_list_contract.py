import json
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_OPENAPI = _REPO / "src" / "api" / "frontend" / "shell" / "openapi.json"
_EVENTS_DOC = _REPO / "help" / "api" / "08-events.md"
_ISSUES_DOC = _REPO / "help" / "api" / "11-issues.md"


def _events_list_params():
    d = json.loads(_OPENAPI.read_text(encoding="utf-8"))
    op = d["paths"]["/api/events/{owner}/{repo}"]["get"]
    assert op["operationId"] == "events_list"
    return {p["name"]: p for p in op.get("parameters", [])}


class TestContractParams:
    def test_issue_param_present_with_normalization_doc(self):
        params = _events_list_params()
        assert "issue" in params
        p = params["issue"]
        assert p["in"] == "query"
        desc = p.get("description") or ""
        assert "normalized" in desc
        assert "#pr_" in desc
        assert "#0" in desc

    def test_seq_param_present_with_scope_doc(self):
        params = _events_list_params()
        assert "seq" in params
        p = params["seq"]
        assert p["in"] == "query"
        desc = p.get("description") or ""
        assert "live" in desc
        assert "archive" in desc

    def test_issue_param_documents_issues_view_alignment(self):
        params = _events_list_params()
        desc = params["issue"].get("description") or ""
        assert "pull_request" in desc
        assert "issues views" in desc

    def test_existing_params_unchanged(self):
        params = _events_list_params()
        for name in ("page", "page_size", "status"):
            assert name in params, f"existing param {name} must stay"


class TestEventsDoc:
    def test_events_list_doc_has_issue_and_seq_query(self):
        text = _EVENTS_DOC.read_text(encoding="utf-8")
        seg = text.split("operation_id=events_list")[1].split("---")[0]
        assert "`issue`" in seg and "`seq`" in seg

    def test_events_doc_documents_issues_view_alignment(self):
        text = _EVENTS_DOC.read_text(encoding="utf-8")
        seg = text.split("operation_id=events_list")[1].split("---")[0]
        assert "entity_type='pull_request'" in seg
        assert "issues events.total" in seg

    def test_events_doc_has_seq_scope_semantics(self):
        text = _EVENTS_DOC.read_text(encoding="utf-8")
        assert "全局单调" in text
        assert "archive" in text and "另属" in text.replace("另属一个域", "另属")
        assert "seq_scope" in text

    def test_events_detail_doc_has_seq_scope(self):
        text = _EVENTS_DOC.read_text(encoding="utf-8")
        seg = text.split("operation_id=events_detail")[1].split("---")[0]
        assert "seq_scope" in seg


class TestIssuesDoc:
    def test_issues_doc_mentions_seq_source_and_count_consistency(self):
        text = _ISSUES_DOC.read_text(encoding="utf-8")
        assert "seq_source" in text
        assert "events_count" in text
