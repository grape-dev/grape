from __future__ import annotations

import src.api.session_store as _store
import src.domains.runtime.engine.repogit as repogit


def _patch_scene(monkeypatch, custom_fields):
    monkeypatch.setattr(_store, "resolve_scene_id", lambda rk, iid="": "scene-5221")
    monkeypatch.setattr(
        _store, "get_scene_advanced_options",
        lambda rk, sid="": {"custom_fields": custom_fields})


def test_scene_repo_binding_status_match_ok(monkeypatch):
    _patch_scene(monkeypatch, [{"name": "BLOG_HOST", "bind_repo": "org/repo"}])
    monkeypatch.setattr(repogit, "git_origin_identity", lambda wd: "gitcode:org/repo")
    out = repogit.scene_repo_binding_status("gitcode:org/repo", "/tmp/wd", 1)
    assert out["ok"] is True
    assert out["origin"] == "gitcode:org/repo"
    assert out["bound"] == [{"name": "BLOG_HOST", "repo": "org/repo"}]
    assert out["mismatches"] == []


def test_scene_repo_binding_status_mismatch_reports(monkeypatch):
    _patch_scene(monkeypatch, [{"name": "BLOG_HOST", "bind_repo": "org/other"}])
    monkeypatch.setattr(repogit, "git_origin_identity", lambda wd: "gitcode:org/repo")
    out = repogit.scene_repo_binding_status("gitcode:org/repo", "/tmp/wd", 1)
    assert out["ok"] is False
    assert out["mismatches"] == [{"name": "BLOG_HOST", "repo": "org/other"}]


def test_scene_repo_binding_status_empty_origin_no_false_mismatch(monkeypatch):
    _patch_scene(monkeypatch, [{"name": "BLOG_HOST", "bind_repo": "org/other"}])
    monkeypatch.setattr(repogit, "git_origin_identity", lambda wd: "")
    out = repogit.scene_repo_binding_status("", "/tmp/wd", 1)
    assert out["ok"] is True
    assert out["mismatches"] == []
    assert out["origin"] == ""


def test_scene_repo_binding_status_origin_probe_falls_back_to_repo_key(monkeypatch):
    _patch_scene(monkeypatch, [{"name": "BLOG_HOST", "bind_repo": "org/other"}])
    monkeypatch.setattr(repogit, "git_origin_identity", lambda wd: "")
    out = repogit.scene_repo_binding_status("gitcode:org/repo", "/tmp/wd", 1)
    assert out["origin"] == "org/repo"
    assert out["ok"] is False
    assert out["mismatches"] == [{"name": "BLOG_HOST", "repo": "org/other"}]


def test_scene_repo_binding_status_unbound_empty(monkeypatch):
    _patch_scene(monkeypatch, [{"name": "ENV", "value": "prod"}])
    monkeypatch.setattr(repogit, "git_origin_identity", lambda wd: "gitcode:org/repo")
    out = repogit.scene_repo_binding_status("gitcode:org/repo", "/tmp/wd", 1)
    assert out["ok"] is True
    assert out["bound"] == []
    assert out["mismatches"] == []


def test_scene_repo_binding_status_read_failure_degrades(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("read failed")
    monkeypatch.setattr(_store, "resolve_scene_id", _boom)
    out = repogit.scene_repo_binding_status("gitcode:org/repo", "/tmp/wd", 1)
    assert out["ok"] is True
    assert out["bound"] == []
    assert out["mismatches"] == []
