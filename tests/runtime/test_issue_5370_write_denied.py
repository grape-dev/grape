"""Issue #5370：codearts 拒绝写 + 零改动 → 终态不得记为纯成功。

缺陷链：安装器 wrapper 覆盖 KERNEL_DATA_DIR → per-task 写权限白名单从未生效 → 无 TTY
下 Write/Edit 一律被拒，而 bash 走 --auto 不受该闸门约束 → 「bash 一切正常、落盘全拒、
任务仍 completed、exit=0、git status 干净」。修复：拒绝写证据 ∧ 无 git 改动/commit
同时成立时，终态改记 ``codearts_write_denied``（复用 #4440 delivery_verify 的
fail-closed 结构），成功路径自动推进/回帖/后端成功态全部不触发。

覆盖：证据判定（标记 / 引擎门禁 / 工作区探测三态）、worker 收尾 complete_task 降级、
非 coding 与无证据时零行为改动、结构化产出不得把零产出洗回 completed。
"""
import json
import os
import subprocess
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_i5370_write_denied.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.kernel.session_manager import db, db_lock
from src.api.db_setup import init_database

init_database()

REPO = "gitcode:i5370/dev-repo"
# 非交付核实清单内的工作流：隔离 #4440 闸门，只验证 #5370 的零产出判定
PLAIN_SKILL = "coding-cli-1"


# ===== 输出证据判定 =====

class TestWriteDeniedEvidence:
    def test_marker_detected_case_insensitive(self):
        from src.domains.runtime.engine.delivery_verify import has_write_denied_evidence
        assert has_write_denied_evidence("Permission requested: write src/a.py")
        assert has_write_denied_evidence("permission.asked edit")
        assert has_write_denied_evidence("permission denied by policy")

    def test_no_marker_means_no_evidence(self):
        from src.domains.runtime.engine.delivery_verify import has_write_denied_evidence
        assert not has_write_denied_evidence("task done, all writes fine")
        assert not has_write_denied_evidence("")
        assert not has_write_denied_evidence(None)

    def test_env_override_markers(self, monkeypatch):
        from src.domains.runtime.engine import delivery_verify as dv
        monkeypatch.setenv("GRAPE_CODEARTS_WRITE_DENIED_MARKERS", "custom-denied-marker")
        assert dv.has_write_denied_evidence("custom-denied-marker occurred")
        assert not dv.has_write_denied_evidence("permission requested:")

    def test_iso_to_epoch_naive_string_parsed_as_utc(self):
        """PR #2856 QA CS3：无时区裸串按 UTC 解析，不随宿主时区漂移。"""
        from src.domains.runtime.engine import delivery_verify as dv
        naive = "2026-12-03T05:00:00"
        got = dv._iso_to_epoch(naive)
        from datetime import datetime, timezone
        want = datetime(2026, 12, 3, 5, 0, 0,
                        tzinfo=timezone.utc).timestamp()
        assert got == want, f"naive 串必须按 UTC：got={got} want={want}"
        # 显式时区串不受影响
        aware = dv._iso_to_epoch("2026-12-03T05:00:00+00:00")
        assert aware == want
        assert dv._iso_to_epoch("2026-12-03T05:00:00Z") == want
        # 非法/空值仍走退化判据
        assert dv._iso_to_epoch("") == 0.0
        assert dv._iso_to_epoch("not-a-date") == 0.0


# ===== 工作区交付证据（真 git 仓库）=====

def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, timeout=60)


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "tester")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "init")
    # 模拟真实任务 worktree：HEAD 已被远端引用覆盖（grape worktree 恒有 origin/base）
    _git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return path


