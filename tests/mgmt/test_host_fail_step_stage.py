import inspect
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def test_detail_step_wins():
    from src.domains.mgmt.routes.repos import _host_fail_step
    assert _host_fail_step({"step": "owner_token"}) == "owner_token"
    assert _host_fail_step({"code": 400, "step": "token_missing"}) == "token_missing"
    assert _host_fail_step({"step": "create_webhook"}, default="github_host") == "create_webhook"


def test_fallback_when_no_step():
    from src.domains.mgmt.routes.repos import _host_fail_step
    assert _host_fail_step(None) == "precheck_permission"
    assert _host_fail_step({}) == "precheck_permission"
    assert _host_fail_step({"step": ""}) == "precheck_permission"
    assert _host_fail_step("plain upstream error") == "precheck_permission"
    assert _host_fail_step([("step", "x")]) == "precheck_permission"
    assert _host_fail_step({"code": 500}, default="configure_webhook_url") == "configure_webhook_url"


def test_host_repo_marks_real_stage_in_both_branches():
    from src.domains.mgmt.routes.repos import host_repo
    src = inspect.getsource(host_repo)
    hits = src.count("_host_fail_step(")
    assert hits >= 2, f"expected both GitHub and generic branches to derive the stage, got {hits}"
    assert '"partial", "precheck_permission"' not in src
    assert '"precheck_permission", _host_http_error_code' not in src
