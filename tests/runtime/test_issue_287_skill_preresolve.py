"""Issue #287 / #4040: 定时任务（autopilot）入队前 skill_id 预解析测试。

验证点：
  1. Issue #4040：场景语境按名禁个人档——仅 user 档同名技能不再被预解析，
     skill_id=0、user_id 写任务创建者（Issue #432 行为不变）
  2. 同名 repo/official 存在时命中 repo/official（不被 user 档抢占）
  3. 不可解析 skill → skill_id=0 + 任务照常入队（降级不阻断）
  4. repo scope / official 解析路径回归不受影响（resolve_skill_id 既有行为）
"""
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest
from unittest.mock import patch

from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db
from src.domains.runtime.engine import scheduler
from src.kernel.session_manager import db, db_lock


def _mk_user(prefix="ap287"):
    uname = f"{prefix}_{uuid.uuid4().hex[:8]}"
    u = grape_account_db.create_grape_account(uname, email=None, password="pw123")
    if not u:
        u = grape_account_db.get_grape_account_by_username(uname)
    return u, uname


def _cleanup(uname):
    u = grape_account_db.get_grape_account_by_username(uname)
    if u:
        grape_account_db.soft_delete_account(u["id"])
    with db_lock:
        db.cursor().execute("DELETE FROM unified_user_mapping WHERE gitcode_user=?", (uname,))
        db.commit()


def _mk_user_skill(uid, sname):
    assert user_db.create_skill(uid, sname, "issue")
    skills = [s for s in user_db.list_skills(uid) if s["skill_name"] == sname]
    assert skills, f"user skill {sname} not created"
    return skills[0]["id"]


class TestAutopilotSkillPreResolve:
    def _run_remote(self, task, skill_name):
        """驱动 _execute_autopilot_remote，捕获 enqueue_task 收到的 kwargs。"""
        captured = {}

        def _fake_enqueue(**kwargs):
            captured.update(kwargs)
            return "t_fake287"

        statuses = []

        with patch("src.domains.runtime.engine.service.enqueue_task", side_effect=_fake_enqueue),              patch("src.api.session_store.get_or_create_agent_session",
                   return_value={"id": "sess-287"}),              patch("src.kernel.prompt_builder._resolve_server_url", return_value="http://srv"),              patch.object(scheduler, "_update_execution_result",
                          side_effect=lambda *a, **k: statuses.append(a)):
            scheduler._execute_autopilot_remote(
                repo_key="gitcode:org/test287", task=task, exec_id=998287,
                agent_type="issue", skill_name=skill_name, engine_id=1,
                backend="", inst_name="opencode-1", ws="/tmp/ws287",
                prompt="p", repo_token="", agent_display_name="bot",
                env_extra={}, repository="org/test287", evt={})
        return captured, statuses

    def test_user_scope_skill_not_preresolved(self):
        """Issue #4040：仅 user 档同名技能不再被 autopilot 预解析（禁个人档）。"""
        u, uname = _mk_user()
        sname = f"usk_{uuid.uuid4().hex[:6]}"
        try:
            _mk_user_skill(u["id"], sname)
            task = {"created_by": u["id"], "engine_runtime_ids": ""}
            captured, statuses = self._run_remote(task, sname)
            assert captured.get("skill_id") == 0, (
                f"user 档不应被预解析，got {captured.get('skill_id')}")
            assert captured.get("allow_user") is False, (
                "Autopilot 入队必须透传 allow_user=False，避免 service 按名回退绑定个人档")
            assert captured.get("user_id") == u["id"], "user_id 写任务创建者（Issue #432）"
            assert captured.get("skill") == sname
            assert "dispatched" in [s[1] for s in statuses], statuses
        finally:
            _cleanup(uname)

    def test_enqueue_persists_zero_for_user_only_skill(self):
        """端到端：入队按名回退同口径 allow_user=False → agent_tasks.skill_id 落 0。

        QA R2-③ 回归：仅校验 scheduler 入参不够——service.enqueue_task 在
        skill_id=0 时默认 allow_user=True 会按名重新解析并写回个人档 id。
        """
        u, uname = _mk_user()
        sname = f"usk_e2e_{uuid.uuid4().hex[:6]}"
        task_id = None
        try:
            _mk_user_skill(u["id"], sname)
            from src.domains.runtime.engine import service as svc
            task_id = svc.enqueue_task(
                agent_session_id="sess-287-e2e", runtime_id=1, prompt="p",
                event_type="autopilot_event", account="org/test287",
                user_id=u["id"], repo_key="gitcode:org/test287",
                agent_type="issue", skill=sname, skill_id=0, allow_user=False)
            assert task_id, "入队应成功（降级不阻断）"
            with db_lock:
                row = db.cursor().execute(
                    "SELECT skill_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            assert row is not None
            assert int(row[0] or 0) == 0, (
                f"同名 user 技能不得写回任务行，got skill_id={row[0]!r}")
        finally:
            if task_id:
                with db_lock:
                    db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
                    db.commit()
            _cleanup(uname)

    def test_repo_scope_wins_over_same_name_user(self):
        """同名 repo + user → repo 档优先（allow_user=False）。"""
        u, uname = _mk_user()
        sname = f"rsk4040_{uuid.uuid4().hex[:6]}"
        rk = "gitcode:org/test287"
        try:
            _mk_user_skill(u["id"], sname)
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO skill (skill_name, agent_type, scope, owner_id, is_active) "
                    "VALUES (?,?, 'repo', ?, 1)", (sname, "issue", rk))
                sid_r = c.lastrowid
                db.commit()
            task = {"created_by": u["id"], "engine_runtime_ids": ""}
            captured, _ = self._run_remote(task, sname)
            assert captured.get("skill_id") == sid_r
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
                db.commit()
            _cleanup(uname)

    def test_unresolvable_skill_degrades_without_blocking(self):
        """解析不中 → skill_id=0 + warning，任务仍入队不阻断。"""
        u, uname = _mk_user()
        try:
            task = {"created_by": u["id"], "engine_runtime_ids": ""}
            captured, statuses = self._run_remote(task, "no_such_skill_287xyz")
            assert captured.get("skill_id") == 0
            assert captured.get("user_id") == u["id"]
            assert "dispatched" in [s[1] for s in statuses], "降级不得阻断入队"
        finally:
            _cleanup(uname)

    def test_missing_created_by_still_enqueues(self):
        """历史任务 created_by 为空 → 与旧行为一致（skill_id=0）照常入队。"""
        captured, statuses = self._run_remote(
            {"created_by": 0, "engine_runtime_ids": ""}, "some_skill_287")
        assert captured.get("skill_id") == 0
        assert "dispatched" in [s[1] for s in statuses]

    def test_repo_and_official_scope_regression(self):
        """回归：repo scope 命中路径不受 created_by 传参影响。"""
        u, uname = _mk_user()
        sname = f"rsk_{uuid.uuid4().hex[:6]}"
        rk = "gitcode:org/test287"
        try:
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO skill (skill_name, agent_type, scope, owner_id, is_active) "
                    "VALUES (?,?, 'repo', ?, 1)", (sname, "issue", rk))
                db.commit()
            sid = user_db.resolve_skill_id(sname, repo_key=rk, user_id=u["id"])
            assert sid and sid > 0, "repo scope 应命中"
            task = {"created_by": u["id"], "engine_runtime_ids": ""}
            captured, _ = self._run_remote(task, sname)
            assert captured.get("skill_id") == sid
            assert captured.get("user_id") == u["id"]
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
                db.commit()
            _cleanup(uname)

