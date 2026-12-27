import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.auth_sdk import auth_token

_client = TestClient(app)
REPO = "gitcode:org/pi3103"


@pytest.fixture(autouse=True)
def _managed_repo():
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE '3103%'")
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO, "org", "pi3103", "org/pi3103"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE '3103%'")
        db.commit()


def _get(params=None):
    token = auth_token.issue_session_token(
        session_key="t_3103", repo_key=REPO, agent_type="vod")
    return _client.get(
        "/api/repos/org/pi3103/project-info",
        params=params or {},
        headers={"Authorization": f"Bearer {token}"},
    )


def _patch_load(monkeypatch, files, meta=None):
    meta = meta or {
        "engine_version": "1.0.0",
        "degraded": False,
        "degraded_reason": {},
        "fallback": [],
        "sections_available": {"graph.architecture": True, "caps.tech_stack": True},
    }
    monkeypatch.setattr(
        "src.domains.runtime.public.load_project_info",
        lambda repo_key: (dict(files), dict(meta)),
    )


def _classify_graph():
    return (
        "# Graph\n\n## Contract\nintro paragraph\n\n"
        "```python\n"
        "def classify(value):\n"
        "    if value:\n"
        "        return {\"label\": value}\n"
        "    return {\"label\": \"none\"}\n"
        "```\n\n## Footer\ntail paragraph\n"
    )


def test_default_full_returns_original_files_without_regression(monkeypatch):
    files = {
        "project-graph.md": "# Graph\n\n## Contract\n" + ("x" * 9000),
        "project-capabilities.md": "# Caps\n\n## Tech Stack\n" + ("y" * 9000),
    }
    _patch_load(monkeypatch, files)
    r = _get()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["files"] == files
    assert body["full"] is True
    assert body["summary"] is False
    assert body["truncated"] is False


def test_summary_default_8000_keeps_content_below_threshold(monkeypatch):
    files = {
        "project-graph.md": "# Graph\n\n## Contract\n" + ("x" * 6000),
        "project-capabilities.md": "# Caps\n\n## Tech Stack\nshort",
    }
    _patch_load(monkeypatch, files)
    r = _get({"full": "false"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["files"] == files
    assert body["full"] is False
    assert body["summary"] is True
    assert body["truncated"] is False
    assert body["summary_chars"] == 8000


def test_summary_truncation_uses_structure_boundary_and_flags(monkeypatch):
    graph = _classify_graph()
    files = {
        "project-graph.md": graph,
        "project-capabilities.md": "# Caps\n\n## Tech Stack\nshort",
    }
    _patch_load(monkeypatch, files)
    limit = graph.index("def classify") + 12
    r = _get({"full": "false", "summary_chars": str(limit)})
    assert r.status_code == 200, r.text
    body = r.json()
    summary = body["files"]["project-graph.md"]
    assert summary.startswith("# Graph\n\n## Contract\nintro paragraph\n")
    assert summary.endswith("\n...(已截断，完整内容用 full=true 获取)")
    assert "def classify" not in summary
    assert "```" not in summary
    assert body["files"]["project-capabilities.md"] == files["project-capabilities.md"]
    assert body["full"] is False
    assert body["summary"] is True
    assert body["truncated"] is True
    assert body["summary_chars"] == limit


def test_summary_chars_zero_disables_truncation(monkeypatch):
    files = {
        "project-graph.md": "# Graph\n\n## Contract\n" + ("x" * 9000),
        "project-capabilities.md": "# Caps\n\n## Tech Stack\n" + ("y" * 9000),
    }
    _patch_load(monkeypatch, files)
    r = _get({"full": "false", "summary_chars": "0"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["files"] == files
    assert body["full"] is False
    assert body["summary"] is True
    assert body["truncated"] is False
    assert body["summary_chars"] == 0
