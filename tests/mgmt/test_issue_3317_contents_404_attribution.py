import os
from urllib.parse import parse_qs, unquote, urlparse

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 98735
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_123"
BASE = f"/api/git-repo/{OWNER}/{REPO}"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


class FakeRepo:

    def __init__(self, branches, default_branch="main"):
        self.branches = {b: dict(files) for b, files in branches.items()}
        self.default_branch = default_branch
        self.calls = []
        self._shas = {}
        self.broken = set()
        self.empty_dirs = set()
        self.branches_broken = False
        self.commits_broken = False
        self.trees_broken = False

    def _sha(self, branch, d):
        key = (branch, d)
        if key not in self._shas:
            self._shas[key] = f"t{len(self._shas) + 1:04d}"
        return self._shas[key]

    def _branch_from_sha(self, sha):
        for (branch, d), val in self._shas.items():
            if val == sha:
                return branch, d
        return None

    def _entries(self, branch, d):
        out = []
        for path, kind in self.branches[branch].items():
            parent, _, name = path.rpartition("/")
            if parent == d:
                out.append({"name": name, "path": name, "type": kind,
                            "sha": self._sha(branch, path)})
        return sorted(out, key=lambda e: e["name"])

    def _not_found(self, method, url):
        return UpstreamAPIError(method, url, 404, '{"message":"Not Found"}')

    def _upstream_error(self, method, url, status=500):
        return UpstreamAPIError(method, url, status, '{"message":"Internal Server Error"}')

    def __call__(self, method, url, token="", body=None):
        self.calls.append(url)
        u = urlparse(url)
        qs = parse_qs(u.query)
        path = u.path
        if "/contents" in path:
            branch = (qs.get("ref") or [""])[0] or self.default_branch
            if branch not in self.branches:
                raise self._not_found(method, url)
            idx = path.index("/contents")
            rel = unquote(path[idx + len("/contents"):])
            if rel == "/":
                rel = ""
            elif rel.endswith("/"):
                raise self._not_found(method, url)
            rel = rel.lstrip("/")
            files = self.branches[branch]
            if rel in self.broken:
                raise self._not_found(method, url)
            if rel in self.empty_dirs:
                return []
            if rel in files:
                if files[rel] == "blob":
                    return {"type": "file", "path": rel, "content": "eA=="}
                return self._entries(branch, rel)
            raise self._not_found(method, url)
        if "/commits" in path and "sha" in qs:
            if self.commits_broken:
                raise self._upstream_error(method, url)
            branch = qs["sha"][0]
            if branch in self.branches:
                return [{"sha": "c-" + branch,
                         "commit": {"tree": {"sha": self._sha(branch, "")}}}]
            raise self._not_found(method, url)
        if "/git/trees/" in path:
            if self.trees_broken:
                raise self._upstream_error(method, url)
            sha = unquote(path.split("/git/trees/")[1])
            hit = self._branch_from_sha(sha)
            if hit is None:
                raise self._not_found(method, url)
            branch, d = hit
            return {"sha": sha, "tree": self._entries(branch, d)}
        if path.endswith("/branches"):
            if self.branches_broken:
                raise self._upstream_error(method, url)
            return [{"name": self.default_branch}]
        return {}


@pytest.fixture
def fake_repo(monkeypatch):
    def _install(branches, default_branch="main"):
        repo = FakeRepo(branches, default_branch=default_branch)
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", repo)
        return repo
    return _install



def test_path_not_in_ref_code_and_echo(_client, fake_repo):
    fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    r = _client.get(f"{BASE}/contents/no/such/dir?ref=main")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["code"] == 404, "detail.code 保持既有 int 404 契约"
    assert d["error_code"] == "path_not_in_ref"
    assert d["ref"] == "main"
    assert d["path"] == "no/such/dir"


def test_same_path_missing_in_other_branch_is_path_not_in_ref(_client, fake_repo):
    fake_repo({
        "weekly-a": {"src": "tree", "src/agent": "tree", "src/agent/x.py": "blob"},
        "weekly-b": {"src": "tree", "src/api": "tree", "src/api/y.py": "blob"},
    })
    ok = _client.get(f"{BASE}/contents/src/agent?ref=weekly-a")
    assert ok.status_code == 200
    r = _client.get(f"{BASE}/contents/src/agent?ref=weekly-b")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["error_code"] == "path_not_in_ref"
    assert d["ref"] == "weekly-b"
    assert d["path"] == "src/agent"



def test_file_with_trailing_slash_is_type_mismatch(_client, fake_repo):
    fake_repo({"main": {"README.md": "blob"}})
    r = _client.get(f"{BASE}/contents/README.md/?ref=main")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["error_code"] == "type_mismatch"
    assert d["ref"] == "main"
    assert d["path"] == "README.md/"


