"""Issue #6032：GitLab `/merge_requests/{iid}/changes` 响应归一钩子（provider 收口）。

seam：provider 模块公开钩子 ``gitlab.normalize_pull_files(resp)``——与既有
``tree_url``/``normalize_tree``/``normalize_file`` 同形态（public 函数，行为级断言，
不测路由层内部 helper）。

契约：
- ``changes[]`` → ``files[]``，``new_path``/``old_path`` → ``filename``，
  ``new_file``/``deleted_file``/``renamed_file`` → ``status``（added/deleted/renamed，
  三者皆无 → modified）；diff 文本原样保留（.patch.diff 收敛是路由层共用归一，不重复实现）；
- ``/changes`` 单次返回全量变更集（不分页）→ 未 overflow 时 ``_pagination.changed_files``
  = 条数；上游自带 ``_pagination`` 时以其为准；
- ``overflow: true``（上游按上限截断变更集）→ 顶层 ``truncated: True``，且**不得**给总数，
  否则「截断条数」会被两侧统计当成权威总数（#6022 QA 建议项 3）；
- 非 ``changes`` 形态（错误包络 / 顶层数组 / 非 dict）原样返回（路由层形态识别兜底）。
"""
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
    # diff 文本原样透传（收敛到 .patch.diff 由路由层共用归一完成）
    assert out["files"][0]["diff"] == "@@ -0,0 +1 @@\n+a"


def test_old_path_is_used_when_new_path_absent():
    """删除型变更可能只带 old_path：filename 必须有值（去重键依赖它）。"""
    out = gl.normalize_pull_files({"changes": [
        {"old_path": "gone.py", "deleted_file": True},
    ]})
    assert out["files"][0]["filename"] == "gone.py"
    assert out["files"][0]["status"] == "deleted"


def test_prefilled_filename_and_status_are_kept():
    """上游已给 filename/status 时不覆盖（方言映射只补缺，幂等）。"""
    out = gl.normalize_pull_files({"changes": [
        {"new_path": "a.py", "old_path": "z.py", "filename": "kept.py",
         "status": "copied", "new_file": True},
    ]})
    assert out["files"][0]["filename"] == "kept.py"
    assert out["files"][0]["status"] == "copied"


def test_unpaginated_changes_count_is_total():
    """``/changes`` 单次全量：未 overflow 时条数即总数，且不标记 truncated。"""
    out = gl.normalize_pull_files({"changes": [{"new_path": "a.py"}, {"new_path": "b.py"}]})
    assert out["_pagination"]["changed_files"] == 2
    assert not out.get("truncated")


def test_upstream_pagination_wins_over_item_count():
    out = gl.normalize_pull_files({"changes": [{"new_path": "a.py"}],
                                   "_pagination": {"changed_files": 7, "total_pages": 3}})
    assert out["_pagination"]["changed_files"] == 7
    assert out["_pagination"]["total_pages"] == 3   # 上游额外键保留


def test_overflow_marks_truncated_and_keeps_no_total():
    """overflow=true → 条数不是总数：不得写 changed_files，必须标 truncated。"""
    out = gl.normalize_pull_files({"changes": [{"new_path": "a.py"}, {"new_path": "b.py"}],
                                   "overflow": True})
    assert out["truncated"] is True
    assert "changed_files" not in out["_pagination"]
    assert len(out["files"]) == 2


def test_non_changes_payload_is_passed_through():
    """非 /changes 形态原样返回：路由层形态识别负责「未知 → 显式 null」。"""
    assert gl.normalize_pull_files({"ok": True}) == {"ok": True}
    assert gl.normalize_pull_files(None) is None
    assert gl.normalize_pull_files([{"filename": "a.py"}]) == [{"filename": "a.py"}]
    # changes 不是列表（错误包络）→ 视为不可识别，原样返回
    assert gl.normalize_pull_files({"changes": None}) == {"changes": None}