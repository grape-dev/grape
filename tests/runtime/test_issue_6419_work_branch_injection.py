"""Issue #6419：派发声明开发基线 → 运行时 GRAPE_WORK_BRANCH 注入链路。

覆盖：
1. 派发侧场景环境组装以场景配置 work_branch 为唯一数据源注入 GRAPE_WORK_BRANCH；
2. 运行时读取处对注入值与场景声明做一致性校验：缺失/不一致显式告警并以声明为准，
   不回退仓库默认分支；双方均缺失时显式提示将回退默认分支；
3. 派发 → 运行时链路断言 GRAPE_WORK_BRANCH 等于声明基线。
"""
import os
import sys
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.pipeline import event_pipeline as pipe

REPO_KEY = "gitcode:octo/issue6419"


def _dispatch_env(scene_opts):
    env = {}
    with mock.patch.object(pipe, "_resolve_scene_id", return_value="scene-6419"), \
            mock.patch("src.api.session_store.get_scene_advanced_options",
                       return_value=scene_opts):
        pipe._inject_scene_env(env, REPO_KEY, "6419", "coding")
    return env


class TestDispatchInjectsDeclaredBaseline:

    def test_scene_work_branch_injected(self):
        env = _dispatch_env({"work_branch": "dev"})
        assert env["GRAPE_WORK_BRANCH"] == "dev"

    def test_no_declared_baseline_left_unset(self):
        env = _dispatch_env({"custom_fields": []})
        assert "GRAPE_WORK_BRANCH" not in env

    def test_local_sentinel_not_injected(self):
        env = _dispatch_env({"work_branch": "local-work"})
        assert "GRAPE_WORK_BRANCH" not in env

    def test_pr_subscription_override_uses_subscription_scene_baseline(self):
        """PR 订阅派发以 override 订阅场景为单一数据源，不用 Issue 场景基线。"""
        opts_by_scene = {
            "issue-scene": {"work_branch": "main"},
            "sub-scene": {"work_branch": "feature-branch"},
        }
        env = {}
        with mock.patch.object(pipe, "_resolve_scene_id", return_value="issue-scene"), \
                mock.patch("src.domains.mgmt.pipeline_config.resolve_registered_scene_id",
                           return_value="sub-scene"), \
                mock.patch("src.api.session_store.get_scene_advanced_options",
                           side_effect=lambda _rk, sid: opts_by_scene.get(sid, {})):
            pipe._inject_scene_env(env, REPO_KEY, "6419", "coding",
                                   scene_id_override="sub-scene")
        assert env["GRAPE_SCENE_ID"] == "sub-scene"
        assert env["GRAPE_WORK_BRANCH"] == "feature-branch"

    def test_scene_baseline_clears_stale_dispatch_markers(self):
        """场景声明出实际基线后，先前解析留下的缺失标记不得残留。"""
        env = {"GRAPE_WORK_BRANCH_MISSING": "1",
               "GRAPE_WORK_BRANCH_RESOLVE_FAILED": "1"}
        with mock.patch.object(pipe, "_resolve_scene_id", return_value="scene-6419"), \
                mock.patch("src.api.session_store.get_scene_advanced_options",
                           return_value={"work_branch": "dev"}):
            pipe._inject_scene_env(env, REPO_KEY, "6419", "coding")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "GRAPE_WORK_BRANCH_MISSING" not in env
        assert "GRAPE_WORK_BRANCH_RESOLVE_FAILED" not in env


class TestRuntimeConsistency:

    def _run(self, env, declared):
        with mock.patch(
                "src.domains.runtime.engine.repogit._read_scene_work_branch",
                return_value=declared), \
                mock.patch.object(ex.log, "warning") as warn:
            ex._apply_runtime_env_contract(
                env, event_type="a2a_event", repo_key=REPO_KEY,
                label="[Agent:coding] ", backend_name="opencode")
        return env, " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)

    def test_dispatch_to_runtime_injects_declared_baseline(self):
        env = _dispatch_env({"work_branch": "dev"})
        env["ISSUE_NUMBER"] = "6419"
        env, text = self._run(env, "dev")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "GRAPE_WORK_BRANCH inconsistent" not in text
        assert "GRAPE_WORK_BRANCH missing from dispatch" not in text

    def test_missing_injected_value_warns_and_uses_declared(self):
        env = {"ISSUE_NUMBER": "6419"}
        env, text = self._run(env, "dev")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "missing from dispatch" in text and "dev" in text

    def test_inconsistent_injected_value_warns_and_uses_declared(self):
        env = {"ISSUE_NUMBER": "6419", "GRAPE_WORK_BRANCH": "main"}
        env, text = self._run(env, "dev")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "inconsistent" in text and "main" in text and "dev" in text

    def test_no_declared_and_no_injected_warns_default_fallback(self):
        env = {"ISSUE_NUMBER": "6419"}
        env, text = self._run(env, "")
        assert "GRAPE_WORK_BRANCH" not in env
        assert "fall back to repo default" in text

    def test_pr_subscription_override_validates_against_subscription_scene(self):
        """PR 订阅任务按 GRAPE_SCENE_ID 的订阅场景复核，不用 Issue 场景基线。"""
        env = {"GRAPE_SCENE_ID": "sub-scene", "ISSUE_NUMBER": "6419",
               "GRAPE_WORK_BRANCH": "feature-branch"}
        with mock.patch(
                "src.domains.runtime.engine.repogit._read_scene_work_branch",
                return_value="feature-branch") as m_wb, \
                mock.patch.object(ex.log, "warning") as warn:
            ex._apply_runtime_env_contract(
                env, event_type="a2a_event", repo_key=REPO_KEY,
                label="[Agent:coding] ", backend_name="opencode")
        text = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
        assert env["GRAPE_WORK_BRANCH"] == "feature-branch"
        assert "inconsistent" not in text
        m_wb.assert_called_once_with(REPO_KEY, "6419", scene_id="sub-scene")

    def test_pr_subscription_override_rewrites_to_subscription_baseline(self):
        env = {"GRAPE_SCENE_ID": "sub-scene", "ISSUE_NUMBER": "6419",
               "GRAPE_WORK_BRANCH": "main"}
        with mock.patch(
                "src.domains.runtime.engine.repogit._read_scene_work_branch",
                return_value="feature-branch"), \
                mock.patch.object(ex.log, "warning") as warn:
            ex._apply_runtime_env_contract(
                env, event_type="a2a_event", repo_key=REPO_KEY,
                label="[Agent:coding] ", backend_name="opencode")
        text = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
        assert env["GRAPE_WORK_BRANCH"] == "feature-branch"
        assert "inconsistent" in text
        assert "main" in text and "feature-branch" in text