class TestWorkdirEvidence:
    def test_dirty_worktree_counts_as_evidence(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import workdir_has_delivery_evidence
        repo = _init_repo(tmp_path / "ws")
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        has, why = workdir_has_delivery_evidence(str(repo))
        assert has is True and "git status" in why

    def test_commit_inside_run_window_counts_as_evidence(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import workdir_has_delivery_evidence
        repo = _init_repo(tmp_path / "ws")
        # 任务窗口起点早于本次 commit：窗口判据命中
        has, why = workdir_has_delivery_evidence(str(repo), since="2000-01-01T00:00:00+00:00")
        assert has is True and "commit" in why

    def test_clean_worktree_without_new_commit_has_no_evidence(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import workdir_has_delivery_evidence
        repo = _init_repo(tmp_path / "ws")
        # 窗口起点取未来：本次执行未产生 commit，且 HEAD 已被 origin 覆盖 → 无证据
        has, why = workdir_has_delivery_evidence(str(repo), since="2999-01-01T00:00:00+00:00")
        assert has is False, why

    def test_non_git_and_missing_workdir_are_fail_closed(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import workdir_has_delivery_evidence
        assert workdir_has_delivery_evidence("")[0] is False
        assert workdir_has_delivery_evidence(str(tmp_path / "absent"))[0] is False
        plain = tmp_path / "plain"
        plain.mkdir()
        assert workdir_has_delivery_evidence(str(plain))[0] is False

    def test_probe_failure_is_third_state_not_clean(self, tmp_path, monkeypatch):
        """PR #2879 QA CS3-08：探测失败 ≠ 工作区干净（第三态，原因可区分）。"""
        from src.domains.runtime.engine import delivery_verify as dv
        probe_dir = tmp_path / "any"
        probe_dir.mkdir()
        monkeypatch.setattr(dv, "_git_probe",
                            lambda wd, *a: (-1, "TimeoutExpired: timeout after 10s"))
        has, why = dv.workdir_has_delivery_evidence(str(probe_dir))
        assert has is False
        assert why.startswith("git 探测失败"), why
        assert "TimeoutExpired" in why, "探测失败原因要带原始异常便于排障"


# ===== 判定入口 =====

class TestDetectCodeartsWriteDenied:
    def test_denied_when_marker_and_clean_worktree(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import (
            detect_codearts_write_denied, is_codearts_write_denied)
        repo = _init_repo(tmp_path / "ws")
        r = detect_codearts_write_denied(
            "permission requested: write src/a.py", str(repo), "codearts",
            since="2999-01-01T00:00:00+00:00")
        assert r["applies"] is True and is_codearts_write_denied(r)
        assert r["code"] == "codearts_write_denied"
        assert "per-task" in r["reason"]

    def test_not_denied_when_worktree_has_changes(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import (
            detect_codearts_write_denied, is_codearts_write_denied)
        repo = _init_repo(tmp_path / "ws")
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        r = detect_codearts_write_denied(
            "permission requested: write src/a.py", str(repo), "codearts")
        assert r["applies"] is True and not is_codearts_write_denied(r)
        assert "已有交付" in r["reason"]

    def test_not_applicable_without_marker(self, tmp_path):
        from src.domains.runtime.engine.delivery_verify import detect_codearts_write_denied
        r = detect_codearts_write_denied("done", str(tmp_path), "codearts")
        assert r["applies"] is False and r["denied"] is False

    def test_not_applicable_for_other_engines(self):
        from src.domains.runtime.engine.delivery_verify import detect_codearts_write_denied
        r = detect_codearts_write_denied("permission requested: write", "/tmp", "hermes")
        assert r["applies"] is False and r["denied"] is False

    def test_acp_engine_out_of_scope(self):
        """ACP 模式不重定向 KERNEL_DATA_DIR（本单范围外）→ 不参与零产出判定。"""
        from src.domains.runtime.engine.delivery_verify import detect_codearts_write_denied
        r = detect_codearts_write_denied("permission requested: write", "/tmp", "codearts-acp")
        assert r["applies"] is False and r["denied"] is False

    def test_probe_failure_not_demoted_and_attributed(self, tmp_path, monkeypatch):
        """PR #2879 QA CS3-08：探测失败不降级、不误归因为白名单缺陷。"""
        from src.domains.runtime.engine import delivery_verify as dv
        probe_dir = tmp_path / "ws"
        probe_dir.mkdir()
        monkeypatch.setattr(dv, "_git_probe",
                            lambda wd, *a: (-1, "TimeoutExpired: timeout after 10s"))
        r = dv.detect_codearts_write_denied(
            "permission requested: write src/a.py", str(probe_dir), "codearts")
        assert r["applies"] is True and r["denied"] is False, \
            "探测失败无法核实零产出，不得降级"
        assert "探测失败" in r["reason"], r["reason"]
        assert "白名单" in r["reason"], "原因须显式说明不降级理由（避免误归因）"

    def test_commit_inside_clock_tolerance_counts_as_delivery(self, tmp_path):
        """Issue #5370 架构复审 B2：started_at 前 60s 容差内的 HEAD commit 算本次产出。"""
        from src.domains.runtime.engine.delivery_verify import (
            detect_codearts_write_denied, workdir_has_delivery_evidence,
            COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS)
        import datetime
        repo = _init_repo(tmp_path / "ws")
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%ct"],
                             capture_output=True, text=True).stdout.strip()
        commit_ts = int(out)
        # started_at 落在 commit 后 tolerance 秒内 → 容差把该 commit 判为窗口内产出
        since_dt = datetime.datetime.fromtimestamp(
            commit_ts + COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS - 5, datetime.timezone.utc)
        since = since_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        has, why = workdir_has_delivery_evidence(str(repo), since)
        assert has and "commit" in why, f"容差内 commit 应判有产出：{why}"
        r = detect_codearts_write_denied(
            "permission requested: write src/a.py", str(repo), "codearts", since=since)
        assert r["applies"] is True and r["denied"] is False and "已有交付" in r["reason"]

    def test_commit_outside_clock_tolerance_is_zero_output(self, tmp_path):
        """容差外（窗口前 >60s）的 HEAD commit 不算产出 → 拒绝写 ∧ 零产出成立。"""
        from src.domains.runtime.engine.delivery_verify import (
            detect_codearts_write_denied, workdir_has_delivery_evidence,
            COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS)
        import datetime
        repo = _init_repo(tmp_path / "ws")
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%ct"],
                             capture_output=True, text=True).stdout.strip()
        since_dt = datetime.datetime.fromtimestamp(
            int(out) + COMMIT_CLOCK_SKEW_TOLERANCE_SECONDS + 5, datetime.timezone.utc)
        since = since_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        has, why = workdir_has_delivery_evidence(str(repo), since)
        assert not has, f"容差外 commit 不应算产出：{why}"
        r = detect_codearts_write_denied(
            "permission requested: write src/a.py", str(repo), "codearts", since=since)
        assert r["applies"] is True and r["denied"] is True

    def test_clock_tolerance_env_override(self, tmp_path, monkeypatch):
        """env 覆盖容差：GRAPE_CODEARTS_COMMIT_CLOCK_TOLERANCE_SECONDS=0 时按纯窗口判。"""
        from src.domains.runtime.engine import delivery_verify as dv
        import datetime
        repo = _init_repo(tmp_path / "ws")
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%ct"],
                             capture_output=True, text=True).stdout.strip()
        commit_ts = int(out)
        since_dt = datetime.datetime.fromtimestamp(commit_ts + 30, datetime.timezone.utc)
        since = since_dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        monkeypatch.setenv("GRAPE_CODEARTS_COMMIT_CLOCK_TOLERANCE_SECONDS", "0")
        assert dv.commit_clock_tolerance_seconds() == 0
        has, _ = dv.workdir_has_delivery_evidence(str(repo), since)
        assert not has, "容差 0 时窗口前 30s 的 commit 不算产出"
        monkeypatch.setenv("GRAPE_CODEARTS_COMMIT_CLOCK_TOLERANCE_SECONDS", "60")
        assert dv.commit_clock_tolerance_seconds() == 60
        has, _ = dv.workdir_has_delivery_evidence(str(repo), since)
        assert has, "容差 60 时窗口前 30s 的 commit 算产出"

    def test_probe_timeout_env_override_and_floor(self, monkeypatch):
        """env 覆盖探测超时；非法值/低于 1s 回退默认（fail-safe）。"""
        from src.domains.runtime.engine import delivery_verify as dv
        monkeypatch.setenv("GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS", "5")
        assert dv.git_probe_timeout_seconds() == 5.0
        monkeypatch.setenv("GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS", "0")
        assert dv.git_probe_timeout_seconds() == dv.CODEARTS_GIT_PROBE_TIMEOUT_SECONDS
        monkeypatch.setenv("GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS", "abc")
        assert dv.git_probe_timeout_seconds() == dv.CODEARTS_GIT_PROBE_TIMEOUT_SECONDS
        monkeypatch.delenv("GRAPE_CODEARTS_GIT_PROBE_TIMEOUT_SECONDS")
        assert dv.git_probe_timeout_seconds() == dv.CODEARTS_GIT_PROBE_TIMEOUT_SECONDS

    def test_empty_engine_not_applicable(self):
        """PR #2856 QA Optional-3：引擎标签缺失时不得参与判定（避免误判其它引擎任务）。"""
        from src.domains.runtime.engine.delivery_verify import detect_codearts_write_denied
        for eng in ("", "  ", "unknown"):
            r = detect_codearts_write_denied("permission requested: write", "/tmp", eng)
            assert r["applies"] is False and r["denied"] is False, eng


# ===== 远程 Worker 收尾路径：service.complete_task =====

WSEQ = 95370
WTASK = "t_i5370_worker"


def _seed_worker_task(skill=PLAIN_SKILL, agent_type="coding",
                      event_type="issue_comment"):
    # 本文件只验证 codearts 拒绝写判定；用非 A2A 事件类型隔离 #6390 的 A2A 交付核实。
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (WTASK,))
        c.execute("DELETE FROM events WHERE seq=?", (WSEQ,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at) "
            "VALUES (?, 'sess-5370', 0, ?, '#5370', ?, ?, 'running', 'p', '/tmp', ?, ?, ?)",
            (WTASK, REPO, agent_type, event_type, skill, WSEQ, "2026-12-03T02:00:00+00:00"))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 'event', '')",
            (WSEQ, REPO, "#5370", event_type, "coding"))
        db.commit()


