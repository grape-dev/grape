"""Issue #5165：活跃度双轨（进程存活 + 结构化心跳）与分档超时策略回归。

覆盖 Spec Acceptance Criteria：
1. 进程存活 + 周期心跳 → 不判静默终止（心跳事件被上报）；
2. 完全无输出且无心跳 → 仍按 -9 口径终止；
3. 分档超时倍率表与 timeout_policy 单一来源；
4. 旧 worker（无心跳字段）回退 stdout 口径，不误杀；
5. 超时收尾 progress_snapshot（worktree diff / todo）可落盘续跑。
"""
import io
import os
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import timeout_policy as tp
from src.domains.runtime.engine import task_activity
from src.domains.runtime.engine.checkpoint import TaskCheckpoint


# ── 档位与倍率 ────────────────────────────────────────────────

class TestTierResolution:
    def test_skill_coding_is_max(self):
        tier, src = tp.resolve_tier({"skill": "coding"}, cfg={}, env={})
        assert tier == "max"
        assert src == "skill:coding"

    def test_task_env_explicit_tier_wins(self):
        tier, src = tp.resolve_tier(
            {"skill": "coding", "env": {"RUNTIME_TIMEOUT_TIER": "max"}},
            cfg={}, env={})
        assert tier == "max"
        assert src == "task-env"

    def test_unknown_defaults_to_standard(self):
        tier, src = tp.resolve_tier({"skill": "unknown-skill"}, cfg={}, env={})
        assert tier == "standard"
        assert src == "default"

    def test_custom_skill_inherits_agent_type_qa(self):
        """自定义 QA skill（如 atomic-pr-qa）未命中映射表 → agent_type 兜底 long(3600)。"""
        tier, src = tp.resolve_tier(
            {"skill": "atomic-pr-qa", "agent_type": "qa"}, cfg={}, env={})
        assert tier == "long"
        assert src == "agent:qa"

    def test_custom_skill_inherits_agent_type_coding(self):
        tier, src = tp.resolve_tier(
            {"skill": "coding-mattpocock", "agent_type": "coding"}, cfg={}, env={})
        assert tier == "max"
        assert src == "agent:coding"

    def test_custom_skill_inherits_agent_type_sre(self):
        tier, src = tp.resolve_tier(
            {"skill": "deploy-cli", "agent_type": "sre"}, cfg={}, env={})
        assert tier == "long"
        assert src == "agent:sre"

    def test_agent_type_fallback_loses_to_scene_config(self):
        tier, src = tp.resolve_tier(
            {"skill": "atomic-pr-qa", "agent_type": "qa", "scene_id": "s-1"},
            cfg={"per_scene_tier": {"s-1": "xlong"}}, env={})
        assert tier == "xlong"
        assert src == "scene:s-1"

    def test_process_env_does_not_override_skill_or_agent(self):
        """部署级进程 env 是兜底，不得旁路 skill 映射与 agent_type 兜底。"""
        tier, src = tp.resolve_tier(
            {"skill": "coding", "agent_type": "coding"},
            cfg={}, env={"RUNTIME_TIMEOUT_TIER": "long"})
        assert (tier, src) == ("max", "skill:coding")
        tier, src = tp.resolve_tier(
            {"skill": "atomic-pr-qa", "agent_type": "qa"},
            cfg={}, env={"RUNTIME_TIMEOUT_TIER": "standard"})
        assert (tier, src) == ("long", "agent:qa")

    def test_process_env_is_last_resort_before_standard(self):
        tier, src = tp.resolve_tier(
            {"skill": "unknown-skill", "agent_type": "unknown-agent"},
            cfg={}, env={"RUNTIME_TIMEOUT_TIER": "xlong"})
        assert (tier, src) == ("xlong", "env")

    def test_autopilot_task_gets_max_tier_7200(self):
        """自动化任务（scheduler 注入 RUNTIME_TIMEOUT_TIER=max）→ 7200s。"""
        p = tp.resolve_policy(
            {"agent_type": "issue", "skill": "autopilot-report",
             "env": {"RUNTIME_TIMEOUT_TIER": "max"}},
            cfg={}, env={})
        assert p["tier"] == "max"
        assert p["task_timeout"] == 7200.0
        assert p["silent_window"] == 2400.0

    def test_autopilot_dispatch_injects_max_tier(self):
        """源级守卫：setdefault 参数为常量，且位于 custom_fields 合并之后。

        用 AST 而非字符串匹配，避免重构/引号变化造成假红；顺序断言保证运维用
        同名 custom_field 显式降档/升档时不会被默认值抢占。
        """
        import ast
        import inspect
        from src.domains.runtime.engine import scheduler as sch
        tree = ast.parse(inspect.getsource(sch._execute_autopilot_agent))
        calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "setdefault"
            and n.args
            and getattr(n.args[0], "value", None) == "RUNTIME_TIMEOUT_TIER"
        ]
        assert len(calls) == 1, "expected one RUNTIME_TIMEOUT_TIER setdefault"
        call = calls[0]
        assert [getattr(a, "value", None) for a in call.args] == [
            "RUNTIME_TIMEOUT_TIER", "max"]
        cf_if = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.If)
            and isinstance(n.test, ast.Name)
            and n.test.id == "_task_custom_fields"
        ]
        assert len(cf_if) == 1
        cf_end = cf_if[0].end_lineno or cf_if[0].lineno
        assert call.lineno > cf_end, \
            "timeout tier default must be injected after custom_fields merge"

    @pytest.mark.parametrize("tier,silent,task", [
        ("standard", 600.0, 1800.0),
        ("long", 1200.0, 3600.0),
        ("xlong", 1800.0, 5400.0),
        ("max", 2400.0, 7200.0),
    ])
    def test_tier_timeout_table(self, tier, silent, task):
        s, t, m = tp.tier_timeouts(tier)
        assert (s, t) == (silent, task)
        assert m == tp.TIER_MULTIPLIERS[tier]


