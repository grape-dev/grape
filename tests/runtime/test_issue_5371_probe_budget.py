"""Issue #5371：注册后首轮引擎探测必须有界收口。

回归背景（Windows 实测，4/4 复现）：PATH 命中 hermes 时，注册后探测串行跑到
`testing hermes...` 后永久停摆——主协程被 `await asyncio.to_thread(
_probe_after_registration, ...)` 挂住，`_run_loop` 从未执行、在线态心跳从未创建，
服务端把设备判离线且 daemon（只判进程存活）无法自愈。

本文件覆盖四层修复：
1. ACP 探测原语：stdin 写入（`_send_bounded`）与 stderr 尾部（`_acp_stderr_tail`）
   全部带 deadline，裸 `proc.stderr.read()` 不再出现；
2. 进程树回收：`_terminate_proc_tree` 终止孙进程（Windows 走 taskkill /T /F，
   POSIX 走进程组信号），保证管道 EOF 可达；
3. 探测调度：`_worker_probe_once` 按总预算逐引擎收口，预算耗尽即 fail；
   注册路径 `_run_registration_probe` 用 wait_for(预算+宽限) 兜底，超时把未探
   引擎按 fail 记账后继续主循环；
4. daemon：start-worker.ps1 心跳/日志停滞看门狗（树级终止 + 重启）；
   worker 侧 `_touch_liveness_heartbeat` 提供 mtime 信号。
"""
import re
import asyncio
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

import src.domains.runtime.engine.agent as ag  # noqa: E402
import src.domains.runtime.engine.probe_dispatch as pd  # noqa: E402

POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX 进程组/管道语义断言")


