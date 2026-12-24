"""project-info 会话 token（tk_）读取测试（issue-219：技能按需获取项目知识）。

覆盖：tk_ 仓库作用域匹配 → 200；不匹配 → 403；openapi x-token-scope=dual。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_repos_pi_auth.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.main import app
from src.api.db_setup import init_database

init_database()

_client = TestClient(app)
REPO = "gitcode:org/pi-repo"


@pytest.fixture(autouse=True)
def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        # Issue #4246：project-info 现在要求仓库已托管；本文件的用例对象视为已托管仓库。
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (REPO, "org", "pi-repo", "org/pi-repo"))
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        db.commit()


def _session_token(repo_key=REPO, agent_type="vod") -> str:
    return auth_token.issue_session_token(session_key="t_pi", repo_key=repo_key, agent_type=agent_type)


def _get(token, owner="org", repo="pi-repo"):
    return _client.get(f"/api/repos/{owner}/{repo}/project-info",
                       headers={"Authorization": f"Bearer {token}"})


def test_session_token_matching_repo_allowed():
    r = _get(_session_token(repo_key=REPO))
    assert r.status_code == 200
    assert r.json()["repo_key"] == REPO


def test_session_token_repo_mismatch_forbidden():
    wrong = auth_token.issue_session_token(session_key="t_other", repo_key="gitcode:org/other-repo", agent_type="vod")
    r = _get(wrong)
    assert r.status_code == 403


def test_no_token_401():
    assert _client.get("/api/repos/org/pi-repo/project-info").status_code == 401


def test_openapi_scope_is_dual():
    data = _client.get("/openapi.json").json()
    op = data["paths"]["/api/repos/{owner}/{repo}/project-info"]["get"]
    assert op["x-token-scope"] == "dual"

def test_project_info_response_normalizes_legacy_degraded_baseline(monkeypatch):
    """Issue #7425：旧基线读取时也返回 files_index 与结构化降级字段（无需等下一次重建）。"""
    import json
    from src.domains.runtime import public as rt

    files = {
        "project-graph.md": "# Project Graph\n\n## Architecture Overview\nreal content\n",
        "project-capabilities.md": "# Project Capabilities\n\n## Tech Stack\nN/A\n",
        ".metadata.json": "{}",
    }
    meta = {
        "degraded": True,
        "note": "codegraph unavailable, generated from README + GitCode API",
        "engine_version": "[Errno 2] No such file or directory: 'codegraph'",
    }
    monkeypatch.setattr(rt, "load_project_info", lambda repo_key: (dict(files), dict(meta)))

    r = _get(_session_token())
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body["files"], dict)
    assert isinstance(body["files_index"], list)
    assert {e["path"] for e in body["files_index"]} == set(body["files"])
    assert body["meta"]["degraded_reason"]["code"] == "codegraph_unavailable"
    assert body["meta"]["fallback"] and any(
        "grape git-repo" in item["command"] for item in body["meta"]["fallback"])
    assert body["meta"]["engine_version"] == ""
    assert body["meta"]["sections_available"]["caps.tech_stack"] is False
    assert body["meta"]["engine_error_code"] == "engine_missing"
    assert "codegraph" in body["meta"]["engine_error_hint"]
    assert json.loads(body["files"][".metadata.json"])["engine_version"] == ""