# ── 心跳周期 / stale 阈值 ─────────────────────────────────────

class TestHeartbeatInterval:
    def test_default_30s(self):
        assert tp.derive_heartbeat_interval(600) == 30.0

    def test_lower_bound_10s(self):
        assert tp.derive_heartbeat_interval(600, requested=5) == 10.0

    def test_upper_bound_and_window_cap(self):
        # 请求 500 → 上限 120；silent 600/10=60 → 进一步压到 60。
        assert tp.derive_heartbeat_interval(600, requested=500) == 60.0

    def test_stale_is_3x(self):
        assert tp.derive_stale_window(30) == 90.0

    def test_policy_derives_all(self):
        p = tp.resolve_policy({"skill": "coding"}, cfg={}, env={})
        assert p["tier"] == "max"
        assert p["silent_window"] == 2400.0
        assert p["heartbeat_interval"] == 30.0
        assert p["stale_window"] == 90.0

    def test_explicit_silent_env_not_multiplied(self):
        p = tp.resolve_policy({"skill": "coding", "env": {"AGENT_SILENT_WINDOW": "700"}},
                              cfg={}, env={})
        assert p["silent_window"] == 700.0
        assert p["silent_window_source"] == "task-env"

    def test_explicit_stale_env_wins(self, monkeypatch):
        # S2：scheduler 直接取 resolve_policy 的 stale_window，须让显式
        # RUNTIME_STALE_WINDOW 生效（不被 derive_stale_window 重算覆盖）。
        monkeypatch.setenv("RUNTIME_STALE_WINDOW", "150")
        p = tp.resolve_policy({"skill": "coding"}, cfg={})
        assert p["stale_window"] == 150.0
        assert p["stale_window_source"] == "env"


# ── 双轨静默判定 ──────────────────────────────────────────────

