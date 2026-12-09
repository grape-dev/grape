"""Issue #5471：外层看门狗总预算 + 进度感知续跑回归。

覆盖 Spec Acceptance Criteria：
1. 场景 skill 后缀（如 qa-mattpocock）按前缀归一命中长任务档位，不再落到 standard/1800s；
2. 策略新增 total_budget（有总预算上限，防无限占用槽位）；
3. 持续进度 → 越过基础 task_timeout 仍续跑不判死；
4. 真静默达 silent_window → 判静默超时；
5. 总预算耗尽 → 判超时；超时终态带 phase 与最后进度。
"""
import asyncio
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import checkpoint as ckpt_mod
from src.domains.runtime.engine import timeout_policy as tp
from src.domains.runtime.engine.agent import _await_exec_with_progress


class TestSkillPrefixTier:
    @pytest.mark.parametrize("skill,key,tier", [
        ("qa-mattpocock", "qa", "long"),
        ("qa-cli-2", "qa-cli", "long"),
        ("coding-cli-2", "coding-cli", "max"),
        ("coding-cli-1", "coding-cli-1", "max"),
        ("coding", "coding", "max"),
    ])
    def test_suffix_skill_matches_prefix(self, skill, key, tier):
        assert tp.match_skill_tier(skill) == key
        got, src = tp.resolve_tier({"skill": skill}, cfg={}, env={})
        assert got == tier
        if key == skill:
            assert src == f"skill:{skill}"
        else:
            assert src == f"skill-prefix:{key}"

    def test_prefix_requires_boundary(self):
        assert tp.match_skill_tier("coder") == ""
        got, src = tp.resolve_tier({"skill": "coder"}, cfg={}, env={})
        assert (got, src) == ("standard", "default")

    def test_qa_suffix_gets_long_budget(self):
        """qa-mattpocock 修复前落 standard/1800s，修复后 long/3600s + 总预算。"""
        p = tp.resolve_policy({"skill": "qa-mattpocock"}, cfg={}, env={})
        assert p["tier"] == "long"
        assert p["task_timeout"] == 3600.0
        assert p["total_budget"] == 7200.0
        assert p["total_budget_source"] == "derived"

    def test_explicit_total_budget_env(self):
        p = tp.resolve_policy(
            {"skill": "qa-mattpocock", "env": {"RUNTIME_TOTAL_BUDGET": "9000"}},
            cfg={}, env={})
        assert p["total_budget"] == 9000.0
        assert p["total_budget_source"] == "task-env"

    def test_spec_total_budget_env_name(self):
        """Spec §四 RUNTIME_TASK_TOTAL_BUDGET 与历史短名等价，任务级优先。"""
        p = tp.resolve_policy(
            {"skill": "qa-mattpocock",
             "env": {"RUNTIME_TASK_TOTAL_BUDGET": "9000"}},
            cfg={}, env={})
        assert p["total_budget"] == 9000.0
        assert p["total_budget_source"] == "task-env"

    def test_task_total_budget_beats_process_env(self):
        p = tp.resolve_policy(
            {"skill": "qa-mattpocock",
             "env": {"RUNTIME_TASK_TOTAL_BUDGET": "9000"}},
            cfg={}, env={"RUNTIME_TOTAL_BUDGET": "5000"})
        assert p["total_budget"] == 9000.0
        assert p["total_budget_source"] == "task-env"

    def test_config_total_budget(self):
        p = tp.resolve_policy({"skill": "qa-mattpocock"},
                              cfg={"total_budget": 8000}, env={})
        assert p["total_budget"] == 8000.0
        assert p["total_budget_source"] == "config"

    def test_derived_total_budget_hard_cap_4x_base(self):
        """Spec §四：派生总预算硬顶 4×基准，max 档不得到 8×（2×7200）。"""
        p = tp.resolve_policy({"skill": "unknown-skill", "env": {
            "RUNTIME_TIMEOUT_TIER": "max"}}, cfg={}, env={})
        assert p["task_timeout"] == 7200.0
        assert p["total_budget"] == 7200.0
        assert p["total_budget"] <= tp.DEFAULT_TASK_TIMEOUT_SECONDS * 4.0

    def test_total_budget_clamped_to_base(self):
        p = tp.resolve_policy(
            {"skill": "coding", "env": {"RUNTIME_TOTAL_BUDGET": "10"}},
            cfg={}, env={})
        assert p["total_budget"] == p["task_timeout"]