class TestClaimSkillMaterializationScope:
    """Issue #4040: claim 物化/zip 必须沿用任务持久化的 allow_user 口径。"""

    @staticmethod
    def _ensure_skill_allow_user_column():
        from src.domains.runtime.engine import service as _svc
        from src.domains.runtime.migrations.skill_allow_user_column import (
            add_skill_allow_user_column,
        )

        add_skill_allow_user_column()
        _svc._TABLE_COLS_CACHE.clear()

    def test_claim_and_zip_do_not_hit_user_scope(self):
        """端到端：agent_tasks.skill_id==0 且 claim skill_key/zip 不命中 user 档。"""
        self._ensure_skill_allow_user_column()
        u, uname = _mk_user()
        sname = f"claim4040_{uuid.uuid4().hex[:6]}"
        user_key = f"user/{u['id']}/{sname}.zip"
        repo_key = "gitcode:org/test287"
        task_id = None
        sid_u = None
        try:
            sid_u = _mk_user_skill(u["id"], sname)
            with db_lock:
                db.cursor().execute(
                    "UPDATE skill SET file_path=? WHERE id=?", (user_key, sid_u))
                db.commit()

            from src.domains.runtime.engine import service as svc
            task_id = svc.enqueue_task(
                agent_session_id="sess-4040-claim", runtime_id=1, prompt="p",
                event_type="autopilot_event", account="org/test287",
                user_id=u["id"], repo_key=repo_key, agent_type="",
                skill=sname, skill_id=0, allow_user=False)
            assert task_id, "入队应成功"
            task = svc.get_task(task_id)
            assert task, "任务行应可读"
            assert int(task.get("skill_id") or 0) == 0, (
                "场景/自动化任务行不得因按名回退写回个人档 id")
            assert task.get("skill_allow_user") is not None, (
                "allow_user 口径必须随任务持久化")
            assert int(task.get("skill_allow_user") or 0) == 0, (
                "任务行必须记录 allow_user=False 口径")

            from src.domains.runtime.routes import runtime as runtime_mod

            class _FakeStorage:
                def temporary_url(self, key, expires=0):
                    return f"url:{key}"

            with patch("src.domains.runtime.storage.get_storage",
                       return_value=_FakeStorage()):
                runtime_mod._attach_skill_obs(task)
            assert "skill_key" not in task, (
                "claim 物化不得命中同名 user 档，"
                f"got skill_key={task.get('skill_key')!r}")

            captured = {}

            def _fake_zip(key):
                captured["key"] = key
                return b"zip"

            with patch.object(svc, "get_task", return_value=task), \
                    patch("src.domains.runtime.storage.get_skill_zip_bytes",
                          side_effect=_fake_zip), \
                    pytest.raises(Exception) as ei:
                runtime_mod.runtime_task_skill_zip(task_id, credential_id=1)
            assert getattr(ei.value, "status_code", None) == 404, (
                "无 repo/official 同名技能时 zip 应 404，而不是命中 user 档")
            assert captured.get("key") != user_key, (
                f"skill-zip 不得命中 user 档，got {captured.get('key')!r}")

            # 对照：显式 allow_user=True（历史 chat 口径）仍命中个人档，证明用例有效。
            task_allow = dict(task)
            task_allow["skill_allow_user"] = 1
            with patch("src.domains.runtime.storage.get_storage",
                       return_value=_FakeStorage()):
                runtime_mod._attach_skill_obs(task_allow)
            assert task_allow.get("skill_key") == user_key
        finally:
            with db_lock:
                if task_id:
                    db.cursor().execute(
                        "DELETE FROM agent_tasks WHERE id=?", (task_id,))
                if sid_u:
                    db.cursor().execute("DELETE FROM skill WHERE id=?", (sid_u,))
                db.commit()
            _cleanup(uname)