class TestSilenceVerdict:
    def test_fresh_heartbeat_keeps_alive(self):
        v = tp.silence_verdict(silent_elapsed=700, silent_window=600,
                               last_heartbeat_age=5, heartbeat_interval=30,
                               process_alive=False)
        assert v["active"] is True
        assert v["terminate"] is False

    def test_process_alive_keeps_alive(self):
        v = tp.silence_verdict(silent_elapsed=700, silent_window=600,
                               process_alive=True)
        assert v["active"] is True

    def test_no_output_no_heartbeat_terminates(self):
        v = tp.silence_verdict(silent_elapsed=700, silent_window=600,
                               last_heartbeat_age=None, process_alive=False)
        assert v["terminate"] is True
        assert v["reason"] == "no_output_no_heartbeat"

    def test_stale_heartbeat_terminates(self):
        v = tp.silence_verdict(silent_elapsed=700, silent_window=600,
                               last_heartbeat_age=500, heartbeat_interval=30,
                               process_alive=False)
        assert v["terminate"] is True
        assert v["reason"] == "no_output_stale_heartbeat"

    def test_extension_exhausted_terminates_even_with_heartbeat(self):
        """复审 AC2：心跳/存活只能有界续期，硬上限耗尽后仍须终止（-9）。"""
        v = tp.silence_verdict(silent_elapsed=700, silent_window=600,
                               last_heartbeat_age=1, heartbeat_interval=30,
                               process_alive=True, extension_exhausted=True)
        assert v["terminate"] is True
        assert v["reason"] == "silence_extend_cap_exhausted"


# ── 旧 worker 兼容 / 任务心跳读取 ─────────────────────────────

class _HeartbeatCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, sql, params=()):
        self._sql = str(sql)
        return self

    def fetchone(self):
        return self._row


class TestTaskHeartbeatRead:
    def test_last_heartbeat_epoch_parsed(self):
        cursor = _HeartbeatCursor(("2026-11-30T15:00:00+00:00",))
        assert task_activity.last_heartbeat_epoch(cursor, "t1") is not None

    def test_missing_heartbeat_returns_none(self):
        assert task_activity.last_heartbeat_epoch(_HeartbeatCursor(None), "t1") is None

    def test_enforce_after_default_off(self):
        assert tp.heartbeat_enforce_after({}) is False
        assert tp.heartbeat_enforce_after({"HEARTBEAT_ENFORCE_AFTER": "true"}) is True


# ── AC1：进程存活 + 周期心跳 → 产出 heartbeat 事件、不被静默杀 ──

class _OneLineThenBlockStdout:
    """首个 readline 返回一行文本，之后阻塞 ~3.2s 再返回 EOF。"""

    def __init__(self, line=b""):
        self._line = line
        self._first = True

    def readline(self):
        if self._first:
            self._first = False
            return self._line
        import threading
        threading.Event().wait(3.2)
        return b""

    def settimeout(self, *_a, **_kw):
        pass


class _AliveProc:
    def __init__(self, line=b""):
        self.stdout = _OneLineThenBlockStdout(line)
        self.stderr = io.BytesIO()
        self.stdin = None
        self.returncode = 0

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


class TestExecutorHeartbeatEmission:
    def test_heartbeat_events_emitted_when_silent(self, monkeypatch):
        import subprocess
        from src.domains.runtime.engine.executor import stream_agent

        line = b'{"type":"text","text":"hello"}\n'
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AliveProc(line))
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "20")
        monkeypatch.delenv("RUNTIME_HEARTBEAT_INTERVAL", raising=False)

        events = list(stream_agent("prompt", "/tmp", session_id="",
                                   backend_name="opencode", max_exec_seconds=20))
        types = [t for t, _ in events]
        assert "heartbeat" in types, "进程存活且无输出期间应上报结构化心跳"
        dones = [d for t, d in events if t == "done"]
        assert dones and dones[0]["exit_code"] != -9


class _BlockingStdout:
    """持续无输出的 stdout：readline 阻塞到进程被终止（release）后返回 EOF。"""

    def __init__(self, release):
        self._release = release

    def readline(self):
        self._release.wait(5)
        return b""

    def settimeout(self, *_a, **_kw):
        pass

    def read(self):
        return b""

    def close(self):
        pass


