"""个人 Loop 仓库：复制到个人仓库 / 个人 Loop 编辑删除 / 个人技能移交 的纯逻辑守卫。

需求口径（Loop → 个人 Loop 仓库）：
1. 市场 tab 增加「个人 Loop 仓库」，与「Loop 市场」并列且不含精选；
2. 个人 Loop 详情支持编辑信息（含 AI 快速编辑）与删除；
3. 复制到个人仓库时：官方市场技能保持引用，仓库/个人技能补同名个人技能（同名已存在跳过）；
4. 个人 Loop 只有属主可编辑/删除。

本文件只覆盖纯函数（不触库/不触网络），端到端行为由 3014 环境实测验证。
"""
import io
import json
import os
import sys
import threading
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi import HTTPException  # noqa: E402

from src.domains.mgmt import skill_personal  # noqa: E402
from src.domains.mgmt.routes import scenes as S  # noqa: E402


class PersonalNameTest(unittest.TestCase):
    """B2（PR #4659 第 10 轮）：截断/候选上界来自配置，未配置时不发明数字。"""

    def setUp(self):
        self._max, self._tries = S.PERSONAL_LOOP_NAME_MAX, S.PERSONAL_LOOP_NAME_TRY_MAX

    def tearDown(self):
        S.PERSONAL_LOOP_NAME_MAX, S.PERSONAL_LOOP_NAME_TRY_MAX = self._max, self._tries

    def test_free_name_keeps_base_when_unused(self):
        self.assertEqual(S._free_personal_name("通用开发", set()), "通用开发")

    def test_unconfigured_keeps_source_name_untruncated(self):
        S.PERSONAL_LOOP_NAME_MAX, S.PERSONAL_LOOP_NAME_TRY_MAX = None, None
        self.assertEqual(S._free_personal_name("x" * 60, set()), "x" * 60)

    def test_unconfigured_conflict_falls_back_to_random_suffix(self):
        S.PERSONAL_LOOP_NAME_MAX, S.PERSONAL_LOOP_NAME_TRY_MAX = None, None
        got = S._free_personal_name("通用开发", {"通用开发"})
        self.assertRegex(got, r"^通用开发-[0-9a-f]{4}$")
        self.assertNotIn(got, {"通用开发"})

    def test_configured_candidates_apply_truncation(self):
        S.PERSONAL_LOOP_NAME_MAX, S.PERSONAL_LOOP_NAME_TRY_MAX = 40, 200
        self.assertEqual(S._free_personal_name("通用开发", {"通用开发"}), "通用开发-copy")
        self.assertEqual(S._free_personal_name("通用开发", {"通用开发", "通用开发-copy"}),
                         "通用开发-copy3")
        self.assertEqual(len(S._free_personal_name("x" * 60, set())), 40)

    def test_empty_base_falls_back_to_structural_name(self):
        self.assertEqual(S._free_personal_name("", set()), "loop")
        self.assertEqual(S._free_personal_name("   ", {"loop"})[:4], "loop")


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

    def test_find_personal_skill_returns_existing_id(self):
        # 行为断言：能命中属主的同名个人技能即返回其 id（不锁内部查询名）
        with mock.patch("src.domains.runtime.public.read_one_any",
                        return_value=("108",)):
            self.assertEqual(skill_personal.find_personal_skill("regression-gate", {"id": "u1"}), 108)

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


