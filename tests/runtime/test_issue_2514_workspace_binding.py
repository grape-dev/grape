import json
import logging
import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine.repogit import WorkspaceBaselineError

# 同 tests/test_worktree_reset_archive.py：repo base 的 pre-push 分支守卫在 pytest
# 临时目录里拿不到 branch_guard_state，按 fail-closed 阻断 push；本文件只把 push 当
# 「已推送」现场取样用，走守卫自带的显式放行开关（fail-open 会留审计告警）。
os.environ.setdefault("BRANCH_GUARD_ALLOW_UNVERIFIED", "1")

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_TTL_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_PATROL_INTERVAL", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    yield


def _advance_main(git_src, text):
    (git_src / "a.txt").write_text(text, encoding="utf-8")
    _git(["add", "-A"], str(git_src))
    _git(["commit", "-m", f"main -> {text}"], str(git_src))


def _wt(agent="coding", num="2514", **kw):
    wt = repogit.ensure_issue_worktree(REPO, agent, num, **kw)
    assert wt, "ensure_issue_worktree 应成功预置 worktree"
    return wt


def _artifacts(*name):
    from src.kernel.repo_key import workspace_repo_dir
    return os.path.join(workspace_repo_dir(REPO), "artifacts", *name)



class TestFreshProvision:
    def test_marker_written_and_excluded_from_git(self):
        wt = _wt(task_id="t-1")
        marker_path = os.path.join(wt, repogit.WORKSPACE_MARKER)
        assert os.path.isfile(marker_path)
        with open(marker_path, encoding="utf-8") as f:
            marker = json.load(f)
        assert marker["issue_number"] == "2514"
        assert marker["agent"] == "coding"
        assert marker["task_id"] == "t-1"
        assert marker["baseline"] == "main"
        assert marker["created_at"]
        st = _git(["status", "--porcelain"], wt)
        assert repogit.WORKSPACE_MARKER not in (st.stdout or "")
        add = _git(["add", "-A"], wt)
        assert add.returncode == 0
        staged = _git(["diff", "--cached", "--name-only"], wt)
        assert repogit.WORKSPACE_MARKER not in (staged.stdout or "")

    def test_clean_reuse_pass_through(self):
        a = _wt(task_id="t-1")
        b = _wt(task_id="t-2")
        assert a == b
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], b).stdout.strip() == "feat/issue-2514"
        with open(os.path.join(b, repogit.WORKSPACE_MARKER), encoding="utf-8") as f:
            assert json.load(f)["task_id"] == "t-2"

    def test_ff_allowed_when_behind_only(self, git_src):
        wt = _wt()
        _advance_main(git_src, "v2")
        wt2 = _wt()
        assert wt2 == wt
        with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "v2"
        r = _git(["rev-list", "--left-right", "--count", "HEAD...origin/main"], wt2)
        assert r.stdout.split() == ["0", "0"]

    def test_ahead_only_allowed(self):
        wt = _wt()
        with open(os.path.join(wt, "round1.txt"), "w", encoding="utf-8") as f:
            f.write("r1")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "round1"], wt)
        wt2 = _wt()
        assert wt2 == wt
        assert os.path.isfile(os.path.join(wt2, "round1.txt"))



