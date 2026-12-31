import os
import urllib.parse

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import clear_git_repo_checks_workflows_cache
from src.api.main import app
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98735
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_123"
SHA = "30e3c73740fb8f8722d05d81c0f6539bb254e165"
SHORT = "30e3c7374"
BRANCH = "feat/issue-4506"
OTHER_SHA = "b" * 40
PR_NUMBER = "2385"
CHECKS_PATH = f"/api/git-repo/{OWNER}/{REPO}/commits/{{ref}}/check-runs"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    clear_git_repo_checks_workflows_cache()
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()
    clear_git_repo_checks_workflows_cache()


def _run(rid, workflow="CI", status="COMPLETED", head_sha=SHA, **extra):
    item = {"workflow_run_id": str(rid), "workflow_id": f"wf-{rid}",
            "workflow_name": workflow, "title": f"run {rid}", "status": status,
            "run_number": rid, "head_branch": BRANCH, "head_sha": head_sha,
            "actor": {"login": "ci-bot"}, "start_time": 1, "end_time": 2}
    item.update(extra)
    return item


def _jobs(rid, names, status="COMPLETED"):
    return {int(rid): {"total_count": len(names),
                       "jobs": [{"id": f"j-{n}", "name": n, "status": status}
                                for n in names]}}


def _q(url):
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


def _mock_upstream(monkeypatch, *, runs_pages=None, jobs=None, workflows=0,
                   commits=None, pulls=None, workflows_error=None,
                   pulls_error=None, runs_error=None, page2_404=False):
    calls = []
    runs_pages = runs_pages or {}

    def _fake_req(method, url, token="", body=None):
        calls.append({"method": method, "url": url})
        if "/actions/workflows" in url:
            if workflows_error is not None:
                raise UpstreamAPIError("GET", url, workflows_error, '{"error_message":"err"}')
            if workflows is None:
                raise UpstreamAPIError("GET", url, 404, '{"error_message":"Not Found"}')
            return {"total_count": workflows, "workflows": [{}] * workflows}
        if "/actions/runs" in url and url.rstrip("/").endswith("/jobs"):
            rid = url.rstrip("/").split("/")[-2]
            return (jobs or {}).get(int(rid), {"total_count": 0, "jobs": []})
        if "/actions/runs" in url:
            page = int((_q(url).get("page") or ["1"])[0])
            if page2_404 and page >= 2:
                raise UpstreamAPIError("GET", url, 404, '{"error_message":"Not Found"}')
            if runs_error is not None and (page == 1 or runs_error != 404):
                raise UpstreamAPIError("GET", url, runs_error, '{"error_message":"err"}')
            return runs_pages.get(page, {"total_count": 0, "workflow_runs": []})
        if "/pulls/" in url:
            if pulls_error is not None:
                raise UpstreamAPIError("GET", url, pulls_error, '{"error_message":"err"}')
            if pulls is None:
                raise UpstreamAPIError("GET", url, 404, '{"error_message":"Not Found"}')
            return pulls
        if "/commits" in url:
            sha = (_q(url).get("sha") or [""])[0]
            if commits is not None:
                return commits
            return [{"sha": SHA}] if sha in (SHA, SHORT, BRANCH) else []
        raise AssertionError(f"unexpected upstream call: {method} {url}")

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return calls


def _get(client, ref):
    return client.get(CHECKS_PATH.format(ref=ref))


@pytest.mark.parametrize("ref", [SHA, SHORT, BRANCH])
def test_pr_head_refs_return_non_empty_check_runs(monkeypatch, _client, ref):
    runs = {1: {"total_count": 1, "workflow_runs": [_run(7)]}}
    calls = _mock_upstream(monkeypatch, runs_pages=runs, jobs=_jobs(7, ["build", "secret-scan"]))

    r = _get(_client, ref)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_count"] == 2 == len(data["check_runs"])
    assert data["provider"] == "gitcode"
    assert data["source"] == "actions"
    assert data["head_sha"] == SHA
    assert data["ref"] == ref
    assert data["diagnostics"]["reason"] == "ok"
    for check in data["check_runs"]:
        assert check["name"]
        assert check["status"] == "completed"
        assert check["conclusion"] == "success"
        assert check["head_sha"] == SHA
    if ref == BRANCH:
        assert any("sha=feat%2Fissue-4506" in c["url"] or "sha=feat/issue-4506" in c["url"]
                   for c in calls)