class DstKeyTest(unittest.TestCase):
    """N3 回归守卫：目标对象键必须是合法非空字符串（曾经只剩 docstring，返回 None）。"""

    def test_dst_key_is_valid_string_per_scope(self):
        import src.domains.mgmt.skill_personal as sp

        uid = "d19c6643-d7db-41cd-84b1-07d59ccae889"
        user_key = sp._dst_key_for("user", uid, "regression-gate")
        repo_key = sp._dst_key_for("repo", "gitcode:qa/loop-repo", "regression-gate")
        for key in (user_key, repo_key):
            self.assertIsInstance(key, str)
            self.assertTrue(key.strip(), "对象键不能为空（否则 storage 直接拒绝并 500）")
            self.assertTrue(key.endswith(".zip"), key)
        self.assertIn("/skills/custom/", user_key)
        self.assertIn("/skills/repo/", repo_key)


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

    def test_prune_never_evicts_running_jobs(self):
        """CS7-07：超限淘汰只挑终态，进行中的作业必须保留（否则线程回来找不到登记项）。

        B2（第 10 轮）：并发/排队改成配置项后，本用例显式给出容量（未配置时默认串行
        且不排队，第 2 条提交就会被 429 拒），再验证淘汰只挑终态。
        """
        from src.domains.mgmt import scene_ai_jobs

        gate = threading.Event()

        def _slow():
            gate.wait(timeout=5)
            return {"ok": True}

        saved = (scene_ai_jobs.JOB_MAX_RUNNING, scene_ai_jobs.JOB_MAX_PENDING,
                 scene_ai_jobs.JOB_MAX_ENTRIES)
        scene_ai_jobs.JOB_MAX_RUNNING, scene_ai_jobs.JOB_MAX_PENDING = 3, 3
        try:
            running_ids = [scene_ai_jobs.submit(_slow) for _ in range(3)]
            scene_ai_jobs.JOB_MAX_ENTRIES = 1  # 强制触发淘汰
            for _ in range(3):
                scene_ai_jobs.submit(lambda: {"ok": True})
            for jid in running_ids:
                self.assertIsNotNone(scene_ai_jobs.result(jid))
        finally:
            (scene_ai_jobs.JOB_MAX_RUNNING, scene_ai_jobs.JOB_MAX_PENDING,
             scene_ai_jobs.JOB_MAX_ENTRIES) = saved
            gate.set()
        for _i in range(80):
            if all((scene_ai_jobs.result(j) or {}).get("status") == "done" for j in running_ids):
                break
            import time as _t
            _t.sleep(0.02)
        self.assertEqual(scene_ai_jobs.result(running_ids[0])["status"], "done")

    def test_submit_rejects_when_queue_is_full(self):
        """CS7-07：并发+排队超限必须明确拒绝（Busy → 429），而不是无界堆线程。"""
        from src.domains.mgmt import scene_ai_jobs

        limit = scene_ai_jobs._running_limit() + scene_ai_jobs._pending_limit()
        gate = threading.Event()
        accepted = []
        with mock.patch.object(scene_ai_jobs, "_live_locked", return_value=limit):
            with self.assertRaises(scene_ai_jobs.Busy):
                scene_ai_jobs.submit(lambda: None)
        gate.set()
        self.assertEqual(accepted, [])


class SkillPackageTest(unittest.TestCase):
    """CS1-14：zip 清单解析只有一份实现，两处调用口径一致（去公共顶层目录）。"""

    def test_shared_helper_strips_common_top_dir(self):
        from src.domains.mgmt.skill_pkg import list_zip_entries
        from src.domains.mgmt.routes.skills import _list_zip_entries

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("my-skill/SKILL.md", "x")
            zf.writestr("my-skill/refs/a.md", "yy")
        payload = buf.getvalue()
        expected = [("SKILL.md", 1), ("refs/a.md", 2)]
        self.assertEqual(list_zip_entries(payload), expected)
        self.assertEqual(_list_zip_entries(payload), expected)

    def test_personal_copy_uses_same_listing(self):
        """个人复制写出的 skill_files 路径与上传侧同口径（不能带 my-skill/ 前缀）。"""
        from src.domains.mgmt.skill_personal import _zip_entries
        from src.domains.mgmt.skill_pkg import list_zip_entries

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("my-skill/SKILL.md", "x")
        self.assertEqual(_zip_entries(buf.getvalue()), list_zip_entries(buf.getvalue()))


