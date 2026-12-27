
import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.api import contract_versioning as cv
from src.api import openapi as openapi_module
from src.api.main import app
from src.api.openapi import custom_openapi
from src.domains.contracts import deprecation as deprecation_module


def _schema():
    return TestClient(app).get("/openapi.json").json()


def _render(check_baseline: bool = False) -> dict:
    app.openapi_schema = None
    return custom_openapi(app, check_baseline=check_baseline)


def _ops(methods):
    return {m: {"operationId": f"op_{m}".lower()} for m in methods}



def test_build_changelog_diffs_against_baseline():
    current = {
        "/api/a2a": _ops(("post",)),
        "/api/new": _ops(("get",)),
    }
    baseline = {
        "/api/a2a": _ops(("post",)),
        "/api/gone": _ops(("get",)),
    }
    changelog = cv.build_changelog(current, baseline, version="2.3.0a1")

    assert changelog["version"] == "2.3.0a1"
    assert changelog["added"] == ["/api/new"]
    assert changelog["removed"] == ["/api/gone"]
    assert changelog["deprecated"] == []
    assert changelog["baseline_available"] is True


def test_build_changelog_collects_deprecated_operations():
    current = {
        "/api/old": {"get": {"operationId": "old_get", "deprecated": True}},
        "/api/keep": {"get": {"operationId": "keep_get"}},
    }
    changelog = cv.build_changelog(current, {}, version="2.3.0a1")
    assert changelog["deprecated"] == ["/api/old"]


def test_build_changelog_degrades_without_baseline():
    changelog = cv.build_changelog({"/api/a2a": _ops(("post",))}, None, version="2.3.0a1")
    assert changelog["baseline_available"] is False
    assert changelog["added"] == []
    assert changelog["removed"] == []


def test_load_contract_baseline_reads_paths_and_metadata(tmp_path):
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({
        "info": {"version": "2.2.0"},
        "paths": {"/api/a2a": _ops(("post",))},
        "x-changelog": {"change_reason": "weekly 合入", "source_commit": "abc1234",
                        "updated_at": "2026-11-16T00:00:00+00:00"},
    }), encoding="utf-8")

    baseline = cv.load_contract_baseline(str(path))
    assert list(baseline["paths"]) == ["/api/a2a"]
    assert baseline["meta"]["change_reason"] == "weekly 合入"
    assert baseline["meta"]["source_commit"] == "abc1234"


def test_load_contract_baseline_missing_file_is_fail_soft(tmp_path):
    baseline = cv.load_contract_baseline(str(tmp_path / "absent.json"))
    assert baseline["paths"] == {}
    assert baseline["meta"] == {}



def test_contract_root_exposes_x_changelog():
    schema = _schema()
    changelog = schema.get("x-changelog")
    assert isinstance(changelog, dict), "契约根必须透出 x-changelog 供 CLI refresh --diff 消费"

    assert changelog["version"] == schema["info"]["version"]
    for key in ("added", "removed", "deprecated"):
        assert isinstance(changelog[key], list), f"x-changelog.{key} 必须是列表"


def test_contract_root_changelog_is_consistent_with_paths():
    schema = _schema()
    changelog = schema["x-changelog"]
    paths = schema["paths"]

    assert all(p in paths for p in changelog["added"]), "新增清单里出现了契约中不存在的端点"
    assert all(p not in paths for p in changelog["removed"]), "删除清单里出现了仍在契约中的端点"

def test_build_changelog_injects_breaking_from_required_operations():
    changelog = cv.build_changelog({"/api/a2a": _ops(("post",))}, {}, version="2.3.0a1")
    assert isinstance(changelog.get("breaking"), list) and changelog["breaking"], (
        "breaking 段须从 required_operations.json 注入非空")
    assert changelog.get("breaking_version"), "breaking_version 须透出"
    entry = changelog["breaking"][0]
    for key in ("operationId", "was", "now", "reason", "migration"):
        assert key in entry, f"breaking 条目缺 {key}"