def test_run_head_dialects_and_capped_per_page_pagination(monkeypatch, _client):
    page1 = {"total_count": 43, "workflow_runs": [_run(i, head_sha=OTHER_SHA)
                                                   for i in range(1, 21)]}
    page2 = {"total_count": 43, "workflow_runs": [_run(i, head_sha=OTHER_SHA)
                                                   for i in range(21, 41)]}
    page3 = {"total_count": 43, "workflow_runs": [
        {"workflow_run_id": "101", "workflow_name": "CI", "status": "COMPLETED",
         "head_sha": SHA.upper()},
        {"workflow_run_id": "102", "workflow_name": "CI", "status": "COMPLETED",
         "sha": SHA[:12]},
        {"workflow_run_id": "103", "workflow_name": "CI", "status": "COMPLETED",
         "head_commit": {"sha": SHA}},
    ]}
    jobs = {}
    for rid in (101, 102, 103):
        jobs.update(_jobs(rid, [f"job-{rid}"]))
    _mock_upstream(monkeypatch, runs_pages={1: page1, 2: page2, 3: page3}, jobs=jobs)

    data = _get(_client, SHA).json()
    assert data["total_count"] == 3
    assert {c["run_id"] for c in data["check_runs"]} == {"101", "102", "103"}
    assert {c["head_sha"].lower() for c in data["check_runs"]} == {SHA}
    assert data["diagnostics"]["reason"] == "ok"
    assert data["diagnostics"]["scanned_pages"] == 3
    assert data["diagnostics"]["observed_page_size"] == 20


def test_short_sha_below_seven_not_matched(monkeypatch, _client):
    runs = {1: {"total_count": 1, "workflow_runs": [_run(1, head_sha=SHA[:6])]}}
    _mock_upstream(monkeypatch, runs_pages=runs)

    data = _get(_client, SHA).json()
    assert data["total_count"] == 0
    assert data["diagnostics"]["reason"] == "no_checks_for_sha"


def test_pr_number_ref_resolves_pull_head(monkeypatch, _client):
    calls = _mock_upstream(
        monkeypatch,
        commits=[],
        pulls={"number": int(PR_NUMBER), "head": {"ref": BRANCH, "sha": SHA},
               "mergeable_state": {"ci_state_passed": True}},
        runs_pages={1: {"total_count": 1, "workflow_runs": [_run(31)]}},
        jobs=_jobs(31, ["build"]),
    )

    r = _get(_client, PR_NUMBER)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ref_kind"] == "pull_request"
    assert data["head_sha"] == SHA
    assert data["total_count"] == 1
    assert data["check_runs"][0]["conclusion"] == "success"
    assert any("/pulls/" in c["url"] for c in calls)


def test_numeric_ref_prefers_commit_over_pull(monkeypatch, _client):
    branch_sha = "d" * 40
    calls = _mock_upstream(
        monkeypatch,
        commits=[{"sha": branch_sha}],
        pulls={"number": int(PR_NUMBER), "head": {"sha": SHA}},
        runs_pages={1: {"total_count": 1, "workflow_runs": [_run(1, head_sha=branch_sha)]}},
        jobs=_jobs(1, ["build"]),
    )

    data = _get(_client, PR_NUMBER).json()
    assert data["ref_kind"] != "pull_request"
    assert data["head_sha"] == branch_sha
    assert data["total_count"] == 1
    assert not any("/pulls/" in c["url"] for c in calls)


