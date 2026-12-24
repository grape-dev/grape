"""个人 Loop 仓库：复制到个人仓库 / 个人 Loop 编辑删除 / 个人技能移交 的纯逻辑守卫。

需求口径（Loop → 个人 Loop 仓库）：
1. 市场 tab 增加「个人 Loop 仓库」，与「Loop 市场」并列且不含精选；
2. 个人 Loop 详情支持编辑信息（含 AI 快速编辑）与删除；
3. 复制到个人仓库时：官方市场技能保持引用，仓库/个人技能补同名个人技能（同名已存在跳过）；
4. 个人 Loop 只有属主可编辑/删除。

本文件只覆盖纯函数（不触库/不触网络），端到端行为由 3014 环境实测验证。
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi import HTTPException  # noqa: E402

from src.domains.mgmt import skill_personal  # noqa: E402
from src.domains.mgmt.routes import scenes as S  # noqa: E402


class PersonalNameTest(unittest.TestCase):
    def test_free_name_keeps_base_when_unused(self):
        self.assertEqual(S._free_personal_name("通用开发", set()), "通用开发")

    def test_free_name_suffixes_when_taken(self):
        self.assertEqual(S._free_personal_name("通用开发", {"通用开发"}), "通用开发-copy")
        self.assertEqual(S._free_personal_name("通用开发", {"通用开发", "通用开发-copy"}),
                         "通用开发-copy3")

    def test_free_name_fallback_for_empty_and_long_base(self):
        self.assertEqual(S._free_personal_name("", set()), "loop")
        self.assertEqual(len(S._free_personal_name("x" * 60, set())), 40)


class PersonalTagsTest(unittest.TestCase):
    def test_tags_normalized_to_json_string(self):
        encoded = S._personal_tags([{"name": "skill", "source": "auto"},
                                    {"name": "grape-cli", "source": "auto"}])
        self.assertIsInstance(encoded, str)
        names = [t["name"] for t in json.loads(encoded)]
        self.assertEqual(names, ["skill", "grape-cli"])

    def test_empty_tags_stay_empty_string(self):
        self.assertEqual(S._personal_tags(""), "")
        self.assertEqual(S._personal_tags(None), "")


class PersonalSceneOwnerTest(unittest.TestCase):
    def test_personal_scene_rejects_non_owner(self):
        scene = {"scope": "user", "source_user_id": "owner-1"}
        with self.assertRaises(HTTPException) as ctx:
            S._require_personal_scene_owner(scene, {"id": "other"}, "编辑")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_personal_scene_allows_owner(self):
        scene = {"scope": "user", "source_user_id": "owner-1"}
        S._require_personal_scene_owner(scene, {"id": "owner-1"}, "编辑")

    def test_repo_scene_not_guarded_here(self):
        S._require_personal_scene_owner({"scope": "repo", "source_user_id": "x"}, {"id": "y"}, "编辑")


class PersonalSkillTest(unittest.TestCase):
    def test_personal_owner_prefers_user_id(self):
        self.assertEqual(skill_personal.personal_owner({"id": "uid-1", "username": "u"}), "uid-1")
        self.assertEqual(skill_personal.personal_owner({"username": "u"}), "u")
        self.assertEqual(skill_personal.personal_owner({}), "")

    def test_find_personal_skill_hits_named_query(self):
        with mock.patch("src.domains.runtime.public.read_one_any",
                        return_value=("108",)) as q:
            self.assertEqual(skill_personal.find_personal_skill("regression-gate", {"id": "u1"}), 108)
        self.assertEqual(q.call_args[0][0], "skill_id_user_owner")
        self.assertEqual(q.call_args[0][1], ("regression-gate", "u1"))

    def test_find_personal_skill_missing_returns_zero(self):
        with mock.patch("src.domains.runtime.public.read_one_any", return_value=None):
            self.assertEqual(skill_personal.find_personal_skill("nope", {"id": "u1"}), 0)
        self.assertEqual(skill_personal.find_personal_skill("", {"id": "u1"}), 0)

    def test_ensure_personal_skill_reuses_existing_without_copy(self):
        with mock.patch.object(skill_personal, "find_personal_skill", return_value=42), \
                mock.patch("src.domains.mgmt.user.db.get_skill_by_id",
                           return_value={"id": 7, "skill_name": "vod-cli", "scope": "repo"}):
            res = skill_personal.ensure_personal_skill(7, {"id": "u1"})
        self.assertEqual(res["skill_id"], 42)
        self.assertFalse(res["copied"])
        self.assertEqual(res["reason"], "exists")

    def test_ensure_personal_skill_reports_missing_skill(self):
        with mock.patch("src.domains.mgmt.user.db.get_skill_by_id", return_value=None):
            res = skill_personal.ensure_personal_skill(999, {"id": "u1"})
        self.assertEqual(res["skill_id"], 0)
        self.assertEqual(res["reason"], "missing_skill")


if __name__ == "__main__":
    unittest.main()