class _NoOutputProc:
    """进程存活但恒无 stdout 的假进程；terminate/wait 时释放 reader。"""

    def __init__(self):
        import threading
        self._release = threading.Event()
        self.stdout = _BlockingStdout(self._release)
        self.stderr = io.BytesIO()
        self.stdin = None
        self.returncode = None
        self.pid = 99999999

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        self._release.set()
        return 0

    def terminate(self):
        self.returncode = 0
        self._release.set()

    def kill(self):
        self.returncode = -9
        self._release.set()


class TestExecutorSilentKill:
    """复审 AC2：真实 executor 级 -9 路径（此前只测未被生产调用的 silence_verdict）。"""

    def test_no_output_no_heartbeat_records_minus9(self, monkeypatch):
        import subprocess
        from src.domains.runtime.engine.executor import stream_agent

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _NoOutputProc())
        # 亚秒窗口 → 心跳被禁用（非生产量级），扩展额度 0 → 首个超窗即终止。
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "0")

        events = list(stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            env_extra={"AGENT_SILENT_WINDOW": "0.1"}, max_exec_seconds=1))
        types = [t for t, _ in events]
        assert "heartbeat" not in types, "无进程存活心跳不应上报"
        dones = [d for t, d in events if t == "done"]
        assert dones and dones[0]["exit_code"] == -9

    def test_heartbeat_does_not_bypass_extend_cap(self, monkeypatch):
        """复审 AC2：心跳周期不得无限重置静默计时，扩展额度耗尽后仍 -9。"""
        import subprocess
        import src.domains.runtime.agents.executor as ex

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _NoOutputProc())
        monkeypatch.setenv("AGENT_SILENT_EXTEND_CAP", "5")
        # 虚拟时钟：心跳窗口 20s → 周期 2s（≥1 → 启用），加速推进到额度耗尽。
        clock = [1000.0]
        monkeypatch.setattr(ex.time, "time", lambda: clock[0])
        monkeypatch.setattr(ex.time, "sleep", lambda sec: clock.__setitem__(
            0, clock[0] + float(sec)))

        events = list(ex.stream_agent(
            "prompt", "/tmp", session_id="", backend_name="opencode",
            env_extra={"AGENT_SILENT_WINDOW": "20"}, max_exec_seconds=20))
        types = [t for t, _ in events]
        assert "heartbeat" in types, "进程存活无输出期间应上报心跳"
        dones = [d for t, d in events if t == "done"]
        assert dones and dones[0]["exit_code"] == -9


# ── AC3：分档超时 fail 文案归因 ───────────────────────────────

