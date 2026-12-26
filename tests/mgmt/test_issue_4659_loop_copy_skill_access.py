"""A9（Gate 2）/ CS3-08 回归：个人 Loop 复制的技能来源归属 + 数值配置解析边界。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.mgmt import env_knobs, skill_personal  # noqa: E402
from src.domains.mgmt.routes import scenes as S  # noqa: E402
from src.domains.mgmt.user import db as user_db  # noqa: E402


class LoopCopySkillAccessTest(unittest.TestCase):
    """A9：复制个人 Loop 只能带走调用者有权读取的技能包。

    回归背景：仓库场景允许节点显式绑定他人的个人技能；复制链路若无归属校验，
    普通成员就能把别人的个人技能整包复制进自己的个人技能仓库（QA BLOCKED）。
    """

    def _run(self, row, *, copy_skills=True, resolve=None, ensure=None,
             repo_check=None, repo_key="owner/repo", uid="user-1"):
        node = {"skill": "s1", "skill_id": int((row or {}).get("id") or 0)}
        calls = {"ensure": 0}

        def _ensure(skill_id, user):
            calls["ensure"] += 1
            if ensure is not None:
                return ensure(skill_id, user)
            return {"skill_id": int(skill_id) + 100, "copied": True}

        patches = [
            mock.patch.object(user_db, "get_skill_by_id", return_value=row),
            mock.patch.object(user_db, "resolve_skill_id", return_value=(resolve if resolve else 0)),
            mock.patch.object(skill_personal, "ensure_personal_skill", side_effect=_ensure),
        ]
        if repo_check is not None:
            from src.api import deps
            patches.append(mock.patch.object(deps, "check_repo_access", side_effect=repo_check))
        for p in patches:
            p.start()
        try:
            out = S._loop_copy_skills([node], repo_key, uid, {"id": uid}, copy_skills)
        finally:
            for p in patches:
                p.stop()
        return node, out, calls

    def test_foreign_personal_skill_is_not_copied(self):
        node, out, calls = self._run({"id": 7, "scope": "user", "owner_id": "user-2"})
        self.assertEqual(out["failed"], [{"skill": "s1", "reason": "no_access"}])
        self.assertEqual(node["skill_id"], 0, "他人的个人技能不得复制，应剥成按名引用")
        self.assertEqual(calls["ensure"], 0, "不得调用技能复制引擎")

    def test_own_personal_skill_keeps_reference(self):
        node, out, calls = self._run({"id": 7, "scope": "user", "owner_id": "user-1"})
        self.assertIn("s1", out["skipped"])
        self.assertEqual(node["skill_id"], 7)
        self.assertEqual(calls["ensure"], 0)

    def test_official_skill_keeps_reference(self):
        node, out, calls = self._run({"id": 7, "scope": "official", "owner_id": ""})
        self.assertIn("s1", out["official"])
        self.assertEqual(node["skill_id"], 7)
        self.assertEqual(calls["ensure"], 0)

    def test_repo_skill_of_source_repo_is_copied(self):
        node, out, calls = self._run({"id": 7, "scope": "repo", "owner_id": "owner/repo"})
        self.assertIn("s1", out["copied"])
        self.assertEqual(node["skill_id"], 107)
        self.assertEqual(calls["ensure"], 1)

    def test_repo_skill_of_inaccessible_repo_is_rejected(self):
        from fastapi import HTTPException

        def _deny(user, key):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "no"})

        node, out, calls = self._run({"id": 7, "scope": "repo", "owner_id": "other/repo"},
                                     repo_check=_deny)
        self.assertEqual(out["failed"], [{"skill": "s1", "reason": "no_access"}])
        self.assertEqual(node["skill_id"], 0)
        self.assertEqual(calls["ensure"], 0)

    def test_unknown_scope_is_rejected(self):
        node, out, calls = self._run({"id": 7, "scope": "weird", "owner_id": "x"})
        self.assertEqual(out["failed"], [{"skill": "s1", "reason": "no_access"}])
        self.assertEqual(calls["ensure"], 0)


class CopyJudgeBoundaryTest(unittest.TestCase):
    """CS3-08：`_may_copy_skill` 的 repo 分支必须 fail-closed（空属主不可放行）。"""

    def test_repo_skill_with_empty_owner_is_rejected(self):
        self.assertFalse(S._may_copy_skill("repo", "", "owner/repo", "user-1", {"id": "user-1"}))

    def test_repo_skill_of_source_repo_is_allowed(self):
        self.assertTrue(S._may_copy_skill("repo", "owner/repo", "owner/repo", "user-1",
                                          {"id": "user-1"}))

    def test_foreign_user_skill_is_rejected(self):
        self.assertFalse(S._may_copy_skill("user", "user-2", "owner/repo", "user-1",
                                           {"id": "user-1"}))

    def test_unknown_scope_is_rejected(self):
        self.assertFalse(S._may_copy_skill("weird", "x", "owner/repo", "user-1", {"id": "user-1"}))


class MarketSyncSkillAccessTest(unittest.TestCase):
    """A9：市场应用 sync_skills 分支与个人 Loop 复制共用同一归属判定。"""

    def _run(self, row, *, ensure=None, repo_key="owner/repo", uid="user-1"):
        node = {"skill": "s1", "skill_id": int((row or {}).get("id") or 0)}
        calls = {"ensure": 0}

        def _ensure(skill_id, target_repo, user):
            calls["ensure"] += 1
            if ensure is not None:
                return ensure(skill_id, target_repo, user)
            return {"skill_id": int(skill_id) + 100, "copied": True}

        with mock.patch.object(user_db, "get_skill_by_id", return_value=row), \
                mock.patch.object(user_db, "resolve_skill_id", return_value=0), \
                mock.patch.object(skill_personal, "ensure_repo_skill", side_effect=_ensure):
            out = S._sync_market_skills([node], repo_key, uid, {"id": uid})
        return node, out, calls

    def test_foreign_personal_skill_is_not_synced(self):
        node, out, calls = self._run({"id": 7, "scope": "user", "owner_id": "user-2"})
        self.assertEqual(calls["ensure"], 0, "不得把他人个人技能复制成仓库技能")
        self.assertEqual(node["skill_id"], 0)
        self.assertEqual(out, [{"skill": "s1", "from_scope": "user", "skill_id": 0,
                                "copied": False, "reason": "no_access"}])

    def test_own_personal_skill_is_synced(self):
        node, out, calls = self._run({"id": 7, "scope": "user", "owner_id": "user-1"})
        self.assertEqual(calls["ensure"], 1)
        self.assertEqual(node["skill_id"], 107)
        self.assertTrue(out[0]["copied"])

    def test_official_skill_is_synced(self):
        node, out, calls = self._run({"id": 7, "scope": "official", "owner_id": ""})
        self.assertEqual(calls["ensure"], 1)
        self.assertEqual(node["skill_id"], 107)

    def test_repo_skill_is_left_alone_by_the_sync_branch(self):
        """仓库档技能不参与 sync（`_rebase_scene_skill_ids` 负责跨仓失效清理）。"""
        node, out, calls = self._run({"id": 7, "scope": "repo", "owner_id": ""})
        self.assertEqual(calls["ensure"], 0)
        self.assertEqual(node["skill_id"], 7)
        self.assertEqual(out, [])


class EnvKnobsBoundaryTest(unittest.TestCase):
    """CS3-08：数值配置解析必须拒绝非有限值，不得让导入期崩溃或静默关掉过期。"""

    def test_rejects_non_finite_and_negative(self):
        for raw in ("inf", "-inf", "nan", "1e999", "-1", "abc"):
            with mock.patch.dict(os.environ, {"X_KNOB": raw}):
                self.assertIsNone(env_knobs.non_negative_number("X_KNOB"), raw)
                self.assertIsNone(env_knobs.non_negative_int("X_KNOB"), raw)

    def test_accepts_valid_values(self):
        with mock.patch.dict(os.environ, {"X_KNOB": "600"}):
            self.assertEqual(env_knobs.non_negative_number("X_KNOB"), 600.0)
            self.assertEqual(env_knobs.non_negative_int("X_KNOB"), 600)
        with mock.patch.dict(os.environ, {"X_KNOB": "1.5"}):
            self.assertEqual(env_knobs.non_negative_number("X_KNOB"), 1.5)
            self.assertIsNone(env_knobs.non_negative_int("X_KNOB"))

    def test_missing_or_blank_is_unset(self):
        os.environ.pop("X_KNOB", None)
        self.assertIsNone(env_knobs.non_negative_number("X_KNOB"))
        with mock.patch.dict(os.environ, {"X_KNOB": "  "}):
            self.assertIsNone(env_knobs.non_negative_int("X_KNOB"))