"""Issue #4410：工作区分叉自愈对齐 + 同 Issue 连续同因失败升级。

现场（Loki，24h）：`workspace baseline mismatch ... reason=diverged` 220 条（约占任务
失败 44%），`reuse_branch_aligned` 恒 0，同一 Issue 被逐轮重派。四条契约：

1. 作者类 coding 分支「既 ahead 又 behind 且未推送」不再直接 failed：先落
   `refs/grape-preserved/issue-N-<sha12>`，再 rebase 对齐；冲突才保留旧树 + 升级；
2. 派发前预检：`behind > 阈值` 先对齐再派，日志区分 `precheck_aligned` / `gate_blocked`；
3. 同 Issue 连续 2 次同因失败 → needs-human + im 告警 + 暂停自动重派；同 task 去抖；
4. 失败日志/落库含 expected 基线 tip sha 与生成时间。
"""
import json
import logging
import os
import subprocess
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import repogit, service
from src.domains.runtime.engine.repogit import WorkspaceBaselineError
from src.domains.runtime.vcs.api_client import VcsApiClient, _issue_label_names
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:issue4410/test"
NUM = "4410"
PATH = "/root/grape-workspaces/gitcode/grape-dev/grape/issues/4410/coding"
BASELINE_TEXT = (
    "workspace baseline mismatch: issue=#4410 "
    f"path={PATH} expected_baseline=arch-weekly-11-ljt "
    "actual_head=feat/issue-4410@abc123 ahead=3 behind=7 "
    "reason=diverged_unaligned"
)


# ===================== service：连续同因失败升级 =====================

@pytest.fixture
def escalate_env(monkeypatch):
    """隔离升级侧的副作用：标签 / 暂停 / im 全部打桩并记录调用。"""
    calls = {"label": [], "pause": [], "im": [], "metric": 0}

    def _label(repo_key, issue_num, label="needs-human"):
        calls["label"].append((repo_key, str(issue_num), label))
        return "applied"

    def _pause(repo_key, issue_num, reason="needs_human_terminal"):
        calls["pause"].append((repo_key, str(issue_num), reason))
        return "awaiting_input"

    def _im(repo_key, issue_num, reason, count, threshold, detail=""):
        calls["im"].append((repo_key, str(issue_num), reason, count, threshold, detail))
        return "issue_owner"

    def _note():
        calls["metric"] += 1

    monkeypatch.setattr(service, "_mark_issue_needs_human_label", _label)
    monkeypatch.setattr(service, "_notify_baseline_escalation", _im)
    monkeypatch.setattr(repogit, "note_baseline_escalated", _note)
    monkeypatch.setattr(
        "src.domains.runtime.issues_center.mark_issue_manual_status",
        lambda repo_key, issue_number, reason="needs_human_terminal": _pause(
            repo_key, issue_number, reason))
    monkeypatch.delenv("GRAPE_BASELINE_ESCALATE_THRESHOLD", raising=False)
    monkeypatch.delenv("GRAPE_BASELINE_ESCALATE", raising=False)
    monkeypatch.delenv("GRAPE_BASELINE_REPEAT_THRESHOLD", raising=False)
    yield calls
    clear()


def clear():
    with service._baseline_failure_lock:
        service._baseline_failure_state.clear()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    clear()
    yield
    clear()


def _insert_event(seq):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO events (seq, repo_key, event_type, status, issue_id) "
                  "VALUES (?, ?, ?, ?, ?)", (seq, REPO, "a2a_event", "running", f"#{NUM}"))
        db.commit()


def _insert_task(task_id, seq):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-4410", 7, seq, f"#{NUM}", REPO, "coding", "p", "running", ts))
        db.commit()


def _fail_once(i, text=BASELINE_TEXT):
    seq = 44100 + i
    tid = f"t_4410_{i}"
    _insert_event(seq)
    _insert_task(tid, seq)
    service.fail_task(tid, text, exit_code=-1)
    return tid


