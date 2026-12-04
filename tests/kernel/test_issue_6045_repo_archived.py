"""Issue #6045：仓库归档识别纯函数单测。"""
from __future__ import annotations

from src.kernel import repo_archive as ra

PUSH_403 = (
    "remote: <CH.00905403> Push failed, this project has archived "
    "(request-id HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj)"
)
NOT_FOUND_404 = "Project not found (request-id 772bb4c5e53b)"


def test_extract_request_id_from_push_text():
    assert ra.extract_request_id(PUSH_403) == \
        "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"


def test_extract_request_id_from_headers():
    assert ra.extract_request_id("boom", {"X-Request-Id": "rid-123"}) == "rid-123"


def test_classify_archived_push_403():
    assert ra.classify(403, PUSH_403) == ra.REASON_ARCHIVED
    assert ra.is_repo_archived(403, PUSH_403)


def test_classify_project_not_found_404():
    assert ra.classify(404, NOT_FOUND_404) == ra.REASON_PROJECT_NOT_FOUND
    assert ra.is_repo_archived(404, NOT_FOUND_404)


def test_resource_404_not_misclassified():
    assert ra.classify(404, '{"message":"Not Found"}') == ""
    assert not ra.is_repo_archived(404, "tree not found")


def test_plain_forbidden_not_archived():
    assert ra.classify(403, '{"message":"Forbidden"}') == ""
    assert not ra.is_repo_archived(403, "permission denied")


def test_build_error_payload_structured_fields():
    payload = ra.build_error_payload(
        status_code=403, text=PUSH_403, repo="owner/repo",
        provider="gitcode", layer=ra.FAILURE_LAYER_GIT_PROXY)
    assert payload["code"] == 403
    assert payload["error_code"] == "repo_archived"
    assert payload["error_type"] == "RepoArchivedError"
    assert payload["repo_state_fault"] is True
    assert payload["failure_category"] == "repo_state_fault"
    assert payload["failure_layer"] == "git_proxy"
    assert payload["request_id"] == "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"
    assert payload["failed_at"]
    assert "取消归档" in payload["recovery"]
    assert payload["repo"] == "owner/repo"


def test_recovery_guidance_for_project_not_found_mentions_rename():
    guidance = ra.recovery_guidance(ra.REASON_PROJECT_NOT_FOUND)
    assert "改名" in guidance and "归档" in guidance

def test_classify_disabled_project_403():
    assert ra.classify(403, "project has been disabled") == ra.REASON_DISABLED
    assert "启用" in ra.recovery_guidance(ra.REASON_DISABLED)


def test_extract_request_id_roundtrip_structured_payload():
    """回读 build_error_payload 的 JSON 时必须取真实 request-id，而非派生键。"""
    import json
    payload = ra.build_error_payload(
        status_code=403, text=PUSH_403, repo="owner/repo",
        layer=ra.FAILURE_LAYER_GIT_PROXY)
    assert payload["request_id_available"] is True
    assert ra.extract_request_id(json.dumps(payload)) == \
        "HEZszJgGiz/Pk1c8U7QSj/eMQjOiPprT/DbuzixP5Sj"


def test_extract_request_id_ignores_availability_flag_without_value():
    """仅有 ``request_id_available`` 时不得误取 ``_available``。"""
    assert ra.extract_request_id('{"request_id_available": true}') == ""


def test_build_error_payload_message_matches_reason():
    """不同 reason 的 message 必须可被 classify 回读为同一 reason。"""
    archived = ra.build_error_payload(
        status_code=403, text=PUSH_403, repo="o/r", reason=ra.REASON_ARCHIVED)
    assert ra.classify(403, archived["message"]) == ra.REASON_ARCHIVED
    disabled = ra.build_error_payload(
        status_code=403, text="project has been disabled", repo="o/r",
        reason=ra.REASON_DISABLED)
    assert ra.classify(403, disabled["message"]) == ra.REASON_DISABLED
    not_found = ra.build_error_payload(
        status_code=404, text=NOT_FOUND_404, repo="o/r",
        reason=ra.REASON_PROJECT_NOT_FOUND)
    assert ra.classify(404, not_found["message"]) == ra.REASON_PROJECT_NOT_FOUND
