from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from src.domains.runtime.engine import repogit

RK = "gitcode:owner/repo"
SHA = "a" * 40


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()


def _git(args, cwd):
    return subprocess.run(["git", "-C", str(cwd)] + args,
                          capture_output=True, text=True, check=False)


class _FakeClient:
    def __init__(self, trees, blobs):
        self.trees = trees
        self.blobs = blobs
        self.calls = []

    def get_tree(self, sha, recursive=False, page=0, per_page=0):
        self.calls.append(("tree", sha, page))
        return self.trees.get(sha, {"tree": []})

    def get_blob_bytes(self, sha):
        self.calls.append(("blob", sha))
        return self.blobs.get(sha, b"")


def _install(monkeypatch, client):
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda repo_key, token="": client)
    return client


@pytest.fixture
def fake_client(monkeypatch):
    blobs = {"a.txt": b"alpha\n", "m.py": b"print(1)\n", "r.sh": b"#!/bin/sh\n"}
    sha_a, sha_m, sha_r = (_blob_sha(blobs["a.txt"]), _blob_sha(blobs["m.py"]),
                           _blob_sha(blobs["r.sh"]))
    trees = {
        SHA: [
            {"path": "a.txt", "type": "blob", "sha": sha_a, "mode": "100644"},
            {"path": "src", "type": "tree", "sha": "tree-src"},
            {"path": "run.sh", "type": "blob", "sha": sha_r, "mode": "100755"},
        ],
        "tree-src": [
            {"name": "m.py", "type": "blob", "sha": sha_m, "mode": "100644"},
        ],
    }
    return _install(monkeypatch, _FakeClient(
        trees, {sha_a: blobs["a.txt"], sha_m: blobs["m.py"], sha_r: blobs["r.sh"]}))


def test_materialize_writes_whole_tree_and_content_digest(tmp_path, fake_client):
    target = tmp_path / "delivery"
    res = repogit.materialize_delivery_tree(RK, SHA, str(target), token="t")

    assert res["ok"] is True, res
    assert res["files"] == 3
    assert res["content_verified"] is True
    assert len(res["content_digest"]) == 64
    assert (target / "a.txt").read_text() == "alpha\n"
    assert (target / "src" / "m.py").read_text() == "print(1)\n"
    assert _git(["rev-parse", "HEAD"], target).stdout.strip() == SHA
    manifest = json.loads((target / repogit.DELIVERY_TREE_MANIFEST).read_text())
    assert manifest["sha"] == SHA and manifest["files"] == 3
    assert manifest["content_digest"] == res["content_digest"]


def test_materialize_is_idempotent_and_refuses_foreign_dir(tmp_path, fake_client):
    target = tmp_path / "delivery"
    assert repogit.materialize_delivery_tree(RK, SHA, str(target), token="t")["ok"]
    again = repogit.materialize_delivery_tree(RK, SHA, str(target), token="t")
    assert again["ok"] is True and again["reason"] == "already_materialized"
    assert again["content_verified"] is True

    other = tmp_path / "other"
    other.mkdir()
    (other / "keep.txt").write_text("x")
    refused = repogit.materialize_delivery_tree(RK, SHA, str(other), token="t")
    assert refused["ok"] is False and refused["reason"] == "dir_not_empty"


def test_no_token_is_explicit_unverified_not_success(tmp_path):
    res = repogit.materialize_delivery_tree(RK, SHA, str(tmp_path / "d"), token="")
    assert res["ok"] is False and res["reason"] == "no_token"


def test_tree_api_error_is_not_success(tmp_path, monkeypatch):
    _install(monkeypatch, _FakeClient(
        {SHA: {"error": "HTTP 403"}}, {}))
    res = repogit.materialize_delivery_tree(RK, SHA, str(tmp_path / "d"), token="t")
    assert res["ok"] is False
    assert "tree api error" in res["reason"]
    assert not (tmp_path / "d").exists()


def test_truncated_tree_is_not_success(tmp_path, monkeypatch):
    _install(monkeypatch, _FakeClient(
        {SHA: {"tree": [{"path": "a.txt", "type": "blob", "sha": "x"}],
               "truncated": True}}, {}))
    res = repogit.materialize_delivery_tree(RK, SHA, str(tmp_path / "d"), token="t")
    assert res["ok"] is False and "truncated" in res["reason"]


