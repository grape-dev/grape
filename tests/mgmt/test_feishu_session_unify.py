from src.domains.runtime.im.handler_async import _resolve_oc_sid


def test_conv_priority_when_nonempty():
    conv = {"runtime_session_id": "ses_web1", "id": "c1"}
    assert _resolve_oc_sid(conv, "ses_repoX") == "ses_web1"


def test_fallback_repo_when_empty():
    assert _resolve_oc_sid({"runtime_session_id": ""}, "ses_repoX") == ""


def test_fallback_repo_when_missing():
    assert _resolve_oc_sid({}, "ses_repoX") == ""
    assert _resolve_oc_sid(None, "ses_repoX") == ""


def test_empty_both():
    assert _resolve_oc_sid({"runtime_session_id": "   "}, "") == ""
    assert _resolve_oc_sid(None, "") == ""


def test_conv_wins_over_repo_even_if_both():
    assert _resolve_oc_sid({"runtime_session_id": "ses_conv"}, "ses_repoOld") == "ses_conv"
