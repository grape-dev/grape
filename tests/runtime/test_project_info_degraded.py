import json
import os

import pytest


@pytest.fixture(autouse=True)
def _tmp_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_latest_commit",
                        lambda repo_key, owner, rname, token="": "abc123")
    monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_branches",
                        lambda repo_key, owner, rname, token="": (["main"], "main"))
    yield tmp_path


def _pi_dir(repo_key="gitcode:org/test"):
    from src.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(repo_key), "project-info")


def _patch_codegraph(monkeypatch, explore, files):
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
    monkeypatch.setattr(
        "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
        lambda repo_key, token="", default_branch="": "/fake/work",
    )
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", explore)
    monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", files)


ARCH_QUERY = "main entry point application startup"


class TestUnindexedDetection:
    def test_all_sections_placeholder_marks_degraded(self, _tmp_workspace, monkeypatch):
        placeholder = "No files indexed. Run codegraph index first"
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: placeholder, lambda work: placeholder)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        pi = _pi_dir()
        assert os.path.isfile(os.path.join(pi, "project-graph.md"))
        assert os.path.isfile(os.path.join(pi, "project-capabilities.md"))
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta.get("degraded") is True
        assert "index missing" in meta.get("note", "")

    def test_normal_sections_not_degraded(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": False, "reason": "codegraph"}
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta.get("degraded") is False
        assert meta.get("note") == ""

    def test_single_empty_section_marks_degraded(self, _tmp_workspace, monkeypatch):
        def _explore(work, q, max_files=10):
            return "" if q == ARCH_QUERY else "real content"

        _patch_codegraph(monkeypatch, _explore, lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        assert r["reason"] == "codegraph index missing"

    def test_empty_files_marks_degraded(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        assert r["reason"] == "codegraph index missing"

    def test_helper_empty_list_and_placeholder_markers(self):
        from src.domains.runtime.project_info.builder import _codegraph_unindexed
        assert _codegraph_unindexed([]) is False
        assert _codegraph_unindexed(["NO FILES Indexed，无法分析"]) is True
        assert _codegraph_unindexed(["Run CodeGraph Index first"]) is True
        assert _codegraph_unindexed(["CodeGraph isn't available here"]) is True
        assert _codegraph_unindexed(["No .codegraph/ index exists"]) is True
        assert _codegraph_unindexed(["CodeGraph is not initialized"]) is True
        assert _codegraph_unindexed(["src/\n  api/\n  runtime/", "", "modules", "chains"]) is True
        assert _codegraph_unindexed(["real content", "real content"]) is False

    def test_codegraph_unavailable_here_marks_degraded(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "CodeGraph isn't available here",
                         lambda work: "src/\n  api/\n")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta["degraded"] is True
        assert "建议安装" in meta["note"]

    def test_no_codegraph_index_marker_marks_degraded(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "No .codegraph index exists; run init",
                         lambda work: "src/\n  api/\n")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": True, "degraded": True, "reason": "codegraph index missing"}


class TestStructuredDegradedContract:

    def test_codegraph_unavailable_reason_and_fallback(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta["degraded_reason"]["code"] == "codegraph_unavailable"
        assert meta["degraded_reason"]["stage"]
        assert meta["degraded_reason"]["detail"]
        assert meta["fallback"], "降级态 fallback 至少一条"
        assert all(item.get("command") for item in meta["fallback"])
        assert "[Errno" not in meta.get("engine_version", "")
        assert "Traceback" not in meta.get("engine_version", "")
        assert meta["sections_available"]["caps.features"] is False

    def test_unindexed_reason(self, _tmp_workspace, monkeypatch):
        placeholder = "No files indexed. Run codegraph index first"
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: placeholder, lambda work: placeholder)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta["degraded_reason"]["code"] == "codegraph_index_missing"
        assert meta["fallback"]

    def test_normal_clears_reason_and_fallback(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert meta["degraded"] is False
        assert meta["degraded_reason"] == {}
        assert meta["fallback"] == []
        assert meta["sections_available"]["caps.tech_stack"] is True


class TestExistingDegradedBranchesUnchanged:
    def test_codegraph_unavailable_branch(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        assert r["reason"] == "codegraph unavailable"
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert "codegraph unavailable" in meta.get("note", "")

    def test_worktree_failed_branch(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
            lambda repo_key, token="", default_branch="": None,
        )
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r == {"ok": False, "degraded": True, "reason": "analysis worktree failed"}

    def test_lock_lost_branch(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test", renew_fn=lambda: False)
        assert r == {"ok": False, "degraded": True, "reason": "lock lost during build"}
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        assert "lock lost" in meta.get("note", "")

class TestReadSideNormalization:

    def test_legacy_degraded_meta_normalized_from_files(self):
        from src.domains.runtime.project_info.builder import normalize_project_info_response
        files = {
            "project-graph.md": "# G\n\n## Architecture Overview\nreal content\n",
            "project-capabilities.md": "# C\n\n## Tech Stack\nN/A\n",
            ".metadata.json": "{}",
        }
        meta = {"degraded": True, "note": "codegraph unavailable, generated from README + GitCode API",
                "engine_version": "[Errno 2] No such file or directory: 'codegraph'"}
        files, meta = normalize_project_info_response(files, meta)
        assert meta["degraded_reason"]["code"] == "codegraph_unavailable"
        assert meta["degraded_reason"]["stage"] == "index"
        assert meta["fallback"] and all(item.get("command") for item in meta["fallback"])
        assert meta["engine_version"] == ""
        assert meta["sections_available"]["graph.architecture"] is True
        assert meta["sections_available"]["caps.tech_stack"] is False
        assert json.loads(files[".metadata.json"])["engine_version"] == ""

    def test_legacy_normal_meta_clears_structured_fields(self):
        from src.domains.runtime.project_info.builder import normalize_project_info_response
        files = {"project-graph.md": "# G\n\n## Architecture Overview\nreal\n", ".metadata.json": "{}"}
        meta = {"degraded": False, "engine_version": "1.2.3",
                "degraded_reason": {"code": "stale"}, "fallback": [{"source": "x", "command": "y"}]}
        files, meta = normalize_project_info_response(files, meta)
        assert meta["degraded_reason"] == {}
        assert meta["fallback"] == []
        assert meta["sections_available"]["graph.architecture"] is True


class TestSectionAvailability:

    def test_placeholders_are_unavailable_from_files(self):
        from src.domains.runtime.project_info.builder import normalize_project_info_response
        files = {
            "project-graph.md": (
                "# G\n\n## Architecture Overview\ncodegraph 不可用，降级生成\n"
                "## Module Dependency Graph\nreal content\n"
            ),
            "project-capabilities.md": (
                "# C\n\n## Tech Stack\nN/A\n"
                "## Supported Features\n未发现 SKILL.md / skills/ 文档\n"
            ),
            ".metadata.json": "{}",
        }
        _, meta = normalize_project_info_response(files, {"degraded": False})
        assert meta["sections_available"]["graph.architecture"] is False
        assert meta["sections_available"]["graph.modules"] is True
        assert meta["sections_available"]["caps.tech_stack"] is False
        assert meta["sections_available"]["caps.features"] is False

    def test_lock_lost_uses_full_keyset(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test", renew_fn=lambda: False)
        meta = json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))
        expected = {
            "graph.architecture", "graph.modules", "graph.chains", "graph.background_jobs",
            "graph.error_handling", "graph.auth_security", "graph.deployment", "graph.key_files",
            "caps.tech_stack", "caps.features", "caps.api", "caps.integrations",
            "caps.skills_agents", "caps.data_model", "caps.config",
        }
        assert set(meta["sections_available"]) == expected


class TestStaleEngineVersionCleared:

    def test_old_exception_text_is_cleared(self, _tmp_workspace, monkeypatch):
        pi = _pi_dir()
        os.makedirs(pi, exist_ok=True)
        with open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8") as f:
            json.dump({"engine_version": "[Errno 2] No such file or directory: 'codegraph'"}, f)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._probe_codegraph_version",
            lambda: ("", "[Errno 2] No such file or directory: 'codegraph'"))
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta["engine_version"] == ""
        assert "codegraph" in meta["degraded_reason"]["detail"]