def test_empty_tree_is_not_success(tmp_path, monkeypatch):
    _install(monkeypatch, _FakeClient({SHA: {"tree": []}}, {}))
    res = repogit.materialize_delivery_tree(RK, SHA, str(tmp_path / "d"), token="t")
    assert res["ok"] is False and "no files" in res["reason"]


def test_blob_content_mismatch_fails(tmp_path, monkeypatch):
    _install(monkeypatch, _FakeClient(
        {SHA: [{"path": "a.txt", "type": "blob", "sha": _blob_sha(b"expected\n"),
                "mode": "100644"}]},
        {_blob_sha(b"expected\n"): b"tampered\n"}))
    res = repogit.materialize_delivery_tree(RK, SHA, str(tmp_path / "d"), token="t")
    assert res["ok"] is False and "content mismatch" in res["reason"]


def test_identical_subtrees_at_distinct_paths_are_both_materialized(tmp_path, monkeypatch):
    blob = b"x\n"
    sha_x = _blob_sha(blob)
    _install(monkeypatch, _FakeClient(
        {SHA: [{"path": "a", "type": "tree", "sha": "dup"},
               {"path": "b", "type": "tree", "sha": "dup"}],
         "dup": [{"path": "x.txt", "type": "blob", "sha": sha_x, "mode": "100644"}]},
        {sha_x: blob}))
    target = tmp_path / "d"
    res = repogit.materialize_delivery_tree(RK, SHA, str(target), token="t")
    assert res["ok"] is True, res
    assert res["files"] == 2
    assert (target / "a" / "x.txt").read_text() == "x\n"
    assert (target / "b" / "x.txt").read_text() == "x\n"


def test_unverified_tree_is_not_exported(tmp_path, monkeypatch):
    monkeypatch.setattr(repogit, "materialize_delivery_tree", lambda *a, **k: {
        "ok": True, "dir": "/tree/skipped", "files": 4, "content_verified": False,
        "skipped": 1, "content_digest": "d", "measured_sha": SHA})
    fb = repogit._delivery_tree_fallback(
        str(tmp_path), RK, SHA, "t", align=repogit.DELIVERY_ALIGN_READONLY)
    assert fb["tree"] == ""
    assert fb["align"] == repogit.DELIVERY_ALIGN_UNVERIFIED
    assert fb["tree_error"] == "tree_not_content_verified"


def test_delivery_env_carries_tree_and_align_and_clears_stale():
    info = {"sha": SHA, "aligned": False, "reason": "dirty_skip",
            "align": repogit.DELIVERY_ALIGN_DIRTY_SKIP,
            "tree": "/ws/delivery-tree/aaaaaaaaaaaa", "tree_verified": True,
            "head_check": repogit.DELIVERY_HEAD_CHECK_DEGRADED_DIRTY}
    out = repogit._build_qa_delivery_env(
        {}, RK, 6807, "/ws/issues/6807/qa", delivery_info=info)
    assert out[repogit.DELIVERY_TREE_ENV] == "/ws/delivery-tree/aaaaaaaaaaaa"
    assert out[repogit.DELIVERY_ALIGN_ENV] == repogit.DELIVERY_ALIGN_DIRTY_SKIP
    assert out["GRAPE_DELIVERY_SHA"] == SHA
    assert out[repogit.DELIVERY_HEAD_CHECK_ENV] == repogit.DELIVERY_HEAD_CHECK_DEGRADED_DIRTY

    cleared = repogit._build_qa_delivery_env(
        {repogit.DELIVERY_TREE_ENV: "/old/tree",
         repogit.DELIVERY_ALIGN_ENV: "readonly"},
        RK, 6807, "/ws/issues/6807/qa",
        delivery_info={"sha": SHA, "aligned": True, "align": "aligned"})
    assert cleared[repogit.DELIVERY_TREE_ENV] == ""
    assert cleared[repogit.DELIVERY_ALIGN_ENV] == ""
    assert cleared["GRAPE_DELIVERY_SHA"] == SHA


