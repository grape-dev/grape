"""Issue #1547：codegraph 未建索引时 project-info 应标记 degraded。

覆盖：未索引判定（占位文案 + files 空串双信号）、正常内容防误判、单段缺失不触发、
既有降级分支（二进制缺失 / worktree 失败 / 锁丢失）行为不变。
Issue #3439：meta.degraded_reasons/degraded_reason_text 归一化透出（degraded_reason
保留 Issue #2140 机器码）、渲染区分「本节未生成：<原因>」与「N/A（无对应内容）」、meta 字段透传。
"""
import json
import os

import pytest


@pytest.fixture(autouse=True)
def _tmp_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder.WORKSPACE_DIR", str(tmp_path))
    # 隔离网络探测：默认按非空仓、有提交处理，需要其它分支语义的用例自行覆盖。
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

    def test_single_empty_section_not_degraded(self, _tmp_workspace, monkeypatch):
        def _explore(work, q, max_files=10):
            return "" if q == ARCH_QUERY else "real content"

        _patch_codegraph(monkeypatch, _explore, lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        assert r["reason"] == "codegraph"

    def test_empty_files_marks_degraded(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is True
        assert r["reason"] == "codegraph index missing"

    def test_helper_empty_list_and_mixed_case_marker(self):
        from src.domains.runtime.project_info.builder import _codegraph_unindexed
        assert _codegraph_unindexed([]) is False
        assert _codegraph_unindexed(["NO FILES Indexed，无法分析"]) is True
        assert _codegraph_unindexed(["Run CodeGraph Index first"]) is True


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


class TestDegradedReasonsMeta:
    """Issue #3439：各失败分支归一化 reason 写入 meta.degraded_reasons/degraded_reason_text。

    degraded_reason 保持 Issue #2140 机器码语义；degraded_reasons 与它同表。
    """

    def _meta(self):
        return json.load(open(os.path.join(_pi_dir(), ".metadata.json"), encoding="utf-8"))

    def test_codegraph_unavailable_reason(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = self._meta()
        reasons = meta.get("degraded_reasons") or []
        assert reasons and reasons[0]["code"] == "codegraph_unavailable"
        assert reasons[0].get("stage") and reasons[0].get("message")
        # Issue #2140 机器码保留，人类可读说明落 degraded_reason_text
        assert meta.get("degraded_reason") == "codegraph_unavailable"
        assert "codegraph" in (meta.get("degraded_reason_text") or "")
        # 兼容：degraded 布尔与 note 保留
        assert meta.get("degraded") is True
        assert "codegraph unavailable" in meta.get("note", "")

    def test_worktree_failed_reason(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: True)
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._ensure_analysis_worktree",
            lambda repo_key, token="", default_branch="": None,
        )
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = self._meta()
        reasons = meta.get("degraded_reasons") or []
        assert reasons and reasons[0]["code"] == "worktree_prepare_failed"
        assert reasons[0]["stage"] == "analysis_worktree"
        assert meta.get("degraded_reason") == "worktree_prepare_failed"
        assert meta.get("degraded_reason_text")

    def test_lock_lost_reason(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test", renew_fn=lambda: False)
        meta = self._meta()
        reasons = meta.get("degraded_reasons") or []
        assert reasons and reasons[0]["code"] == "unknown"
        assert reasons[0]["stage"] == "build_lock"
        assert meta.get("degraded_reason") == "unknown"
        assert "锁" in meta.get("degraded_reason_text", "")

    def test_index_missing_reason(self, _tmp_workspace, monkeypatch):
        placeholder = "No files indexed. Run codegraph index first"
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: placeholder, lambda work: placeholder)
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = self._meta()
        reasons = meta.get("degraded_reasons") or []
        assert reasons and reasons[0]["code"] == "codegraph_unavailable"
        assert reasons[0]["stage"] == "codegraph_index"
        assert meta.get("degraded_reason") == "codegraph_unavailable"
        assert "索引" in meta.get("degraded_reason_text", "")

    def test_branches_probe_failure_recorded_not_degraded(self, _tmp_workspace, monkeypatch):
        """分支探测失败（None）→ 回落 main/master，披露 branches_analyzed_empty 但不置 degraded。"""
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._fetch_branches",
                            lambda repo_key, owner, rname, token="": (None, ""))
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        meta = self._meta()
        codes = [x["code"] for x in (meta.get("degraded_reasons") or [])]
        assert "branches_analyzed_empty" in codes
        assert meta.get("degraded_reason") == ""
        assert meta.get("degraded") is False

    def test_success_clears_reasons(self, _tmp_workspace, monkeypatch):
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "real content", lambda work: "file-tree")
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        meta = self._meta()
        assert meta.get("degraded_reasons") == []
        assert meta.get("degraded_reason") == ""
        assert meta.get("degraded_reason_text") == ""

    def test_reason_entry_normalization(self):
        """归一化 helper：已知枚举原样产出，未知 code 回落 unknown 并保留原始 code。"""
        from src.domains.runtime.project_info.builder import _degraded_reason_entry
        e = _degraded_reason_entry("worktree_prepare_failed", "analysis_worktree", "副本失败")
        assert e == {"code": "worktree_prepare_failed", "stage": "analysis_worktree", "message": "副本失败"}
        unknown = _degraded_reason_entry("whatever", "", "自定义说明")
        assert unknown["code"] == "unknown"
        assert "whatever" in unknown["message"]

    def test_docs_only_clears_stale_reasons(self, _tmp_workspace, monkeypatch):
        """docs 基线成功产出时清空旧降级原因（防 degraded=false 但 reasons 残留）。"""
        pi = _pi_dir()
        os.makedirs(pi, exist_ok=True)
        json.dump(
            {"degraded": True, "degraded_reason": "codegraph_unavailable",
             "degraded_reason_text": "旧原因",
             "degraded_reasons": [{"code": "codegraph_unavailable", "stage": "codegraph",
                                   "message": "旧原因"}]},
            open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8"),
        )
        _patch_codegraph(monkeypatch, lambda work, q, max_files=10: "", lambda work: "")
        monkeypatch.setattr(
            "src.domains.runtime.project_info.builder._scan_markdown",
            lambda work, parse=True: {"docs": [{"path": "README.md", "title": "readme",
                                               "headings": [], "links": []}],
                                      "doc_count": 1, "code_count": 0},
        )
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        meta = self._meta()
        assert meta.get("degraded") is False
        assert meta.get("degraded_reason") == ""
        assert meta.get("degraded_reason_text") == ""
        assert meta.get("degraded_reasons") == []