def _task_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result_text, errors FROM agent_tasks WHERE id=?",
                  (WTASK,))
        return c.fetchone()


def _event_row():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code, result FROM events WHERE seq=?", (WSEQ,))
        return c.fetchone()


@pytest.fixture()
def _worker_hooks(monkeypatch):
    """屏蔽 complete_task 的外呼/推进副作用，记录自动推进与后端成功态。"""
    import src.domains.runtime.engine.service as svc
    import src.api.event_archive as event_archive
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.domains.mgmt.vcs as mgmt_vcs
    import src.domains.runtime.engine.backend_health as backend_health
    advances, notes = [], []
    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete",
                        lambda *a, **k: advances.append(a))
    monkeypatch.setattr(backend_health, "note_task_success",
                        lambda rid: notes.append(rid))
    monkeypatch.setattr(event_archive, "finalize_event_archive", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda *a, **k: None)
    return {"advances": advances, "notes": notes}


def _complete(skill=PLAIN_SKILL, agent_type="coding", exit_code=0, write_denied=False):
    from src.domains.runtime.engine.service import complete_task
    _seed_worker_task(skill, agent_type)
    usage = {"session_id": "", "work_dir": "/tmp", "engine": "codearts",
             "write_denied": write_denied}
    complete_task(WTASK, json.dumps({"actions": ["x"], "conclusion": "done"}),
                  exit_code=exit_code, usage=usage)