class TestBaselineEscalation:
    def test_second_consecutive_same_cause_escalates(self, escalate_env, caplog):
        caplog.set_level(logging.INFO)
        _fail_once(1)
        assert escalate_env["label"] == [], "首次失败不得升级（未达阈值 2）"
        _fail_once(2)
        assert len(escalate_env["pause"]) == 1, "第 2 次同因失败必须置人工态（暂停重派）"
        assert escalate_env["pause"][0][2] == "needs_human_baseline"
        assert len(escalate_env["label"]) == 1, "第 2 次同因失败必须打 needs-human 标签"
        assert escalate_env["label"][0][2] == "needs-human"
        assert len(escalate_env["im"]) == 1, "第 2 次同因失败必须发一条 im 告警"
        _repo, _issue, _reason, _count, _thr, _detail = escalate_env["im"][0]
        assert _issue == NUM and _count == 2 and _thr == 2
        assert "diverged_unaligned" in _reason
        assert escalate_env["metric"] == 1, "baseline_escalated 计数须递增"
        alerts = [r.getMessage() for r in caplog.records
                  if "baseline_mismatch_escalated" in r.getMessage()]
        assert len(alerts) == 1
        assert "issue=#4410" in alerts[0]
        assert "count=2" in alerts[0] and "threshold=2" in alerts[0]

    def test_third_failure_does_not_escalate_twice(self, escalate_env):
        for i in (1, 2, 3):
            _fail_once(i)
        assert len(escalate_env["label"]) == 1, "同一 Issue 一轮只升级一次（不刷告警）"
        assert len(escalate_env["im"]) == 1

    def test_same_task_failure_deduped(self, escalate_env):
        """同一 task 重复上报同因失败（#4233 同秒双发）只计一次 → 不误升级。"""
        _insert_event(44190)
        _insert_task("t_4410_same", 44190)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET status='queued' WHERE id=?", ("t_4410_same",))
            db.commit()
        service.fail_task("t_4410_same", BASELINE_TEXT, exit_code=-1)
        rec = service._record_baseline_failure(NUM, "diverged_unaligned",
                                              task_id="t_4410_same")
        assert rec["deduped"] is True, "同 task 同因在窗口内重复上报必须去抖"
        assert rec["count"] == 1
        assert rec["escalate"] is False
        assert escalate_env["label"] == []

    def test_reason_change_resets_chain_and_flag(self, escalate_env):
        service._record_baseline_failure(NUM, "diverged_unaligned", task_id="t1")
        rec = service._record_baseline_failure(NUM, "diverged_unaligned", task_id="t2")
        assert rec["escalate"] is True
        service._escalate_baseline_issue({"repo_key": REPO}, {"issue": NUM}, rec)
        assert len(escalate_env["label"]) == 1
        # reason 变化 → 链重置，升级标记随状态条目重建而清除
        rec2 = service._record_baseline_failure(NUM, "head_unreachable", task_id="t3")
        assert rec2["count"] == 1 and rec2["escalate"] is False
        assert rec2["escalated"] is False

    def test_success_reset_allows_re_escalation(self, escalate_env):
        service._record_baseline_failure(NUM, "diverged_unaligned", task_id="t1")
        rec = service._record_baseline_failure(NUM, "diverged_unaligned", task_id="t2")
        service._escalate_baseline_issue({"repo_key": REPO}, {"issue": NUM}, rec)
        service._reset_baseline_failure(f"#{NUM}")
        service._record_baseline_failure(NUM, "diverged_unaligned", task_id="t3")
        rec2 = service._record_baseline_failure(NUM, "diverged_unaligned", task_id="t4")
        assert rec2["escalate"] is True, \
            "人工解除/成功后再次连续同因失败仍须能升级（不得被永久静音）"

    def test_escalation_disabled_by_env(self, escalate_env, monkeypatch):
        monkeypatch.setenv("GRAPE_BASELINE_ESCALATE", "0")
        for i in (1, 2, 3):
            _fail_once(i)
        assert escalate_env["label"] == [] and escalate_env["im"] == []

    def test_tip_sha_and_generated_at_in_failure_payload(self, escalate_env, caplog):
        caplog.set_level(logging.INFO)
        _err = WorkspaceBaselineError(NUM, PATH, "arch-weekly-11-ljt",
                                      f"feat/issue-{NUM}@abc123", 3, 7,
                                      "diverged_unaligned", "",
                                      expected_baseline_tip="0a1b2c3d4e5f",
                                      expected_baseline_tip_at="2026-11-25T17:05:00+08:00")
        tid = _fail_once(9, text=str(_err))
        with db_lock:
            c = db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (tid,))
            row = c.fetchone()
        rec = json.loads(row[0])[0]
        assert rec["error_code"] == "WORKSPACE_BASELINE_MISMATCH"
        assert rec["expected_baseline_tip"] == "0a1b2c3d4e5f", \
            "失败落库必须含 expected 基线 tip sha"
        assert rec["expected_baseline_tip_at"] == "2026-11-25T17:05:00+08:00", \
            "失败落库必须含 tip 生成时间"
        failed = [r.getMessage() for r in caplog.records
                  if r.getMessage().startswith("Task failed:")]
        assert failed, "必须产出 Task failed 日志行"
        assert "expected_baseline_tip=0a1b2c3d4e5f" in failed[-1]
        assert "expected_baseline_tip_at=2026-11-25T17:05:00+08:00" in failed[-1]
        # 无 tip 信息时字段仍在（空串），不破坏 #4023 的六要素 round-trip 契约
        plain = WorkspaceBaselineError(NUM, PATH, "main", "feat/x@abc", 1, 1, "diverged")
        assert plain.to_dict()["expected_baseline_tip"] == ""
        assert "expected_baseline_tip=" not in plain.format_one_line()