class TestDegradedRendering:
    """Issue #3439：渲染区分「本节未生成：<原因>」与「N/A（无对应内容）」。"""

    def test_degraded_empty_section_shows_reason(self, _tmp_workspace, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._git_tree_paths", lambda repo_key: [])
        monkeypatch.setattr("src.domains.runtime.project_info.builder._api_tree_paths",
                            lambda repo_key, owner, rname, token="": [])
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        graph = open(os.path.join(_pi_dir(), "project-graph.md"), encoding="utf-8").read()
        caps = open(os.path.join(_pi_dir(), "project-capabilities.md"), encoding="utf-8").read()
        # degraded 空节 → 本节未生成：<原因>（不再伪装 N/A）
        assert "本节未生成：" in graph
        assert "codegraph" in graph
        assert "本节未生成：" in caps
        # 不再出现裸 N/A 伪装降级空节
        assert "\nN/A\n" not in graph
        assert "\nN/A\n" not in caps

    def test_degraded_keeps_real_candidates(self, _tmp_workspace, monkeypatch):
        """degraded 但 Key Files/Architecture 有 git tree 候选 → 候选保留，空节标注原因。"""
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_available", lambda: False)
        monkeypatch.setattr("src.domains.runtime.project_info.builder._git_tree_paths",
                            lambda repo_key: ["src", "src/api", "README.md", "src/config.py"])
        from src.domains.runtime.project_info.builder import build_project_info
        build_project_info("gitcode:org/test")
        graph = open(os.path.join(_pi_dir(), "project-graph.md"), encoding="utf-8").read()
        assert "src/config.py" in graph          # 候选保留
        assert "本节未生成：" in graph             # 空节（如 Core Call Chains）标注原因

    def test_non_degraded_empty_section_shows_na(self, _tmp_workspace, monkeypatch):
        """非降级单节真空 → N/A（无对应内容），与降级区分。"""
        def _explore(work, q, max_files=10):
            return "" if q == ARCH_QUERY else "real content"

        _patch_codegraph(monkeypatch, _explore, lambda work: "file-tree")
        monkeypatch.setattr("src.domains.runtime.project_info.builder._codegraph_files_section",
                            lambda work, directory, max_depth=3: "")
        from src.domains.runtime.project_info.builder import build_project_info
        r = build_project_info("gitcode:org/test")
        assert r["degraded"] is False
        graph = open(os.path.join(_pi_dir(), "project-graph.md"), encoding="utf-8").read()
        assert "N/A（无对应内容）" in graph
        assert "本节未生成：" not in graph

    def test_cap_helper_distinguishes(self):
        from src.domains.runtime.project_info.builder import _cap
        assert _cap("", 100) == "N/A（无对应内容）"
        assert _cap(None, 100) == "N/A（无对应内容）"
        assert _cap("   ", 100) == "N/A（无对应内容）"
        assert _cap("", 100, missing_reason="codegraph 不可用") == "本节未生成：codegraph 不可用"
        assert _cap("abc", 100) == "abc"


class TestReasonPassthrough:
    """Issue #3439：load_project_info / repos project info 原样透传新增 meta 字段。"""

    def test_load_project_info_keeps_reason_fields(self, _tmp_workspace):
        from src.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        os.makedirs(pi, exist_ok=True)
        meta = {
            "degraded": True,
            "note": "codegraph unavailable, generated from README + GitCode API",
            "engine_version": "[Errno 2] No such file or directory: 'codegraph'",
            "degraded_reasons": [{"code": "codegraph_unavailable", "stage": "codegraph",
                                  "message": "codegraph 不可用，降级生成"}],
            "degraded_reason": "codegraph_unavailable",
            "degraded_reason_text": "codegraph 不可用，降级生成",
        }
        json.dump(meta, open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8"))
        open(os.path.join(pi, "project-graph.md"), "w", encoding="utf-8").write("g")
        open(os.path.join(pi, "project-capabilities.md"), "w", encoding="utf-8").write("c")
        from src.domains.runtime.public import load_project_info
        files, loaded = load_project_info("gitcode:org/test")
        assert loaded.get("degraded_reasons") == meta["degraded_reasons"]
        assert loaded.get("degraded_reason") == meta["degraded_reason"]
        assert loaded.get("degraded_reason_text") == meta["degraded_reason_text"]
        assert loaded.get("degraded") is True
        assert "degraded_reason" in files.get(".metadata.json", "")

    def test_prompt_section_shows_reason_code_and_text(self, _tmp_workspace):
        """prompt 降级提示消费机器码 + 人类可读说明，缺失时回退 degraded_reasons[].code。"""
        from src.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
        os.makedirs(pi, exist_ok=True)
        meta = {
            "degraded": True,
            "degraded_reason": "analysis_error",
            "degraded_reason_text": "分析过程异常：boom",
            "degraded_reasons": [{"code": "analysis_error", "stage": "analysis",
                                  "message": "分析过程异常：boom"}],
        }
        json.dump(meta, open(os.path.join(pi, ".metadata.json"), "w", encoding="utf-8"))
        open(os.path.join(pi, "project-graph.md"), "w", encoding="utf-8").write("g")
        open(os.path.join(pi, "project-capabilities.md"), "w", encoding="utf-8").write("c")
        from src.kernel import prompt_builder
        sec = prompt_builder._build_project_info_section("gitcode:org/test", agent_type="issue")
        assert "analysis_error" in sec
        assert "分析过程异常：boom" in sec
        assert "该基线为降级生成" in sec