def test_file_used_as_directory_shares_type_mismatch_code(_client, fake_repo):
    fake_repo({"main": {"README.md": "blob"}})
    r = _client.get(f"{BASE}/contents/README.md/sub?ref=main")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["error_code"] == "type_mismatch"
    assert "README.md" in d["message"]
    assert d["ref"] == "main"
    assert d["path"] == "README.md/sub"



@pytest.mark.parametrize("slash", ["", "/"])
@pytest.mark.parametrize("ref_query", ["", "?ref=main"])
def test_dir_listing_trailing_slash_four_combinations(_client, fake_repo, slash, ref_query):
    fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    r = _client.get(f"{BASE}/contents/src{slash}{ref_query}")
    assert r.status_code == 200
    assert [e["name"] for e in r.json()] == ["a.py"]



def test_empty_array_listing_filled_from_tree(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    repo.empty_dirs = {"src"}
    for path in ("src", "src/"):
        r = _client.get(f"{BASE}/contents/{path}?ref=main")
        assert r.status_code == 200
        assert [(e["name"], e["type"]) for e in r.json()] == [("a.py", "file")]


def test_empty_array_root_listing_filled_from_tree(_client, fake_repo):
    repo = fake_repo({"main": {"README.md": "blob", "src": "tree", "src/a.py": "blob"}})
    repo.empty_dirs = {""}
    r = _client.get(f"{BASE}/contents?ref=main")
    assert r.status_code == 200
    assert [e["name"] for e in r.json()] == ["README.md", "src"]


def test_empty_array_for_missing_path_is_path_not_in_ref(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    repo.empty_dirs = {"ghost"}
    r = _client.get(f"{BASE}/contents/ghost?ref=main")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["error_code"] == "path_not_in_ref"
    assert d["ref"] == "main"
    assert d["path"] == "ghost"



def test_default_branch_not_main_attribution_uses_resolved_ref(_client, fake_repo):
    fake_repo({"trunk": {"src": "tree", "src/a.py": "blob"}}, default_branch="trunk")
    r = _client.get(f"{BASE}/contents/no/such")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["error_code"] == "path_not_in_ref"
    assert d["ref"] == "trunk", "归因 ref 必须是解析出的默认分支，不能猜 main"
    assert d["path"] == "no/such"


def test_default_branch_resolution_failure_passes_through(_client, fake_repo):
    repo = fake_repo({"main": {"README.md": "blob"}})
    repo.branches_broken = True
    r = _client.get(f"{BASE}/contents/no/such")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["code"] == 404
    assert "error_code" not in d
    assert d["ref"] == "", "默认分支解析失败时不得把猜测的 main 当事实回带"
    assert d["path"] == "no/such"



def test_ref_probe_failure_passes_through(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    repo.commits_broken = True
    r = _client.get(f"{BASE}/contents/README.md?ref=main")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["code"] == 404
    assert "error_code" not in d
    assert "Not Found" in d["message"]


def test_tree_probe_failure_passes_through(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    repo.trees_broken = True
    r = _client.get(f"{BASE}/contents/no/such?ref=main")
    assert r.status_code == 404
    d = r.json()["detail"]
    assert d["code"] == 404
    assert "error_code" not in d


def test_dir_listing_unavailable_passes_through(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    repo.broken = {"src"}
    for path in ("src", "src/"):
        r = _client.get(f"{BASE}/contents/{path}?ref=main")
        assert r.status_code == 404
        d = r.json()["detail"]
        assert d["code"] == 404
        assert "error_code" not in d
        assert d["ref"] == "main" and d["path"] == path


def test_upstream_403_still_passthrough(monkeypatch):
    def _req(method, url, token="", body=None):
        raise UpstreamAPIError(method, url, 403, '{"message":"Forbidden"}')
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _req)
    r = TestClient(app).get(f"{BASE}/contents/README.md?ref=main")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == 403



def test_normal_listing_has_zero_extra_upstream_calls(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    r = _client.get(f"{BASE}/contents/src?ref=main")
    assert r.status_code == 200
    assert all(("/contents" in u or "/commits" in u) for u in repo.calls), f"正常路径只允许 #3518 预校验探测: {repo.calls}"


def test_404_attribution_reuses_single_ref_probe(_client, fake_repo):
    repo = fake_repo({"main": {"src": "tree", "src/a.py": "blob"}})
    r = _client.get(f"{BASE}/contents/src/a/b?ref=main")
    assert r.status_code == 404
    assert len([u for u in repo.calls if "/commits" in u]) == 1


def test_file_and_dir_read_no_regression(_client, fake_repo):
    fake_repo({"main": {"README.md": "blob", "src": "tree", "src/a.py": "blob"}})
    f = _client.get(f"{BASE}/contents/README.md?ref=main")
    assert f.status_code == 200
    assert f.json()["type"] == "file"
    d = _client.get(f"{BASE}/contents/src?ref=main")
    assert d.status_code == 200
    assert [e["name"] for e in d.json()] == ["a.py"]