class TestEscalationLabelWrite:
    """needs-human 标签写路径（不触网：桩化 get_issue/_request）。"""

    def test_idempotent_when_label_present(self, monkeypatch):
        client = VcsApiClient("gitcode", "tok", "owner", "repo")
        monkeypatch.setattr(client, "get_issue",
                            lambda n, timeout=30: {"title": "t", "labels": [{"name": "Needs-Human"}]})
        called = []
        monkeypatch.setattr(client, "_request",
                            lambda *a, **k: called.append(a) or {})
        res = client.add_issue_labels(7, ["needs-human"])
        assert res["changed"] is False
        assert called == [], "已含目标标签不得重复写（幂等）"

    def test_gitcode_payload_merges_and_fills_required_fields(self, monkeypatch):
        client = VcsApiClient("gitcode", "tok", "owner", "repo")
        monkeypatch.setattr(client, "get_issue",
                            lambda n, timeout=30: {"title": "issue title", "labels": ["bug"]})
        seen = {}

        def _req(method, path, data=None, form=False, timeout=30):
            seen.update({"method": method, "path": path, "data": data, "form": form})
            return {"number": 7}

        monkeypatch.setattr(client, "_request", _req)
        res = client.add_issue_labels(7, ["needs-human"])
        assert res.get("error") is None
        assert seen["method"] == "PATCH"
        assert seen["path"] == "/repos/owner/issues/7", "GitCode 走 owner-path 写端点"
        assert seen["data"]["labels"] == "bug,needs-human", "既有标签必须保留（追加语义）"
        assert seen["data"]["repo"] == "repo", "GitCode PATCH 必填 repo（裸仓名）"
        assert seen["data"]["title"] == "issue title", "GitCode PATCH 必填 title"

    def test_github_payload_uses_array_form(self, monkeypatch):
        client = VcsApiClient("github", "tok", "owner", "repo")
        monkeypatch.setattr(client, "get_issue",
                            lambda n, timeout=30: {"title": "t", "labels": ["bug"]})
        seen = {}

        def _req(method, path, data=None, form=False, timeout=30):
            seen.update({"method": method, "path": path, "data": data})
            return {"number": 7}

        monkeypatch.setattr(client, "_request", _req)
        client.add_issue_labels(7, ["needs-human"])
        assert seen["path"] == "/repos/owner/repo/issues/7"
        assert seen["data"]["labels"] == ["bug", "needs-human"], "GitHub labels 必须数组形态"

    def test_issue_label_names_normalization(self):
        assert _issue_label_names({"labels": [{"name": "Bug"}, "Needs-Human", "BUG"]}) \
            == ["Bug", "Needs-Human"]
        assert _issue_label_names({"labels": "bug,needs-human"}) == ["bug", "needs-human"]
        assert _issue_label_names({}) == []
        assert _issue_label_names(None) == []


