import json, os
import pytest


@pytest.fixture(autouse=True)
def _tmp_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder.WORKSPACE_DIR", str(tmp_path))
    yield tmp_path


class TestBuildProjectInfo:
    def test_codegraph_unavailable_degraded(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        from src.domains.runtime.project_info.builder import build_project_info
        from src.kernel.repo_key import workspace_repo_dir
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        assert os.path.isfile(os.path.join(pi, "project-graph.md"))
        assert os.path.isfile(os.path.join(pi, "project-capabilities.md"))
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta.get("degraded") is True
        assert "codegraph" in meta.get("note", "")

    def test_codegraph_available_generates(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree", lambda repo_key, token="", default_branch="": "/fake/work")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", lambda work, q, max_files=10: f"explore:{q}")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        from src.kernel.repo_key import workspace_repo_dir
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        caps = open(os.path.join(pi, "project-capabilities.md"), encoding="utf-8").read()
        assert "Architecture Overview" in graph
        assert "Tech Stack" in caps
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta.get("degraded") is False

    def test_analysis_worktree_failed(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree", lambda repo_key, token="", default_branch="": None)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        assert r["ok"] is False

    def test_analysis_worktree_auto_ensure_repo_base(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        calls = {"n": 0}
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)

        def _fake_ensure_repo_base(repo_key, token=""):
            calls["n"] += 1
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert calls["n"] == 1
        assert r["degraded"] is True

    def test_ensure_repo_base_when_missing_then_generates(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)

        def _fake_ensure_repo_base(repo_key, token=""):
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree",
                            lambda repo_key, token="", default_branch="": os.path.join(workspace_repo_dir(repo_key), "codebase"))
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", lambda work, q, max_files=10: f"explore:{q}")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        assert os.path.isfile(os.path.join(pi, "project-graph.md"))


class TestShouldRefresh:
    def test_missing_files_refresh(self, _tmp_workspace):
        from src.domains.runtime.project_info.builder import should_refresh
        assert should_refresh("gitcode:org/test") is True

    def test_degraded_with_codegraph_refresh(self, _tmp_workspace, monkeypatch):
        import os
        from src.kernel.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        os.makedirs(pi, exist_ok=True)
        open(os.path.join(pi, "project-graph.md"), "w", encoding="utf-8").write("g")
        open(os.path.join(pi, "project-capabilities.md"), "w", encoding="utf-8").write("c")
        json.dump({"degraded": True, "last_updated": "2026-08-01T00:00:00"}, open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8"))
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        from src.domains.runtime.project_info.builder import should_refresh
        assert should_refresh("gitcode:org/test") is True

    def test_fresh_degraded_false_no_refresh(self, _tmp_workspace, monkeypatch):
        import os
        from src.kernel.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        os.makedirs(pi, exist_ok=True)
        open(os.path.join(pi, "project-graph.md"), "w", encoding="utf-8").write("g")
        open(os.path.join(pi, "project-capabilities.md"), "w", encoding="utf-8").write("c")
        import datetime
        recent = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()
        json.dump({"degraded": False, "last_updated": recent}, open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8"))
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        from src.domains.runtime.project_info.builder import should_refresh
        assert should_refresh("gitcode:org/test") is False


class TestEnsureRepoBaseAlwaysRefresh:

    def test_ensure_repo_base_called_even_when_exists(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        calls = {"n": 0}
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)

        base = os.path.join(workspace_repo_dir("gitcode:org/test"), "codebase")
        os.makedirs(base, exist_ok=True)

        def _fake_ensure_repo_base(repo_key, token=""):
            calls["n"] += 1
            calls["token"] = token
            return base

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        assert calls["n"] == 1

    def test_ensure_repo_base_passes_token(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        calls = {"token": ""}
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)

        base = os.path.join(workspace_repo_dir("gitcode:org/test"), "codebase")
        os.makedirs(base, exist_ok=True)

        def _fake_ensure_repo_base(repo_key, token=""):
            calls["token"] = token
            return base

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test", token="my-bot-token")
        assert calls["token"] == "my-bot-token"


class TestWorktreeFetchWithToken:

    def test_worktree_fetch_uses_run_git_with_token(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        fetch_calls = []

        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)

        def _fake_ensure_repo_base(repo_key, token=""):
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        def _fake_run_git(args, token="", timeout=900, repo_key=""):
            fetch_calls.append({"args": args, "token": token})
            import subprocess
            r = subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")
            return r

        def _fake_run(cmd, cwd=None, timeout=300):
            return 1, "", "not a git repo"

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        monkeypatch.setattr("src.domains.runtime.engine.repogit._run_git", _fake_run_git)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._run", _fake_run)
        from src.domains.runtime.project_info.builder import _ensure_analysis_worktree
        _ensure_analysis_worktree("gitcode:org/test", token="test-token")
        assert len(fetch_calls) == 0

    def test_worktree_fetch_logs_failure(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        import subprocess

        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)

        def _fake_ensure_repo_base(repo_key, token=""):
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        def _fake_run_git(args, token="", timeout=900, repo_key=""):
            return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="403 Forbidden")

        def _fake_run(cmd, cwd=None, timeout=300):
            if "worktree" in str(cmd):
                return 0, "", ""
            if "codegraph" in str(cmd):
                return 0, "", ""
            return 0, "", ""

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        monkeypatch.setattr("src.domains.runtime.engine.repogit._run_git", _fake_run_git)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._run", _fake_run)
        from src.domains.runtime.project_info.builder import _ensure_analysis_worktree
        result = _ensure_analysis_worktree("gitcode:org/test", token="test-token")
        assert result is not None


class TestBuildProjectInfoTokenPassing:

    def test_explicit_token_used_over_fallback(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree",
                            lambda repo_key, token="", default_branch="": "/fake/work")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", lambda work, q, max_files=10: "explore")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: "files")

        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test", token="explicit-token")
        assert r["degraded"] is False

    def test_empty_token_falls_back_to_repo(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree",
                            lambda repo_key, token="", default_branch="": "/fake/work")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", lambda work, q, max_files=10: "explore")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: "files")
        from src.domains.mgmt.user import db as user_db
        monkeypatch.setattr(user_db, "get_gitcode_token", lambda repo_key="", user_id=0: "fallback-token")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test", token="")
        assert r["degraded"] is False


class TestCapHelper:
    def test_empty_returns_na(self):
        from src.domains.runtime.project_info.builder import _cap
        assert _cap("", 100) == "N/A（无对应内容）"
        assert _cap(None, 100) == "N/A（无对应内容）"
        assert _cap("   ", 100) == "N/A（无对应内容）"

    def test_within_limit_returns_original(self):
        from src.domains.runtime.project_info.builder import _cap
        assert _cap("abc", 10) == "abc"

    def test_over_limit_truncates_with_marker(self):
        from src.domains.runtime.project_info.builder import _cap
        out = _cap("a" * 50, 10)
        assert out.startswith("a" * 10)
        assert "已截断" in out
        assert "grape knowledge" in out


class TestContentEnrich:

    def _mock_all(self, monkeypatch, work="/fake/work"):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree", lambda repo_key, token="", default_branch="": work)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", lambda work, q, max_files=10: f"explore[{q}]")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: "file-tree")

    def test_capabilities_four_sections_filled(self, _tmp_workspace, monkeypatch):
        self._mock_all(monkeypatch)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files_section",
                            lambda work, directory, max_depth=3: f"tree[{directory}]")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_branches",
                            lambda repo_key, owner, rname, token="": (["main", "release/1.0"], "main"))
        from src.domains.runtime.project_info.builder import build_project_info
        from src.kernel.repo_key import workspace_repo_dir
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        caps = open(os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info", "project-capabilities.md"), encoding="utf-8").read()
        for section, marker in (("External Integrations", "integrations"),
                                ("Data Model", "data model"),
                                ("Configuration", "configuration"),
                                ("Skills & Agents", "tree[skills/]")):
            assert section in caps
            assert marker in caps, f"{section} 应为实数据而非 N/A"
        assert "N/A" not in caps

    def test_graph_new_sections_and_real_branches(self, _tmp_workspace, monkeypatch):
        self._mock_all(monkeypatch)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files_section", lambda work, directory, max_depth=3: "")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_branches",
                            lambda repo_key, owner, rname, token="": (["main", "dev", "release/1.0"], "main"))
        from src.domains.runtime.project_info.builder import build_project_info
        from src.kernel.repo_key import workspace_repo_dir
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        for sec in ("Background Work & Scheduling", "Error Handling & Observability",
                    "Auth & Security", "Deployment & CI-CD"):
            assert sec in graph
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta["branches_analyzed"] == ["main", "dev", "release/1.0"]
        assert meta.get("default_branch") == "main"
        assert meta.get("graph_version") == 2
        assert "build_ms" in meta
        assert "sections_char_counts" in meta

    def test_branches_fallback_when_api_empty(self, _tmp_workspace, monkeypatch):
        self._mock_all(monkeypatch)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files_section", lambda work, directory, max_depth=3: "")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_branches",
                            lambda repo_key, owner, rname, token="": (None, ""))
        monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_latest_commit",
                            lambda repo_key, owner, rname, token="": None)
        from src.domains.runtime.project_info.builder import build_project_info
        from src.kernel.repo_key import workspace_repo_dir
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        meta = json.load(open(os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info", ".metadata.json"), encoding="utf-8"))
        assert meta["branches_analyzed"] == ["main", "master"]


class TestDefaultBranchDrivesWorktree:

    def test_default_branch_passed_to_worktree(self, _tmp_workspace, monkeypatch):
        passed = {}
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._ensure_analysis_worktree",
                            lambda repo_key, token="", default_branch="": (passed.update(default_branch=default_branch), "/fake/work")[1])
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_explore", lambda work, q, max_files=10: f"explore:{q}")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files", lambda work: "file-tree")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files_section", lambda work, directory, max_depth=3: "")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_branches",
                            lambda repo_key, owner, rname, token="": (["main", "develop"], "develop"))
        from src.domains.runtime.project_info.builder import build_project_info
        from src.kernel.repo_key import workspace_repo_dir
        r = build_project_info("gitcode:org/test", token="t")
        assert r["degraded"] is False
        assert passed.get("default_branch") == "develop"
        meta = json.load(open(os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info", ".metadata.json"), encoding="utf-8"))
        assert meta["branches_analyzed"] == ["main", "develop"]
        assert meta.get("default_branch") == "develop"

    def test_worktree_reset_on_tip_change(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        work = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info", "codegraph-repo")
        os.makedirs(work, exist_ok=True)
        open(os.path.join(work, ".git"), "w").write("gitdir: x")
        os.makedirs(os.path.join(work, ".codegraph"), exist_ok=True)
        cmds = []
        git_cmds = []

        def _fake_ensure_repo_base(repo_key, token=""):
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        def _fake_run(cmd, cwd=None, timeout=300):
            cmds.append(cmd)
            joined = " ".join(cmd)
            if "rev-parse" in joined:
                if "refs/remotes/" in joined:
                    return 0, "newsha\n", ""
                return 0, "oldsha\n", ""
            return 0, "", ""

        def _fake_run_git(args, token="", timeout=900, repo_key=""):
            git_cmds.append(args)
            import subprocess
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        monkeypatch.setattr("src.domains.runtime.engine.repogit._run_git", _fake_run_git)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._run", _fake_run)
        from src.domains.runtime.project_info.builder import _ensure_analysis_worktree
        result = _ensure_analysis_worktree("gitcode:org/test", token="t", default_branch="main")
        assert result == work
        fetch = " ".join(" ".join(c) for c in git_cmds)
        joined = " ".join(" ".join(c) for c in cmds)
        assert "fetch" in fetch and "origin" in fetch and "main" in fetch
        assert "reset --hard" in joined
        assert "codegraph sync" in joined

    def test_worktree_no_reset_when_unchanged(self, _tmp_workspace, monkeypatch):
        from src.kernel.repo_key import workspace_repo_dir
        work = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info", "codegraph-repo")
        os.makedirs(work, exist_ok=True)
        open(os.path.join(work, ".git"), "w").write("gitdir: x")
        os.makedirs(os.path.join(work, ".codegraph"), exist_ok=True)
        cmds = []

        def _fake_ensure_repo_base(repo_key, token=""):
            base = os.path.join(workspace_repo_dir(repo_key), "codebase")
            os.makedirs(base, exist_ok=True)
            return base

        def _fake_run(cmd, cwd=None, timeout=300):
            cmds.append(cmd)
            joined = " ".join(cmd)
            if "rev-parse" in joined:
                return 0, "same\n", ""
            return 0, "", ""

        def _fake_run_git(args, token="", timeout=900, repo_key=""):
            import subprocess
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_repo_base", _fake_ensure_repo_base)
        monkeypatch.setattr("src.domains.runtime.engine.repogit._run_git", _fake_run_git)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._run", _fake_run)
        from src.domains.runtime.project_info.builder import _ensure_analysis_worktree
        result = _ensure_analysis_worktree("gitcode:org/test", token="t", default_branch="main")
        assert result == work
        joined = " ".join(" ".join(c) for c in cmds)
        assert "reset --hard" not in joined
        assert "codegraph sync" in joined



class TestDegradedModuleCandidates:

    @pytest.fixture(autouse=True)
    def _reset_warned(self):
        import src.domains.runtime.project_info.builder as b
        old = b._codegraph_warned
        b._codegraph_warned = False
        yield
        b._codegraph_warned = old

    def _degraded_build(self, monkeypatch, caplog=None):
        import logging
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_codegraph_available", lambda: False)
        if caplog is not None:
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                r = b.build_project_info("gitcode:org/test")
        else:
            r = b.build_project_info("gitcode:org/test")
        return r

    def test_degraded_with_git_tree_candidates(self, _tmp_workspace, monkeypatch):
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_git_tree_paths",
                            lambda repo_key: ["src", "scripts", "README.md",
                                              "src/config.py", "src/api", "src/worker_package.py"])
        r = self._degraded_build(monkeypatch)
        assert r["degraded"] is True
        from src.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        assert "module candidate" in graph
        assert "src/" in graph
        assert "src/config.py" in graph
        assert "inferred" in graph
        assert "（降级：来自 git tree 的路径候选" in graph
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta["degraded"] is True
        assert "git tree" in meta["note"]

    def test_degraded_api_fallback(self, _tmp_workspace, monkeypatch):
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_git_tree_paths", lambda repo_key: [])
        monkeypatch.setattr(b, "_api_tree_paths",
                            lambda repo_key, owner, rname, token="": ["src", "src/api/main.py", "README.md"])
        r = self._degraded_build(monkeypatch)
        assert r["degraded"] is True
        from src.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        assert "GitCode API" in graph
        assert "module candidate" in graph
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert "GitCode API" in meta["note"]

    def test_degraded_api_fallback_logs_warning(self, _tmp_workspace, monkeypatch, caplog):
        import logging
        import src.domains.runtime.project_info.builder as b
        caplog.set_level(logging.WARNING, logger="devops-bot")
        monkeypatch.setattr(b, "_git_tree_paths", lambda repo_key: [])

        class _BoomRepo:
            def __init__(self, repo_key):
                raise RuntimeError("boom")

        monkeypatch.setattr("src.repo.Repo", _BoomRepo)
        r = self._degraded_build(monkeypatch)
        assert r["degraded"] is True
        assert any("api tree paths failed" in r.getMessage() for r in caplog.records)

    def test_degraded_no_source_falls_back(self, _tmp_workspace, monkeypatch):
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_git_tree_paths", lambda repo_key: [])
        monkeypatch.setattr(b, "_api_tree_paths",
                            lambda repo_key, owner, rname, token="": [])
        r = self._degraded_build(monkeypatch)
        assert r["degraded"] is True
        from src.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        assert "codegraph 不可用，降级生成" in graph
        meta = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert "codegraph" in meta["note"]
        assert "module candidates from" not in meta["note"]

    def test_degraded_then_codegraph_available_full_restore(self, _tmp_workspace, monkeypatch):
        import src.domains.runtime.project_info.builder as b
        from src.repo_key import workspace_repo_dir
        monkeypatch.setattr(b, "_git_tree_paths", lambda repo_key: [])
        monkeypatch.setattr(b, "_api_tree_paths", lambda repo_key, owner, rname, token="": [])
        r1 = self._degraded_build(monkeypatch)
        assert r1["degraded"] is True
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        meta1 = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta1["degraded"] is True
        monkeypatch.setattr(b, "_codegraph_available", lambda: True)
        monkeypatch.setattr(b, "_ensure_analysis_worktree",
                            lambda repo_key, token="", default_branch="": "/fake/work")
        monkeypatch.setattr(b, "_codegraph_explore", lambda work, q, max_files=10: f"explore:{q}")
        monkeypatch.setattr(b, "_codegraph_files", lambda work: "file-tree")
        assert b.should_refresh("gitcode:org/test") is True
        r2 = b.build_project_info("gitcode:org/test")
        assert r2["degraded"] is False
        assert r2["reason"] == "codegraph"
        meta2 = json.load(open(os.path.join(pi, ".metadata.json"), encoding="utf-8"))
        assert meta2["degraded"] is False
        assert meta2["note"] == ""
        graph = open(os.path.join(pi, "project-graph.md"), encoding="utf-8").read()
        assert "explore:main entry point application startup" in graph
        assert "module candidate" not in graph
        assert "file-tree" in graph

    def test_degraded_tree_max_entries_invalid_env_fallback(self, _tmp_workspace, monkeypatch, caplog):
        import logging
        import src.domains.runtime.project_info.builder as b
        caplog.set_level(logging.WARNING, logger="devops-bot")
        monkeypatch.setenv("PROJECT_INFO_DEGRADED_TREE_ENTRIES", "not-a-number")
        assert b._degraded_tree_max_entries() == 200
        assert any("invalid PROJECT_INFO_DEGRADED_TREE_ENTRIES" in r.getMessage()
                   for r in caplog.records)
        monkeypatch.setenv("PROJECT_INFO_DEGRADED_TREE_ENTRIES", "5")
        assert b._degraded_tree_max_entries() == 5

    def test_warn_codegraph_missing_once(self, _tmp_workspace, monkeypatch, caplog):
        import logging
        import src.domains.runtime.project_info.builder as b
        caplog.set_level(logging.WARNING, logger="devops-bot")
        b._codegraph_warned = False
        monkeypatch.setattr(b, "_codegraph_available", lambda: False)
        monkeypatch.setattr(b, "_degraded_candidates_md", lambda repo_key, token="": ("", "", "", ""))
        b.build_project_info("gitcode:org/a")
        full = [r for r in caplog.records if "codegraph NOT INSTALLED" in r.getMessage()]
        assert len(full) == 1
        assert "Recovery" in full[0].getMessage()
        caplog.clear()
        b.build_project_info("gitcode:org/b")
        full = [r for r in caplog.records if "codegraph NOT INSTALLED" in r.getMessage()]
        assert len(full) == 0
        short = [r for r in caplog.records if "codegraph unavailable" in r.getMessage()]
        assert len(short) == 1


class TestEngineErrorMeta:
    """Issue #7671：引擎不可用的结构化错误码、engine_version 净化与无索引降级语义。"""

    def _patch_build(self, monkeypatch, *, available, probe, explore="", files="src/app.py\n"):
        import src.domains.runtime.project_info.builder as b
        monkeypatch.setattr(b, "_codegraph_available", lambda: available)
        monkeypatch.setattr(b, "_probe_codegraph_version", lambda: probe)
        monkeypatch.setattr(b, "_fetch_latest_commit",
                            lambda repo_key, owner, rname, token="": "abc123")
        monkeypatch.setattr(b, "_fetch_branches",
                            lambda repo_key, owner, rname, token="": (["main"], "main"))
        monkeypatch.setattr(b, "_ensure_analysis_worktree",
                            lambda repo_key, token="", default_branch="": "/fake/work")
        monkeypatch.setattr(b, "_codegraph_explore",
                            lambda work, q, max_files=10: explore)
        monkeypatch.setattr(b, "_codegraph_files", lambda work: files)
        return b

    def _seed_meta(self, b, meta):
        pi = b._pi_dir("gitcode:org/test")
        os.makedirs(pi, exist_ok=True)
        with open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)

    def _read_meta(self, b):
        path = os.path.join(b._pi_dir("gitcode:org/test"), ".metadata.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def test_engine_missing_returns_structured_reason(self, _tmp_workspace, monkeypatch):
        b = self._patch_build(
            monkeypatch, available=False,
            probe=("", "[Errno 2] No such file or directory: 'codegraph'"))
        self._seed_meta(b, {"engine_version": "[Errno 2] No such file or directory: 'codegraph'"})
        r = b.build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        meta = self._read_meta(b)
        assert meta["degraded"] is True
        assert meta["engine_version"] == ""
        assert meta["engine_error_code"] == "engine_missing"
        assert "codegraph" in meta["engine_error_hint"]
        assert "Errno 2" not in json.dumps(meta, ensure_ascii=False)

    def test_engine_available_without_index_marks_index_missing(self, _tmp_workspace, monkeypatch):
        b = self._patch_build(monkeypatch, available=True, probe=("1.2.3", ""),
                              explore="", files="")
        r = b.build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        meta = self._read_meta(b)
        assert meta["degraded"] is True
        assert meta["engine_version"] == "1.2.3"
        assert meta["engine_error_code"] == "engine_index_missing"
        assert "codegraph init" in meta["engine_error_hint"]

    def test_engine_available_indexed_overwrites_polluted_version(self, _tmp_workspace, monkeypatch):
        b = self._patch_build(monkeypatch, available=True, probe=("1.2.3", ""),
                              explore="real code content", files="src/app.py\n")
        self._seed_meta(b, {"engine_version": "[Errno 2] No such file or directory: 'codegraph'"})
        r = b.build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        meta = self._read_meta(b)
        assert meta["degraded"] is False
        assert meta["engine_version"] == "1.2.3"
        assert meta["engine_error_code"] == ""
        assert meta["engine_error_hint"] == ""

    def test_engine_probe_failed_returns_probe_error(self, _tmp_workspace, monkeypatch):
        b = self._patch_build(monkeypatch, available=True, probe=("", "timeout after 30s"),
                              explore="", files="")
        b.build_project_info("gitcode:org/test")
        meta = self._read_meta(b)
        assert meta["engine_version"] == ""
        assert meta["engine_error_code"] == "engine_probe_failed"
        assert meta["engine_error_hint"] != ""

    def test_unindexed_markers_cover_new_cli_copy(self):
        import src.domains.runtime.project_info.builder as b
        assert b._codegraph_unindexed(["No symbols indexed yet. Run `codegraph init`."]) is True
        assert b._codegraph_unindexed(["Index not found for this repository"]) is True
        assert b._codegraph_unindexed(["src/\n  api/\n  runtime/"]) is False

    def test_normalize_legacy_polluted_meta(self):
        import src.domains.runtime.project_info.builder as b
        m = b.normalize_project_info_meta({
            "degraded": True,
            "degraded_reason": {"code": "codegraph_unavailable",
                                "detail": "codegraph executable not found on PATH", "stage": "index"},
            "engine_version": "[Errno 2] No such file or directory: 'codegraph'",
        })
        assert m["engine_version"] == ""
        assert m["engine_error_code"] == "engine_missing"
        assert m["engine_error_hint"]
        m2 = b.normalize_project_info_meta({
            "degraded": True,
            "degraded_reason": {"code": "codegraph_unavailable", "detail": "", "stage": "index"},
            "engine_version": "1.2.3",
        })
        assert m2["engine_version"] == "1.2.3"
        assert m2["engine_error_code"] == "engine_index_missing"
        m3 = b.normalize_project_info_meta({
            "degraded": True,
            "degraded_reason": {"code": "codegraph_unavailable", "detail": "timeout after 30s", "stage": "index"},
            "engine_version": "",
        })
        assert m3["engine_error_code"] == "engine_probe_failed"
        m4 = b.normalize_project_info_meta({
            "degraded": True,
            "degraded_reason": {"code": "codegraph_unavailable", "detail": "", "stage": "index"},
            "engine_version": "0.9.0",
            "note": "[Errno 2] No such file or directory: 'codegraph'",
        })
        assert "Errno 2" not in m4["note"]
        assert m4["note"]

    def test_normalize_legacy_degraded_false_unindexed_baseline(self):
        import src.domains.runtime.project_info.builder as b
        files = {
            "project-graph.md": (
                "# Project Graph\n\n## Architecture Overview\n"
                "No symbols indexed yet. Run `codegraph init`.\n"
            ),
        }
        m = b.normalize_project_info_meta(
            {"degraded": False, "engine_version": "1.2.3", "note": ""}, files)
        assert m["degraded"] is True
        assert m["degraded_reason"]["code"] == "codegraph_index_missing"
        assert m["engine_error_code"] == "engine_index_missing"
        assert m["engine_error_hint"]
        assert m["fallback"]
