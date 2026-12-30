"""Issue #7638：技能物化目录生命周期覆盖任务全程 + 降级指引对齐 zip_url 恢复。"""
import os

import pytest

from src.kernel.session_manager import db, db_lock

REPO = "gitcode:org/issue7638-lifecycle"
ISSUE = "7638"


@pytest.fixture(autouse=True)
def _clean_db():
    def _wipe():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
            c.execute("DELETE FROM issue_agent_session WHERE repo_key=?", (REPO,))
            db.commit()
    _wipe()
    yield
    _wipe()


def _insert_task(tid, cwd, status="running", issue_id="#" + ISSUE):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks "
            "(id, agent_session_id, runtime_id, status, prompt, cwd, repo_key, "
            "agent_type, issue_id) VALUES (?, 'as-7638', 1, ?, 'p', ?, ?, 'coding', ?)",
            (tid, status, str(cwd), REPO, issue_id))
        db.commit()


def _write_skills(ws):
    d = os.path.join(ws, ".skills", "grape-skill-pr-merge")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# skill\n")
    os.makedirs(os.path.join(d, "scripts"), exist_ok=True)
    with open(os.path.join(d, "scripts", "scan_and_handoff.py"), "w",
              encoding="utf-8") as f:
        f.write("print('ok')\n")
    return d


def test_worker_terminal_cleanup_keeps_skills_while_sibling_task_active(
        tmp_path):
    from src.domains.runtime.engine import agent
    ws = tmp_path / "ws"
    _write_skills(str(ws))
    _insert_task("t-7638-self", ws)
    _insert_task("t-7638-sibling", ws)
    task = {"id": "t-7638-self", "cwd": str(ws), "issue_id": ""}
    agent._cleanup_task_workdir(task, {})
    assert os.path.isfile(os.path.join(
        str(ws), ".skills", "grape-skill-pr-merge", "scripts", "scan_and_handoff.py")), \
        "运行中任务仍引用该工位时不得清理 .skills"
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE repo_key=?", (REPO,))
        db.commit()
    agent._cleanup_task_workdir(task, {})
    assert not os.path.isdir(os.path.join(str(ws), ".skills")), \
        "目录引用归零（任务均终态）后才允许清理 .skills"


def test_sweeper_cleanup_skips_non_git_workdir_referenced_by_active_task(
        tmp_path, monkeypatch):
    from src.domains.runtime.engine import cleanup, repogit
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    ws = repogit.issue_dir_for(REPO, "coding", ISSUE)
    _write_skills(ws)
    _insert_task("t-7638-sweep", ws)
    assert repogit.cleanup_issue_worktree(REPO, "coding", ISSUE) is False
    assert os.path.isfile(os.path.join(
        ws, ".skills", "grape-skill-pr-merge", "SKILL.md")), \
        "无 issue_session_id 关联的运行中任务 cwd 引用也必须保护物化目录"
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE repo_key=?", (REPO,))
        db.commit()
    assert repogit.cleanup_issue_worktree(REPO, "coding", ISSUE) is True
    assert not os.path.isdir(ws)


def test_guard_issue_workdir_removal_keeps_active_materialized_dir(tmp_path, monkeypatch):
    from src.domains.runtime.engine import worktree_guard as wg
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    ws = tmp_path / "ws" / "gitcode" / "org" / "issue7638-lifecycle" / "issues" / ISSUE / "coding"
    _write_skills(str(ws))
    _insert_task("t-7638-guard", ws)
    assert wg.guard_issue_workdir_removal(str(ws), reason="zombie_ttl",
                                           skip_if_dirty=True) is False
    assert os.path.isdir(str(ws / ".skills"))
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='failed' WHERE repo_key=?", (REPO,))
        db.commit()
    assert wg.guard_issue_workdir_removal(str(ws), reason="zombie_ttl",
                                           skip_if_dirty=True) is True


def test_active_task_probe_fails_closed_on_missing_schema(monkeypatch):
    from src.domains.runtime.engine import cleanup

    def _reader_unavailable():
        raise RuntimeError("no such table: agent_tasks")

    monkeypatch.setattr("src.kernel.bulk_read.reader", _reader_unavailable)
    ok, cwds = cleanup._query_active_task_cwds()
    assert ok is False and cwds == set()
    assert cleanup.workdir_has_active_task("/tmp/issue-7638-ws") is True


def test_fallback_and_prompt_notices_give_zip_url_recovery_steps(tmp_path):
    from src.domains.runtime.engine.skill_materialize import (
        SKILL_DETAIL_FILE,
        skill_fallback_notice_text,
        skill_recovery_hint_text,
    )
    from src.domains.runtime.agents.materializer.skill import SkillMaterializer

    # 指引把 detail 输出写到哪里，恢复脚本就必须从哪里读；不配对时脚本
    # 在解压阶段才失败，所以在这里断言两者的落盘路径一致。
    reads_detail = f"json.load(open({SKILL_DETAIL_FILE!r}))"

    dst = os.path.join(str(tmp_path), "grape-skill-pr-merge")
    fallback = skill_fallback_notice_text("grape-skill-pr-merge", "obs down",
                                          "obs_url", str(tmp_path), dst=dst)
    assert "`content`" in fallback and "`files` manifest" in fallback
    assert "skill name" in fallback
    assert "zip_url" in fallback
    assert "grape skills detail --skill_id grape-skill-pr-merge" in fallback
    assert f"--json-out > {SKILL_DETAIL_FILE}\n" in fallback
    assert reads_detail in fallback
    assert "zipfile.ZipFile" in fallback and "extractall" in fallback
    assert "external_attr" in fallback and "chmod" in fallback
    assert f"skills_root = {str(tmp_path)!r}" in fallback
    assert f"{tmp_path}/grape-skill-pr-merge" in fallback
    assert "DEVOPS_SKILLS_DIR" not in fallback
    assert "returns 404" not in fallback

    hint = skill_recovery_hint_text("grape-skill-pr-merge", str(tmp_path),
                                    dst=dst)
    assert "zip_url" in hint and "manifest" in hint and "`content`" in hint
    assert f"--json-out > {SKILL_DETAIL_FILE}" in hint
    assert reads_detail in hint
    assert "external_attr" in hint and "chmod" in hint
    assert f"skills_root = {str(tmp_path)!r}" in hint
    notice = SkillMaterializer._degrade_notice(
        str(tmp_path), "obs down", ["grape-skill-pr-merge"], set(), set(),
        skill_name="grape-skill-pr-merge")
    assert "zip_url" in notice and "manifest" in notice and "`content`" in notice
    assert f"--json-out > {SKILL_DETAIL_FILE}" in notice
    assert reads_detail in notice