# ===================== repogit：预检 + 闸门口径 =====================

GR = "gitcode:owner/repo"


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


@pytest.fixture
def git_env(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    monkeypatch.delenv("GRAPE_WORKSPACE_TTL_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD", raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    repogit._reset_workspace_metrics_for_tests()
    return git_src


def _advance(src, text, times=1):
    for i in range(times):
        (src / "a.txt").write_text(f"{text}-{i}", encoding="utf-8")
        _git(["add", "-A"], str(src))
        _git(["commit", "-m", f"base {text}-{i}"], str(src))
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


def _wt(agent="coding", num=NUM, **kw):
    wt = repogit.ensure_issue_worktree(GR, agent, num, **kw)
    assert wt, "ensure_issue_worktree 应成功预置 worktree"
    return wt


def _base():
    return repogit.repo_base_dir(GR)


class TestPrecheck:
    def test_behind_over_threshold_aligns_before_dispatch(self, git_env, caplog):
        caplog.set_level(logging.INFO)
        wt = _wt()
        old = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "b", times=3)
        res = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=_base(), threshold=1, work_dir=wt)
        assert res["action"] == "aligned" and res["aligned"] is True
        assert res["behind"] == 0
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() != old, "behind 超阈值须先对齐"
        msgs = [r.getMessage() for r in caplog.records]
        assert any("workspace.precheck_aligned" in m and "mode=ff" in m for m in msgs), \
            "预检对齐必须与闸门阻断日志可区分（precheck_aligned）"
        assert repogit.workspace_metrics()["precheck_aligned"] >= 1

    def test_below_threshold_left_alone(self, git_env):
        wt = _wt()
        head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "c", times=2)
        res = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=_base(), threshold=50, work_dir=wt)
        assert res["action"] == "not_needed"
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head, "未超阈值不得动手"

    def test_diverged_over_threshold_rebase_logs_precheck_aligned(self, git_env, caplog):
        caplog.set_level(logging.INFO)
        wt = _wt()
        (open(os.path.join(wt, "wip.txt"), "w", encoding="utf-8").write("wip"))
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "wip"], wt)
        old = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "d", times=2)
        res = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=_base(), threshold=1, work_dir=wt)
        assert res["action"] == "aligned"
        assert res["behind"] == 0 and res["ahead"] == 1
        assert os.path.exists(os.path.join(wt, "wip.txt")), "本地提交内容必须保留"
        refs = _git(["for-each-ref", "--format=%(refname)", "refs/grape-preserved/"],
                    _base()).stdout
        assert any(old[:12] in r for r in refs.split()), "rebase 前必须落 preserved ref"
        msgs = [r.getMessage() for r in caplog.records]
        assert any("workspace.precheck_aligned" in m and "mode=rebase" in m for m in msgs)

    def test_conflict_logs_gate_blocked_not_precheck_aligned(self, git_env, caplog):
        caplog.set_level(logging.INFO)
        wt = _wt()
        (open(os.path.join(wt, "a.txt"), "w", encoding="utf-8").write("local edit"))
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local edit"], wt)
        _advance(git_env, "e", times=1)
        with pytest.raises(WorkspaceBaselineError) as ei:
            _wt()
        assert ei.value.reason == "diverged_unaligned"
        msgs = [r.getMessage() for r in caplog.records]
        assert any("workspace.gate_blocked" in m for m in msgs), "闸门最终阻断必须打点"
        assert not any("workspace.precheck_aligned" in m for m in msgs), \
            "对齐未成功时不得报预检对齐成功（两条日志必须互斥）"
        assert repogit.workspace_metrics()["gate_blocked"] >= 1
        assert repogit.workspace_metrics()["diverged_align_failed"] >= 1

    def test_dirty_worktree_kept_and_not_rebased(self, git_env, caplog):
        caplog.set_level(logging.INFO)
        wt = _wt()
        (open(os.path.join(wt, "dirty.txt"), "w", encoding="utf-8").write("dirty"))
        _advance(git_env, "f", times=1)
        res = repogit.align_diverged_worktree(wt, NUM, "coding", "main",
                                              repo_key=GR, source="reuse")
        assert res["ok"] is False and res["reason"] == "dirty"
        assert os.path.exists(os.path.join(wt, "dirty.txt")), "脏树必须原样保留"
        msgs = [r.getMessage() for r in caplog.records]
        assert any("reason=dirty" in m for m in msgs)