class TestDecideTimeoutAction:
    def test_progress_continues_past_base_budget(self):
        d = tp.decide_timeout_action(
            elapsed=2000, task_timeout=1800, total_budget=3600,
            silent_elapsed=20, silent_window=600, progress_active=True)
        assert d["action"] == "continue"
        assert d["reason"] == "progress"

    def test_true_silence_times_out_at_window(self):
        d = tp.decide_timeout_action(
            elapsed=650, task_timeout=1800, total_budget=3600,
            silent_elapsed=650, silent_window=600, progress_active=False)
        assert d["action"] == "timeout"
        assert d["reason"] == "silent_timeout"

    def test_total_budget_hard_cap(self):
        d = tp.decide_timeout_action(
            elapsed=3600, task_timeout=1800, total_budget=3600,
            silent_elapsed=20, silent_window=600, progress_active=True)
        assert d["action"] == "timeout"
        assert d["reason"] == "timeout_budget_exhausted"

    def test_no_progress_after_base_budget(self):
        d = tp.decide_timeout_action(
            elapsed=1800, task_timeout=1800, total_budget=3600,
            silent_elapsed=100, silent_window=600, progress_active=False)
        assert d["action"] == "timeout"
        assert d["reason"] == "no_progress_after_budget"

    def test_no_progress_after_budget_reachable_when_silent_gt_task(self):
        """显式把静默窗调到大于 task_timeout 时，第三类原因可达。"""
        d = tp.decide_timeout_action(
            elapsed=2000, task_timeout=1800, total_budget=3600,
            silent_elapsed=2000, silent_window=5000, progress_active=False)
        assert d["action"] == "timeout"
        assert d["reason"] == "no_progress_after_budget"

    def test_grace_within_silent_window(self):
        d = tp.decide_timeout_action(
            elapsed=100, task_timeout=1800, total_budget=3600,
            silent_elapsed=100, silent_window=600, progress_active=False)
        assert d["action"] == "continue"
        assert d["reason"] == "grace"


class TestTimeoutFailurePhase:
    def test_message_carries_phase_and_reason(self):
        msg = tp.build_timeout_failure_message(
            {"skill": "qa-mattpocock"}, 3600,
            attempts=2, retries=1, env={},
            snapshot_text="[progress_snapshot]\nlast_step:\nedited a.py",
            timeout_reason="silent_timeout")
        assert "task timed out after 3600s" in msg
        assert "phase=timeout" in msg
        assert "timeout_reason=silent_timeout" in msg
        assert "[progress_snapshot]" in msg
        assert "last_step:" in msg

    def test_message_carries_real_execution_phase(self):
        """phase 透出真实执行阶段（而非恒定 timeout），timeout 语义靠签名承载。"""
        msg = tp.build_timeout_failure_message(
            {"skill": "qa-mattpocock"}, 3600, env={},
            phase="tool_use", timeout_reason="timeout_budget_exhausted")
        assert "phase=tool_use" in msg
        assert "phase=timeout" not in msg
        assert "task timed out after 3600s" in msg
        assert "timeout_reason=timeout_budget_exhausted" in msg