class TestIssue7425ProjectInfoContract:
    """Issue #7425：路由级双态出参 + OpenAPI 契约显式声明。"""

    def _patch(self, monkeypatch, files, meta):
        monkeypatch.setattr(
            "src.domains.runtime.public.load_project_info",
            lambda repo_key: (files, meta))

    def test_degraded_response(self, monkeypatch):
        files = {"project-graph.md": "graph", "project-capabilities.md": ""}
        meta = {
            "engine_version": "0.9.0", "degraded": True, "note": "codegraph unavailable",
            "degraded_reason": {"code": "codegraph_unavailable",
                                "detail": "codegraph not found", "stage": "index"},
            "fallback": [{"source": "git-tree",
                          "command": "grape git-repo tree --owner org --repo pi-repo "
                                     "--ref main --depth single"}],
            "sections_available": {"graph.architecture": False, "caps.features": False},
        }
        self._patch(monkeypatch, files, meta)
        r = _get(_session_token())
        assert r.status_code == 200
        data = r.json()
        assert data["repo_key"] == REPO
        assert isinstance(data["files"], dict)
        assert data["files"]["project-graph.md"] == "graph"
        assert [e["path"] for e in data["files_index"]] == sorted(files)
        index = {e["path"]: e for e in data["files_index"]}
        assert set(index) == set(files)
        assert index["project-graph.md"]["available"] is True
        assert index["project-graph.md"]["bytes"] == len("graph".encode("utf-8"))
        assert index["project-capabilities.md"]["reason_code"] == "degraded_baseline"
        assert data["meta"]["degraded"] is True
        assert data["meta"]["degraded_reason"]["code"] == "codegraph_unavailable"
        assert data["meta"]["fallback"][0]["command"]
        assert data["meta"]["sections_available"]["graph.architecture"] is False

    def test_normal_response(self, monkeypatch):
        files = {"project-graph.md": "graph"}
        meta = {
            "engine_version": "0.9.0", "degraded": False, "note": "",
            "degraded_reason": {}, "fallback": [],
            "sections_available": {"caps.tech_stack": True},
        }
        self._patch(monkeypatch, files, meta)
        r = _get(_session_token())
        assert r.status_code == 200
        data = r.json()
        assert data["meta"]["degraded"] is False
        assert data["meta"]["degraded_reason"] == {}
        assert data["meta"]["fallback"] == []
        assert data["files_index"][0]["available"] is True
        assert data["files_index"][0]["reason_code"] == ""

    def test_normal_missing_degraded_defaults_false(self, monkeypatch):
        """旧基线/损坏 .metadata.json 丢 degraded 字段时，正常态也须显式给出 false。"""
        files = {"project-graph.md": "graph", ".metadata.json": "not-json"}
        self._patch(monkeypatch, files, {})
        r = _get(_session_token())
        assert r.status_code == 200
        data = r.json()
        assert data["meta"]["degraded"] is False
        assert data["meta"]["degraded_reason"] == {}
        assert data["meta"]["fallback"] == []

    def test_no_baseline_response_fields_present(self, monkeypatch):
        self._patch(monkeypatch, {}, {})
        r = _get(_session_token())
        assert r.status_code == 200
        data = r.json()
        assert data["files"] == {}
        assert data["files_index"] == []
        assert data["meta"]["degraded"] is False
        assert data["meta"]["degraded_reason"] == {}
        assert data["meta"]["fallback"] == []
        assert data["meta"]["sections_available"]

    def test_all_false_sections_with_content_recomputed(self, monkeypatch):
        """全 False 可用性但 files 仍有真实内容时，以出参 files 为准重新派生。"""
        files = {
            "project-graph.md": "# G\n\n## Architecture Overview\nreal content\n",
            "project-capabilities.md": "# C\n\n## Tech Stack\nreal content\n",
        }
        meta = {
            "degraded": True, "note": "analysis worktree prepare failed",
            "degraded_reason": {"code": "analysis_worktree_failed",
                                "detail": "analysis worktree prepare failed", "stage": "worktree"},
            "sections_available": {"graph.architecture": False, "caps.tech_stack": False},
        }
        self._patch(monkeypatch, files, meta)
        data = _get(_session_token()).json()
        assert data["meta"]["sections_available"]["graph.architecture"] is True
        assert data["meta"]["sections_available"]["caps.tech_stack"] is True

    def test_openapi_declares_shapes(self):
        schemas = _client.get("/openapi.json").json()["components"]["schemas"]
        assert "ProjectInfoResponse" in schemas
        assert "ProjectInfoFileEntry" in schemas
        props = schemas["ProjectInfoResponse"]["properties"]
        assert props["files"]["type"] == "object"
        assert props["files"]["additionalProperties"] == {"type": "string"}
        assert props["files_index"]["type"] == "array"
        assert props["files_index"]["items"]["$ref"].endswith("/ProjectInfoFileEntry")
        assert props["meta"]["$ref"].endswith("/ProjectInfoMeta")
        meta_props = schemas["ProjectInfoMeta"]["properties"]
        assert {"degraded_reason", "fallback", "sections_available"} <= set(meta_props)