class TestTimeoutAttribution:
    @pytest.mark.parametrize("tier,silent", [
        ("standard", 600), ("long", 1200), ("xlong", 1800), ("max", 2400),
    ])
    def test_failure_message_has_tier_silent_window_task_type(self, tier, silent):
        task = {"skill": "coding", "agent_type": "coding-cli",
                "env": {"RUNTIME_TIMEOUT_TIER": tier}}
        msg = tp.build_timeout_failure_message(task, 3600, attempts=2, retries=1, env={})
        assert "task timed out after 3600s" in msg
        assert f"tier={tier}" in msg
        assert f"silent_window={silent}s" in msg
        assert "task_type=coding-cli" in msg
        assert "(attempts: 2, retries: 1)" in msg

    def test_failure_message_task_type_falls_back_to_skill(self):
        msg = tp.build_timeout_failure_message({"skill": "qa"}, 1800, env={})
        assert "task_type=qa" in msg
        assert "tier=long" in msg

    def test_failure_message_appends_snapshot(self):
        msg = tp.build_timeout_failure_message(
            {"agent_type": "coding"}, 1800, env={},
            snapshot_text="[progress_snapshot]\nlast_step:\ndone")
        assert "[progress_snapshot]" in msg
        assert "last_step:" in msg

    def test_failure_message_marks_explicit_env_override(self):
        """M-1：显式 RUNTIME_TASK_TIMEOUT/AGENT_SILENT_WINDOW 优先且不乘档位，
        归因串必须标出这个前提，避免「tier=max + timed out after 3600」误导。"""
        msg = tp.build_timeout_failure_message(
            {"skill": "coding", "agent_type": "coding"}, 3600,
            env={"RUNTIME_TASK_TIMEOUT": "3600", "AGENT_SILENT_WINDOW": "1200"})
        assert "tier=max" in msg
        assert "overridden_by_env=RUNTIME_TASK_TIMEOUT,AGENT_SILENT_WINDOW" in msg
        clean = tp.build_timeout_failure_message(
            {"skill": "coding", "agent_type": "coding"}, 7200, env={})
        assert "overridden_by_env" not in clean

    def test_failure_message_env_none_reads_process_env(self, monkeypatch):
        """生产调用形态 env=None：os.environ 是 os._Environ 而非 dict，
        必须按 Mapping 判断，否则 overridden_by_env 永不输出（QA CS3-08）。"""
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "3600")
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "1200")
        msg = tp.build_timeout_failure_message(
            {"skill": "coding", "agent_type": "coding"}, 3600)
        assert "tier=max" in msg
        assert "overridden_by_env=RUNTIME_TASK_TIMEOUT,AGENT_SILENT_WINDOW" in msg

    def test_failure_message_no_env_tag_when_config_wins(self):
        """M-1（第4轮）：配置段优先于部署 env 时不得标 overridden_by_env。"""
        msg = tp.build_timeout_failure_message(
            {"skill": "custom-x", "agent_type": "coding"}, 7200,
            cfg={"agent_defaults": {"coding": 7200}},
            env={"RUNTIME_TASK_TIMEOUT": "3600"})
        assert "tier=max" in msg
        assert "overridden_by_env" not in msg

    def test_failure_message_no_tag_when_config_equals_env_value(self):
        """第6轮 CS1-14：配置胜出且数值恰等于部署 env 时也不得误标。"""
        msg = tp.build_timeout_failure_message(
            {"skill": "custom-x", "agent_type": "coding"}, 3600,
            cfg={"per_skill": {"custom-x": 3600}},
            env={"RUNTIME_TASK_TIMEOUT": "3600"})
        assert "overridden_by_env" not in msg

    def test_failure_message_tags_env_when_task_env_invalid(self):
        """第6轮 CS1-14：任务 env 非法、进程 env 实际胜出时仍要标出。"""
        msg = tp.build_timeout_failure_message(
            {"skill": "custom-x", "agent_type": "coding",
             "env": {"RUNTIME_TASK_TIMEOUT": "abc"}}, 3600,
            env={"RUNTIME_TASK_TIMEOUT": "3600"})
        assert "overridden_by_env=RUNTIME_TASK_TIMEOUT" in msg


# ── AC5：超时收尾 progress_snapshot ───────────────────────────

class TestProgressSnapshot:
    def test_build_snapshot_contains_fields(self, tmp_path):
        snap = tp.build_progress_snapshot(str(tmp_path), "line one\n- [ ] todo A\n",
                                          step_count=3, tool_count=2)
        assert set(snap).issuperset({"worktree_diff_stat", "todo", "last_step"})
        assert snap["step_count"] == 3
        assert any("todo A" in x for x in snap["todo"])

    def test_render_snapshot_text(self):
        txt = tp.render_progress_snapshot_text(
            {"todo": ["- [ ] x"], "last_step": "done step", "step_count": 1})
        assert "[progress_snapshot]" in txt
        assert "todo" in txt and "done step" in txt

    def test_checkpoint_persists_snapshot(self, tmp_path):
        ckpt = TaskCheckpoint("t-ac5", base_dir=str(tmp_path))
        ckpt.set_snapshot_provider(
            lambda: {"worktree_diff_stat": " 1 file changed", "todo": [], "last_step": "s"})
        ckpt.feed("text", "hello")
        assert ckpt.flush() is True
        loaded = ckpt.load()
        assert loaded and loaded.get("progress_snapshot", {}).get(
            "worktree_diff_stat") == " 1 file changed"

# ── 三轮复审：分档超时真实接入运行时 ─────────────────────────