class TestWrapperOverriddenDiagnosticFlag:
    def test_overridden_error_entry_is_marked_diagnostic(self):
        """PR #2879 QA CS8-03：改为行为断言——直接断言单一真源 helper 的返回值。

        #2790 约定诊断条目须带 diagnostic: True；本条目仅可见性标注，不与
        CODEARTS_WRITE_DENIED 等真实失败归因混排在「任务失败归因」视图。
        """
        from src.domains.runtime.engine.codearts import (
            codearts_data_dir_overridden_error_entry)
        entry = codearts_data_dir_overridden_error_entry(
            {"line": 'export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"'},
            "codearts_data_dir_overridden")
        assert entry["error_code"] == "codearts_data_dir_overridden"
        assert entry["diagnostic"] is True, "诊断条目必须显式带 diagnostic: True"
        assert entry["code"] == "codearts_data_dir_overridden"
        assert "KERNEL_DATA_DIR" in entry["message"]

    def test_agent_consumes_shared_helper_no_dead_store(self):
        """F6 配套：agent 侧消费单一真源 helper，且不再写无读取方的
        task["_codearts_data_dir_overridden"] 死赋值。"""
        import inspect
        from src.domains.runtime.engine import agent
        src = inspect.getsource(agent)
        assert "codearts_data_dir_overridden_error_entry" in src, \
            "诊断条目必须复用 codearts.py 的单一真源 helper"
        assert '"_codearts_data_dir_overridden"' not in src, \
            "死赋值（全仓无读取方）必须删除"


