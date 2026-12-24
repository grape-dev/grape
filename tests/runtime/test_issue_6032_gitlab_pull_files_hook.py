from __future__ import annotations

from src.domains.runtime.vcs.providers import gitlab as gl


def test_changes_dialect_maps_to_filename_and_status():
    out = gl.normalize_pull_files({"changes": [
        {"old_path": "a.py", "new_path": "a.py", "new_file": True,
         "diff": "@@ -0,0 +1 @@\n+a"},
        {"old_path": "b.py", "new_path": "b.py", "deleted_file": True},
        {"old_path": "c.py", "new_path": "d.py", "renamed_file": True},
        {"old_path": "e.py", "new_path": "e.py"},
    ]})
    assert [f["filename"] for f in out["files"]] == ["a.py", "b.py", "d.py", "e.py"]
    assert [f["status"] for f in out["files"]] == ["added", "deleted", "renamed", "modified"]
    assert out["files"][0]["diff"] == "@@ -0,0 +1 @@\n+a"


def test_old_path_is_used_when_new_path_absent():
    out = gl.normalize_pull_files({"changes": [
        {"old_path": "gone.py", "deleted_file": True},
    ]})
    assert out["files"][0]["filename"] == "gone.py"
    assert out["files"][0]["status"] == "deleted"


def test_prefilled_filename_and_status_are_kept():
    out = gl.normalize_pull_files({"changes": [
        {"new_path": "a.py", "old_path": "z.py", "filename": "kept.py",
         "status": "copied", "new_file": True},
    ]})
    assert out["files"][0]["filename"] == "kept.py"
    assert out["files"][0]["status"] == "copied"


def test_unpaginated_changes_count_is_total():
    out = gl.normalize_pull_files({"changes": [{"new_path": "a.py"}, {"new_path": "b.py"}]})
    assert out["_pagination"]["changed_files"] == 2
    assert not out.get("truncated")


def test_upstream_pagination_wins_over_item_count():
    out = gl.normalize_pull_files({"changes": [{"new_path": "a.py"}],
                                   "_pagination": {"changed_files": 7, "total_pages": 3}})
    assert out["_pagination"]["changed_files"] == 7
    assert out["_pagination"]["total_pages"] == 3


def test_overflow_marks_truncated_and_keeps_no_total():
    out = gl.normalize_pull_files({"changes": [{"new_path": "a.py"}, {"new_path": "b.py"}],
                                   "overflow": True})
    assert out["truncated"] is True
    assert "changed_files" not in out["_pagination"]
    assert len(out["files"]) == 2


def test_non_changes_payload_is_passed_through():
    assert gl.normalize_pull_files({"ok": True}) == {"ok": True}
    assert gl.normalize_pull_files(None) is None
    assert gl.normalize_pull_files([{"filename": "a.py"}]) == [{"filename": "a.py"}]
    assert gl.normalize_pull_files({"changes": None}) == {"changes": None}