class CopyConcurrencyTest(unittest.TestCase):
    """CS7-10 / CS4-22：同名复制靠「进程内同名锁 + 回滚前确认键无主」防误删。

    不变量：
    - 并发同名只有一个请求真正写入（另一个命中 exists）；
    - 锁条目用完即清理，不会随复制次数累积（锁字典泄漏已修）；
    - 回滚只在目标作用域里仍没有同名行时才删对象。
    """

    @staticmethod
    def _fake_storage(saves, deletes):
        class _S:
            def save_bytes(self, key, payload):
                saves.append(key)

            def read_bytes(self, key):
                return b""

            def delete_object(self, key):
                deletes.append(key)

        return _S()

    def test_concurrent_copy_creates_one_skill(self):
        import threading as _th

        import src.domains.mgmt.skill_personal as sp

        row = {"skill_name": "regression-gate", "agent_type": "agent",
               "description": "d", "category_id": 3}
        created = []
        lock = _th.Lock()

        def _upsert(scope, owner, name, *_a, **_kw):
            with lock:
                if created:
                    return 0  # 唯一约束冲突
                created.append(name)
                return 108

        def _find(_name, _user):
            with lock:
                return 108 if created else 0

        saves, deletes = [], []
        with mock.patch.object(sp, "find_personal_skill", side_effect=_find), \
                mock.patch("src.domains.mgmt.user.db.get_skill_by_id", return_value=dict(row)), \
                mock.patch("src.domains.runtime.public.get_skill_storage",
                           return_value=self._fake_storage(saves, deletes)), \
                mock.patch.object(sp, "_read_source_payload", return_value=b"zipbytes"), \
                mock.patch("src.domains.mgmt.user.db.upsert_skill_obs", side_effect=_upsert), \
                mock.patch.object(sp, "_write_skill_detail"), \
                mock.patch.object(sp, "_announce_copy"), \
                mock.patch("src.domains.runtime.public.read_one_any", return_value=(None,)):
            uid = "d19c6643-d7db-41cd-84b1-07d59ccae889"  # skill_key 校验要求合法 user id
            results = []

            def _run():
                results.append(sp._ensure_skill_in_scope(7, "user", uid, {"id": uid}))

            threads = [_th.Thread(target=_run, name=f"copy-{i}") for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(len(results), 2)
        self.assertEqual(len(created), 1, "同名复制只能写一次归属行")
        self.assertEqual(sorted(r["copied"] for r in results), [False, True])
        self.assertEqual(deletes, [], "命中 exists 的分支不应删除对象")
        self.assertEqual(sp._LOCKS, {}, "锁条目用后必须清理（不留累积）")

    def test_copy_writes_through_real_local_storage(self):
        """真存储闭环（N3 回归）：对象键必须能被 LocalStorage 接受并落盘。

        上一轮的 fake storage 不校验键，才让「_dst_key_for 返回 None」溜过去；
        这里用真实 LocalStorage 写一次，键非法会直接抛 ValueError。
        """
        import tempfile

        from src.domains.runtime.storage.local import LocalStorage
        import src.domains.mgmt.skill_personal as sp

        uid = "d19c6643-d7db-41cd-84b1-07d59ccae889"
        row = {"skill_name": "regression-gate", "agent_type": "agent",
               "description": "d", "category_id": 3}
        payload = b"PK\x03\x04fake-zip-bytes"
        with tempfile.TemporaryDirectory() as tmp:
            storage = LocalStorage(tmp)
            with mock.patch.object(sp, "find_personal_skill", return_value=0), \
                    mock.patch("src.domains.mgmt.user.db.get_skill_by_id", return_value=dict(row)), \
                    mock.patch("src.domains.runtime.public.get_skill_storage",
                               return_value=storage), \
                    mock.patch.object(sp, "_read_source_payload", return_value=payload), \
                    mock.patch("src.domains.mgmt.user.db.upsert_skill_obs", return_value=108), \
                    mock.patch.object(sp, "_write_skill_detail"), \
                    mock.patch.object(sp, "_announce_copy"), \
                    mock.patch("src.domains.runtime.public.read_one_any", return_value=(None,)):
                res = sp._ensure_skill_in_scope(7, "user", uid, {"id": uid})
            self.assertTrue(res["copied"], res)
            key = sp._dst_key_for("user", uid, "regression-gate")
            on_disk = os.path.join(tmp, *key.split("/"))
            self.assertTrue(os.path.isfile(on_disk), f"包未落盘: {on_disk}")
            with open(on_disk, "rb") as f:
                self.assertEqual(f.read(), payload)

    def test_rollback_keeps_object_when_row_exists(self):
        """回滚前发现目标作用域已有同名行 → 保留对象（并发方/既有技能正在用这个键）。"""
        import src.domains.mgmt.skill_personal as sp

        saves, deletes = [], []
        storage = self._fake_storage(saves, deletes)
        with mock.patch.object(sp, "_target_skill_id", return_value=108):
            sp._rollback_object(storage, "skills/custom/u/rg/rg.zip", skill_name="rg",
                                target_scope="user", target_owner="u", user={"id": "u"})
        self.assertEqual(deletes, [], "有主时不得删除确定性键上的对象")

    def test_rollback_deletes_when_unclaimed(self):
        import src.domains.mgmt.skill_personal as sp

        saves, deletes = [], []
        storage = self._fake_storage(saves, deletes)
        with mock.patch.object(sp, "_target_skill_id", return_value=0):
            sp._rollback_object(storage, "skills/custom/u/rg/rg.zip", skill_name="rg",
                                target_scope="user", target_owner="u", user={"id": "u"})
        self.assertEqual(deletes, ["skills/custom/u/rg/rg.zip"], "无主时清掉孤儿包")


class AuditEventTypesTest(unittest.TestCase):
    """QA C3（PR #4659）：三条复制类业务审计必须登记在白名单，否则写入即被丢弃。"""

    def test_copy_event_types_registered(self):
        from src.domains.mgmt.auth import audit
        for et in ("scene_copied_to_personal", "skill_copied_to_personal",
                   "skill_copied_to_repo", "skill_copied_to_user"):
            self.assertIn(et, audit.EVENT_TYPES)


if __name__ == "__main__":
    unittest.main()