class TestNeedsHumanLabelWiring:
    """C1 复审：标签写路径的 provider 必须是平台标识字符串。

    只桩化 TokenResolver / VcsApiClient（不发网络请求），**不桩**
    ``_mark_issue_needs_human_label`` 本身——断言的正是它传给客户端的实参形态。
    """

    def test_provider_passed_to_client_is_platform_string(self, monkeypatch):
        import src.domains.runtime.vcs.api_client as api_mod
        import src.kernel.token_resolver as tr_mod
        from src.domains.runtime.engine import service as svc

        sentinel = object()

        class _Resolver:
            def __init__(self, provider):
                assert provider is sentinel, "TokenResolver 仍应收 provider 实例"

            def get_token(self, repo_key):
                return "tok"

        monkeypatch.setattr(tr_mod, "TokenResolver", _Resolver)
        monkeypatch.setattr("src.domains.mgmt.public.create_provider_from_repo_key",
                            lambda repo_key: sentinel)

        seen = {}

        class _Client:
            def __init__(self, provider, token, owner, repo):
                seen.update(provider=provider, token=token, owner=owner, repo=repo)

            def add_issue_labels(self, number, labels):
                seen.update(number=number, labels=list(labels))
                return {"labels": list(labels), "changed": True}

        monkeypatch.setattr(api_mod, "VcsApiClient", _Client)

        status = svc._mark_issue_needs_human_label("gitcode:owner/repo", "#7")
        assert status == "applied", "标签写入成功必须回报 applied（add_issue_labels 真被调用）"
        assert isinstance(seen["provider"], str), \
            "VcsApiClient 必须收平台标识字符串；传 provider 实例会让 _platform_card() 恒 None"
        assert seen["provider"] == "gitcode"
        assert seen["owner"] == "owner" and seen["repo"] == "repo"
        assert seen["token"] == "tok"
        assert seen["number"] == 7 and seen["labels"] == ["needs-human"]


