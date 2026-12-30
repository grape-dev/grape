# -*- coding: utf-8 -*-
"""Issue #7760：缺交接续跑保留原任务上下文/工作区，并识别中间态流结束。

覆盖验收：
- 续跑 prompt 同时包含原任务 prompt/技能上下文与交接指引（不再是 372 字提示单源）；
- 等待后台命令的中间态流结束续接原任务，不注册缺交接、不落入
  CODING_DELIVERY_UNVERIFIED / zero_delivery；
- 中间态/疑似提前结束标记可识别；
- requeue_task 恢复上一轮未提交工作区与 checkpoint 交接快照。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.engine import checkpoint, repogit, service as svc
from src.domains.runtime.engine import worktree_guard as wg

REPO = "gitcode:hs/repo"
ISSUE_NUM = 7760
NODES = [
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]
TASK_IDS = ("t_7760_prompt", "t_7760_int", "t_7760_premature", "t_7760_ws")


def _wipe():
    with db_lock:
        c = db.cursor()
        for tid in TASK_IDS:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, str(ISSUE_NUM)))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-7760'")
        c.execute("DELETE FROM issue_agent_session WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function(_fn):
    _wipe()


def teardown_function(_fn):
    _wipe()


def _seed(task_id, *, prompt="ORIGINAL PROMPT: 实现 Issue #7760",
          skill="coding-cli-1", status="running", cwd="",
          env_extra="{}", event_type=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO devops_pipeline_scene "
            "(scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES ('scene-7760', 's', ?, 1, ?)",
            (json.dumps(NODES, ensure_ascii=False), REPO),
        )
        c.execute(
            "INSERT OR IGNORE INTO issue "
            "(user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', 'processing', 'scene-7760')",
            (REPO, str(ISSUE_NUM)),
        )
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, skill, prompt, cwd, status, issue_id, event_seq, event_type, "
            "started_at, runtime_session_id, issue_session_id, errors, env_extra) "
            "VALUES (?, 'sess-7760', 0, ?, 'coding', ?, ?, ?, ?, ?, 0, ?, "
            "'2026-12-22T00:00:00+00:00', 'oc-7760', '', '', ?)",
            (task_id, REPO, skill, prompt, cwd, status, f"#{ISSUE_NUM}",
             event_type, env_extra),
        )
        db.commit()


def _row(task_id):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, prompt, started_at, stream_ended, self_reported, errors, "
            "runtime_session_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()


def _errors_of(row):
    raw = row[5] or ""
    return json.loads(raw) if raw else []


def _codes(row):
    return [e.get("error_code") for e in _errors_of(row) if isinstance(e, dict)]


def test_resume_prompt_keeps_original_task_and_skill_context(monkeypatch):
    _seed("t_7760_prompt", skill="coding-cli-1")
    assert svc.finalize_by_stream_end("t_7760_prompt", "stream ended", 0) is False
    row = _row("t_7760_prompt")
    assert row[0] == "queued"
    prompt = row[1]
    assert prompt.startswith("ORIGINAL PROMPT: 实现 Issue #7760")
    assert "技能=coding-cli-1" in prompt
    assert prompt.endswith(hg._guidance("coding"))
    assert prompt != hg._guidance("coding"), "交接提示不得替换原任务 prompt"


def test_intermediate_stream_end_detects_background_and_premature_marker(
        monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    spec = ws / "openspec" / "changes" / "home-api" / "spec.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("spec content\n", encoding="utf-8")
    _seed("t_7760_int", skill="atomcode-bug-fix", cwd=str(ws),
          event_type="a2a_event")
    alerts = []
    monkeypatch.setattr(hg, "notify_missing_handoff",
                        lambda t, r: alerts.append(t.get("id")) or True)
    text = ("依赖安装（npm ci）仍在后台进行，完成后我会继续运行先失败的测试，"
            "再完成实现")
    assert svc.finalize_by_stream_end("t_7760_int", text, 0) is False
    row = _row("t_7760_int")
    assert row[0] == "queued", "中间态流结束应续接而非终端定案"
    prompt = row[1]
    assert prompt.startswith("ORIGINAL PROMPT: 实现 Issue #7760")
    assert "续跑续接" in prompt and "完成后" in prompt
    assert "接着原任务继续" in prompt
    assert "先执行上面其中一条命令" not in prompt, "中间态续接不得催促立即交棒"
    assert "已经收尾" not in prompt, "中间态不得下发「任务已收尾」提示"
    assert row[6] == "oc-7760", "续接必须保留原会话指针"
    codes = _codes(row)
    assert "STREAM_INTERMEDIATE_RESUME" in codes
    assert "HANDOFF_MISSING" not in codes and "HANDOFF_RESUME" not in codes
    assert alerts == [], "中间态续接不应升级缺交接告警"
    raw = json.dumps(_errors_of(row), ensure_ascii=False)
    assert "CODING_DELIVERY_UNVERIFIED" not in raw
    assert "zero_delivery" not in raw
    assert spec.exists(), "上一轮未提交工作区必须保留可见"

    _seed("t_7760_premature", skill="coding-cli-1")
    text = f"progress: tests pending\n{svc.premature_end_marker()}"
    assert svc.finalize_by_stream_end("t_7760_premature", text, 0) is False
    row = _row("t_7760_premature")
    assert row[0] == "queued"
    assert "STREAM_INTERMEDIATE_RESUME" in _codes(row)
    assert "HANDOFF_MISSING" not in _codes(row)
    assert alerts == []


def test_completed_report_with_progress_words_is_not_intermediate():
    assert hg.is_intermediate_stream_end(
        "测试正在运行并全部通过，任务已完成。", structured_output=None) is False
    assert hg.is_intermediate_stream_end(
        "还在等待后台任务，完成后继续。",
        structured_output={"actions": ["done"], "conclusion": "完成"}) is False


def test_intermediate_resume_then_handoff_completes_without_zero_delivery(monkeypatch):
    """续接后完成交接：流程正常完成，不落入 CODING_DELIVERY_UNVERIFIED / zero_delivery。"""
    _seed("t_7760_premature", skill="atomcode-bug-fix", event_type="a2a_event")
    text = "依赖安装（npm ci）仍在后台进行，完成后我会继续实现"
    assert svc.finalize_by_stream_end("t_7760_premature", text, 0) is False
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_tasks SET status='running', "
            "started_at='2026-12-22T00:01:00+00:00' WHERE id='t_7760_premature'")
        db.commit()
    monkeypatch.setattr(
        hg, "check_task_handoff",
        lambda task, **k: {"status": hg.STATUS_OK, "reason": "a2a_event",
                           "node": "coding"})
    from src.domains.runtime.engine import delivery_verify as dv
    monkeypatch.setattr(
        dv, "verify_coding_delivery_safe",
        lambda *a, **k: {"applies": True, "delivered": True, "code": ""})
    out = svc.finalize_by_stream_end(
        "t_7760_premature",
        json.dumps({"actions": ["grape a2a handoff"], "conclusion": "done"}),
        0)
    assert out is True
    row = _row("t_7760_premature")
    assert row[0] == "completed"
    raw = json.dumps(_errors_of(row), ensure_ascii=False)
    assert "CODING_DELIVERY_UNVERIFIED" not in raw
    assert "zero_delivery" not in raw


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture
def workspace_env(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.setattr(repogit, "_active_workspace_sessions", lambda: set())
    monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path / "ckpt"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test User")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test User")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    return tmp_path


def _seed_resume_task(task_id, wt):
    _seed(task_id, cwd=wt, skill="coding-cli-1",
          env_extra=json.dumps({"GRAPE_WORK_BRANCH": "main"}))


def test_requeue_task_restores_workspace_and_checkpoint(
        workspace_env, monkeypatch):
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7760", task_id="t_7760_ws")
    assert wt and os.path.isdir(wt)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty-change\n")
    spec = os.path.join(wt, "openspec", "changes", "home-api", "spec.md")
    os.makedirs(os.path.dirname(spec), exist_ok=True)
    with open(spec, "w", encoding="utf-8") as f:
        f.write("spec content\n")
    skills = os.path.join(wt, ".skills", "coding.md")
    os.makedirs(os.path.dirname(skills), exist_ok=True)
    with open(skills, "w", encoding="utf-8") as f:
        f.write("skill content\n")
    cleanup = repogit.cleanup_issue_worktree(
        REPO, "coding", "7760", reason="task_terminal", task_id="t_7760_ws")
    assert cleanup is True
    assert not os.path.isdir(wt), "模拟终态清理后工作区已删除"

    _seed_resume_task("t_7760_ws", wt)
    ok = svc.requeue_task(
        "t_7760_ws", force=True,
        expect_started_at="2026-12-22T00:00:00+00:00",
        resume_prompt="ORIGINAL PROMPT: 实现 Issue #7760\n\n[续跑续接] 继续",
        resume_session_id="oc-7760")
    assert ok is True
    row = _row("t_7760_ws")
    assert row[0] == "queued"
    assert row[1].startswith("ORIGINAL PROMPT: 实现 Issue #7760")
    assert os.path.isdir(wt), "回队续跑必须恢复上一轮工作区"
    assert open(spec, encoding="utf-8").read() == "spec content\n"
    assert open(os.path.join(wt, "a.txt"), encoding="utf-8").read() == "dirty-change\n"
    assert open(skills, encoding="utf-8").read() == "skill content\n"
    handoff = checkpoint.load_handoff("t_7760_ws")
    assert handoff and handoff.get("reason"), "回队续跑必须恢复 checkpoint 交接快照"


def test_requeue_restores_workspace_patch_when_platform_assets_restored(
        workspace_env):
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7760", task_id="t_7760_ws")
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("dirty-change\n")
    spec = os.path.join(wt, "openspec", "spec.md")
    os.makedirs(os.path.dirname(spec), exist_ok=True)
    with open(spec, "w", encoding="utf-8") as f:
        f.write("spec content\n")
    skills = os.path.join(wt, ".skills", "coding.md")
    os.makedirs(os.path.dirname(skills), exist_ok=True)
    with open(skills, "w", encoding="utf-8") as f:
        f.write("skill content\n")
    patch = repogit._archive_workspace_patch(
        wt, REPO, task_id="t_7760_ws", issue_num="7760", agent_type="coding")
    assert patch and os.path.isfile(patch)
    assert repogit.archive_workspace_platform_assets(
        wt, REPO, task_id="t_7760_ws")
    # 清干净现场后删除，只留下 workspace patch 与平台资产快照（无 reset 归档）
    shutil.rmtree(os.path.join(wt, ".skills"))
    _git(["checkout", "--", "."], wt)
    _git(["clean", "-fd"], wt)
    assert repogit.cleanup_issue_worktree(
        REPO, "coding", "7760", reason="task_terminal", task_id="t_7760_ws") is True
    assert not os.path.isdir(wt)

    _seed_resume_task("t_7760_ws", wt)
    out = svc._restore_resume_workspace("t_7760_ws")
    assert out["restored"] is True, out
    assert open(os.path.join(wt, "a.txt"), encoding="utf-8").read() == "dirty-change\n"
    assert open(spec, encoding="utf-8").read() == "spec content\n"
    assert os.path.isfile(skills), "平台资产与 workspace 补丁必须同时恢复"


def test_requeue_restores_unpushed_patch_fallback(workspace_env):
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7760", task_id="t_7760_ws")
    base = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v2\n")
    _git(["add", "a.txt"], wt)
    _git(["commit", "-m", "feat: unpushed work"], wt)
    head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    patch = repogit._archive_workspace_patch(
        wt, REPO, task_id="t_7760_ws", suffix="-unpushed",
        log_range=(base, head), issue_num="7760", agent_type="coding")
    assert patch and patch.endswith("-unpushed.patch")
    assert patch in repogit.find_workspace_archive_patches(
        REPO, "7760", "coding", task_id="t_7760_ws")
    _git(["reset", "--hard", base], wt)
    assert repogit.cleanup_issue_worktree(
        REPO, "coding", "7760", reason="task_terminal", task_id="t_7760_ws") is True
    assert not os.path.isdir(wt)

    _seed_resume_task("t_7760_ws", wt)
    out = svc._restore_resume_workspace("t_7760_ws")
    assert out["restored"] is True, out
    assert open(os.path.join(wt, "a.txt"), encoding="utf-8").read() == "v2\n"


def test_requeue_restores_multiple_unpushed_commits_with_overlapping_edits(
        workspace_env):
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7760", task_id="t_7760_ws")
    base = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v2\n")
    _git(["add", "a.txt"], wt)
    _git(["commit", "-m", "feat: unpushed one"], wt)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v3\n")
    _git(["add", "a.txt"], wt)
    _git(["commit", "-m", "feat: unpushed two"], wt)
    head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v3-dirty\n")
    patch = repogit._archive_workspace_patch(
        wt, REPO, task_id="t_7760_ws", suffix="-unpushed",
        log_range=(base, head), issue_num="7760", agent_type="coding")
    assert patch and patch.endswith("-unpushed.patch")
    _git(["reset", "--hard", base], wt)
    assert repogit.cleanup_issue_worktree(
        REPO, "coding", "7760", reason="task_terminal", task_id="t_7760_ws") is True
    assert not os.path.isdir(wt)

    _seed_resume_task("t_7760_ws", wt)
    out = svc._restore_resume_workspace("t_7760_ws")
    assert out["restored"] is True, out
    assert open(os.path.join(wt, "a.txt"), encoding="utf-8").read() == "v3-dirty\n"


def test_unpushed_replay_failure_not_masked_by_base_dirty_patch(workspace_env):
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7760", task_id="t_7760_ws")
    base = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v2\n")
    _git(["add", "a.txt"], wt)
    _git(["commit", "-m", "feat: unpushed one"], wt)
    with open(os.path.join(wt, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v3\n")
    _git(["add", "a.txt"], wt)
    _git(["commit", "-m", "feat: unpushed two"], wt)
    head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    spec = os.path.join(wt, "spec.md")
    with open(spec, "w", encoding="utf-8") as f:
        f.write("spec content\n")
    base_patch = repogit._archive_workspace_patch(
        wt, REPO, task_id="t_7760_ws", issue_num="7760", agent_type="coding")
    assert base_patch and os.path.basename(base_patch) == "workspace-t_7760_ws.patch"
    unpushed_patch = repogit._archive_workspace_patch(
        wt, REPO, task_id="t_7760_ws", suffix="-unpushed",
        log_range=(base, head), issue_num="7760", agent_type="coding")
    assert unpushed_patch and unpushed_patch.endswith("-unpushed.patch")
    with open(unpushed_patch, "w", encoding="utf-8") as f:
        f.write("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
                "@@ -1 +1 @@\n-no-such-base\n+boom\n")
    os.remove(spec)
    _git(["reset", "--hard", base], wt)
    assert repogit.cleanup_issue_worktree(
        REPO, "coding", "7760", reason="task_terminal", task_id="t_7760_ws") is True
    assert not os.path.isdir(wt)

    _seed_resume_task("t_7760_ws", wt)
    out = svc._restore_resume_workspace("t_7760_ws")
    assert out["ok"] is True, "目录重建成功"
    assert out["restored"] is False, "未推送快照回放失败不得被基础补丁掩盖成 restored"
    assert out["reason"].startswith("patch_replay_failed"), out
    assert not os.path.exists(spec), "基础 dirty 补丁不应作为完整快照回放"
    assert open(os.path.join(wt, "a.txt"), encoding="utf-8").read() == "v1\n"


def test_restore_reports_incomplete_when_patch_replay_fails(workspace_env):
    wt = repogit.ensure_issue_worktree(REPO, "coding", "7760", task_id="t_7760_ws")
    patch = repogit._archive_workspace_patch(wt, REPO, task_id="t_7760_ws",
                                             issue_num="7760", agent_type="coding")
    assert patch
    with open(patch, "w", encoding="utf-8") as f:
        f.write("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
                "@@ -1 +1 @@\n-no-such-base\n+boom\n")
    assert repogit.cleanup_issue_worktree(
        REPO, "coding", "7760", reason="task_terminal", task_id="t_7760_ws") is True

    _seed_resume_task("t_7760_ws", wt)
    out = svc._restore_resume_workspace("t_7760_ws")
    assert out["ok"] is True, "目录重建成功"
    assert out["restored"] is False, "补丁未回放成功不得报 restored"
    assert out["reason"].startswith("patch_replay_failed"), out