class TestReuseGates:
    def test_dirty_reuse_refused_and_rebuilt(self, caplog):
        wt = _wt(task_id="t-a")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("unrelated local change from another issue")
        wt2 = _wt(task_id="t-b")
        assert wt2 == wt
        assert repogit._worktree_state(wt2)[0] == 0
        with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "v1"
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt2).stdout.strip() == "feat/issue-2514"
        art = _artifacts("workspace-t-b-reuse-refused.patch")
        assert os.path.isfile(art), "拒绝复用前必须先落 patch 存档"
        with open(art, encoding="utf-8") as f:
            content = f.read()
        assert "unrelated local change" in content
        assert "dirty_files=1" in content
        msgs = [r.getMessage() for r in caplog.records]
        assert any("workspace.reuse_refused" in m and "reason=dirty" in m
                   and "dirty_files=1" in m for m in msgs), \
            "必须有 workspace.reuse_refused 结构化日志（含 dirty 文件数）"

    def test_wrong_branch_refused_and_rebuilt(self):
        wt = _wt()
        _git(["checkout", "-b", "feat/issue-1588"], wt)
        wt2 = _wt(task_id="t-d")
        assert wt2 == wt
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt2).stdout.strip() == "feat/issue-2514"
        assert repogit._worktree_state(wt2)[0] == 0

    def test_stale_marker_refused_and_rebuilt(self):
        wt = _wt()
        os.remove(os.path.join(wt, repogit.WORKSPACE_MARKER))
        with open(os.path.join(wt, "b.txt"), "w", encoding="utf-8") as f:
            f.write("stale residue")
        wt2 = _wt(task_id="t-c")
        assert wt2 == wt
        assert not os.path.exists(os.path.join(wt2, "b.txt"))
        with open(os.path.join(wt2, repogit.WORKSPACE_MARKER), encoding="utf-8") as f:
            assert json.load(f)["task_id"] == "t-c"

    def test_wrong_branch_and_dirty_together(self):
        wt = _wt(task_id="t-e")
        _git(["checkout", "-b", "feat/issue-1588"], wt)
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty from foreign issue round")
        with open(os.path.join(wt, "foreign.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        wt2 = _wt(task_id="t-f")
        assert wt2 == wt
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt2).stdout.strip() == "feat/issue-2514"
        assert repogit._worktree_state(wt2)[0] == 0
        assert not os.path.exists(os.path.join(wt2, "foreign.txt"))
        art = _artifacts("workspace-t-f-reuse-refused.patch")
        assert os.path.isfile(art), "错误分支 + 脏文件必须先存档再重建"



class TestBaselineGate:
    def test_diverged_head_self_heals_before_start(self, git_src):
        repogit._reset_workspace_metrics_for_tests()
        wt = _wt()
        with open(os.path.join(wt, "local.txt"), "w", encoding="utf-8") as f:
            f.write("local")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local commit"], wt)
        old_head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance_main(git_src, "v2")
        base_tip = _git(["rev-parse", "main"], git_src).stdout.strip()

        wt2 = _wt()
        counts = _git(["rev-list", "--left-right", "--count",
                       "HEAD...origin/main"], wt2).stdout.split()
        assert (int(counts[0]), int(counts[1])) == (1, 0), "ahead 保留、behind 归零"
        assert _git(["merge-base", "--is-ancestor", base_tip, "HEAD"], wt2).returncode == 0
        with open(os.path.join(wt2, "local.txt"), encoding="utf-8") as f:
            assert f.read() == "local", "未推送工作必须随 rebase 保留"
        refs = _git(["for-each-ref", "--format=%(refname)",
                     "refs/grape-preserved/"], wt2).stdout
        assert any(old_head[:12] in r for r in refs.split()), \
            f"旧 tip 必须落 refs/grape-preserved/（实得 {refs!r}）"
        assert repogit.workspace_metrics()["reuse_branch_aligned"] >= 1, \
            "reuse_branch_aligned 不得恒 0"

    def test_diverged_rebase_conflict_raises_structured_error(self, git_src):
        wt = _wt()
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("local edit")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local edit"], wt)
        old_head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance_main(git_src, "v2")
        with pytest.raises(WorkspaceBaselineError) as ei:
            _wt()
        msg = str(ei.value)
        assert "workspace baseline mismatch" in msg
        assert "issue=#2514" in msg
        assert f"path={wt}" in msg
        assert "expected_baseline=main" in msg
        assert "actual_head=feat/issue-2514@" in msg
        assert "ahead=1" in msg
        assert "behind=1" in msg
        assert "reason=diverged_unaligned" in msg
        assert ei.value.path == wt
        assert ei.value.expected_baseline == "main"
        assert (ei.value.ahead, ei.value.behind) == (1, 1)
        d = ei.value.to_dict()
        assert d["issue"] == "2514" and d["expected_baseline"] == "main"
        assert d["ahead"] == 1 and d["behind"] == 1
        assert d["expected_baseline_tip"], "失败日志/落库必须带 expected 基线 tip sha"
        assert d["expected_baseline_tip_at"], "失败日志/落库必须带 tip 生成时间"
        assert f"expected_baseline_tip={d['expected_baseline_tip']}" in msg
        assert d["recovery_endpoint"] == "/api/issues/{issue_id}/workspace/reset"
        assert d["recovery_example"].startswith("curl -X POST")
        assert "recovery_endpoint=/api/issues/{issue_id}/workspace/reset" in msg
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == old_head
        assert _git(["rebase", "--show-current-patch"], wt).returncode != 0, "不得残留 rebase 状态"

    def test_injected_baseline_absent_falls_back_visibly(self, caplog):
        wt = _wt(work_branch="arch-weekly-11-zj", task_id="t-fb")
        with open(os.path.join(wt, repogit.WORKSPACE_MARKER), encoding="utf-8") as f:
            assert json.load(f)["baseline"] == "main"
        msgs = [r.getMessage() for r in caplog.records]
        assert any("workspace.baseline_fallback" in m and "arch-weekly-11-zj" in m
                   for m in msgs), "基线回退必须可见（workspace.baseline_fallback）"
        assert not any("head_unreachable" in m for m in msgs), \
            "注入基线不存在不得把闸门打成恒失败"

    def test_diverged_error_carries_requested_baseline(self, git_src):
        wt = _wt(task_id="t-x")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("local edit")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local edit"], wt)
        _advance_main(git_src, "v2")
        with pytest.raises(WorkspaceBaselineError) as ei:
            _wt(work_branch="arch-weekly-11-zj")
        msg = str(ei.value)
        assert "expected_baseline=main" in msg
        assert "requested_baseline=arch-weekly-11-zj" in msg
        assert ei.value.to_dict()["requested_baseline"] == "arch-weekly-11-zj"

    def test_strict_off_downgrades_to_warning(self, git_src, monkeypatch):
        wt = _wt()
        with open(os.path.join(wt, "local.txt"), "w", encoding="utf-8") as f:
            f.write("local")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local commit"], wt)
        _advance_main(git_src, "v2")
        monkeypatch.setenv("GRAPE_WORKSPACE_STRICT", "0")
        assert _wt(strict_override="0") == wt

    def test_inspector_skips_branch_baseline_gate(self, git_src, caplog):
        caplog.set_level(logging.INFO)
        coding_wt = _wt(agent="coding")
        with open(os.path.join(coding_wt, "c.txt"), "w", encoding="utf-8") as f:
            f.write("coding round")
        _git(["add", "-A"], coding_wt)
        _git(["commit", "-m", "coding round"], coding_wt)
        assert _git(["push", "origin", "HEAD:refs/heads/feat/issue-2514"], coding_wt).returncode == 0
        _advance_main(git_src, "v2")
        qa_wt = _wt(agent="qa", task_id="t-qa",
                    delivery_branch="feat/issue-2514", delivery_info={})
        head = _git(["rev-parse", "HEAD"], qa_wt).stdout.strip()
        delivery = _git(["rev-parse", "origin/feat/issue-2514"], qa_wt).stdout.strip()
        assert head == delivery, "qa 工作区应对齐到交付 sha"
        msgs = [r.getMessage() for r in caplog.records]
        assert any("workspace baseline gate skipped for inspector" in m for m in msgs), \
            "inspector 不应走分支基线闸门（交付提交相对基线 ahead 属正常）"
        assert _wt(agent="qa", task_id="t-qa2",
                   delivery_branch="feat/issue-2514", delivery_info={}) == qa_wt



class TestTerminalCleanup:
    def test_terminal_cleanup_archives_dirty_then_rebuild_clean(self):
        wt = _wt(task_id="t-cl")
        base = repogit.repo_base_dir(REPO)
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty before terminal cleanup")
        assert repogit.remove_issue_worktree_if_pushed(REPO, "coding", "2514",
                                                      task_id="t-cl") is True
        assert not os.path.isdir(wt)
        assert wt not in (_git(["worktree", "list", "--porcelain"], base).stdout or "")
        art = _artifacts("workspace-t-cl.patch")
        assert os.path.isfile(art), "脏树移除前必须落 workspace-<task_id>.patch"
        with open(art, encoding="utf-8") as f:
            assert "dirty before terminal cleanup" in f.read()
        wt2 = _wt(task_id="t-cl2")
        assert wt2 == wt
        with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "v1"
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt2).stdout.strip() == "feat/issue-2514"

    def test_terminal_cleanup_archives_never_pushed_commits(self):
        wt = _wt(task_id="t-never")
        with open(os.path.join(wt, "local.txt"), "w", encoding="utf-8") as f:
            f.write("local commit body")
        assert _git(["add", "local.txt"], wt).returncode == 0
        assert _git(["commit", "-m", "local work never pushed"], wt).returncode == 0
        assert repogit.remove_issue_worktree_if_pushed(
            REPO, "coding", "2514", task_id="t-never") is True
        assert not os.path.isdir(wt)
        art = _artifacts("workspace-t-never-unpushed.patch")
        assert os.path.isfile(art), "从未 push 的本地提交也必须落区间存档"
        with open(art, encoding="utf-8") as f:
            content = f.read()
        assert "local work never pushed" in content
        assert "local commit body" in content



