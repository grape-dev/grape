"""Issue #2140：project-info 降级原因机器可区分（meta.degraded_reason 原因码）。

覆盖：空仓（no_source，判定前置到工作树准备之前）、worktree 准备失败
（worktree_prepare_failed）、codegraph 不可用（codegraph_unavailable）、
分析过程异常（analysis_error）、未知回退（unknown）。
既有降级分支的 degraded/note 语义保持向后兼容。
"""
import json
import os

import pytest


@pytest.fixture(autouse=True)
def _tmp_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder.WORKSPACE_DIR", str(tmp_path))
    yield tmp_path


def _pi_dir(repo_key="gitcode:org/test"):
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "project-info")


def _read_meta(repo_key="gitcode:org/test"):
    return json.load(open(os.path.join(_pi_dir(repo_key), ".metadata.json"), encoding="utf-8"))


def _patch_common(monkeypatch, *, codegraph=True, worktree: "str | None" = "/fake/work",
                  explore=None, files="file-tree"):
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: codegraph)
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
        lambda repo_key, token="", default_branch="": worktree,
    )
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._codegraph_explore",
        explore or (lambda work, q, max_files=10: f"explore:{q}"),
    )
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: files)


class TestNoSourceEmptyRepo:
    """空仓判定前置：工作树准备之前即命中 no_source，不落入 worktree prepare failed。"""

    def test_empty_repo_beats_codegraph_gate(self, _tmp_workspace, monkeypatch):
        """QA 复审：codegraph 缺失环境下空仓仍返回 no_source（空仓判定先于 codegraph 门）。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": ([], ""),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "",
        )
        _patch_common(monkeypatch, codegraph=False, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "no source (empty repo)"}
        meta = _read_meta()
        assert meta["degraded_reason"] == "no_source"

    def test_no_branches_marks_no_source(self, _tmp_workspace, monkeypatch):
        """/api branches 为空（新建空仓）→ no_source，note 首句声明仓库为空。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": ([], ""),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "",
        )
        # worktree 准备被 mock 为失败：空仓判定必须发生在它之前，否则会得到错误原因码
        _patch_common(monkeypatch, codegraph=True, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "no source (empty repo)"}
        meta = _read_meta()
        assert meta["degraded"] is True
        assert meta["degraded_reason"] == "no_source"
        assert meta["note"].startswith("仓库为空")
        assert "analysis worktree prepare failed" not in meta["note"]

    def test_no_commit_marks_no_source(self, _tmp_workspace, monkeypatch):
        """branches 存在但 commits 列表为空（无提交）→ no_source。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "",
        )
        _patch_common(monkeypatch, codegraph=True, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        assert r["reason"] == "no source (empty repo)"
        meta = _read_meta()
        assert meta["degraded_reason"] == "no_source"
        assert meta["note"].startswith("仓库为空")

    def test_default_branch_missing_in_branches_marks_no_source(self, _tmp_workspace, monkeypatch):
        """default_branch 存在但不在非空 branches 列表（远端刚删/初始化中）→ no_source。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["develop"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(monkeypatch, codegraph=True, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = _read_meta()
        assert meta["degraded_reason"] == "no_source"

    def test_latest_commit_probe_failure_not_no_source(self, _tmp_workspace, monkeypatch):
        """latest commit 探测失败（helper 返回 None）≠ 空仓——不能误判 no_source，
        应回落正常流程（此处 worktree 失败 → worktree_prepare_failed）。
        branches 探测成功返回 main，排除 branches 信号干扰。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": None,
        )
        _patch_common(monkeypatch, codegraph=True, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = _read_meta()
        assert meta["degraded_reason"] == "worktree_prepare_failed"
        assert meta["note"] != ""
        assert "no_source" not in json.dumps(meta)


class TestWorktreePrepareFailed:
    def test_worktree_failure_reason_code(self, _tmp_workspace, monkeypatch):
        """非空仓 + worktree 准备失败 → worktree_prepare_failed。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(monkeypatch, codegraph=True, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": False, "degraded": True, "reason": "analysis worktree failed"}
        meta = _read_meta()
        assert meta["degraded_reason"] == "worktree_prepare_failed"
        assert meta["note"].startswith("analysis worktree prepare failed")

    def test_note_backward_compatible(self, _tmp_workspace, monkeypatch):
        """note 继续含既有文案（向后兼容），首句声明原因类别。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(monkeypatch, codegraph=True, worktree=None)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = _read_meta()
        assert "analysis worktree prepare failed" in meta["note"]
        assert meta["degraded"] is True


class TestCodegraphUnavailableReason:
    def test_codegraph_missing_reason_code(self, _tmp_workspace, monkeypatch):
        """codegraph 二进制缺失（非空仓、探测成功）→ codegraph_unavailable。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._degraded_candidates_md",
            lambda repo_key, token="": ("", "", "", ""),
        )
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        meta = _read_meta()
        assert meta["degraded_reason"] == "codegraph_unavailable"
        assert meta["note"].startswith("codegraph unavailable")

    def test_codegraph_missing_docs_only_note_states_reason(self, _tmp_workspace, monkeypatch):
        """codegraph 缺失 + 文档型仓库：note 首句仍以原因类别开头。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._degraded_candidates_md",
            lambda repo_key, token="": ("", "", "", "git-tree"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._git_tree_paths_full",
            lambda repo_key: ["README.md", "docs/guide.md"],
        )
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = _read_meta()
        assert meta["degraded_reason"] == "codegraph_unavailable"
        assert meta["note"].startswith("codegraph unavailable")
        assert "无代码文件，仅文档结构" in meta["note"]

    def test_codegraph_index_missing_reason_code(self, _tmp_workspace, monkeypatch):
        """codegraph 装了但仓库未建索引 → codegraph_unavailable。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(
            monkeypatch, codegraph=True, worktree="/fake/work",
            explore=lambda work, q, max_files=10: "No files indexed. Run codegraph index first",
            files="",
        )
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        meta = _read_meta()
        assert meta["degraded_reason"] == "codegraph_unavailable"


class TestAnalysisErrorAndUnknown:
    def test_explore_exception_marks_analysis_error(self, _tmp_workspace, monkeypatch):
        """分析过程自身异常（explore 抛错）→ analysis_error。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )

        def _boom(work, q, max_files=10):
            raise RuntimeError("explore crashed")

        _patch_common(monkeypatch, codegraph=True, worktree="/fake/work", explore=_boom)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        meta = _read_meta()
        assert meta["degraded_reason"] == "analysis_error"

    def test_not_degraded_no_reason(self, _tmp_workspace, monkeypatch):
        """正常生成（degraded=false）→ degraded_reason 为空串，不误报。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(monkeypatch, codegraph=True, worktree="/fake/work")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        meta = _read_meta()
        assert meta["degraded"] is False
        assert meta.get("degraded_reason", "") == ""
        assert meta.get("note", "") == ""

    def test_lock_lost_keeps_own_note(self, _tmp_workspace, monkeypatch):
        """既有 lock lost 分支不受影响（note 语义不变，reason=lock lost）。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(monkeypatch, codegraph=True, worktree="/fake/work")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test", renew_fn=lambda: False)
        assert r == {"ok": False, "degraded": True, "reason": "lock lost during build"}
        meta = _read_meta()
        assert "lock lost" in meta.get("note", "")
        # QA 复审：文档承诺 degraded=true 时 degraded_reason 非空 → lock lost 走 unknown 兜底
        assert meta["degraded_reason"] == "unknown"

    def test_scan_failure_marks_analysis_error(self, _tmp_workspace, monkeypatch):
        """目录扫描阶段异常（非 explore）同样归 analysis_error。"""
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_branches",
            lambda repo_key, owner, rname, token="": (["main"], "main"),
        )
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._fetch_latest_commit",
            lambda repo_key, owner, rname, token="": "abc123",
        )
        _patch_common(monkeypatch, codegraph=True, worktree="/fake/work")
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._scan_markdown",
            lambda work, parse=True: (_ for _ in ()).throw(RuntimeError("walk failed")),
        )
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        meta = _read_meta()
        assert meta["degraded_reason"] == "analysis_error"
        assert "walk failed" in meta["note"]
