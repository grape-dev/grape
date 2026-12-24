"""Issue #7014：CodeGraph 占位基线必须标记 degraded 并给出 degraded_reasons。

覆盖：codegraph 1.6 实际占位文案（isn't available / no .codegraph index / not initialized）、
分析副本缺 `.codegraph/` 目录的独立信号、索引存在但段内容缺失、正常索引不回归、
既有降级分支的 reasons 契约。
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


def _meta():
    return json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))


def _patch_build(monkeypatch, work, explore, files):
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
        lambda repo_key, token="", default_branch="": work,
    )
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", explore)
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", files)
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._codegraph_files_section",
        lambda w, directory, max_depth=3: "",
    )
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._fetch_branches",
        lambda repo_key, owner, rname, token="": (["main"], "main"),
    )


def _checkout(tmp_path, with_index: bool) -> str:
    """模拟真实分析副本：git worktree add 产出 `.git` 标记，codegraph init 产出 `.codegraph/`。"""
    work = os.path.join(str(tmp_path), "analysis")
    os.makedirs(os.path.join(work, "src"), exist_ok=True)
    open(os.path.join(work, ".git"), "w", encoding="utf-8").write("gitdir: /bare/worktrees/x\n")
    open(os.path.join(work, "src", "main.py"), "w", encoding="utf-8").write("print('hi')\n")
    if with_index:
        os.makedirs(os.path.join(work, ".codegraph"), exist_ok=True)
    return work


_PLACEHOLDERS = [
    "✗ CodeGraph isn't available here — no .codegraph/ index exists in /w. "
    "If you are an AI agent: continue with your usual tools.",
    "✗ CodeGraph not initialized in /w",
    "✗ CodeGraph isn't available here — no .codegraph/ index exists in /w",
]


class TestPlaceholderDetection:
    @pytest.mark.parametrize("placeholder", _PLACEHOLDERS)
    def test_placeholder_text_marks_placeholder_degraded(self, _tmp_workspace, monkeypatch, placeholder):
        _patch_build(monkeypatch, "/fake/work",
                     lambda work, q, max_files=10: placeholder,
                     lambda work: placeholder)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        meta = _meta()
        assert meta["degraded"] is True
        assert meta["baseline_kind"] == "placeholder"
        assert meta["degraded_reasons"] == ["no_codegraph_index"]

    def test_index_dir_missing_on_checkout_marks_placeholder(self, _tmp_workspace, monkeypatch):
        """命令输出看似正常但检出副本无 `.codegraph/` → 索引目录信号独立判定。"""
        work = _checkout(_tmp_workspace, with_index=False)
        _patch_build(monkeypatch, work,
                     lambda w, q, max_files=10: "real content",
                     lambda w: "src/main.py")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        meta = _meta()
        assert meta["degraded"] is True
        assert meta["baseline_kind"] == "placeholder"
        assert meta["degraded_reasons"] == ["no_codegraph_index"]

    def test_index_present_but_sections_missing(self, _tmp_workspace, monkeypatch):
        """索引存在、只有 explore 无命中 → 内容缺失原因，baseline_kind 仍为 code。"""
        work = _checkout(_tmp_workspace, with_index=True)
        _patch_build(monkeypatch, work,
                     lambda w, q, max_files=10: "No relevant code found for query",
                     lambda w: "src/main.py")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        meta = _meta()
        assert meta["degraded"] is True
        assert meta["baseline_kind"] == "code"
        assert meta["degraded_reasons"] == ["missing_sections"]

    def test_valid_index_not_degraded(self, _tmp_workspace, monkeypatch):
        """有索引且各段真实内容 → 不回归。"""
        work = _checkout(_tmp_workspace, with_index=True)
        _patch_build(monkeypatch, work,
                     lambda w, q, max_files=10: f"explore:{q}",
                     lambda w: "src/main.py")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": False, "reason": "codegraph"}
        meta = _meta()
        assert meta["degraded"] is False
        assert meta["baseline_kind"] == "code"
        assert meta["degraded_reasons"] == []


class TestExistingDegradedReasons:
    def test_codegraph_unavailable_reason(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = _meta()
        assert meta["degraded_reasons"] == ["codegraph_unavailable"]

    def test_worktree_failed_reason(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
            lambda repo_key, token="", default_branch="": None,
        )
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = _meta()
        assert meta["degraded_reasons"] == ["analysis_worktree_failed"]

    def test_lock_lost_reason(self, _tmp_workspace, monkeypatch):
        _patch_build(monkeypatch, "/fake/work",
                     lambda w, q, max_files=10: "real content",
                     lambda w: "src/main.py")
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test", renew_fn=lambda: False)
        meta = _meta()
        assert meta["degraded"] is True
        assert meta["degraded_reasons"] == ["build_interrupted"]