def test_delivery_env_clears_stale_degradation_without_tree():
    out = repogit._build_qa_delivery_env(
        {repogit.DELIVERY_ALIGN_ENV: "unverified",
         repogit.DELIVERY_HEAD_CHECK_ENV: "degraded_unverified",
         repogit.DELIVERY_DEGRADED_REASON_ENV: "pr_query_failed"},
        RK, 6807, "/ws/issues/6807/qa",
        delivery_info={"sha": SHA, "aligned": True, "align": "aligned"})
    assert out[repogit.DELIVERY_ALIGN_ENV] == ""
    assert out[repogit.DELIVERY_HEAD_CHECK_ENV] == ""
    assert out[repogit.DELIVERY_DEGRADED_REASON_ENV] == ""


def test_dirty_worktree_falls_back_to_materialized_tree(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], src)
    _git(["config", "user.email", "t@example.com"], src)
    _git(["config", "user.name", "T"], src)
    (src / "a.txt").write_text("v1\n")
    _git(["add", "-A"], src)
    _git(["commit", "-m", "init"], src)
    wt = tmp_path / "qa"
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], src)
    (wt / "dirty.txt").write_text("local\n")

    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(repogit, "materialize_delivery_tree", lambda *a, **k: {
        "ok": True, "dir": "/tree/dirty", "files": 4, "content_verified": True,
        "measured_sha": SHA})

    info: dict = {}
    res = repogit._align_inspector_delivery(
        str(wt), str(src), 6807, "feat/issue-6807",
        delivery_info=info, token="t", delivery_sha=SHA,
        repo_key=RK, pr_number="")
    assert res["align"] == repogit.DELIVERY_ALIGN_DIRTY_SKIP
    assert res["tree"] == "/tree/dirty"
    assert res["head_check"] == repogit.DELIVERY_HEAD_CHECK_DEGRADED_DIRTY


def test_no_worktree_falls_back_and_is_explicit(tmp_path, monkeypatch):
    empty = tmp_path / "cloud-agent"
    empty.mkdir()
    monkeypatch.setattr(repogit, "materialize_delivery_tree", lambda *a, **k: {
        "ok": True, "dir": "/tree/no-wt", "files": 7, "content_verified": True,
        "measured_sha": SHA})

    info: dict = {}
    res = repogit._align_inspector_delivery(
        str(empty), "", 6807, "feat/issue-6807",
        delivery_info=info, token="t", delivery_sha=SHA, repo_key=RK)
    assert res["align"] == repogit.DELIVERY_ALIGN_NO_WORKTREE
    assert res["tree"] == "/tree/no-wt"
    assert res["head_check"] == repogit.DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE


def test_readonly_worktree_falls_back_to_tree(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], src)
    _git(["config", "user.email", "t@example.com"], src)
    _git(["config", "user.name", "T"], src)
    (src / "a.txt").write_text("v1\n")
    _git(["add", "-A"], src)
    _git(["commit", "-m", "init"], src)
    wt = tmp_path / "qa"
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], src)

    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: {
        "ok": False, "readonly": True, "reason": "readonly_gitdir: EROFS"})
    monkeypatch.setattr(repogit, "materialize_delivery_tree", lambda *a, **k: {
        "ok": True, "dir": "/tree/ro", "files": 9, "content_verified": True,
        "measured_sha": SHA})

    info: dict = {}
    res = repogit._align_inspector_delivery(
        str(wt), str(src), 6807, "feat/issue-6807",
        delivery_info=info, token="t", delivery_sha=SHA, repo_key=RK)
    assert res["align"] == repogit.DELIVERY_ALIGN_READONLY
    assert res["tree"] == "/tree/ro"
    assert res["head_check"] == repogit.DELIVERY_HEAD_CHECK_DEGRADED_READONLY


