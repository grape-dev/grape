"""Issue #6743：引擎非零退出证据链（分类打点 / artifacts 落盘 / 空stderr告警 /
同仓连续升级 / 启动健康检查）的单元与 executor 集成测试。

覆盖验收口径（docs/issue-6743/spec.md）：
- classify：-9/-15 → killed；其它非零 → crash；0/None → None；
- artifacts：exit_code / 完整 stderr / stdout 尾部（200 行）/ argv / 引擎版本齐备，
  原子写、exit=0 不落盘；
- 空 stderr 崩溃：`engine_exit_no_stderr` 告警行保留 session id；同仓连续 ≥2 →
  ERROR（engine_exit_crash_streak）；exit=0 重置；
- 启动健康检查：rc=0 → ok + 版本缓存（进程内只探一次）；rc!=0 → fail；
  存在但不可执行 → fail；解析不到 → skip（缺失由 find_cli 负责）；
- executor 集成：真实子进程 exit=1 空 stderr → artifacts 落盘 + 分类打点 +
  session id 保留（fake crash backend 走完整 _run_once_impl 路径）。
"""
import json
import logging
import os
import sys

import pytest

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

import src.domains.runtime.engine.engine_exit_evidence as eee
from src.domains.runtime.engine.engine_exit_evidence import (
    classify_engine_exit, record_engine_exit, write_engine_exit_artifact,
    engine_startup_health_check, cached_engine_version,
    reset_engine_exit_streak, EXIT_KIND_CRASH, EXIT_KIND_KILLED,
    STDOUT_TAIL_LINES)



class TestClassify:
    def test_kill_codes_are_killed(self):
        assert classify_engine_exit(-9) == EXIT_KIND_KILLED
        assert classify_engine_exit(-15) == EXIT_KIND_KILLED

    def test_other_nonzero_is_crash(self):
        assert classify_engine_exit(1) == EXIT_KIND_CRASH
        assert classify_engine_exit(2) == EXIT_KIND_CRASH
        assert classify_engine_exit(127) == EXIT_KIND_CRASH

    def test_zero_and_invalid_are_none(self):
        assert classify_engine_exit(0) is None
        assert classify_engine_exit(None) is None
        assert classify_engine_exit("abc") is None