class TestPrecheckGuards:
    """R1/R2 复审：预检在锁内、只作用于归属/分支校验通过后的工位，且豁免 inspector。"""

    def test_precheck_runs_inside_repo_lock(self, git_env, monkeypatch):
        orig = repogit.precheck_baseline_alignment
        locked_at = []

        def _spy(*a, **k):
            locked_at.append(repogit._repo_lock(repogit.repo_base_dir(GR)).locked())
            return orig(*a, **k)

        monkeypatch.setattr(repogit, "precheck_baseline_alignment", _spy)
        _wt()
        assert locked_at, "预检必须被调用（clean 工位）"
        assert all(locked_at), "预检的 git 写操作必须在 _repo_lock(base) 内串行化"

    def test_precheck_not_run_on_unowned_worktree(self, git_env, monkeypatch):
        wt = _wt()
        marker = repogit._read_workspace_marker(wt)
        marker["issue_number"] = "9999"
        with open(repogit._marker_path(wt), "w", encoding="utf-8") as f:
            json.dump(marker, f)
        _advance(git_env, "stale", times=3)

        seen_dirs = []

        def _spy(*a, **k):
            seen_dirs.append(k.get("work_dir"))
            return {"ok": True, "action": "not_needed", "reason": "", "ahead": -1,
                    "behind": -1, "threshold": 50, "aligned": False}

        monkeypatch.setattr(repogit, "precheck_baseline_alignment", _spy)
        _wt()
        assert wt not in seen_dirs, \
            "残留/无归属工位必须先过归属校验，预检不得直接 ff/rebase 该工位"

    def test_precheck_skips_inspector_agent(self, git_env):
        wt = _wt("qa")
        head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
        _advance(git_env, "qa", times=3)
        res = repogit.precheck_baseline_alignment(
            GR, "qa", NUM, "main", base=_base(), threshold=1, work_dir=wt)
        assert res["action"] == "not_needed" and res["reason"] == "inspector"
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head, \
            "qa 工位按交付 sha 对齐，预检不得 fast-forward/rebase"
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == branch

    def test_precheck_refuses_branch_mismatch(self, git_env):
        wt = _wt()
        _git(["checkout", "-b", "other"], wt)
        head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "mismatch", times=3)
        res = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=_base(), threshold=1, work_dir=wt)
        assert res["action"] == "failed" and res["reason"] == "no_branch"
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head, \
            "HEAD 不在期望分支上时不得按本 Issue 的分叉计数快进/改写"
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == "other"

    def test_precheck_uses_pr_scoped_branch(self, git_env):
        wt = repogit.ensure_issue_worktree(GR, "coding", NUM, pr_number=7)
        assert wt
        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip()
        assert branch == "feat/issue-4410-pr-7", "PR 维度工位必须用 pr 分支建树"
        with open(os.path.join(wt, "wip.txt"), "w", encoding="utf-8") as f:
            f.write("wip")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "wip"], wt)
        head_before = _git(["rev-parse", "HEAD"], wt).stdout.strip()
        _advance(git_env, "pr", times=2)

        no_pr = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=_base(), threshold=1, work_dir=wt)
        assert no_pr["action"] == "not_needed", \
            "无 pr_number 时按 feat/issue-N 判定（与建树口径不同，必须显式区分）"
        assert _git(["rev-parse", "HEAD"], wt).stdout.strip() == head_before

        with_pr = repogit.precheck_baseline_alignment(
            GR, "coding", NUM, "main", base=_base(), threshold=1, work_dir=wt,
            pr_number=7)
        assert with_pr["action"] == "aligned" and with_pr["behind"] == 0
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], wt).stdout.strip() == \
            "feat/issue-4410-pr-7"

    def test_unhealable_conflict_rebased_once_per_dispatch(self, git_env, monkeypatch):
        """O2 复审：预检失败后建树后对齐/闸门不再重复 rebase（1 次尝试、指标不放大）。"""
        monkeypatch.setenv("GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD", "1")
        wt = _wt()
        with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
            f.write("local edit")
        _git(["add", "-A"], wt)
        _git(["commit", "-m", "local edit"], wt)
        _advance(git_env, "once", times=1)
        repogit._reset_workspace_metrics_for_tests()
        with pytest.raises(WorkspaceBaselineError):
            _wt()
        metrics = repogit.workspace_metrics()
        assert metrics["diverged_preserved"] == 1, \
            "不可自愈冲突一次派发只允许 preserve/rebase 一次（预检已尝试，后续不得重试）"
        assert metrics["diverged_align_failed"] == 1
        assert metrics["gate_blocked"] == 1, "对齐失败仍须 fail-closed（闸门阻断）"