def test_dispatch_clears_stale_tree_and_sets_delivery_ref(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    new_sha = "b" * 40
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": new_sha, "ref": "feat/issue-6807", "reason": ""})
    evt = {
        "type": "a2a_event",
        "payload": {"pr_number": "6807", "context": "PR #6807"},
        "_env_extra": {
            "GRAPE_REVIEW_HEAD_SHA": "c" * 40,
            "GRAPE_DELIVERY_TREE": "/old/tree",
            "GRAPE_DELIVERY_ALIGN": "dirty_skip",
        },
    }
    apply_a2a_sha_authority(RK, 0, "qa", evt, evt["payload"])
    env = evt["_env_extra"]
    assert env["GRAPE_REVIEW_HEAD_SHA"] == new_sha
    assert env["GRAPE_DELIVERY_REF"] == "feat/issue-6807"
    assert "GRAPE_DELIVERY_TREE" not in env
    assert "GRAPE_DELIVERY_ALIGN" not in env


def test_materialize_endpoint_returns_measured_sha(tmp_path, monkeypatch):
    from src.api import git_repo_api as api

    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "t")
    monkeypatch.setattr(repogit, "materialize_delivery_tree", lambda *a, **k: {
        "ok": True, "sha": SHA, "dir": str(tmp_path / "m"), "files": 5,
        "content_verified": True, "measured_sha": SHA, "live_head_sha": SHA,
        "head_drift": False, "reason": ""})
    res = api.materialize_pull(
        "owner", "repo", 6807, sha=SHA, dir=str(tmp_path / "m"),
        user={"repo_key": RK}, p="gitcode")
    assert res["ok"] is True and res["files"] == 5
    assert res["measured_sha"] == SHA


def test_materialize_endpoint_rejects_dir_outside_roots(monkeypatch):
    from fastapi import HTTPException

    from src.api import git_repo_api as api

    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "t")
    with pytest.raises(HTTPException) as ei:
        api.materialize_pull("owner", "repo", 6807, sha=SHA, dir="/etc/grape-6807",
                             user={"repo_key": RK}, p="gitcode")
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "materialize_dir_outside_roots"


def test_materialize_endpoint_rejects_empty_dir(monkeypatch):
    from fastapi import HTTPException

    from src.api import git_repo_api as api

    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "t")
    with pytest.raises(HTTPException) as ei:
        api.materialize_pull("owner", "repo", 6807, sha=SHA, dir="",
                             user={"repo_key": RK}, p="gitcode")
    assert ei.value.status_code == 422
    assert ei.value.detail["error_code"] == "materialize_dir_invalid"


def test_materialize_endpoint_rejects_relative_dir(monkeypatch):
    from fastapi import HTTPException

    from src.api import git_repo_api as api

    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "t")
    with pytest.raises(HTTPException) as ei:
        api.materialize_pull("owner", "repo", 6807, sha=SHA, dir="relative/grape-6807",
                             user={"repo_key": RK}, p="gitcode")
    assert ei.value.status_code == 422
    assert ei.value.detail["error_code"] == "materialize_dir_invalid"


def test_qa_prompt_tells_consumer_to_run_pytest_in_delivery_tree():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": "#6807",
        "payload": {"pull_request": {"number": 6807, "title": "t", "body": "b",
                                     "head": {"sha": SHA, "ref": "feat/x"}}},
    }
    prompt = build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")
    assert "`GRAPE_DELIVERY_TREE` is non-empty" in prompt
    assert "run `pytest` inside that directory" in prompt


def test_vcs_client_get_tree_and_get_blob_bytes_contract(monkeypatch):
    """Real VcsApiClient must expose both tree dict and blob bytes methods."""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    client = VcsApiClient("gitcode", "tok", "owner", "repo")
    calls = []
    monkeypatch.setattr(client, "_dialect_is_gitlab", lambda: False)

    def _fake_card_request(method, path):
        calls.append((method, path))
        if "/git/trees/" in path:
            return {"sha": "abc", "tree": [{"path": "a.txt", "type": "blob"}]}
        if "/git/blobs/" in path:
            return {"content": "aGVsbG8=", "encoding": "base64"}
        return {}

    monkeypatch.setattr(client, "_card_request", _fake_card_request)
    tree = client.get_tree("abc", recursive=True, page=2, per_page=100)
    assert isinstance(tree, dict) and "tree" in tree
    assert hasattr(client, "get_blob_bytes")
    assert client.get_blob_bytes("blob1") == b"hello"
    assert any("/git/trees/abc?recursive=1&page=2&per_page=100" in path
               for _m, path in calls)
    assert any("/git/blobs/blob1" in path for _m, path in calls)
