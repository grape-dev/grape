"""Issue #5325：local-* 本机工作区基线哨兵不得参与 SHA 校验 / 不得落库。

验收：
1. `_resolve_base_branch` 识别 `local-*` 为哨兵，按非基线回落真实基线；
2. `_validate_issue_baseline` 收到 `expected=local-*` 时不做 fetch/rev-list/SHA 比对，
   不抛 WorkspaceBaselineError，并留 `workspace.baseline_sentinel` 事件；
3. 工作区归属标记 / 场景 work_branch 读取侧 / 承接分支校验均把哨兵归一，不再落脏值。
"""
import logging
import types

from src.api import session_store
from src.domains.runtime.engine import repogit


def _git_result(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class TestResolveBaseBranch:
    def test_local_sentinel_falls_back_to_real_baseline(self, monkeypatch, tmp_path):
        seen = []

        def _fake_default(base, token="", repo_key="", env_work_branch=""):
            seen.append(env_work_branch)
            return "weekly-mys"

        def _must_not_run_git(*a, **k):
            raise AssertionError("哨兵分支不得进入 show-ref 候选校验")

        monkeypatch.setattr(repogit, "_default_base_branch", _fake_default)
        monkeypatch.setattr(repogit, "_run_git", _must_not_run_git)

        resolved, requested, reason = repogit._resolve_base_branch(
            str(tmp_path), env_work_branch="local-liufei")
        assert resolved == "weekly-mys", "必须回落真实基线，不能把 local-* 当基线"
        assert requested == "local-liufei", "requested 保留原值用于溯源"
        assert reason == "local_sentinel"
        assert seen == [""], "不得把哨兵继续传给默认分支候选校验"

    def test_local_prefix_detection_is_not_remote_dependent(self):
        assert repogit.is_local_baseline_sentinel("local-liufei")
        assert repogit.is_local_baseline_sentinel("origin/local-liufei")
        assert repogit.is_local_baseline_sentinel("refs/remotes/origin/local-x")
        assert not repogit.is_local_baseline_sentinel("weekly-mys")
        assert not repogit.is_local_baseline_sentinel("")

    def test_default_base_branch_ignores_sentinel_candidate(self, monkeypatch, tmp_path):
        calls = []

        monkeypatch.setattr(
            repogit, "_repo_default_branch_candidates",
            lambda *a, **k: (["weekly-mys"], {"weekly-mys": "test"}))
        monkeypatch.setattr(repogit, "repo_base_has_refs", lambda *a, **k: True)

        def _fake_run_git(args, token="", **kw):
            calls.append(args)
            if "show-ref" in args:
                return _git_result(0 if args[-1].endswith("origin/weekly-mys") else 1)
            return _git_result(1)

        monkeypatch.setattr(repogit, "_run_git", _fake_run_git)
        resolved = repogit._default_base_branch(
            str(tmp_path), env_work_branch="local-liufei")
        assert resolved == "weekly-mys"
        assert not any("local-liufei" in str(a) for a in calls), \
            "哨兵不得在默认分支候选里被 show-ref 命中"


class TestValidateIssueBaseline:
    def test_sentinel_skips_all_git_sha_compare(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        calls = []

        def _fake_run_git(args, token="", **kw):
            calls.append(args)
            return _git_result(1, "", "should not run")

        monkeypatch.setattr(repogit, "_run_git", _fake_run_git)
        repogit._write_workspace_marker(
            str(tmp_path), "5325", "coding", baseline="weekly-mys")

        # strict=on 也必须通过：哨兵天然不等于 head，不能判 mismatch
        repogit._validate_issue_baseline(
            str(tmp_path), "5325", "coding", "local-liufei",
            requested="local-liufei", repo_key="gitcode:o/r", strict_override=True)

        assert calls == [], "命中哨兵不得执行 fetch/rev-list/SHA 比对"
        assert any("workspace.baseline_sentinel" in r.getMessage()
                   for r in caplog.records), "必须留 workspace.baseline_sentinel 事件"

    def test_sentinel_ownership_and_device_are_observed(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.WARNING)
        monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: _git_result(1))
        monkeypatch.setattr(repogit, "_current_device_id", lambda: "device-b")
        repogit._write_workspace_marker(
            str(tmp_path), "5325", "coding", baseline="weekly-mys")
        marker = repogit._read_workspace_marker(str(tmp_path))
        marker["device"] = "device-a"
        import json
        with open(repogit._marker_path(str(tmp_path)), "w", encoding="utf-8") as f:
            json.dump(marker, f)

        repogit._validate_issue_baseline(
            str(tmp_path), "5325", "coding", "local-x", strict_override=True)

        msgs = [r.getMessage() for r in caplog.records]
        assert any("device_ok=False" in m for m in msgs), "设备不一致须留痕"
        assert any("workspace.baseline_sentinel" in m for m in msgs)


class TestNoSentinelLeaks:
    def test_marker_device_refreshes_on_rewrite(self, monkeypatch, tmp_path):
        monkeypatch.setattr(repogit, "_current_device_id", lambda: "device-a")
        repogit._write_workspace_marker(
            str(tmp_path), "5325", "coding", baseline="weekly-mys")
        monkeypatch.setattr(repogit, "_current_device_id", lambda: "device-b")
        repogit._write_workspace_marker(
            str(tmp_path), "5325", "coding", baseline="weekly-mys")
        assert repogit._read_workspace_marker(str(tmp_path))["device"] == "device-b", \
            "设备迁移后 marker 须刷新为当前设备，不得长期残留旧值"

    def test_marker_never_stores_local_sentinel(self, tmp_path):
        repogit._write_workspace_marker(
            str(tmp_path), "5325", "coding", baseline="local-liufei")
        assert repogit._read_workspace_marker(str(tmp_path))["baseline"] == ""

    def test_resolve_work_branch_normalizes_sentinel(self, monkeypatch):
        monkeypatch.setattr(
            repogit, "list_repo_branches",
            lambda repo_key, token="", **kw: ({"weekly-mys", "main"}, "weekly-mys"))
        effective, note = repogit.resolve_work_branch("gitcode:o/r", "local-liufei")
        assert effective == "weekly-mys", "承接/派发写入前须归一为真实目标分支"
        assert "local-liufei" in note and "weekly-mys" in note, "归一必须留痕"

    def test_resolve_work_branch_clears_sentinel_when_default_unknown(self, monkeypatch):
        monkeypatch.setattr(
            repogit, "list_repo_branches",
            lambda repo_key, token="", **kw: (None, ""))
        effective, note = repogit.resolve_work_branch("gitcode:o/r", "local-liufei")
        assert effective == "", "默认分支不可核实也不得回退哨兵值"
        assert "local-liufei" in note

    def test_scene_work_branch_read_compat_drops_sentinel(self, monkeypatch):
        monkeypatch.setattr(
            session_store, "get_scene_advanced_options",
            lambda repo_key, scene_id: {"work_branch": "local-liufei"})
        assert session_store.get_scene_work_branch(
            "gitcode:o/r", scene_id="scene-1") == "", \
            "已落库的历史哨兵值不得再下发到任务 env"