class TestWorkerPrSubscriptionExemption:
    """PR #2879 QA 第 2 轮新观察 1：worker 侧零产出门禁与 direct 同口径豁免 PR 订阅任务。"""

    def test_pseudo_id_detection(self):
        """行为断言：worker 任务行的 PR 订阅伪 issue_id 必须被判出（豁免判据本体）。"""
        from src.domains.runtime.engine.delivery_verify import is_pr_subscription_issue_id
        assert is_pr_subscription_issue_id("#pr_2025")
        assert is_pr_subscription_issue_id("#pr_2025_scene-7d5bbf8e")
        assert is_pr_subscription_issue_id("pr_2025")
        assert not is_pr_subscription_issue_id("#5370")
        assert not is_pr_subscription_issue_id("5370")
        assert not is_pr_subscription_issue_id("")
        assert not is_pr_subscription_issue_id(None)

    def test_worker_gate_consumes_the_marker(self):
        """守卫：agent.py worker 侧门禁条件必须消费 is_pr_subscription_issue_id。

        内联门禁条件无法脱离 6000 行执行链单测，按仓内「顺序/条件约束落
        源级守卫」惯例锚定 `_write_denied = False` 后的判定段。
        """
        import inspect
        from src.domains.runtime.engine import agent
        src = inspect.getsource(agent)
        i = src.index("_write_denied = False")
        gate = src[i:i + 1200]
        assert "is_pr_subscription_issue_id" in gate, \
            "worker 侧门禁必须按伪 issue_id 豁免 PR 订阅任务（与 direct 同口径）"


class TestWorkerCompleteTaskDemotion:
    def test_write_denied_demotes_to_failed(self, _worker_hooks):
        _complete(write_denied=True)
        row = _task_row()
        assert row[0] == "failed", "拒绝写 + 零产出不得记为纯成功"
        assert row[1] == 1
        errs = json.loads(row[3] or "[]")
        assert any(isinstance(e, dict)
                   and e.get("error_code") == "CODEARTS_WRITE_DENIED"
                   and e.get("code") == "codearts_write_denied" for e in errs), errs
        ev = _event_row()
        assert ev[0] == "failed" and ev[1] == 1
        assert "codearts_write_denied" in (ev[2] or "")
        assert not _worker_hooks["advances"], "零产出不得触发成功路径自动推进"
        assert not _worker_hooks["notes"], "零产出不得释放后端成功态"

    def test_no_flag_keeps_success(self, _worker_hooks):
        _complete(write_denied=False)
        row = _task_row()
        assert row[0] == "completed" and row[1] == 0
        assert _event_row()[0] == "completed"
        assert _worker_hooks["advances"], "无零产出证据时行为零改动（照常推进）"

    def test_non_coding_agent_ignores_flag(self, _worker_hooks):
        _complete(agent_type="qa", write_denied=True)
        assert _task_row()[0] == "completed", "非 coding 任务不要求 git 交付，零行为改动"

    def test_structured_output_cannot_revive_zero_output(self, _worker_hooks):
        """-15 + 完整 actions/conclusion 的复活通道同样不得把零产出洗成成功。"""
        _complete(exit_code=-15, write_denied=True)
        row = _task_row()
        assert row[0] == "failed", "结构化自述不是交付证据"
        assert row[1] == 1
        assert "codearts_write_denied" in (_event_row()[2] or "")
        assert not _worker_hooks["advances"]

    def test_zero_output_and_delivery_unverified_both_recorded(self, _worker_hooks,
                                                               monkeypatch):
        """PR #2856 QA Optional-2：两个根因同时成立时都不得被抑制。"""
        import src.domains.runtime.engine.delivery_verify as dv

        def _unverified(*a, **k):
            return {"applies": True, "delivered": False, "code": dv.DELIVERY_CODE_NO_LINKED_PR,
                    "reason": "Issue #5370 在托管平台无关联 PR", "prs": []}

        monkeypatch.setattr(dv, "verify_coding_delivery_safe", _unverified)
        _complete(skill="atomcode-bug-fix", write_denied=True)
        row = _task_row()
        assert row[0] == "failed" and row[1] == 1
        codes = {e.get("error_code") for e in json.loads(row[3] or "[]")
                 if isinstance(e, dict)}
        assert "CODEARTS_WRITE_DENIED" in codes, codes
        assert "CODING_DELIVERY_UNVERIFIED" in codes, codes
        result = _event_row()[2] or ""
        assert "codearts_write_denied" in result
        assert "Coding 未交付" in result