def test_open_pr_checks_agree_with_ci_state_direction(monkeypatch, _client):
    pr = {"number": int(PR_NUMBER), "state": "open", "head": {"ref": BRANCH, "sha": SHA},
          "mergeable_state": {"ci_state_passed": True, "ci_state": None}}
    page1 = {"total_count": 21, "workflow_runs": [_run(i, head_sha=OTHER_SHA)
                                                  for i in range(1, 21)]}
    page2 = {"total_count": 21, "workflow_runs": [_run(41, status="COMPLETED")]}
    _mock_upstream(
        monkeypatch,
        commits=[],
        pulls=pr,
        runs_pages={1: page1, 2: page2},
        jobs=_jobs(41, ["build"], status="COMPLETED"),
    )
    data = _get(_client, PR_NUMBER).json()
    assert pr["mergeable_state"]["ci_state_passed"] is True
    assert data["total_count"] >= 1
    assert all(c["conclusion"] == "success" for c in data["check_runs"])

    clear_git_repo_checks_workflows_cache()
    _mock_upstream(
        monkeypatch,
        commits=[{"sha": SHA}],
        pulls=pr,
        runs_pages={1: {"total_count": 1, "workflow_runs": [_run(42, status="FAILED")]}},
        jobs=_jobs(42, ["build"], status="FAILED"),
    )
    failed = _get(_client, SHA).json()
    assert failed["total_count"] >= 1
    assert all(c["conclusion"] == "failure" for c in failed["check_runs"])
    assert failed["check_runs"][0]["conclusion"] != "success"


@pytest.mark.parametrize(
    ("workflows", "workflows_error", "runs_pages", "reason", "upstream_wf"),
    [
        (0, None, {1: {"total_count": 0, "workflow_runs": []}}, "no_actions_workflows", 0),
        (3, None, {1: {"total_count": 0, "workflow_runs": []}}, "no_actions_runs", 3),
        (None, None, {1: {"total_count": 0, "workflow_runs": []}},
         "workflows_probe_unavailable", None),
        (3, 502, {1: {"total_count": 0, "workflow_runs": []}},
         "workflows_probe_unavailable", None),
        (3, None, {1: {"total_count": 2, "workflow_runs": [
            _run(1, head_sha=OTHER_SHA), _run(2, head_sha=OTHER_SHA)]}},
         "no_checks_for_sha", None),
    ],
)
def test_empty_checks_diagnostics_distinguish_causes(monkeypatch, _client, workflows,
                                                     workflows_error, runs_pages,
                                                     reason, upstream_wf):
    _mock_upstream(monkeypatch, runs_pages=runs_pages, workflows=workflows,
                   workflows_error=workflows_error)
    r = _get(_client, SHA)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_count"] == 0
    assert data["check_runs"] == []
    assert data["diagnostics"]["reason"] == reason
    assert data["diagnostics"]["upstream_workflows"] == upstream_wf
    assert data["diagnostics"]["message"]


def test_scan_truncated_and_incomplete_are_explicit(monkeypatch, _client):
    pages = {p: {"total_count": 5000, "workflow_runs": [
        _run(f"{p}-{i}", head_sha=OTHER_SHA) for i in range(1, 101)]}
        for p in range(1, 20)}
    _mock_upstream(monkeypatch, runs_pages=pages, workflows=3)
    truncated = _get(_client, SHA).json()
    assert truncated["total_count"] == 0
    assert truncated["scan_truncated"] is True
    assert truncated["diagnostics"]["reason"] == "scan_truncated"
    assert truncated["diagnostics"]["truncated"] is True
    assert truncated["diagnostics"]["stop_reason"] == "page_cap"

    clear_git_repo_checks_workflows_cache()
    page1 = {"total_count": 45, "workflow_runs": [_run(i, head_sha=OTHER_SHA)
                                                   for i in range(1, 21)]}
    _mock_upstream(monkeypatch, runs_pages={1: page1}, workflows=3)
    incomplete = _get(_client, SHA).json()
    assert incomplete["total_count"] == 0
    assert incomplete.get("scan_incomplete") is True
    assert incomplete["diagnostics"]["reason"] == "scan_incomplete"
    assert incomplete["diagnostics"]["scan_incomplete"] is True