class TestPatrol:
    def _ws(self):
        from src.kernel.config import WORKSPACE_DIR
        return WORKSPACE_DIR

    def test_patrol_recycles_stale_marked_and_orphan_empty(self):
        wt_marked = _wt(task_id="t-old")
        orphan_dir = os.path.join(self._ws(), "gitcode", "owner", "repo",
                                  "issues", "1588", "coding")
        os.makedirs(orphan_dir, exist_ok=True)
        for d in (wt_marked, orphan_dir):
            os.utime(d, (0, 0))
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert stats["removed"] >= 1, "超 TTL 带标记目录应被回收"
        assert not os.path.isdir(wt_marked)
        assert not os.path.isdir(orphan_dir), "空 orphan 残留应被回收"
        assert stats["orphan"] >= 1

    def test_patrol_protects_active_and_unmarked_dirs(self):
        wt_live = _wt(task_id="t-live")
        manual_dir = os.path.join(self._ws(), "gitcode", "owner", "repo",
                                  "issues", "2001", "coding")
        os.makedirs(manual_dir, exist_ok=True)
        with open(os.path.join(manual_dir, "work.txt"), "w", encoding="utf-8") as f:
            f.write("manual")
        os.utime(wt_live, (0, 0))
        os.utime(manual_dir, (0, 0))
        stats = repogit.patrol_workspaces(active_dirs=[wt_live], ttl_hours=1)
        assert os.path.isdir(wt_live), "活跃任务 cwd 不应被回收（in-flight 保护）"
        assert os.path.isdir(manual_dir), "无归属标记的非空目录不得回收（防误删人工 worktree）"
        assert stats["kept"] >= 1

    def test_patrol_keeps_fresh_dirs(self):
        wt = _wt(task_id="t-fresh")
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=24)
        assert os.path.isdir(wt)
        assert stats["kept"] >= 1

    def test_patrol_keeps_dirty_marked_before_removal(self):
        wt = _wt(task_id="t-dirty")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty in stale workspace")
        os.utime(wt, (0, 0))
        repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert os.path.isdir(wt), "带未提交改动的超期工作区不得被回收"
        with open(os.path.join(wt, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "dirty in stale workspace"

    def test_patrol_keeps_multiple_dirty_dirs_independently(self):
        wt1 = _wt(task_id="")
        wt2 = _wt(num="1588", task_id="")
        with open(os.path.join(wt1, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty dir one")
        with open(os.path.join(wt2, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty dir two")
        for d in (wt1, wt2):
            os.utime(d, (0, 0))
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert stats["removed"] == 0
        assert os.path.isdir(wt1) and os.path.isdir(wt2), "脏工作区不得被合并回收"
        with open(os.path.join(wt1, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "dirty dir one"
        with open(os.path.join(wt2, "a.txt"), encoding="utf-8") as f:
            assert f.read() == "dirty dir two"


class TestEvidenceIntegrity:
    def test_untracked_content_archived_on_refusal(self):
        wt = _wt(task_id="t-untracked")
        with open(os.path.join(wt, "new-note.txt"), "w", encoding="utf-8") as f:
            f.write("untracked body 42\n")
        _wt(task_id="t-untracked2")
        art = _artifacts("workspace-t-untracked2-reuse-refused.patch")
        assert os.path.isfile(art)
        with open(art, encoding="utf-8") as f:
            content = f.read()
        assert "new-note.txt" in content, "存档需包含未跟踪文件补丁头"
        assert "untracked body 42" in content, "存档需包含未跟踪文件内容"

    def test_archive_failure_keeps_worktree_and_skips_marker_rewrite(self, monkeypatch):
        wt = _wt(task_id="t-old")
        os.remove(os.path.join(wt, repogit.WORKSPACE_MARKER))
        with open(os.path.join(wt, "foreign.txt"), "w", encoding="utf-8") as f:
            f.write("foreign content")
        monkeypatch.setattr(repogit, "_archive_workspace_patch", lambda *a, **k: "")
        wt2 = repogit.ensure_issue_worktree(REPO, "coding", "2514", task_id="t-new")
        assert wt2 == wt, "移除失败/存档失败时降级为保留原目录"
        assert os.path.isfile(os.path.join(wt, "foreign.txt")), "存档失败不得删除工作区"
        assert not os.path.exists(os.path.join(wt, repogit.WORKSPACE_MARKER)), \
            "外来脏树保留时不得重写归属标记"

    def test_foreign_kept_skips_baseline_and_branch_guard(self, monkeypatch):
        wt = _wt(task_id="t-fk")
        os.remove(os.path.join(wt, repogit.WORKSPACE_MARKER))
        with open(os.path.join(wt, "foreign.txt"), "w", encoding="utf-8") as f:
            f.write("foreign content")
        from src.domains.runtime.engine import branch_guard, worktree_guard
        called = {"baseline": 0, "hook": 0}

        def _baseline(*a, **k):
            called["baseline"] += 1

        def _hook(*a, **k):
            called["hook"] += 1
            return True

        monkeypatch.setattr(worktree_guard, "save_baseline", _baseline)
        monkeypatch.setattr(branch_guard, "install_pre_push_hook", _hook)
        monkeypatch.setattr(repogit, "_archive_workspace_patch", lambda *a, **k: "")
        wt2 = repogit.ensure_issue_worktree(REPO, "coding", "2514", task_id="t-fk2")
        assert wt2 == wt
        assert called == {"baseline": 0, "hook": 0}, \
            "外来保留树不得在其分支上落保真基线/装守卫"

    def test_terminal_cleanup_defers_when_archive_fails(self, monkeypatch):
        wt = _wt(task_id="t-term")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty body before terminal")
        monkeypatch.setattr(repogit, "_archive_workspace_patch", lambda *a, **k: "")
        assert repogit.remove_issue_worktree_if_pushed(
            REPO, "coding", "2514", task_id="t-term") is False
        assert os.path.isdir(wt), "存档失败时终态清理必须保留工作区"

    def test_patrol_keeps_dirty_when_archive_fails(self, monkeypatch):
        wt = _wt(task_id="t-patrol-fail")
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("dirty in patrol fail case")
        os.utime(wt, (0, 0))
        monkeypatch.setattr(repogit, "_archive_workspace_patch", lambda *a, **k: "")
        stats = repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert os.path.isdir(wt), "存档失败时巡检不得删除工作区"
        assert stats["kept"] >= 1



class TestRepoLockUnification:
    def test_patrol_uses_same_repo_lock_as_ensure(self, monkeypatch):
        keys = []
        _orig = repogit._lock_for

        def _spy(key):
            keys.append(key)
            return _orig(key)

        monkeypatch.setattr(repogit, "_lock_for", _spy)
        wt = _wt(task_id="t-lock")
        ensure_keys = set(keys)
        keys.clear()
        os.utime(wt, (0, 0))
        repogit.patrol_workspaces(active_dirs=[], ttl_hours=1)
        assert ensure_keys & set(keys), "巡检锁键必须与建树/清理一致（realpath(repo_base)）"


class TestCleanupSignature:
    def test_cleanup_uses_token_reason_task_id(self):
        wt = _wt(task_id="t-clean")
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "2514", token="tok", reason="task_terminal",
            task_id="t-clean") is True
        assert not os.path.isdir(wt)

    def test_cleanup_returns_false_when_dir_remains(self, monkeypatch):
        wt = _wt(task_id="t-keep")
        monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: None)
        monkeypatch.setattr(repogit.shutil, "rmtree", lambda *a, **k: None)
        assert repogit.cleanup_issue_worktree(
            REPO, "coding", "2514", reason="test", task_id="t-keep") is False
        assert os.path.isdir(wt)


class TestPorcelainParse:
    def test_worktree_side_rename_skips_original_path(self, monkeypatch):
        class _R:
            returncode = 0
            stdout = " R renamed.txt\0original.txt\0?? new.txt\0"

        monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: _R())
        entries = repogit._porcelain_entries("/tmp/unused")
        assert entries == [(" ", "renamed.txt"), ("?", "new.txt")]