class TestActivityRegistry:
    def test_record_and_clear(self):
        ckpt_mod.clear_activity("t-5471")
        assert ckpt_mod.last_activity_age("t-5471") is None
        ckpt_mod.record_activity("t-5471")
        age = ckpt_mod.last_activity_age("t-5471")
        assert age is not None and age < 1.0
        ckpt_mod.clear_activity("t-5471")
        assert ckpt_mod.last_activity_age("t-5471") is None

    def test_feed_marks_activity(self, tmp_path):
        from src.domains.runtime.engine.checkpoint import TaskCheckpoint
        ckpt_mod.clear_activity("t-5471-feed")
        c = TaskCheckpoint("t-5471-feed", base_dir=str(tmp_path))
        c.feed("text", "hello")
        assert ckpt_mod.last_activity_age("t-5471-feed") is not None
        c.clear()
        assert ckpt_mod.last_activity_age("t-5471-feed") is None

    def test_progress_age_prefers_activity_over_file_mtime(self, tmp_path, monkeypatch):
        """进程内活动登记优先于 checkpoint 文件 mtime（跨进程兜底才用文件）。"""
        from src.domains.runtime.engine.checkpoint import TaskCheckpoint
        tid = "t-5471-priority"
        monkeypatch.setenv("GRAPE_CHECKPOINT_DIR", str(tmp_path))
        ckpt_mod.clear_activity(tid)
        c = TaskCheckpoint(tid, base_dir=str(tmp_path))
        c.feed("tool_use", "run tests")
        c.flush()
        # 文件 mtime 人为设到很早；活动登记仍在 → 优先返回活动年龄（<1s）
        os.utime(c.path, (0, 0))
        age = ckpt_mod.checkpoint_progress_age(tid)
        assert age is not None and age < 1.0
        # 清理活动登记后才回退到文件 mtime（此时年龄≈当前 wall-clock）
        ckpt_mod.clear_activity(tid)
        fallback = ckpt_mod.checkpoint_progress_age(tid)
        assert fallback is not None and fallback > 100000
        c.clear()

    def test_progress_age_none_without_activity_or_file(self, tmp_path):
        tid = "t-5471-none"
        ckpt_mod.clear_activity(tid)
        from src.domains.runtime.engine import checkpoint as cp
        monkey = cp.checkpoint_path
        try:
            cp.checkpoint_path = lambda task_id, base_dir=None: os.path.join(
                str(tmp_path), "missing.json")
            assert ckpt_mod.checkpoint_progress_age(tid) is None
        finally:
            cp.checkpoint_path = monkey

    def test_feed_records_execution_phase(self, tmp_path):
        from src.domains.runtime.engine.checkpoint import TaskCheckpoint
        tid = "t-5471-phase"
        ckpt_mod.clear_activity(tid)
        c = TaskCheckpoint(tid, base_dir=str(tmp_path))
        c.feed("tool_use", "pytest")
        assert ckpt_mod.checkpoint_progress_phase(tid) == "tool_use"
        c.flush()
        snap = c.load().get("progress_snapshot") or {}
        assert snap.get("phase") == "tool_use"
        c.clear()
        assert ckpt_mod.checkpoint_progress_phase(tid) == "execution"