class TestProbeBudgetPrimitives:
    def test_step_timeout_is_capped_by_remaining_budget(self):
        deadline = time.monotonic() + 2.0
        assert ag._probe_step_timeout(30.0, deadline) <= 2.0
        assert ag._probe_step_timeout(30.0, None) == 30.0
        assert ag._probe_step_timeout(30.0, time.monotonic() - 1) == 0.0

    def test_probe_dispatch_total_budget_env_parsing(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TOTAL_BUDGET", raising=False)
        assert pd.probe_total_budget() == pd._PROBE_TOTAL_BUDGET
        monkeypatch.setenv("RUNTIME_PROBE_TOTAL_BUDGET", "120")
        assert pd.probe_total_budget() == 120.0
        monkeypatch.setenv("RUNTIME_PROBE_TOTAL_BUDGET", "not-a-number")
        assert pd.probe_total_budget() == pd._PROBE_TOTAL_BUDGET
        monkeypatch.setenv("RUNTIME_PROBE_TOTAL_BUDGET", "5")
        assert pd.probe_total_budget() == pd._PROBE_TOTAL_BUDGET

    @POSIX
    def test_send_bounded_raises_when_child_stops_reading_stdin(self):
        """子进程不读 stdin → 管道写满时 write/flush 阻塞 → 必须在 deadline 内失败。"""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            bufsize=0, start_new_session=True,
        )
        try:
            started = time.monotonic()
            with pytest.raises(ag._ProbeIOTimeout):
                ag._send_bounded(proc, b"x" * (4 * 1024 * 1024), 0.5)
            elapsed = time.monotonic() - started
            assert elapsed < 5.0, f"_send_bounded 未在 deadline 内返回（{elapsed:.1f}s）"
        finally:
            ag._terminate_proc_tree(proc, grace=2.0)
            ag._close_proc_pipes(proc)

    @POSIX
    def test_stderr_tail_returns_within_deadline_on_live_pipe(self):
        """孙进程持写句柄时 stderr 永不 EOF；尾部读取必须有界返回。"""
        proc = subprocess.Popen(
            [sys.executable, "-c",
             "import sys,time; sys.stderr.write('probe-boom\\n'); "
             "sys.stderr.flush(); time.sleep(30)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            bufsize=0, start_new_session=True,
        )
        try:
            started = time.monotonic()
            tail = ag._acp_stderr_tail(proc, timeout=0.3)
            elapsed = time.monotonic() - started
            assert elapsed < 5.0, f"_acp_stderr_tail 阻塞（{elapsed:.1f}s）"
            assert "probe-boom" in tail
        finally:
            ag._terminate_proc_tree(proc, grace=2.0)
            ag._close_proc_pipes(proc)

    @POSIX
    def test_terminate_proc_tree_reclaims_grandchild(self, tmp_path):
        """Windows shim 形态的模型：直接子进程退出后孙进程仍存活 → 树级终止必须回收。"""
        pid_file = tmp_path / "grandchild.pid"
        script = tmp_path / "shim.py"
        script.write_text(
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            for _ in range(100):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                time.sleep(0.05)
            grandchild = int(pid_file.read_text().strip())
            ag._terminate_proc_tree(proc, grace=3.0)
            for _ in range(100):
                # `kill -0` 探测存活：用子进程 rc 表示「已消失」，避免测试里再写 try/except 吞异常
                if subprocess.run(["kill", "-0", str(grandchild)],
                                  capture_output=True).returncode != 0:
                    break
                time.sleep(0.05)
            with pytest.raises(ProcessLookupError):
                os.kill(grandchild, 0)
        finally:
            ag._terminate_proc_tree(proc, grace=1.0)
            ag._close_proc_pipes(proc)

    def test_terminate_proc_tree_windows_uses_tree_taskkill(self):
        """Windows 分支必须树级终止（taskkill /T /F），单点 terminate 回收不了孙进程。"""
        import inspect
        src = inspect.getsource(ag._terminate_proc_tree)
        assert "taskkill" in src and '"/T"' in src and '"/F"' in src
        assert "killpg" in src, "POSIX 分支应按进程组终止（start_new_session=True）"

    def test_hermes_probe_has_no_unbounded_stderr_read(self):
        import inspect
        src = inspect.getsource(ag._probe_hermes_acp_once)
        assert "proc.stderr.read()" not in src, "裸 stderr.read() 会永久阻塞在 EOF 上"
        assert "_acp_stderr_tail" in src
        assert "_terminate_proc_tree" in src
        assert "_send_bounded" in src, "stdin 写入必须带 deadline"


class TestWorkerProbeBudget:
    def _engines(self, n=3):
        return [{"name": f"eng{i}", "installed": True, "cli_path": f"/bin/eng{i}"}
                for i in range(n)]

    def test_exhausted_budget_marks_every_engine_fail_without_probing(self, monkeypatch):
        engines = self._engines(3)
        monkeypatch.setattr(ag, "_discover_local_runtimes", lambda: engines)
        calls = []
        monkeypatch.setattr(ag, "_probe_engine_worker",
                            lambda *a, **kw: calls.append(a) or {"status": "ok", "latency": 1})
        monkeypatch.setattr(ag, "_attach_backend_capability", lambda r, n: r)
        ag._worker_probe_results.clear()

        started = time.monotonic()
        ag._worker_probe_once(deadline=time.monotonic() - 1.0)
        elapsed = time.monotonic() - started

        assert calls == [], "预算耗尽后不得再起探测子进程"
        assert elapsed < 2.0
        for eng in engines:
            res = ag._worker_probe_results[eng["name"]]
            assert res["status"] == "fail"
            assert "budget exhausted" in res["error"]

    def test_remaining_budget_is_forwarded_to_probe(self, monkeypatch):
        engines = self._engines(2)
        monkeypatch.setattr(ag, "_discover_local_runtimes", lambda: engines)
        monkeypatch.setattr(ag, "_attach_backend_capability", lambda r, n: r)
        seen = []

        def _probe(name, cli_path, deadline=None):
            seen.append((name, deadline))
            return {"status": "ok", "latency": 0.1}

        monkeypatch.setattr(ag, "_probe_engine_worker", _probe)
        ag._worker_probe_results.clear()
        deadline = time.monotonic() + 30.0
        ag._worker_probe_once(deadline=deadline)
        assert [s[0] for s in seen] == ["eng0", "eng1"]
        assert all(s[1] == deadline for s in seen), "每个引擎都要拿到同一个总预算 deadline"

    def test_probe_after_registration_keeps_legacy_zero_arg_call(self, monkeypatch):
        """#2791 兼容：无 deadline 时仍以无参方式调用 _worker_probe_once（测试 seam 不变）。"""
        probed = []
        monkeypatch.setattr(ag, "_worker_probe_once", lambda: probed.append(True))
        monkeypatch.setattr(ag, "_start_first_probe_window", lambda engines, reason="": None)
        ag._probe_after_registration([{"name": "x", "installed": False}])
        assert probed == [True]


class TestRegistrationBoundedWait:
    def test_registration_probe_times_out_and_marks_unprobed_fail(self, monkeypatch):
        """探测线程挂住时，注册路径必须在「预算+宽限」内返回并把未探引擎按 fail 记账。"""
        engines = [{"name": "hermes-dev", "installed": True},
                   {"name": "opencode-dev", "installed": True}]
        ag._worker_probe_results.clear()

        def _hang(installed, deadline=None):
            ag._worker_probe_results["opencode-dev"] = {
                "status": "ok", "last_probe": "9999-01-01T00:00:00Z"}
            time.sleep(5)

        monkeypatch.setattr(ag, "_probe_after_registration", _hang)
        monkeypatch.setattr(ag, "_PROBE_BUDGET_GRACE", 0.1)

        async def _scenario():
            started = time.monotonic()
            await ag._run_registration_probe(engines, budget=0.2)
            return time.monotonic() - started

        # 在事件循环内计时：asyncio.run 关停默认执行器时会等后台线程结束，
        # 那属于进程退出语义，不是主协程被拖住。
        elapsed = asyncio.run(_scenario())

        assert elapsed < 3.0, f"注册探测未在预算内收口（{elapsed:.1f}s）"
        assert ag._worker_probe_results["hermes-dev"]["status"] == "fail"
        assert "budget exhausted" in ag._worker_probe_results["hermes-dev"]["error"]
        # 已产生本轮观测的引擎不被覆盖
        assert ag._worker_probe_results["opencode-dev"]["status"] == "ok"

    def test_main_uses_bounded_helper_instead_of_unbounded_to_thread(self):
        import inspect
        src = inspect.getsource(ag.main)
        assert "await _run_registration_probe(installed)" in src
        assert "await asyncio.to_thread(_probe_after_registration" not in src, (
            "无界等待探测线程会让 _run_loop / 心跳永不启动（Issue #5371 根因）")


class TestProbeDispatchDeadline:
    def test_cli_run_timeout_is_capped_by_remaining_budget(self, monkeypatch):
        captured = {}

        class _R:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def _run(cmd, **kwargs):
            captured.update(kwargs)
            return _R()

        monkeypatch.setattr(pd.subprocess, "run", _run)
        deadline = time.monotonic() + 2.0
        out = pd.probe_deep("codex", cli_path="/usr/local/bin/codex", deadline=deadline)
        assert out["status"] == "ok"
        assert captured["timeout"] <= 2.0

    def test_expired_budget_fails_without_spawning(self, monkeypatch):
        called = []
        monkeypatch.setattr(pd.subprocess, "run", lambda *a, **kw: called.append(1))
        out = pd.probe_deep("codex", cli_path="/usr/local/bin/codex",
                            deadline=time.monotonic() - 1)
        assert out["status"] == "fail"
        assert "budget exhausted" in out["error"]
        assert called == []

    def test_deadline_forwarded_to_acp_impl_supporting_it(self, monkeypatch):
        seen = {}

        def _fake_acp(cli_path, deadline=None):
            seen["deadline"] = deadline
            return {"status": "ok", "latency": 0.1}

        monkeypatch.setitem(pd._ACP_IMPLS, "hermes_acp", (ag.__name__, "_probe_hermes_acp"))
        monkeypatch.setattr(ag, "_probe_hermes_acp", _fake_acp)
        deadline = time.monotonic() + 30.0
        out = pd.probe_deep("hermes", cli_path="/usr/local/bin/hermes", deadline=deadline)
        assert out["status"] == "ok"
        assert seen["deadline"] == deadline

    def test_acp_impl_without_deadline_param_still_called(self, monkeypatch):
        called = []

        def _legacy_acp(cli_path):
            called.append(cli_path)
            return {"status": "ok", "latency": 0.1}

        monkeypatch.setitem(pd._ACP_IMPLS, "hermes_acp", (ag.__name__, "_probe_hermes_acp"))
        monkeypatch.setattr(ag, "_probe_hermes_acp", _legacy_acp)
        out = pd.probe_deep("hermes", cli_path="/usr/local/bin/hermes",
                            deadline=time.monotonic() + 30.0)
        assert out["status"] == "ok"
        assert called == ["/usr/local/bin/hermes"]


class TestColdStartRetryClassification:
    def test_io_timeout_is_not_retried(self, monkeypatch):
        """F4：I/O timeout 文案含 'timeout'，但必须按结构化 retryable=False 不重试。"""
        calls = []

        def _once(cli_path, deadline=None):
            calls.append(cli_path)
            return {"status": "fail", "latency": 0.1,
                    "error": "ACP probe I/O timeout: stdin write blocked > 1.0s",
                    "retryable": False}

        monkeypatch.setattr(ag, "_probe_hermes_acp_once", _once)
        out = ag._probe_hermes_acp("/usr/local/bin/hermes")
        assert out["status"] == "fail"
        assert len(calls) == 1, "I/O timeout 不是冷启动超时，重试不会改变子进程不读 stdin"

    def test_cold_start_no_response_retried_once(self, monkeypatch):
        results = [
            {"status": "fail", "latency": 0.1,
             "error": "ACP initialize no response:", "retryable": True},
            {"status": "ok", "latency": 0.2, "error": "", "output": "ok"},
        ]
        calls = []

        def _once(cli_path, deadline=None):
            calls.append(cli_path)
            return results[len(calls) - 1]

        monkeypatch.setattr(ag, "_probe_hermes_acp_once", _once)
        out = ag._probe_hermes_acp("/usr/local/bin/hermes")
        assert out["status"] == "ok"
        assert len(calls) == 2, "冷启动无响应应重试一次"


class TestDaemonStallWatchdog:
    def test_worker_touches_liveness_heartbeat_file(self, tmp_path, monkeypatch):
        target = tmp_path / "nested" / "worker-heartbeat"
        monkeypatch.setattr(ag, "_liveness_heartbeat_path", lambda: str(target))
        ag._touch_liveness_heartbeat()
        assert target.exists()
        first = target.stat().st_mtime_ns
        time.sleep(0.02)
        ag._touch_liveness_heartbeat()
        assert target.stat().st_mtime_ns > first, (
            "心跳必须显式刷新 mtime——open('a')+close 的副作用不可靠，daemon 会误杀健康 worker")

    def test_presence_heartbeat_loop_refreshes_liveness(self, tmp_path, monkeypatch):
        target = tmp_path / "worker-heartbeat"
        monkeypatch.setattr(ag, "_liveness_heartbeat_path", lambda: str(target))

        class _Client:
            async def heartbeat(self, runtime_ids):
                return {"ok": True}

        async def _run():
            task = asyncio.create_task(ag._presence_heartbeat_loop(_Client(), ["r1"], 0.05))
            await asyncio.sleep(0.12)
            task.cancel()
            await asyncio.wait([task])
            assert task.cancelled(), "收尾必须是真 cancel（不吞异常）"

        asyncio.run(_run())
        assert target.exists(), "在线态心跳必须刷新 daemon 判活信号文件"

    def test_startup_ticker_keeps_heartbeat_fresh(self, tmp_path, monkeypatch):
        """复审 C-1（行为）：启动期 ticker 按固定间隔持续刷新心跳文件 mtime。"""
        hb = tmp_path / "worker-heartbeat"
        hb.write_text("")
        monkeypatch.setattr(ag, "_liveness_heartbeat_path", lambda: str(hb))
        stamps = []

        async def _run():
            task = asyncio.create_task(ag._startup_heartbeat_ticker(0.2))
            for _ in range(6):
                await asyncio.sleep(0.1)
                stamps.append(hb.stat().st_mtime_ns)
            task.cancel()
            await asyncio.wait([task])
            assert task.cancelled()

        asyncio.run(_run())
        assert len(set(stamps)) > 1, f"ticker 未刷新心跳：{stamps}"

    def test_startup_liveness_covers_whole_startup_block(self, tmp_path, monkeypatch):
        """复审 F1r：判活心跳要盖住「注册探测 + 启动巡检」整段，不只探测那一段。"""
        hb = tmp_path / "worker-heartbeat"
        hb.write_text("")
        monkeypatch.setattr(ag, "_liveness_heartbeat_path", lambda: str(hb))
        monkeypatch.setenv("RUNTIME_HEARTBEAT_INTERVAL", "0.2")
        stamps = []

        async def _run():
            async with ag._startup_liveness():
                # 模拟「探测 + 巡检」整段（巡检里 git 调用上界 900s ≫ 看门狗 180s）
                for _ in range(6):
                    await asyncio.sleep(0.1)
                    stamps.append(hb.stat().st_mtime_ns)
            # 退出后 ticker 已 cancel（块 finally），与在线态心跳不重复刷新
            return None

        asyncio.run(_run())
        assert len(set(stamps)) > 1, f"启动窗口内心跳未刷新：{stamps}"

    def test_startup_window_wraps_probe_and_patrol(self):
        """复审 F1r（接线）：探测与启动巡检必须都在 `_startup_liveness()` 块内、且按序执行。

        不依赖缩进字面量（原实现用固定 8 空格锚点切块，任何重排都会假红）：
        先定位块起始行，再按「比块头更深缩进或空行」的规则取块范围，最后比行号顺序。
        """
        lines = open(os.path.join(ROOT, "src/domains/runtime/engine/agent.py"),
                     encoding="utf-8").read().splitlines()
        head = next(i for i, l in enumerate(lines) if "async with _startup_liveness():" in l)
        head_indent = len(lines[head]) - len(lines[head].lstrip())

        block = []
        for i in range(head + 1, len(lines)):
            raw = lines[i]
            if not raw.strip():
                block.append((i, raw))
                continue
            indent = len(raw) - len(raw.lstrip())
            if indent <= head_indent:
                break
            block.append((i, raw))
        text = "\n".join(raw for _, raw in block)

        probe_at = next((ln for ln, raw in block if "_run_registration_probe(" in raw), None)
        patrol_at = next((ln for ln, raw in block if "_patrol_workspaces_startup(" in raw), None)
        assert probe_at is not None, f"探测不在启动宽限块内：{text[:200]}"
        assert patrol_at is not None, f"启动巡检不在启动宽限块内：{text[:200]}"
        assert probe_at < patrol_at, "必须先探测再巡检（顺序即启动语义）"

    def test_start_worker_ps1_watchdog_uses_launch_time_baseline(self):
        """复审 C-1：daemon 基线取 max(心跳 mtime, 启动时刻)，防上一轮残留心跳文件误杀。"""
        path = os.path.join(ROOT, "scripts", "start-worker.ps1")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        assert "$LaunchUtc" in src
        assert re.search(r"\$sigUtc\s+-lt\s+\$LaunchUtc", src), \
            "看门狗必须把信号时刻与本次启动时刻取 max"
        assert "$StallTimeout" in src

    def test_start_worker_ps1_has_stall_watchdog(self):
        path = os.path.join(ROOT, "scripts", "start-worker.ps1")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        assert "GRAPE_WORKER_STALL_TIMEOUT" in src
        assert "worker-heartbeat" in src
        assert "LastWriteTimeUtc" in src
        assert "HasExited" in src, "看门狗轮询必须基于进程存活状态而不是阻塞 WaitForExit"
        assert "taskkill.exe" in src and "/T" in src and "/F" in src

class TestFreshObservationComparison:
    """复审 CS1-03：本轮观测是否「已探过」必须比时间戳，不能比 ISO 字符串。

    ``isoformat()`` 在微秒为 0 时省略小数位：``…T14Z`` 与 ``…T14.123456Z`` 的字典序
    与时间序相反（'Z' > '.'），字符串比较会把**本轮更新鲜**的观测判成旧值、按 fail 覆盖。
    """

    def test_microsecond_form_does_not_regress_fresh_observation(self):
        ag._worker_probe_results.clear()
        engines = [{"name": "hermes-dev", "installed": True}]
        ag._worker_probe_results["hermes-dev"] = {
            "status": "ok", "latency": 1.2, "last_probe": "2026-12-07T11:00:00.123456Z"}
        ag._mark_unprobed_engines_failed(engines, "2026-12-07T11:00:00Z")

        assert ag._worker_probe_results["hermes-dev"]["status"] == "ok", \
            "同一秒内带微秒的观测比整秒起点新，不得判旧"
        ag._worker_probe_results.clear()

    def test_isoformat_with_appended_z_form_is_parsed(self):
        """生产写入形态是 `datetime.now(tz).isoformat() + "Z"`（`…+00:00Z`）。

        读侧必须认这种带偏移又补 Z 的串——认不出会把整轮观测都判旧，全部覆盖成 fail。
        """
        ag._worker_probe_results.clear()
        engines = [{"name": "hermes-dev", "installed": True}]
        ag._worker_probe_results["hermes-dev"] = {
            "status": "ok", "latency": 2.0,
            "last_probe": "2026-12-07T11:00:00.500000+00:00Z"}
        ag._mark_unprobed_engines_failed(engines, "2026-12-07T11:00:00.400000+00:00Z")

        assert ag._worker_probe_results["hermes-dev"]["status"] == "ok"
        ag._worker_probe_results.clear()

    def test_older_observation_is_marked_fail(self):
        ag._worker_probe_results.clear()
        engines = [{"name": "codex-dev", "installed": True}]
        ag._worker_probe_results["codex-dev"] = {
            "status": "ok", "latency": 0.9, "last_probe": "2026-12-07T10:59:59Z"}
        ag._mark_unprobed_engines_failed(engines, "2026-12-07T11:00:00Z")

        assert ag._worker_probe_results["codex-dev"]["status"] == "fail"
        ag._worker_probe_results.clear()

def test_startup_liveness_warns_when_ticker_crashes(caplog):
    """复审 CS8-02：ticker 非 CancelledError 退场必须出声（caplog 命中 warning），块照常收口。"""
    async def _boom_ticker(interval=None):
        raise RuntimeError("ticker boom")

    original = ag._startup_heartbeat_ticker
    ag._startup_heartbeat_ticker = _boom_ticker
    try:
        async def _run():
            async with ag._startup_liveness():
                await asyncio.sleep(0.05)

        with caplog.at_level("WARNING"):
            asyncio.run(_run())
    finally:
        ag._startup_heartbeat_ticker = original

    hits = [r.getMessage() for r in caplog.records if "startup heartbeat ticker" in r.getMessage()]
    assert hits, caplog.records
    assert "ticker boom" in hits[0]


class TestBudgetComposition:
    """R2 弱化门整改（原子回归灰项 #3）：把预算组合与宽限写成可算术复核的断言。

    原文件的源码正则断言易随排版漂移，这里改为对**运行期取值**做数值断言：
    预算与宽限不是"文档里的数字"，而是被测模块实际返回值。
    """

    def test_default_budget_equals_documented_composition(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TOTAL_BUDGET", raising=False)
        # 300s 是 best-effort 上界（策略值），不覆盖串行最坏情况（B2 勘正）：
        # 4 ACP×90 + 7 cli×30 = 570s ≫ 300s；预算耗尽的引擎由 600s 周期补探纠正。
        # 断言口径 = 与登记的策略值一致 + 显式不宣称覆盖最坏情况。
        assert pd.probe_total_budget() == 300
        worst_case = 4 * 90 + 7 * 30
        assert 300 < worst_case  # 不是「单步相加」的覆盖式推导
        assert 300 < 600         # 远小于周期补探窗（best-effort 自愈保证）

    def test_grace_defaults_to_process_tree_upper_bound(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_BUDGET_GRACE", raising=False)
        assert float(ag._PROBE_BUDGET_GRACE) == 10.0, (
            "宽限必须等于进程树终止既有上界（Windows taskkill timeout=10），"
            "不能凭空取数")

    def test_effective_deadline_is_budget_plus_grace(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TOTAL_BUDGET", raising=False)
        monkeypatch.delenv("RUNTIME_PROBE_BUDGET_GRACE", raising=False)
        assert pd.probe_total_budget() + float(ag._PROBE_BUDGET_GRACE) == 310.0