class TestPolicyDrivesRuntimeTimeouts:
    """Spec 最差项：档位倍率必须真实驱动静默窗口与任务超时，且与归因同源。"""

    @pytest.mark.parametrize("tier,silent,task_timeout", [
        ("standard", 600.0, 1800.0),
        ("long", 1200.0, 3600.0),
        ("xlong", 1800.0, 5400.0),
        ("max", 2400.0, 7200.0),
    ])
    def test_policy_derives_silent_and_task_timeout(self, tier, silent, task_timeout):
        p = tp.resolve_policy(
            {"skill": "coding", "env": {"RUNTIME_TIMEOUT_TIER": tier}}, cfg={}, env={})
        assert p["tier"] == tier
        assert p["silent_window"] == silent
        assert p["task_timeout"] == task_timeout

    def test_explicit_task_env_wins_without_multiplier(self):
        p = tp.resolve_policy({
            "skill": "coding",
            "env": {"AGENT_SILENT_WINDOW": "700", "RUNTIME_TASK_TIMEOUT": "5000"},
        }, cfg={}, env={})
        assert p["silent_window"] == 700.0
        assert p["task_timeout"] == 5000.0
        assert p["silent_window_source"] == "task-env"
        assert p["task_timeout_source"] == "task-env"

    def test_per_repo_config_overrides_tier(self):
        p = tp.resolve_policy(
            {"skill": "coding", "repo_key": "o/r"},
            cfg={"per_repo": {"o/r": {"timeout": 4321}}}, env={})
        assert p["task_timeout"] == 4321.0
        assert p["task_timeout_source"] == "per_repo:o/r"

    def test_attribution_uses_actual_task_timeout(self):
        """fail 文案的 task_timeout 必须等于实际看门狗值（同源，不分叉）。"""
        task = {"skill": "coding", "agent_type": "coding"}
        msg = tp.build_timeout_failure_message(task, 3600, env={})
        assert "task timed out after 3600s" in msg
        assert "tier=max" in msg


# ── 三轮复审：AC5 续跑消费 progress_snapshot ─────────────────

class TestResumeUsesProgressSnapshot:
    def test_resume_context_renders_worktree_and_todo(self, tmp_path):
        ckpt = TaskCheckpoint("t-resume", base_dir=str(tmp_path))
        ckpt.record_snapshot({
            "worktree_diff_stat": " src/a.py | 2 +-",
            "todo": ["- [x] step done", "- [ ] step pending"],
            "last_step": "edited src/a.py",
            "step_count": 4, "tool_count": 3,
        })
        ckpt.feed("text", "working")
        assert ckpt.flush() is True
        ctx = ckpt.resume_context()
        assert "[progress_snapshot]" in ctx
        assert "worktree_diff_stat" in ctx and "src/a.py" in ctx
        assert "step pending" in ctx

    def test_done_snapshot_preferred_over_provider(self, tmp_path):
        ckpt = TaskCheckpoint("t-pref", base_dir=str(tmp_path))
        ckpt.set_snapshot_provider(lambda: {"last_step": "provider"})
        ckpt.record_snapshot({"last_step": "executor-done", "step_count": 7})
        assert ckpt.flush() is True
        snap = ckpt.load()["progress_snapshot"]
        assert snap["last_step"] == "executor-done"
        assert snap["step_count"] == 7

    def test_public_accessors_reflect_events(self, tmp_path):
        ckpt = TaskCheckpoint("t-acc", base_dir=str(tmp_path))
        ckpt.feed("text", "hello")
        ckpt.feed("tool_use", "bash")
        assert ckpt.recent_text() == "hello"
        assert len(ckpt.recent_events()) == 2


# ── 三轮复审：git diff 采集不阻塞事件循环 ─────────────────────

class TestSnapshotNonBlocking:
    def test_git_diff_stat_returns_immediately(self, monkeypatch, tmp_path):
        import time as _t
        import threading

        release = threading.Event()

        def _slow_run(*_a, **_kw):
            release.wait(0.5)
            raise RuntimeError("stop")

        monkeypatch.setattr(tp.subprocess, "run", _slow_run)
        start = _t.monotonic()
        out = tp.git_diff_stat_cached(str(tmp_path / "unique-cwd"))
        elapsed = _t.monotonic() - start
        assert out == ""
        assert elapsed < 0.2, "同步 subprocess 不应阻塞调用方（应走后台线程）"