class TestArtifact:
    def test_payload_fields_and_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        path = write_engine_exit_artifact(
            1, backend="opencode", repo="o/r", task_id="t1", session_id="sess-42",
            stderr="boom", stdout_tail=["l1", "l2"], argv=["run", "--format", "json"],
            binary="/usr/local/bin/opencode", engine_version="1.17.0", cwd="/w")
        assert path and os.path.isfile(path)
        data = json.load(open(path, encoding="utf-8"))
        assert data["exit_code"] == 1
        assert data["kind"] == EXIT_KIND_CRASH
        assert data["backend"] == "opencode"
        assert data["repo"] == "o/r"
        assert data["task_id"] == "t1"
        assert data["session_id"] == "sess-42"
        assert data["stderr"] == "boom"
        assert data["stderr_empty"] is False
        assert data["stdout_tail"] == ["l1", "l2"]
        assert data["argv"] == ["run", "--format", "json"]
        assert data["engine_version"] == "1.17.0"
        assert data["captured_at"]

    def test_zero_exit_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        assert write_engine_exit_artifact(0, backend="opencode") == ""
        assert list(tmp_path.iterdir()) == []

    def test_stdout_tail_capped_at_200_lines(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        lines = [f"line-{i}" for i in range(STDOUT_TAIL_LINES + 50)]
        path = write_engine_exit_artifact(1, backend="opencode",
                                          stdout_tail=lines)
        data = json.load(open(path, encoding="utf-8"))
        assert len(data["stdout_tail"]) == STDOUT_TAIL_LINES
        assert data["stdout_tail"] == lines[-STDOUT_TAIL_LINES:]



class TestRecordExit:
    def setup_method(self):
        reset_engine_exit_streak()

    def teardown_method(self):
        reset_engine_exit_streak()

    def test_killed_logs_info_not_crash(self, caplog, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            out = record_engine_exit(-15, backend="opencode", repo="o/r",
                                     agent_type="qa", stderr="", stdout_tail=[])
        assert out["kind"] == EXIT_KIND_KILLED
        killed = [r for r in caplog.records if "engine_exit_killed" in r.message]
        assert killed, "killed 打点行缺失"
        assert killed[0].levelno == logging.INFO
        assert not [r for r in caplog.records if "engine_exit_crash:" in r.message]
        assert not [r for r in caplog.records if "engine_exit_no_stderr" in r.message]

    def test_crash_empty_stderr_alert_keeps_session_id(self, caplog, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            record_engine_exit(1, backend="opencode", repo="o/r", agent_type="coding",
                               task_id="t9", session_id="sess-crash-1",
                               stderr="", stdout_tail=["tail-1"])
        nos = [r for r in caplog.records if "engine_exit_no_stderr" in r.message]
        assert nos, "空 stderr 崩溃应产出单独告警行"
        assert "sess-crash-1" in nos[0].message, "告警行必须保留 session id"
        crash = [r for r in caplog.records if "engine_exit_crash:" in r.message]
        assert crash and crash[0].levelno == logging.WARNING

    def test_same_repo_consecutive_crash_escalates_to_error(self, caplog, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_STREAK_ALERT", "2")
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            record_engine_exit(1, backend="opencode", repo="same/r", agent_type="coding",
                               stderr="", stdout_tail=[])
            assert not [r for r in caplog.records
                        if "engine_exit_crash_streak" in r.message]
            record_engine_exit(1, backend="opencode", repo="same/r", agent_type="coding",
                               stderr="", stdout_tail=[])
        streak = [r for r in caplog.records if "engine_exit_crash_streak" in r.message]
        assert streak and streak[0].levelno == logging.ERROR, \
            "同仓连续第 2 次空 stderr 崩溃应升级 ERROR"

    def test_zero_exit_resets_streak(self, caplog, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_STREAK_ALERT", "2")
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            record_engine_exit(1, backend="opencode", repo="r0", stderr="", stdout_tail=[])
            record_engine_exit(0, backend="opencode", repo="r0", stderr="", stdout_tail=[])
            record_engine_exit(1, backend="opencode", repo="r0", stderr="", stdout_tail=[])
        assert not [r for r in caplog.records
                    if "engine_exit_crash_streak" in r.message]

    def test_crash_with_stderr_not_in_empty_streak(self, caplog, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_STREAK_ALERT", "2")
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            record_engine_exit(1, backend="opencode", repo="r1", agent_type="qa",
                               stderr="Error: Session not found", stdout_tail=[])
            record_engine_exit(1, backend="opencode", repo="r1", agent_type="qa",
                               stderr="Error: Session not found", stdout_tail=[])
        assert not [r for r in caplog.records
                    if "engine_exit_crash_streak" in r.message], \
            "带遗言的 crash 有归因，不计入空 stderr 连续升级口径"



class TestStartupHealthCheck:
    def test_ok_with_version_and_cached_once(self, monkeypatch):
        eee._startup_check_cache.clear()
        calls = {"n": 0}
        real_run = eee.subprocess.run

        def counting_run(*a, **kw):
            calls["n"] += 1
            return real_run(*a, **kw)
        monkeypatch.setattr(eee.subprocess, "run", counting_run)
        res = engine_startup_health_check(sys.executable)
        assert res["status"] == "ok"
        assert res["version"]
        engine_startup_health_check(sys.executable)
        engine_startup_health_check(sys.executable)
        assert calls["n"] == 1
        assert cached_engine_version(sys.executable) == res["version"]

    def test_failing_binary_reports_fail(self, tmp_path):
        eee._startup_check_cache.clear()
        script = tmp_path / "badengine.sh"
        script.write_text("#!/bin/sh\nexit 3\n")
        script.chmod(0o755)
        res = engine_startup_health_check(str(script))
        assert res["status"] == "fail"
        assert "rc=3" in res["detail"]
        eee._startup_check_cache.pop(str(script), None)

    def test_timeout_reports_fail(self, tmp_path):
        eee._startup_check_cache.clear()
        script = tmp_path / "slowengine.sh"
        script.write_text("#!/bin/sh\nsleep 5\n")
        script.chmod(0o755)
        res = engine_startup_health_check(str(script), timeout=0.2)
        assert res["status"] == "fail"
        assert "timed out" in res["detail"]
        eee._startup_check_cache.pop(str(script), None)

    def test_nonexistent_binary_skips(self):
        eee._startup_check_cache.clear()
        res = engine_startup_health_check("/nonexistent/path/opencode")
        assert res["status"] == "skip"

    def test_non_executable_binary_fails(self, tmp_path):
        eee._startup_check_cache.clear()
        script = tmp_path / "noexec6743.sh"
        script.write_text("#!/bin/sh\nprintenv >/dev/null\n")
        script.chmod(0o644)
        res = engine_startup_health_check(str(script))
        assert res["status"] == "fail"
        assert "not executable" in res["detail"]



class _CrashBackend:
    """真崩（无遗言）假 backend：子进程 exit=1、无 stderr、无 stdout。"""
    from src.domains.runtime.engine.base import AgentRuntime as _AR

    def __init__(self):
        self.name = "crashbackend6743"
        self.binary = "python3"
        self.prompt_via_stdin = True

    def build_args(self, prompt, session_id=""):
        return ["-c", "import sys; sys.exit(1)"]

    def get_env(self, account="", user_id=0):
        return {}

    def parse_output(self, line):
        return None

    text_separator = "\n"


class TestExecutorIntegration:
    def _register(self, backend):
        from src.domains.runtime.agents.executor import _BACKENDS
        _BACKENDS[backend.name] = backend
        return backend.name

    def test_crash_exit_lands_artifact_and_alert(self, tmp_path, monkeypatch, caplog):
        from src.domains.runtime.agents.executor import stream_agent
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        monkeypatch.delenv("AGENT_SILENT_EXTEND_CAP", raising=False)
        monkeypatch.delenv("AGENT_SILENT_LIMIT", raising=False)
        reset_engine_exit_streak()
        name = self._register(_CrashBackend())

        events = []
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            for et, d in stream_agent(
                    "prompt", os.getcwd(), session_id="sess-int-6743",
                    backend_name=name, max_exec_seconds=5,
                    agent_label="[Agent:qa|repo:o/r]",
                    env_extra={"REPO_FULL_NAME": "o/r", "GRAPE_TASK_ID": "t-6743"}):
                events.append((et, d))

        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 1, done

        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files, "exit=1 空stderr 崩溃应落盘 artifacts"
        data = json.load(open(files[0], encoding="utf-8"))
        assert data["exit_code"] == 1
        assert data["kind"] == EXIT_KIND_CRASH
        assert data["backend"] == "crashbackend6743"
        assert data["repo"] == "o/r"
        assert data["stderr"] == ""
        assert data["stdout_tail"] == []
        assert "-c" in data["argv"]
        assert data["engine_version"], "启动健康检查探得的版本应随 artifacts 交付"

        crash = [r for r in caplog.records if "engine_exit_crash:" in r.message]
        assert crash, "crash 打点行缺失"
        nos = [r for r in caplog.records if "engine_exit_no_stderr" in r.message]
        assert nos and "sess-int-6743" in nos[0].message

    def test_healthy_exit_no_artifact(self, tmp_path, monkeypatch):
        from src.domains.runtime.agents.executor import stream_agent
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        monkeypatch.delenv("AGENT_SILENT_EXTEND_CAP", raising=False)
        monkeypatch.delenv("AGENT_SILENT_LIMIT", raising=False)
        reset_engine_exit_streak()

        class _OkBackend(_CrashBackend):
            def __init__(self):
                super().__init__()
                self.name = "okbackend6743"

            def build_args(self, prompt, session_id=""):
                return ["-c", "print('done')"]

        name = self._register(_OkBackend())
        events = list(stream_agent("prompt", os.getcwd(), backend_name=name,
                                   max_exec_seconds=5,
                                   env_extra={"REPO_FULL_NAME": "o/r"}))
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0, done
        assert list(tmp_path.iterdir()) == [], "exit=0 不落盘 artifacts"



class _ScriptBackend:
    """按 build_args 装入 python -c 脚本的假 backend；parse_output 把非空行当文本。"""

    def __init__(self, name, code, *, prompt_in_argv=False):
        self.name = name
        self.binary = "python3"
        self.prompt_via_stdin = False
        self._code = code
        self._prompt_in_argv = prompt_in_argv

    def build_args(self, prompt, session_id=""):
        args = ["-c", self._code]
        if self._prompt_in_argv:
            args.append(prompt)
        return args

    def get_env(self, account="", user_id=0):
        return {}

    def parse_output(self, line):
        return {"type": "text", "text": line} if line.strip() else None

    text_separator = "\n"


class TestEvidenceCorrections:
    def _register(self, backend):
        from src.domains.runtime.agents.executor import _BACKENDS
        _BACKENDS[backend.name] = backend
        return backend.name

    def _run(self, name, **kw):
        from src.domains.runtime.agents.executor import stream_agent
        return list(stream_agent("SECRET-PROMPT-BODY", os.getcwd(),
                                 backend_name=name, max_exec_seconds=5, **kw))

    def test_full_stderr_survives_beyond_tail_window(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        reset_engine_exit_streak()
        code = "import sys; sys.stderr.write('E'*5000); sys.exit(1)"
        name = self._register(_ScriptBackend("fullstderr6743", code))
        events = self._run(name, env_extra={"REPO_FULL_NAME": "o/r"})
        assert [d for et, d in events if et == "done"][0]["exit_code"] == 1
        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files
        data = json.load(open(files[0], encoding="utf-8"))
        assert len(data["stderr"]) >= 5000, "artifacts 必须存完整 stderr，不是 2000B 尾采"

    def test_argv_prompt_masked_and_not_landed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        reset_engine_exit_streak()
        code = "import sys; sys.exit(1)"
        name = self._register(_ScriptBackend("argv6743", code, prompt_in_argv=True))
        self._run(name, env_extra={"REPO_FULL_NAME": "o/r"})
        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files
        data = json.load(open(files[0], encoding="utf-8"))
        joined = " ".join(data["argv"])
        assert "SECRET-PROMPT-BODY" not in joined, "内联 prompt 原文不得落盘"
        assert "prompt:redacted" in joined

    def test_retry_success_leaves_no_crash_artifact(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        reset_engine_exit_streak()

        class _SessionRetry(_ScriptBackend):
            def __init__(self):
                super().__init__("retry6743", "")
                self._n = 0

            def build_args(self, prompt, session_id=""):
                self._n += 1
                if self._n == 1:
                    return ["-c", "import sys; sys.stderr.write('Session not found'); sys.exit(1)"]
                return ["-c", "print('recovered')"]

        name = self._register(_SessionRetry())
        events = self._run(name, session_id="stale-sess", env_extra={"REPO_FULL_NAME": "o/r"})
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == 0, done
        assert list(tmp_path.iterdir()) == [], "重试成功不得残留失败轮的 crash artifacts"

    def test_startup_fail_path_lands_artifact(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        reset_engine_exit_streak()
        script = tmp_path / "badengine6743.sh"
        script.write_text("#!/bin/sh\nexit 3\n")
        script.chmod(0o755)

        class _BadBinary(_ScriptBackend):
            def __init__(self):
                super().__init__("badbin6743", "")
                self.binary = str(script)

        name = self._register(_BadBinary())
        events = self._run(name, env_extra={"REPO_FULL_NAME": "o/r", "GRAPE_TASK_ID": "t1"})
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] == -1
        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files, "启动健康检查失败也要落盘证据"
        data = json.load(open(files[0], encoding="utf-8"))
        assert data["kind"] == EXIT_KIND_CRASH
        assert "rc=3" in data["stderr"]
        eee._startup_check_cache.pop(str(script), None)

    def test_non_ok_cache_reprobes_after_ttl(self, tmp_path, monkeypatch):
        eee._startup_check_cache.clear()
        script = tmp_path / "flaky6743.sh"
        script.write_text("#!/bin/sh\nexit 4\n")
        script.chmod(0o755)
        calls = {"n": 0}
        real_run = eee.subprocess.run

        def counting_run(*a, **kw):
            calls["n"] += 1
            return real_run(*a, **kw)
        monkeypatch.setattr(eee.subprocess, "run", counting_run)
        monkeypatch.setenv("GRAPE_ENGINE_STARTUP_RETRY_TTL", "0.01")
        engine_startup_health_check(str(script))
        engine_startup_health_check(str(script))
        assert calls["n"] == 1, "TTL 内非 ok 结果直接回缓存"
        import time as _t
        _t.sleep(0.05)
        engine_startup_health_check(str(script))
        assert calls["n"] == 2, "TTL 过期后必须重探，引擎修复即可恢复"
        eee._startup_check_cache.pop(str(script), None)

    def test_truncated_stderr_marked_in_artifact(self, tmp_path, monkeypatch):
        import src.domains.runtime.agents.executor as _ex
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        monkeypatch.setattr(_ex, "ENGINE_EXIT_STDERR_MAX_BYTES_DEFAULT", 4096)
        reset_engine_exit_streak()
        code = "import sys; sys.stderr.write('E'*12000); sys.exit(1)"
        name = self._register(_ScriptBackend("truncc6743", code))
        events = self._run(name, env_extra={"REPO_FULL_NAME": "o/r"})
        assert [d for et, d in events if et == "done"][0]["exit_code"] == 1
        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files
        data = json.load(open(files[0], encoding="utf-8"))
        assert data["stderr_truncated"] is True
        assert len(data["stderr"]) <= 4096

    def test_artifacts_rotation_by_max_files(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_MAX_FILES", "3")
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_MAX_AGE_HOURS", "100000")
        for i in range(6):
            write_engine_exit_artifact(1, backend=f"b{i}")
        remaining = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert len(remaining) == 3, "artifacts 超出上限必须轮转，目录不无限增长"



class _AcpDoneBackend:
    """ACP 分派假 backend：done 只含协议层能给出的字段，无原始 stdout/stderr 管道。"""

    def __init__(self, name, done_fields):
        self.name = name
        self.binary = "python3"
        self._done = done_fields

    def acp_backend(self):
        return self

    def get_env(self, account="", user_id=0):
        return {}

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        yield ("done", dict(self._done, oc_session_id=session_id))


class TestAcpExitEvidence:
    def _run(self, monkeypatch, tmp_path, name, done_fields):
        from src.domains.runtime.agents.executor import _BACKENDS, stream_agent
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        reset_engine_exit_streak()
        _BACKENDS[name] = _AcpDoneBackend(name, done_fields)
        events = list(stream_agent("prompt", os.getcwd(), session_id="sess-acp-6743",
                                   backend_name=name, max_exec_seconds=5,
                                   env_extra={"REPO_FULL_NAME": "o/r"}))
        done = [d for et, d in events if et == "done"][0]
        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files, "ACP 非零退出同样要落盘 artifacts"
        return done, json.load(open(files[0], encoding="utf-8"))

    def test_stderr_empty_falls_back_to_errors_and_process_tails(self, monkeypatch,
                                                                tmp_path, caplog):
        """hermes initialize/session 失败形态：stderr 空、错误只在 errors。

        artifacts 必须靠 done.errors 与 process_results 尾部补齐，且不得因协议层
        不回传 stderr 而误触发 engine_exit_no_stderr（那是「引擎无遗言」专属告警）。
        """
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            done, data = self._run(monkeypatch, tmp_path, "acpinit6743", {
                "exit_code": -1, "text": "", "stderr": "",
                "errors": ["initialize failed: handshake timeout"],
                "process_results": [{"exit_code": 1,
                                     "stdout_tail": "step-1\nstep-2",
                                     "stderr_tail": ""}],
            })
        assert done["exit_code"] == -1
        assert "initialize failed: handshake timeout" in data["stderr"]
        assert data["stderr_empty"] is False
        assert data["stdout_tail"] == ["step-1", "step-2"], "process_results 尾部不得丢"
        assert data["capture_basis"] == {"stderr": "done_errors",
                                         "stdout": "process_results"}
        assert not [r for r in caplog.records if "engine_exit_no_stderr" in r.message], \
            "协议层不回传 stderr 不等于空遗言崩溃，不得触发该告警"

    def test_all_evidence_empty_respects_protocol_basis(self, monkeypatch,
                                                        tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger="devops-bot"):
            done, data = self._run(monkeypatch, tmp_path, "acpnoaudit6743", {
                "exit_code": 1, "text": "", "stderr": "", "errors": [],
            })
        assert data["stderr"] == ""
        assert data["stdout_tail"] == []
        assert data["capture_basis"] == {
            "stderr": "acp_protocol_no_raw_stderr",
            "stdout": "acp_protocol_no_raw_stdout",
        }
        assert not [r for r in caplog.records if "engine_exit_no_stderr" in r.message], \
            "协议层无原始 stderr 时不得把空缺误报为空遗言崩溃"
        assert not [r for r in caplog.records
                    if "engine_exit_crash_streak" in r.message]

    def test_protocol_without_stdout_is_annotated(self, monkeypatch, tmp_path):
        """协议层确实拿不到 stdout 时，artifacts 要注明口径而不是留下无解释的空尾。"""
        done, data = self._run(monkeypatch, tmp_path, "acpempty6743", {
            "exit_code": 1, "text": "", "stderr": "",
            "errors": ["session/new failed: engine unreachable"],
        })
        assert data["stdout_tail"] == []
        assert data["capture_basis"]["stdout"] == "acp_protocol_no_raw_stdout"
        assert data["capture_basis"]["stderr"] == "done_errors"



class TestExecutorTerminationAttribution:
    def _register(self, backend):
        from src.domains.runtime.agents.executor import _BACKENDS
        _BACKENDS[backend.name] = backend
        return backend.name

    def test_stdout_eof_wait_timeout_bins_killed(self, tmp_path, monkeypatch):
        """stdout EOF 后进程不退出 = worker 自己终止，须与静默超时同归 killed。

        归成 crash 会把 worker 的终止计进真实崩溃桶，正是本单要消除的稀释。
        """
        import subprocess

        from src.domains.runtime.agents.executor import stream_agent
        monkeypatch.setenv("GRAPE_ENGINE_EXIT_ARTIFACTS_DIR", str(tmp_path))
        monkeypatch.delenv("AGENT_SILENT_WINDOW", raising=False)
        monkeypatch.delenv("AGENT_SILENT_EXTEND_CAP", raising=False)
        reset_engine_exit_streak()
        real_wait = subprocess.Popen.wait

        def fast_eof_wait(self, timeout=None):
            if timeout == 120:
                raise subprocess.TimeoutExpired(self.args, timeout)
            return real_wait(self, timeout=timeout)
        monkeypatch.setattr(subprocess.Popen, "wait", fast_eof_wait)

        code = ("import os, time\n"
                "print('one', flush=True)\n"
                "os.close(1)\n"
                "time.sleep(30)\n")
        name = self._register(_ScriptBackend("eofhang6743", code))
        events = list(stream_agent("prompt", os.getcwd(), backend_name=name,
                                   max_exec_seconds=5,
                                   env_extra={"REPO_FULL_NAME": "o/r"}))
        done = [d for et, d in events if et == "done"][0]
        assert done["exit_code"] in (-9, -15), done
        files = [p for p in tmp_path.iterdir() if p.suffix == ".json"]
        assert files, "worker 主动终止同样要落盘证据"
        data = json.load(open(files[0], encoding="utf-8"))
        assert data["kind"] == EXIT_KIND_KILLED, data
