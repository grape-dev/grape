import os
import sys

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

UID = "u1790"
OWNER = "o1790"
REPO = "r1790"


BOT = "bot_tok_1790"


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    yield TestClient(app)
    app.dependency_overrides.clear()


def _get(_client, url):
    resp = _client.get(url)
    assert resp.status_code == 200, resp.text
    return resp


def test_pulls_files_top_level_diff_alias(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [
        {"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 1,
         "patch": {"diff": "@@ -1 +1 @@\n+a", "added_lines": 1, "removed_lines": 1}},
        {"filename": "new_file.py", "status": "added", "additions": 2, "deletions": 0,
         "diff": "@@ -0,0 +1,2 @@\n+b1\n+b2"},
    ]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    _rj = r.json()
    files = _rj["files"] if isinstance(_rj, dict) else _rj

    assert files[0]["diff"] == "@@ -1 +1 @@\n+a"
    assert files[0]["diff"] == files[0]["patch"]["diff"]
    assert files[1]["diff"] == files[1]["patch"]["diff"] == "@@ -0,0 +1,2 @@\n+b1\n+b2"

    assert files[0]["patch"]["added_lines"] == 1
    assert files[0]["patch"]["removed_lines"] == 1

    for f in files:
        assert "diff_unavailable_reason" not in f


def test_pulls_files_diff_unavailable_reason(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [
        {"filename": "big.txt", "status": "modified", "additions": 0, "deletions": 0,
         "patch": {"too_large": True}},
        {"filename": "assets/logo.png", "status": "modified", "additions": 0, "deletions": 0},
        {"filename": "empty.txt", "status": "added", "additions": 0, "deletions": 0},
        {"filename": "notes.txt", "status": "modified", "additions": 3, "deletions": 1},
        {"filename": "src/a.py", "status": "modified",
         "patch": {"diff": "@@ -1 +1 @@\n+a"}},
    ]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    _rj = r.json()
    files = _rj["files"] if isinstance(_rj, dict) else _rj

    reasons = {f["filename"]: f.get("diff_unavailable_reason") for f in files}
    assert reasons["big.txt"] == "too_large"
    assert reasons["assets/logo.png"] == "binary"
    assert reasons["empty.txt"] == "empty_file"
    assert reasons["notes.txt"] == "upstream_missing"
    assert reasons["src/a.py"] is None

    enum_ok = {"too_large", "binary", "empty_file", "upstream_missing"}
    for f in files:
        if f["diff"]:
            assert "diff_unavailable_reason" not in f
        else:
            assert f["diff"] == ""
            assert f["diff_unavailable_reason"] in enum_ok


def test_pulls_files_empty_file_requires_present_zero_counts(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [
        {"filename": "unknown_counts.txt", "status": "added"},
        {"filename": "half_known.txt", "status": "added", "additions": 0},
        {"filename": "really_empty.txt", "status": "added", "additions": 0, "deletions": 0},
        {"filename": "reason_marked.py", "status": "added",
         "patch": {"diff": "", "reason": "unchanged: no diff between PR base and head"}},
    ]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    _rj = r.json()
    files = _rj["files"] if isinstance(_rj, dict) else _rj

    reasons = {f["filename"]: f.get("diff_unavailable_reason") for f in files}
    assert reasons["unknown_counts.txt"] == "upstream_missing"
    assert reasons["half_known.txt"] == "upstream_missing"
    assert reasons["really_empty.txt"] == "empty_file"
    assert reasons["reason_marked.py"] == "empty_file"

    for f in files:
        assert f["diff"] == ""
        assert f["diff_unavailable_reason"] in {"too_large", "binary", "empty_file", "upstream_missing"}


def test_pulls_files_reason_reuses_patch_reason(monkeypatch, _client):
    base = f"/api/git-repo/{OWNER}/{REPO}"
    upstream = [
        {"filename": "big.txt", "status": "modified",
         "patch": {"diff": "", "reason": "too_large: diff omitted by provider (file exceeds diff size limit)"}},
        {"filename": "plain.txt", "status": "modified",
         "patch": {"diff": "", "reason": "no_diff: provider returned no usable diff for this file"}},
        {"filename": "stale.py", "status": "unchanged", "additions": 0, "deletions": 0,
         "patch": {"diff": "", "reason": "unchanged: no diff between PR base and head"}},
        {"filename": "legacy.py", "status": "modified", "patch": "@@ -1 +1 @@\n+z"},
    ]

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        lambda m, u, token="", body=None: [dict(f) for f in upstream])
    r = _get(_client, f"{base}/pulls/9/files")
    assert r.status_code == 200
    _rj = r.json()
    files = _rj["files"] if isinstance(_rj, dict) else _rj

    reasons = {f["filename"]: f.get("diff_unavailable_reason") for f in files}
    assert reasons["big.txt"] == "too_large"
    assert reasons["plain.txt"] == "upstream_missing"
    assert reasons["stale.py"] == "empty_file"
    assert reasons["legacy.py"] is None

    for f, src in zip(files[:3], upstream[:3]):
        assert f["patch"] == src["patch"]
    assert files[3]["patch"] == {"diff": "@@ -1 +1 @@\n+z"}
    assert files[3]["diff"] == files[3]["patch"]["diff"]



import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

SK1790_REPO = "org-1790/repo-1790"
SK1790_REPO_KEY = "gitcode:org-1790/repo-1790"
FORMAT_MESSAGE = "repo 参数格式应为 owner/repo"

_uid = None
_headers = {}


def setup_module():
    global _uid, _headers
    from src.domains.mgmt.auth import grape_account_db
    _uid = grape_account_db.create_grape_account("test_api_1790", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test_api_1790")
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT OR REPLACE INTO external_identities (grape_user_id, provider, external_id, external_login, access_token) VALUES (?, 'gitcode', ?, ?, ?)",
                (str(_uid["id"]), "gc_test_api_1790", "test_api_1790", "test_api_1790_token"))
        except Exception:
            pass
        c.execute(
            "INSERT OR REPLACE INTO skill (skill_name, display_name, description, agent_type, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,1)",
            ("t-1790-repo-skill", "t-1790-repo-skill", "t", "coding", "repo", SK1790_REPO_KEY))
        c.execute(
            "INSERT OR REPLACE INTO skill (skill_name, display_name, description, agent_type, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,1)",
            ("t-1790-official-skill", "t-1790-official-skill", "t", "coding", "official", "official"))
        c.execute(
            "INSERT OR REPLACE INTO skill (skill_name, display_name, description, agent_type, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,1)",
            ("t-1790-user-skill", "t-1790-user-skill", "t", "coding", "user", str(_uid["id"])))
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (SK1790_REPO_KEY, "org-1790", "repo-1790", SK1790_REPO))
        db.commit()
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (_uid["id"],))
        row = c.fetchone()
    ver = row[0] if row else 0
    token = create_access_token(_uid["id"], _uid["username"], ver)
    _headers = {"Authorization": f"Bearer {token}"}