# ── 四轮复审 S1：enqueue 注入不得钉死档位 ─────────────────────

class TestEnqueueDoesNotPinTiers:
    """QA S1：enqueue 注入值不得作为任务级显式覆盖，四档任务超时必须不同。"""

    @pytest.mark.parametrize("tier,expected", [
        ("standard", 1800.0),
        ("long", 3600.0),
        ("xlong", 5400.0),
        ("max", 7200.0),
    ])
    def test_four_tiers_distinct_with_enqueue_env(self, monkeypatch, tier, expected):
        from src.domains.runtime.engine import service as _svc
        # 模拟真实链路：全局配置值 7200（修复前会 setdefault 成任务级覆盖）。
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        enqueue_env = _svc._runtime_timeout_env_kv()
        assert "RUNTIME_TASK_TIMEOUT" not in enqueue_env, (
            "enqueue 不应注入任务级 RUNTIME_TASK_TIMEOUT，否则会钉死档位")
        task = {"skill": "unknown-skill",
                "env": dict(enqueue_env, RUNTIME_TIMEOUT_TIER=tier)}
        p = tp.resolve_policy(task, env={}, cfg={})
        assert p["tier"] == tier
        assert p["task_timeout"] == expected


# ── 四轮复审 S2：cfg 缺省时自动加载配置文件 ───────────────────

