"""Issue #5221：工位准备阶段「场景绑定仓库 vs origin」一致性校验。

覆盖 scene_repo_binding_status：
1. 绑定仓与 origin 一致 → ok=True、mismatches 为空；
2. 绑定仓与 origin 不一致 → ok=False、mismatches 命中且带 name/repo；
3. origin 取证为空 → 不制造假 mismatch（ok=True）；
4. 场景无 bind_repo → bound/mismatches 均空。
"""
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
    # repo_key 与 workdir 均不可取证 → origin 空，不制造假 mismatch
    out = repogit.scene_repo_binding_status("", "/tmp/wd", 1)
    assert out["ok"] is True
    assert out["mismatches"] == []
    assert out["origin"] == ""


def test_scene_repo_binding_status_origin_probe_falls_back_to_repo_key(monkeypatch):
    """workdir origin 取证失败 → 回退任务目标仓，与注入侧同源。"""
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