class TestAwaitExecWithProgress:
    @pytest.mark.asyncio
    async def test_progress_extends_past_base_timeout(self):
        async def _slow():
            await asyncio.sleep(0.25)
            return "done"

        policy = {"task_timeout": 0.05, "total_budget": 1.0,
                  "silent_window": 0.2, "progress_poll_interval": 0.01}
        got = await _await_exec_with_progress(
            _slow(), task_id="t-5471-progress", task_timeout=0.05,
            policy=policy, progress_age_provider=lambda: 0.0)
        assert got == "done"

    @pytest.mark.asyncio
    async def test_true_silence_judged_at_silent_window(self):
        async def _slow():
            await asyncio.sleep(1.0)
            return "done"

        policy = {"task_timeout": 1.0, "total_budget": 2.0,
                  "silent_window": 0.1, "progress_poll_interval": 0.01}
        with pytest.raises(asyncio.TimeoutError) as ei:
            await _await_exec_with_progress(
                _slow(), task_id="t-5471-silent", task_timeout=1.0,
                policy=policy, progress_age_provider=lambda: None)
        assert str(ei.value.args[0]) == "silent_timeout"

    @pytest.mark.asyncio
    async def test_total_budget_hard_cap(self):
        async def _slow():
            await asyncio.sleep(1.0)
            return "done"

        policy = {"task_timeout": 0.05, "total_budget": 0.15,
                  "silent_window": 0.5, "progress_poll_interval": 0.01}
        with pytest.raises(asyncio.TimeoutError) as ei:
            await _await_exec_with_progress(
                _slow(), task_id="t-5471-budget", task_timeout=0.05,
                policy=policy, progress_age_provider=lambda: 0.0)
        assert str(ei.value.args[0]) == "timeout_budget_exhausted"

    @pytest.mark.asyncio
    async def test_result_returned_before_timeout(self):
        async def _fast():
            return {"exit_code": 0, "text": "ok"}

        policy = {"task_timeout": 1.0, "total_budget": 2.0,
                  "silent_window": 1.0, "progress_poll_interval": 0.01}
        got = await _await_exec_with_progress(
            _fast(), task_id="t-5471-fast", task_timeout=1.0,
            policy=policy, progress_age_provider=lambda: None)
        assert got == {"exit_code": 0, "text": "ok"}

    @pytest.mark.asyncio
    async def test_exhausted_shared_budget_immediate_timeout(self):
        """跨 attempt 共享预算扣减为 0 → 不再给新一轮满额预算。"""
        async def _slow():
            await asyncio.sleep(1.0)
            return "done"

        policy = {"task_timeout": 1.0, "total_budget": 0.0,
                  "silent_window": 1.0, "progress_poll_interval": 0.01}
        with pytest.raises(asyncio.TimeoutError) as ei:
            await _await_exec_with_progress(
                _slow(), task_id="t-5471-shared", task_timeout=1.0,
                policy=policy, progress_age_provider=lambda: 0.0)
        assert str(ei.value.args[0]) == "timeout_budget_exhausted"


class TestCloudWorkerInnerLimit:
    """Issue #5471（QA 复审 Required）：cloud_worker 云路径内层改动须有测试触达。

    覆盖 cloud_worker.py 内层 ``_max_exec_seconds`` 由 total_budget 派生（含下限收敛）
    与云流式事件 ``record_activity`` 进度登记：此前 tests/ 无任何用例触达这两处。
    """

    @pytest.mark.parametrize("policy,base,expected", [
        ({"total_budget": 7200.0}, 3600, 7200),
        ({"total_budget": 1800.0}, 3600, 3600),   # 低于基础预算 → 抬回基础预算
        ({"total_budget": None}, 3600, 3600),      # 无总预算 → 基础预算
        ({"total_budget": "bad"}, 3600, 3600),     # 非法值 → 基础预算
        (None, 5400, 5400),                        # 策略解析失败 → 基础预算
    ])
    def test_max_exec_seconds_derives_from_total_budget(self, policy, base, expected):
        from src.domains.runtime.engine.cloud_worker import _resolve_max_exec_seconds
        assert _resolve_max_exec_seconds(policy, base) == expected

    def test_cloud_execute_task_wires_total_budget_and_activity(self):
        """_cloud_execute_task 必须用 total_budget 派生内层上限并登记流式进度。"""
        import inspect
        from src.domains.runtime.engine import cloud_worker as cw

        src = inspect.getsource(cw._cloud_execute_task)
        assert "_resolve_max_exec_seconds(_policy, _task_timeout)" in src
        assert "max_exec_seconds=_max_exec_seconds" in src
        assert ("from src.domains.runtime.engine.checkpoint import "
                "record_activity as _record_activity") in src
        assert '_record_activity(tid, phase=str(evt_type or ""))' in src
        # 回归：内层不得再用基础 task_timeout 直接作云沙箱硬上限
        assert "max_exec_seconds=_task_timeout" not in src