def teardown_module():
    if _uid:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM skill WHERE skill_name IN ('t-1790-repo-skill', 't-1790-official-skill', 't-1790-user-skill')")
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (SK1790_REPO_KEY,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            db.commit()


class TestRepoParamThreeStates:
    def test_bare_repo_name_returns_400(self):
        r = client.get("/api/skills", params={"repo": "huaweicloud-skills-dev"}, headers=_headers)
        assert r.status_code == 400, f"裸仓库名应返回 400，实际 {r.status_code}: {r.text[:200]}"
        assert r.json()["detail"]["message"] == FORMAT_MESSAGE, \
            f"message 应为完整句 {FORMAT_MESSAGE!r}，实际 {r.json()['detail']['message']!r}"

    def test_invalid_repo_variants_return_400(self):
        for bad in ("/repo-1790",
                    "org-1790/",
                    "org-1790/repo-1790/extra"):
            r = client.get("/api/skills", params={"repo": bad}, headers=_headers)
            assert r.status_code == 400, f"repo={bad!r} 应返回 400，实际 {r.status_code}: {r.text[:200]}"
            assert r.json()["detail"]["message"] == FORMAT_MESSAGE


class TestRepoParamColonVariants:

    def test_residual_colon_repo_returns_400(self):
        r = client.get("/api/skills", params={"repo": "a:b:c/d"}, headers=_headers)
        assert r.status_code == 400, f"repo='a:b:c/d' 应返回 400，实际 {r.status_code}: {r.text[:200]}"
        assert r.json()["detail"]["message"] == FORMAT_MESSAGE, \
            f"message 应为完整句 {FORMAT_MESSAGE!r}，实际 {r.json()['detail']['message']!r}"

    def test_empty_prefix_repo_returns_400(self):
        r = client.get("/api/skills", params={"repo": ":org-1790/repo-1790"}, headers=_headers)
        assert r.status_code == 400, f"repo=':org-1790/repo-1790' 应返回 400，实际 {r.status_code}: {r.text[:200]}"
        assert r.json()["detail"]["message"] == FORMAT_MESSAGE, \
            f"message 应为完整句 {FORMAT_MESSAGE!r}，实际 {r.json()['detail']['message']!r}"

    def test_unknown_prefix_repo_returns_400(self):
        r = client.get("/api/skills", params={"repo": "foo:org-1790/repo-1790"}, headers=_headers)
        assert r.status_code == 400, f"repo='foo:org-1790/repo-1790' 应返回 400，实际 {r.status_code}: {r.text[:200]}"
        assert r.json()["detail"]["message"] == FORMAT_MESSAGE, \
            f"message 应为完整句 {FORMAT_MESSAGE!r}，实际 {r.json()['detail']['message']!r}"


def test_contract_repo_param_has_format_description():
    r = client.get("/openapi.json")
    assert r.status_code == 200
    params = r.json()["paths"]["/api/skills"]["get"]["parameters"]
    repo_param = next(p for p in params if p["name"] == "repo")
    assert "owner/repo" in repo_param.get("description", ""), \
        f"契约 repo 参数缺 owner/repo 格式说明: {repo_param!r}"


class TestRepoParamRegressionLock:
    def setup_method(self):
        from src.api.main import app as _app
        self._saved_overrides = dict(_app.dependency_overrides)
        _app.dependency_overrides.clear()

    def teardown_method(self):
        from src.api.main import app as _app
        _app.dependency_overrides.update(self._saved_overrides)


    def test_full_name_repo_returns_repo_skills(self):
        r = client.get("/api/skills", params={"repo": SK1790_REPO, "scope": "repo"}, headers=_headers)
        assert r.status_code == 200, r.text[:200]
        names = [s["name"] for s in r.json()["skills"]]
        assert "t-1790-repo-skill" in names, f"仓库级技能应可见: {names}"

    def test_provider_prefixed_repo_still_valid(self):
        r = client.get("/api/skills", params={"repo": SK1790_REPO_KEY, "scope": "repo"}, headers=_headers)
        assert r.status_code == 200, r.text[:200]
        names = [s["name"] for s in r.json()["skills"]]
        assert "t-1790-repo-skill" in names, f"前缀形式仓库技能应可见: {names}"

    def test_no_repo_unchanged(self):
        r = client.get("/api/skills", headers=_headers)
        assert r.status_code == 200, r.text[:200]
        assert "skills" in r.json()
        assert isinstance(r.json()["skills"], list)
        names = [s["name"] for s in r.json()["skills"]]
        assert "t-1790-official-skill" in names, f"官方技能应可见: {names[:10]}"
        assert "t-1790-user-skill" in names, f"本人技能应可见: {names[:10]}"
        assert "t-1790-repo-skill" not in names, "无 repo 过滤时仓库级技能不应混入官方+个人列表"

    def test_nonexistent_repo_keeps_empty_semantics(self):
        r = client.get("/api/skills", params={"repo": "ghost-1790/none", "scope": "repo",
                                              "page": 1, "page_size": 5},
                       headers=_headers)
        assert r.status_code == 200, r.text[:200]
        assert r.json()["skills"] == []
        assert r.json()["total"] == 0
