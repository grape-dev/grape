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


class LocalSkillSnapshotTest(unittest.TestCase):
    """官方技能没有对象键时，从 .grape/skills 快照打包（市场技能才能被冻结成仓库技能）。"""

    def test_zip_from_local_skill_dir_packs_skill_md(self):
        import tempfile
        from pathlib import Path
        import zipfile, io
        from unittest import mock as _mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "vod" / "feedback-loop" / "vod-cli"
            (root / "references").mkdir(parents=True)
            (root / "SKILL.md").write_text("# vod-cli\n", encoding="utf-8")
            (root / "references" / "runbook.md").write_text("x", encoding="utf-8")
            with _mock.patch("src.kernel.config.SKILLS_DIR", td):
                payload = skill_personal._zip_from_local_skill_dir(
                    {"skill_name": "vod-cli", "skill_path": "vod/feedback-loop/vod-cli"})
        self.assertTrue(payload)
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            names = zf.namelist()
        self.assertIn("SKILL.md", names)
        self.assertIn("references/runbook.md", names)

    def test_zip_returns_empty_when_snapshot_missing(self):
        from unittest import mock as _mock
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with _mock.patch("src.kernel.config.SKILLS_DIR", td):
                payload = skill_personal._zip_from_local_skill_dir(
                    {"skill_name": "no-such-skill", "skill_path": "x/y/no-such-skill"})
        self.assertEqual(payload, b"")

    def test_ensure_scope_does_not_write_empty_package(self):
        """无对象键 + 无本地快照 → 明确失败，不写空对象（历史 bug：0 字节技能包）。"""
        row = {"id": 999, "skill_name": "no-pkg", "scope": "official",
               "skill_path": "x/y/no-pkg", "agent_type": "coding", "description": ""}
        with mock.patch("src.domains.mgmt.user.db.get_skill_by_id", return_value=row), \
                mock.patch("src.domains.mgmt.user.db.get_skill_object_key", return_value=""), \
                mock.patch("src.domains.mgmt.user.db.upsert_skill_obs") as up, \
                mock.patch.object(skill_personal, "_zip_from_local_skill_dir", return_value=b""):
            out = skill_personal.ensure_repo_skill(999, "gitcode:o/r", {"id": "u1"})
        self.assertEqual(out["skill_id"], 0)
        self.assertEqual(out["reason"], "source_object_missing")
        up.assert_not_called()



class PersonalSceneVisibilityTest(unittest.TestCase):
    """QA A9（PR #4659）：按 market_id 的读/用入口必须收敛到同一属主守卫。"""

    def test_non_owner_read_is_404(self):
        scene = {"scope": "user", "source_user_id": "owner-1"}
        with self.assertRaises(HTTPException) as ctx:
            S._ensure_scene_readable(scene, {"id": "other"})
        self.assertEqual(ctx.exception.status_code, 404)

    def test_owner_read_passes(self):
        S._ensure_scene_readable({"scope": "user", "source_user_id": "owner-1"}, {"id": "owner-1"})

    def test_repo_and_official_scenes_are_not_owner_gated(self):
        for scope in ("official", "repo", "org"):
            S._ensure_scene_readable({"scope": scope, "source_user_id": ""}, {"id": "any"})


class AiFillJobTest(unittest.TestCase):
    """QA A4（PR #4659）：AI 填写是异步作业，提交立即返回 job_id，轮询取结果。"""

    def test_submit_returns_job_id_and_result_becomes_done(self):
        from src.domains.mgmt import scene_ai_jobs

        job_id = scene_ai_jobs.submit(lambda: {"display_name": "x"})
        self.assertTrue(job_id)
        for _ in range(50):
            payload = scene_ai_jobs.result(job_id)
            if payload and payload["status"] == "done":
                break
            import time as _t
            _t.sleep(0.02)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["result"], {"display_name": "x"})

    def test_failed_job_reports_error_text(self):
        from src.domains.mgmt import scene_ai_jobs

        def _boom():
            raise RuntimeError("model down")

        job_id = scene_ai_jobs.submit(_boom)
        for _ in range(50):
            payload = scene_ai_jobs.result(job_id)
            if payload and payload["status"] == "failed":
                break
            import time as _t
            _t.sleep(0.02)
        self.assertEqual(payload["status"], "failed")
        self.assertIn("model down", payload["error"])

    def test_unknown_job_returns_none(self):
        from src.domains.mgmt import scene_ai_jobs
        self.assertIsNone(scene_ai_jobs.result("nope"))


class AuditEventTypesTest(unittest.TestCase):
    """QA C3（PR #4659）：三条复制类业务审计必须登记在白名单，否则写入即被丢弃。"""

    def test_copy_event_types_registered(self):
        from src.domains.mgmt.auth import audit
        for et in ("scene_copied_to_personal", "skill_copied_to_personal",
                   "skill_copied_to_repo", "skill_copied_to_user"):
            self.assertIn(et, audit.EVENT_TYPES)


if __name__ == "__main__":
    unittest.main()