class TestResolvePolicyLoadsConfig:
    """QA S2：cfg=None（worker 全链路调用点）时必须加载 per_skill/per_repo。"""

    def _write_cfg(self, tmp_path):
        import json
        p = tmp_path / "task-timeout.json"
        p.write_text(json.dumps({
            "per_skill": {"coding-cli-1": 10800},
            "per_repo": {"o/r-long": 9000},
        }), encoding="utf-8")
        return p

    def test_per_skill_loaded_when_cfg_none(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import task_timeout as tt
        p = self._write_cfg(tmp_path)
        monkeypatch.setenv("GRAPE_TASK_TIMEOUT_CONFIG", str(p))
        tt._CONFIG_CACHE.update(
            {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0})
        try:
            pol = tp.resolve_policy({"skill": "coding-cli-1"}, env={})
            assert pol["task_timeout"] == 10800.0
            assert pol["task_timeout_source"] == "per_skill:coding-cli-1"
        finally:
            tt._CONFIG_CACHE.update(
                {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0})

    def test_per_repo_loaded_when_cfg_none(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import task_timeout as tt
        p = self._write_cfg(tmp_path)
        monkeypatch.setenv("GRAPE_TASK_TIMEOUT_CONFIG", str(p))
        tt._CONFIG_CACHE.update(
            {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0})
        try:
            pol = tp.resolve_policy(
                {"skill": "unknown-skill", "repo_key": "o/r-long"}, env={})
            assert pol["task_timeout"] == 9000.0
            assert pol["task_timeout_source"] == "per_repo:o/r-long"
        finally:
            tt._CONFIG_CACHE.update(
                {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0})

    def test_agent_defaults_loaded_when_cfg_none(self, monkeypatch, tmp_path):
        import json
        from src.domains.runtime.engine import task_timeout as tt
        p = tmp_path / "agent-defaults.json"
        p.write_text(json.dumps({"agent_defaults": {"coding": 7777}}),
                     encoding="utf-8")
        monkeypatch.setenv("GRAPE_TASK_TIMEOUT_CONFIG", str(p))
        tt._CONFIG_CACHE.update(
            {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0})
        try:
            pol = tp.resolve_policy(
                {"agent_type": "coding", "skill": "unknown-skill"}, env={})
            assert pol["task_timeout"] == 7777.0
            assert pol["task_timeout_source"] == "agent_defaults:coding"
        finally:
            tt._CONFIG_CACHE.update(
                {"path": None, "mtime": None, "data": {}, "loaded_at": 0.0})


# ── 后续复审 S1：注入路径读取 os.environ ─────────────────────

class TestInjectionPathProcEnv:
    """S1：注入点以 os.environ 为底叠加任务 env，避免与看门狗两套值。"""

    def test_os_environ_effective_on_injection_path(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "3600")
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "2000")
        monkeypatch.delenv("RUNTIME_STALE_WINDOW", raising=False)
        monkeypatch.delenv("RUNTIME_TIMEOUT_TIER", raising=False)
        pol = tp.resolve_policy_for_injection(
            task={"skill": "coding"}, task_env={}, cfg={})
        assert pol["task_timeout"] == 3600.0
        assert pol["task_timeout_source"] == "env"
        assert pol["silent_window"] == 2000.0
        assert pol["silent_window_source"] == "env"

    def test_injection_matches_watchdog(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "3600")
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "2000")
        monkeypatch.delenv("RUNTIME_STALE_WINDOW", raising=False)
        task = {"skill": "coding"}
        injected = tp.resolve_policy_for_injection(task=task, task_env={}, cfg={})
        watchdog = tp.resolve_policy(task=task, cfg={})  # env=None -> os.environ
        assert injected["task_timeout"] == watchdog["task_timeout"] == 3600.0
        assert injected["silent_window"] == watchdog["silent_window"] == 2000.0

    def test_task_env_overrides_os_environ(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "3600")
        pol = tp.resolve_policy_for_injection(
            task={"skill": "coding"},
            task_env={"RUNTIME_TASK_TIMEOUT": "5000"}, cfg={})
        assert pol["task_timeout"] == 5000.0

    def test_attribution_reads_os_environ(self, monkeypatch):
        """QA 五轮 AC3：归因不得以 env={} 忽略部署级 os.environ。"""
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "2000")
        monkeypatch.delenv("RUNTIME_STALE_WINDOW", raising=False)
        monkeypatch.delenv("RUNTIME_TIMEOUT_TIER", raising=False)
        task = {"skill": "coding", "agent_type": "coding"}
        msg = tp.build_timeout_failure_message(task, 7200)
        assert "task timed out after 7200s" in msg
        assert "silent_window=2000s" in msg, msg
        assert "tier=max" in msg

    def test_attribution_matches_watchdog(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "2000")
        monkeypatch.delenv("RUNTIME_STALE_WINDOW", raising=False)
        monkeypatch.delenv("RUNTIME_TIMEOUT_TIER", raising=False)
        task = {"skill": "coding", "agent_type": "coding"}
        msg = tp.build_timeout_failure_message(task, 7200)
        watchdog = tp.resolve_policy(task=task)
        assert f"silent_window={int(round(watchdog['silent_window']))}s" in msg
        assert watchdog["silent_window"] == 2000.0

    def test_apply_policy_env_single_source(self, monkeypatch):
        """QA 五轮 S2：注入块抽到 apply_policy_env，显式 env 不被覆盖。"""
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        env = {"AGENT_SILENT_WINDOW": "700"}
        pol = tp.apply_policy_env(env, task={"skill": "coding"})
        assert pol is not None
        assert env["AGENT_SILENT_WINDOW"] == "700"
        assert env["HERMES_SILENT_TIMEOUT"] == "700"
        assert env["RUNTIME_TASK_TIMEOUT"] == str(int(round(pol["task_timeout"])))
        assert env["RUNTIME_TIMEOUT_TIER"] == pol["tier"]


# ── 四轮复审 S4：git diff 缓存有界 ────────────────────────────

class TestDiffCacheBounded:
    """QA S4：_DIFF_CACHE 按 cwd 只增不减，需上限回收。"""

    def test_prune_keeps_cache_bounded(self, monkeypatch):
        monkeypatch.setattr(tp, "_DIFF_CACHE_MAX", 4)
        tp._DIFF_CACHE.clear()
        with tp._DIFF_LOCK:
            for i in range(20):
                tp._DIFF_CACHE[f"/tmp/cwd-{i}"] = (float(i), "x")
                tp._prune_diff_cache_locked()
        assert len(tp._DIFF_CACHE) <= 4
        tp._DIFF_CACHE.clear()
