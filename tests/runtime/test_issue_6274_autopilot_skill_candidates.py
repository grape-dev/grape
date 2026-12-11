"""Issue #6274 问题 4：Autopilot 定时任务技能候选支持 repo 级技能。"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.domains.runtime import public as rt  # noqa: E402
from src.domains.mgmt.user.db import resolve_skill_id  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

RK = "gitcode:org/cand6274"
RK_OTHER = "gitcode:org/cand6274-other"
UID = "uid-cand-6274"
NAMES = ("cand-repo-only", "cand-generic-official", "cand-typed-official",
         "cand-user-auto", "cand-other-repo", "cand-other-user")


def _purge():
    with db_lock:
        c = db.cursor()
        for name in NAMES:
            c.execute("DELETE FROM skill WHERE skill_name=?", (name,))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _insert(name, scope, owner_id, agent_type):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "scope, owner_id, is_active) VALUES (?,?,?,?,?,?,1)",
            (name, name, f"{name} desc", agent_type, scope, owner_id))
        db.commit()
        row = c.execute("SELECT id FROM skill WHERE skill_name=? AND scope=? AND owner_id=?",
                        (name, scope, owner_id)).fetchone()
    return int(row[0])


def test_candidates_include_repo_level_skill_any_agent_type():
    rid = _insert("cand-repo-only", "repo", RK, "coding")
    _insert("cand-generic-official", "official", "", "")
    _insert("cand-typed-official", "official", "", "coding")   # 非 auto 的 typed 官方技能不入候选
    _insert("cand-user-auto", "user", UID, "auto")
    _insert("cand-other-repo", "repo", RK_OTHER, "coding")
    _insert("cand-other-user", "user", "someone-else", "")

    rows = rt.autopilot_skill_candidates(UID, RK)
    names = {r["skill_name"] for r in rows}
    assert "cand-repo-only" in names, "当前仓库 repo 级技能必须出现在候选（不限 agent_type）"
    assert "cand-generic-official" in names
    assert "cand-user-auto" in names
    assert "cand-typed-official" not in names
    assert "cand-other-repo" not in names
    assert "cand-other-user" not in names
    # repo 级排在最前（作用域优先级）
    assert rows[0]["skill_name"] == "cand-repo-only"
    assert rows[0]["id"] == rid

    # 作用域过滤可用
    only_repo = rt.autopilot_skill_candidates(UID, RK, scope="repo")
    assert {r["skill_name"] for r in only_repo} == {"cand-repo-only"}


def test_candidates_empty_without_repo():
    assert rt.autopilot_skill_candidates(UID, "") == []


def test_repo_level_skill_resolves_by_name_for_dispatch():
    rid = _insert("cand-repo-only", "repo", RK, "coding")
    # 调度器入队前解析（repo → official，禁个人档）必须命中 repo 级技能
    assert resolve_skill_id("cand-repo-only", repo_key=RK, allow_user=False) == rid
    assert resolve_skill_id("cand-repo-only", repo_key=RK_OTHER, allow_user=False) == 0