def test_repeated_upstream_page_is_deduplicated(monkeypatch, _client):
    batch = {"total_count": 250,
             "workflow_runs": [_run(7, head_sha=SHA), _run(8, head_sha=OTHER_SHA)]}
    pages = {p: batch for p in range(1, 20)}
    calls = _mock_upstream(monkeypatch, runs_pages=pages, jobs=_jobs(7, ["build"]))

    data = _get(_client, SHA).json()
    assert data["total_count"] == 1
    assert [c["run_id"] for c in data["check_runs"]] == ["7"]
    assert data["diagnostics"]["matched_runs"] == 1
    assert data["diagnostics"]["stop_reason"] == "duplicate_page"
    assert data["diagnostics"]["truncated"] is True
    assert data["scan_truncated"] is True
    job_pages = [c["url"] for c in calls if c["url"].rstrip("/").endswith("/jobs")]
    assert len(job_pages) == 1


def test_short_page_below_reported_total_continues_scanning(monkeypatch, _client):
    page1 = {"total_count": 45, "workflow_runs": [_run(i, head_sha=OTHER_SHA)
                                                   for i in range(1, 21)]}
    page2 = {"total_count": 45, "workflow_runs": [_run(i, head_sha=OTHER_SHA)
                                                   for i in range(21, 26)]}
    page3 = {"total_count": 45, "workflow_runs": [_run(41, head_sha=SHA)] +
             [_run(i, head_sha=OTHER_SHA) for i in range(42, 61)]}
    _mock_upstream(monkeypatch, runs_pages={1: page1, 2: page2, 3: page3},
                   jobs=_jobs(41, ["build"]))

    data = _get(_client, SHA).json()
    assert data["total_count"] == 1
    assert data["check_runs"][0]["run_id"] == "41"
    assert data["diagnostics"]["scanned_pages"] == 4
    assert data["diagnostics"]["stop_reason"] == "empty_page"
    assert data["diagnostics"]["scan_incomplete"] is False


def test_error_semantics_are_not_silently_empty(monkeypatch, _client):
    _mock_upstream(monkeypatch, commits=[], pulls=None)
    fake = _get(_client, "c" * 40)
    assert fake.status_code == 404
    assert fake.json()["detail"]["code"] == "ref_not_found"

    clear_git_repo_checks_workflows_cache()
    _mock_upstream(monkeypatch, commits=[{"sha": SHA}], runs_error=404)
    unavailable = _get(_client, SHA)
    assert unavailable.status_code == 404
    assert unavailable.json()["detail"]["code"] == "checks_unavailable"

    clear_git_repo_checks_workflows_cache()
    _mock_upstream(monkeypatch, commits=[{"sha": SHA}], runs_error=403)
    forbidden = _get(_client, SHA)
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"]["code"] == 403


def test_page_two_404_keeps_matched_checks(monkeypatch, _client):
    page1 = {"total_count": 20, "workflow_runs": [_run(1)] +
             [_run(i, head_sha=OTHER_SHA) for i in range(2, 21)]}
    _mock_upstream(monkeypatch, runs_pages={1: page1}, jobs=_jobs(1, ["build"]),
                   page2_404=True)

    data = _get(_client, SHA).json()
    assert data["total_count"] == 1
    assert data["check_runs"][0]["name"] == "build"
    assert data["diagnostics"]["stop_reason"] == "last_page_404"


@pytest.mark.parametrize("branch_ref", ["1234567", "deadbeef"])
def test_sha_like_branch_name_reports_ref_kind_branch(monkeypatch, _client, branch_ref):
    branch_sha = "c" * 40
    _mock_upstream(
        monkeypatch,
        commits=[{"sha": branch_sha}],
        pulls={"number": int(PR_NUMBER), "head": {"sha": SHA}},
        runs_pages={1: {"total_count": 1, "workflow_runs": [_run(1, head_sha=branch_sha)]}},
        jobs=_jobs(1, ["build"]),
    )

    data = _get(_client, branch_ref).json()
    assert data["ref_kind"] == "branch"
    assert data["head_sha"] == branch_sha
    assert data["total_count"] == 1


def test_contract_operation_and_description_document_diagnostics():
    from src.api.openapi import custom_openapi
    schema = custom_openapi(app)
    op = schema["paths"]["/api/git-repo/{owner}/{repo}/commits/{ref}/check-runs"]["get"]
    assert op["operationId"] == "gitrepo_checks_list"
    assert {p["name"] for p in op["parameters"]} == {"owner", "repo", "ref"}
    assert "ref_kind" in op["description"]
    assert "diagnostics" in op["description"]