def _write_checked_in_baseline(tmp_path, payload: dict):
    target = tmp_path / "help" / "api"
    target.mkdir(parents=True)
    (target / "openapi-baseline.json").write_text(json.dumps(payload), encoding="utf-8")


def test_changelog_baseline_prefers_released_snapshot_over_checked_in(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "openapi_schema", None, raising=False)
    current = _render()["paths"]
    assert current, "渲染失败时测试前提不成立"

    dropped = sorted(current)[0]
    released_only = "/api/__released_only_marker"
    _write_checked_in_baseline(tmp_path, {"info": {}, "paths": dict(current)})
    released_paths = dict(current)
    del released_paths[dropped]
    released_paths[released_only] = {"get": {"operationId": "released_only_marker"}}

    monkeypatch.setattr(openapi_module, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(deprecation_module, "latest_released_snapshot", lambda: {
        "release_index": 9, "version": "9.9.9", "paths": released_paths})

    changelog = _render()["x-changelog"]

    assert changelog["baseline_available"] is True
    assert changelog["added"] == [dropped], "added 口径 = 当前 paths − 发布快照 paths"
    assert changelog["removed"] == [released_only]


def test_changelog_falls_back_to_checked_in_when_snapshot_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "openapi_schema", None, raising=False)
    current = _render()["paths"]

    checked_in_only = "/api/__checked_in_only_marker"
    _write_checked_in_baseline(
        tmp_path, {"info": {}, "paths": {checked_in_only: {"get": {"operationId": "ci_marker"}}}})
    monkeypatch.setattr(openapi_module, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(deprecation_module, "latest_released_snapshot", lambda: None)

    changelog = _render()["x-changelog"]

    assert changelog["baseline_available"] is True
    assert changelog["added"] == sorted(current)
    assert changelog["removed"] == [checked_in_only]


def test_changelog_degrades_when_checked_in_baseline_unreadable(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "openapi_schema", None, raising=False)
    target = tmp_path / "help" / "api"
    target.mkdir(parents=True)
    (target / "openapi-baseline.json").write_text('{"paths": {"api/a": ', encoding="utf-8")
    monkeypatch.setattr(openapi_module, "_REPO_ROOT", str(tmp_path))

    def _corrupt():
        raise RuntimeError("released contract snapshot corrupt: (fixture)")

    monkeypatch.setattr(deprecation_module, "latest_released_snapshot", _corrupt)

    changelog = _render()["x-changelog"]

    assert "error" not in changelog, f"基线不可读时写出了错误桩：{changelog.get('error')}"
    assert changelog["baseline_available"] is False
    assert changelog["version"]
    assert changelog["added"] == [] and changelog["removed"] == []


def test_checked_in_contract_copies_share_a_real_changelog():
    root = Path(__file__).resolve().parents[2]
    changelogs = {}
    for rel in ("help/api/openapi-baseline.json", "src/api/frontend/shell/openapi.json"):
        data = json.loads((root / rel).read_text(encoding="utf-8"))
        changelog = data.get("x-changelog")
        assert isinstance(changelog, dict), f"{rel} 缺少 x-changelog"
        assert "error" not in changelog, f"{rel} x-changelog 是渲染错误桩：{changelog['error']}"
        for key in ("added", "removed", "deprecated"):
            assert isinstance(changelog.get(key), list), f"{rel} x-changelog.{key} 必须是列表"
        changelogs[rel] = changelog
    baseline, copy = changelogs.values()
    assert baseline == copy, "两份契约副本 changelog 口径分叉（未同批生成）"


def test_changelog_marks_baseline_unavailable_when_both_sources_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "openapi_schema", None, raising=False)
    _write_checked_in_baseline(tmp_path, {"info": {}})
    monkeypatch.setattr(openapi_module, "_REPO_ROOT", str(tmp_path))

    def _corrupt():
        raise RuntimeError("released contract snapshot corrupt: (fixture)")

    monkeypatch.setattr(deprecation_module, "latest_released_snapshot", _corrupt)

    changelog = _render()["x-changelog"]

    assert changelog["baseline_available"] is False
    assert changelog["added"] == []
    assert changelog["removed"] == []
