"""Issue #6078：文档型仓库 Markdown 轻量索引与文档基线。

覆盖：
- 文档型仓库（仅有 Markdown）产出文档基线：baseline_kind=docs、degraded=false，
  graph/capabilities 非空且含文件清单与章节层级，degraded note 给出替代命令；
- 代码/文档混合仓库保持代码索引路径（不回归）；
- Markdown 解析单元行为（标题层级 / 锚点 / 文件间链接 / 围栏跳过）；
- 代码文件存在时不被误判为文档型仓库。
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


def _write(path: str, content: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _docs_repo(tmp_path) -> str:
    work = os.path.join(str(tmp_path), "docsrepo")
    _write(os.path.join(work, "README.md"), (
        "# Demo Docs Repo\n\n"
        "Intro text.\n\n"
        "## Getting Started\n\n"
        "See [Guide](docs/guide.md).\n\n"
        "## API Reference\n\n"
        "External [site](https://example.com) should be ignored.\n"
    ))
    _write(os.path.join(work, "docs", "guide.md"), (
        "# Guide\n\n"
        "## Installation\n\n"
        "Back to [README](../README.md).\n\n"
        "### Deep Note\n"
    ))
    _write(os.path.join(work, "skills", "demo", "SKILL.md"), (
        "# Demo Skill\n\n## Usage\n"
    ))
    return work


def _patch_docs_codegraph(monkeypatch, work, explore="", files="", sections=""):
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
        lambda repo_key, token="", default_branch="": work,
    )
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._codegraph_explore",
        lambda w, q, max_files=10: explore,
    )
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda w: files)
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._codegraph_files_section",
        lambda w, directory, max_depth=3: sections,
    )
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._fetch_branches",
        lambda repo_key, owner, rname, token="": (["main"], "main"),
    )


class TestDocsOnlyBaseline:
    def test_docs_only_repo_uses_docs_baseline(self, _tmp_workspace, monkeypatch):
        work = _docs_repo(_tmp_workspace)
        _patch_docs_codegraph(monkeypatch, work)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": False, "reason": "docs"}

        pi = _pi_dir()
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta["degraded"] is False
        assert meta["degraded_reason"] == ""
        assert meta["baseline_kind"] == "docs"
        assert meta["doc_files_indexed"] == 3
        assert "无代码文件，仅文档结构" in meta["note"]
        assert "grape git-repo" in meta["note"]

        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        assert "文档型仓库" in graph
        assert "README.md" in graph
        assert "docs/guide.md" in graph
        assert "Getting Started" in graph
        assert "getting-started" in graph          # 章节锚点
        assert "→ `docs/guide.md`" in graph        # 文件间链接

        caps = open(os.path.join(pi, "project-capabilities.md"), encoding="utf-8").read()
        assert "文档型仓库" in caps
        assert "Getting Started" in caps           # 文档化特性段
        assert "SKILL.md" in caps                  # Skills & Agents 段

    def test_docs_baseline_even_when_codegraph_tree_nonempty(self, _tmp_workspace, monkeypatch):
        """codegraph files 返回非空树但实际无代码文件 → 仍判文档型仓库。"""
        work = _docs_repo(_tmp_workspace)
        _patch_docs_codegraph(monkeypatch, work, explore="CodeGraph isn't available here",
                              files="README.md\ndocs/\n")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": False, "reason": "docs"}
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta["baseline_kind"] == "docs"

    def test_docs_note_mentions_alt_commands(self, _tmp_workspace, monkeypatch):
        work = _docs_repo(_tmp_workspace)
        _patch_docs_codegraph(monkeypatch, work)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        note = meta["note"]
        assert "grape git-repo tree" in note
        assert "grape git-repo contents" in note


class TestMixedAndCodeReposUnchanged:
    def test_mixed_repo_keeps_code_baseline(self, _tmp_workspace, monkeypatch):
        work = _docs_repo(_tmp_workspace)
        _write(os.path.join(work, "src", "main.py"), "print('hi')\n")
        _patch_docs_codegraph(monkeypatch, work, explore="real code content", files="file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": False, "reason": "codegraph"}
        pi = _pi_dir()
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta["baseline_kind"] == "code"
        assert meta["degraded_reason"] == ""
        assert meta["note"] == ""
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        assert "real code content" in graph
        assert "文档型仓库（无代码文件）" not in graph

    def test_mixed_repo_unindexed_stays_degraded(self, _tmp_workspace, monkeypatch):
        """有代码文件但 codegraph 未索引 → 保持 degraded（不误判为文档型仓库）。"""
        work = _docs_repo(_tmp_workspace)
        _write(os.path.join(work, "app", "worker.ts"), "export {}\n")
        _patch_docs_codegraph(monkeypatch, work, explore="",
                              files="No files indexed. Run codegraph index first")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta["degraded"] is True
        # 无索引占位 → baseline_kind=placeholder（degraded 与内容语义一致，Issue #7014）
        assert meta["baseline_kind"] == "placeholder"
        assert meta["degraded_reasons"] == ["no_codegraph_index"]


class TestMarkdownIndexer:
    def test_headings_levels_and_anchors(self):
        from src.domains.runtime.project_info.builder import _md_parse
        headings, links = _md_parse(
            "# Title\n\n## Getting Started\n\n### Deep Note\n", 80)
        assert [h["level"] for h in headings] == [1, 2, 3]
        assert headings[0]["anchor"] == "title"
        assert headings[1]["anchor"] == "getting-started"
        assert headings[2]["anchor"] == "deep-note"
        assert links == []

    def test_fenced_code_headings_ignored(self):
        from src.domains.runtime.project_info.builder import _md_parse
        headings, _ = _md_parse(
            "# Real\n\n```\n# not a heading\n```\n\n## Also Real\n", 80)
        assert [h["text"] for h in headings] == ["Real", "Also Real"]

    def test_interfile_links_only(self):
        from src.domains.runtime.project_info.builder import _md_parse
        _, links = _md_parse(
            "[Guide](docs/guide.md) [Site](https://example.com) "
            "[Anchor](#section) [Img](pic.png)\n", 80)
        assert [l["path"] for l in links] == ["docs/guide.md"]

    def test_non_doc_files_are_ignored(self, tmp_path):
        from src.domains.runtime.project_info.builder import _scan_markdown
        work = os.path.join(str(tmp_path), "repo")
        _write(os.path.join(work, "README.md"), "# R\n")
        _write(os.path.join(work, "notes.txt"), "hello\n")
        _write(os.path.join(work, ".git", "HEAD"), "x\n")
        idx = _scan_markdown(work)
        assert idx["doc_count"] == 1
        assert idx["code_count"] == 0
        assert idx["docs"][0]["path"] == "README.md"

    def test_code_file_early_exit_not_docs_only(self, tmp_path):
        from src.domains.runtime.project_info.builder import _scan_markdown, _is_docs_only
        work = os.path.join(str(tmp_path), "repo")
        _write(os.path.join(work, "README.md"), "# R\n")
        _write(os.path.join(work, "main.go"), "package main\n")
        idx = _scan_markdown(work)
        assert idx["code_count"] == 1
        assert _is_docs_only(idx) is False

    def test_invalid_scan_limit_env_falls_back(self, monkeypatch):
        from src.domains.runtime.project_info.builder import _docs_scan_limits
        monkeypatch.setenv("PROJECT_INFO_DOCS_MAX_FILES", "not-a-number")
        files, _, _ = _docs_scan_limits()
        assert files == 200

class TestClassificationRegressions:
    """QA 复审回归：代码扩展名补全 / 未知扩展名 / .github 扫描 / 完整 tree 判定。"""

    @pytest.mark.parametrize("code_file", [
        "main.tf", "vars.hcl", "model.jl", "solver.f90", "kernel.cu", "notebook.ipynb",
    ])
    def test_extended_code_extensions_not_docs_only(self, tmp_path, code_file):
        from src.domains.runtime.project_info.builder import _scan_markdown, _is_docs_only
        work = os.path.join(str(tmp_path), "repo")
        _write(os.path.join(work, "README.md"), "# R\n")
        _write(os.path.join(work, code_file), "x\n")
        idx = _scan_markdown(work)
        assert idx["code_count"] == 1
        assert _is_docs_only(idx) is False

    def test_unknown_extension_treated_as_code(self, tmp_path):
        from src.domains.runtime.project_info.builder import _scan_markdown, _is_docs_only
        work = os.path.join(str(tmp_path), "repo")
        _write(os.path.join(work, "README.md"), "# R\n")
        _write(os.path.join(work, "pipeline.weird"), "x\n")
        idx = _scan_markdown(work)
        assert idx["code_count"] == 1
        assert _is_docs_only(idx) is False

    def test_github_markdown_is_scanned(self, tmp_path):
        from src.domains.runtime.project_info.builder import _scan_markdown
        work = os.path.join(str(tmp_path), "repo")
        _write(os.path.join(work, "README.md"), "# R\n")
        _write(os.path.join(work, ".github", "GUIDE.md"), "# Guide\n")
        idx = _scan_markdown(work)
        assert idx["doc_count"] == 2
        assert {d["path"] for d in idx["docs"]} == {"README.md", ".github/GUIDE.md"}

    def test_anchor_preserves_underscore(self):
        from src.domains.runtime.project_info.builder import _md_parse
        headings, _ = _md_parse("# My_Section\n", 80)
        assert headings[0]["anchor"] == "my_section"

    def test_parse_false_matches_counts(self, tmp_path):
        from src.domains.runtime.project_info.builder import _scan_markdown
        work = os.path.join(str(tmp_path), "repo")
        _write(os.path.join(work, "README.md"), "# R\n## A\n")
        _write(os.path.join(work, "docs", "g.md"), "# G\n")
        light = _scan_markdown(work, parse=False)
        full = _scan_markdown(work)
        assert (light["doc_count"], light["code_count"]) == (full["doc_count"], full["code_count"])


class TestDegradedDocsNote:
    def test_codegraph_unavailable_docs_note(self, _tmp_workspace, monkeypatch):
        """codegraph 不可用且仅文档 → degraded note 明确文档结构并给替代命令。"""
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_codegraph_available", lambda: False)
        monkeypatch.setattr(b, "_git_tree_paths_full", lambda repo_key: ["README.md", "docs/guide.md"])
        monkeypatch.setattr(
            b, "_degraded_candidates_md",
            lambda repo_key, token="": ("arch", "mods", "key files", "git tree"),
        )
        r = b.build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert "无代码文件，仅文档结构" in meta["note"]
        assert "grape git-repo" in meta["note"]

    def test_codegraph_unavailable_code_note_unchanged(self, _tmp_workspace, monkeypatch):
        """有代码文件时 degraded note 保持原语义（不被文档 note 覆盖）。"""
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_codegraph_available", lambda: False)
        monkeypatch.setattr(b, "_git_tree_paths_full", lambda repo_key: ["src", "src/main.py", "README.md"])
        monkeypatch.setattr(
            b, "_degraded_candidates_md",
            lambda repo_key, token="": ("arch", "mods", "key files", "git tree"),
        )
        b.build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert "codegraph unavailable" in meta["note"]
        assert "无代码文件，仅文档结构" not in meta["note"]

    def test_multilayer_code_repo_not_docs(self, _tmp_workspace, monkeypatch):
        """QA 复审：完整 tree 下多层代码仓（cmd/internal/go.mod）不得被判 docs-only。"""
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_codegraph_available", lambda: False)
        monkeypatch.setattr(b, "_git_tree_paths_full", lambda repo_key: [
            "README.md", "go.mod", "cmd", "cmd/main.go", "internal", "internal/app.go",
        ])
        monkeypatch.setattr(
            b, "_degraded_candidates_md",
            lambda repo_key, token="": ("arch", "mods", "key files", "git tree"),
        )
        b.build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert "无代码文件，仅文档结构" not in meta["note"]

    def test_docs_under_subdir_still_docs(self, _tmp_workspace, monkeypatch):
        """QA 复审：完整 tree 下仅 docs/ 子目录有 Markdown 也应命中 docs note。"""
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_codegraph_available", lambda: False)
        monkeypatch.setattr(
            b, "_git_tree_paths_full",
            lambda repo_key: ["LICENSE", "docs/guide.md", "docs/intro.md"],
        )
        monkeypatch.setattr(
            b, "_degraded_candidates_md",
            lambda repo_key, token="": ("arch", "mods", "key files", "git tree"),
        )
        b.build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert "无代码文件，仅文档结构" in meta["note"]


class TestDocsWorktreeWhenCodegraphInitFails:
    def _prepare(self, tmp_path, monkeypatch, with_code: bool):
        from src.kernel.repo_key import workspace_repo_dir
        work = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info", "codegraph-repo")
        os.makedirs(work, exist_ok=True)
        _write(os.path.join(work, ".git"), "gitdir: x\n")
        _write(os.path.join(work, "README.md"), "# Docs\n")
        if with_code:
            _write(os.path.join(work, "main.py"), "print('x')\n")

        def _fake_ensure_repo_base(repo_key, token=""):
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        def _fake_run(cmd, cwd=None, timeout=300):
            joined = " ".join(cmd)
            if "rev-parse" in joined:
                return 0, "same\n", ""
            if "codegraph" in joined and "init" in joined:
                return 1, "", "no code to index"
            return 0, "", ""

        def _fake_run_git(args, token="", timeout=900, repo_key=""):
            import subprocess
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        monkeypatch.setattr("src.domains.runtime.engine.repogit._run_git", _fake_run_git)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._run", _fake_run)
        return work

    def test_init_failure_keeps_docs_worktree(self, _tmp_workspace, monkeypatch):
        work = self._prepare(_tmp_workspace, monkeypatch, with_code=False)
        from src.domains.runtime.project_info.builder import _ensure_analysis_worktree
        assert _ensure_analysis_worktree("gitcode:org/test", token="t", default_branch="main") == work

    def test_init_failure_code_repo_returns_none(self, _tmp_workspace, monkeypatch):
        self._prepare(_tmp_workspace, monkeypatch, with_code=True)
        from src.domains.runtime.project_info.builder import _ensure_analysis_worktree
        assert _ensure_analysis_worktree("gitcode:org/test", token="t", default_branch="main") is None
