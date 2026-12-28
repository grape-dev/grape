"""Issue #5362: atomcode 非零退出无终态时的失败证据、错误面与受控重试。"""
import json
import sys
from pathlib import Path

import pytest

from src.domains.runtime.engine.atomcode import AtomCodeRuntime


def _build_stub(tmp_path: Path) -> Path:
    counter = tmp_path / "invocations.txt"
    script = tmp_path / "stub_atomcode.py"
    script.write_text(f'''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "--version" in args:
    print("atomcode-stub 1.0.0")
    sys.exit(0)
prompt = Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")
assert prompt == "prompt"
counter = Path({str(counter)!r})
try:
    count = int(counter.read_text() or "0")
except Exception:
    count = 0
count += 1
counter.write_text(str(count))
mode = os.environ.get("ATOMCODE_TEST_MODE", "zero_output")
def emit(kind, **fields):
    print(json.dumps({{"type": kind, **fields}}), flush=True)
if mode == "zero_output":
    sys.exit(1)
if mode == "always_zero":
    sys.exit(1)
if mode == "zero_then_ok":
    if count == 1:
        sys.exit(1)
    emit("run.started", schema_version=1, session_id="s2")
    emit("message.delta", text="ok")
    emit("usage", prompt_tokens=10, completion_tokens=2, cached_tokens=0)
    emit("turn.completed", exit_code=0, stop_reason="end_turn")
    sys.exit(0)
if mode == "one_frame":
    emit("run.started", schema_version=1, session_id="s1")
    emit("message.delta", text="partial")
    sys.exit(1)
if mode == "stderr_crash":
    emit("run.started", schema_version=1, session_id="s1")
    sys.stderr.write("fatal: engine exploded\\n")
    sys.stderr.flush()
    sys.exit(1)
emit("turn.completed", exit_code=0, stop_reason="end_turn")
sys.exit(0)
''', encoding="utf-8")
    return script


@pytest.fixture
def stub_engine(tmp_path, monkeypatch):
    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine import os_adapter

    executor.reset_runtime_health_state()
    runtime = AtomCodeRuntime()
    script = _build_stub(tmp_path)
    build_args = runtime.build_args

    def invocation(prompt, session_id=""):
        return [str(script)] + build_args(prompt, session_id)

    monkeypatch.setattr(runtime, "build_args", invocation)
    monkeypatch.setitem(executor._BACKENDS, "atomcode", runtime)
    monkeypatch.setattr(os_adapter, "find_cli", lambda name: sys.executable)
    monkeypatch.setattr(executor, "_assemble_env", lambda *a, **k: None)
    import src.kernel.config
    monkeypatch.setattr(src.kernel.config, "GRAPE_AGENT_SANDBOX", False)
    yield executor, tmp_path
    executor.reset_runtime_health_state()


def _run(executor, tmp_path, mode, **env):
    env_extra = {"ATOMCODE_TEST_MODE": mode, "GRAPE_RUNTIME_ID": "rt-5362", **env}
    events = list(executor.stream_agent(
        "prompt", str(tmp_path), backend_name="atomcode", env_extra=env_extra))
    done = [data for kind, data in events if kind == "done"]
    assert len(done) == 1
    return done[0], events


def test_zero_output_classified_and_retried_once(stub_engine):
    executor, tmp_path = stub_engine
    done, _ = _run(executor, tmp_path, "always_zero")
    assert done["exit_code"] != 0
    assert done["error_code"] == "ENGINE_EXITED_NO_OUTPUT"
    assert done["phase"] == "engine_protocol"
    assert done["error_type"] == "EngineProtocolError"
    assert done["attempt"] == 2
    evidence = done["evidence"]
    assert evidence["exit_code"] == done["exit_code"]
    assert evidence["parsed_count"] == 0
    assert evidence["reader_total"] == 0
    assert evidence["stderr_bytes"] == 0
    assert evidence["attempt"] == 2
    assert evidence["first_exit_code"] == done["exit_code"]
    assert (tmp_path / "invocations.txt").read_text() == "2"


def test_zero_output_retry_success_idempotent(stub_engine):
    executor, tmp_path = stub_engine
    done, events = _run(executor, tmp_path, "zero_then_ok")
    assert done["exit_code"] == 0
    assert done["attempt"] == 2
    assert (tmp_path / "invocations.txt").read_text() == "2"
    # 首次零输出不产生 usage；重试成功只计一次用量。
    usages = [data for kind, data in events if kind == "usage"]
    assert usages == [{"input": 10, "output": 2, "cache_read": 0}]
    assert len([kind for kind, _ in events if kind == "text"]) == 1


def test_one_frame_without_terminal_event(stub_engine):
    executor, tmp_path = stub_engine
    done, _ = _run(executor, tmp_path, "one_frame")
    assert done["error_code"] == "ENGINE_NO_TERMINAL_EVENT"
    assert done["phase"] == "engine_protocol"
    evidence = done["evidence"]
    assert evidence["parsed_count"] >= 1
    assert evidence["reader_total"] >= 1
    assert "message.delta" in evidence["jsonl_tail"]
    assert len(evidence["jsonl_tail"]) <= 4096
    # 有帧无终态不是零输出瞬退，不重试。
    assert (tmp_path / "invocations.txt").read_text() == "1"


def test_stderr_tail_in_evidence(stub_engine):
    executor, tmp_path = stub_engine
    done, _ = _run(executor, tmp_path, "stderr_crash")
    evidence = done["evidence"]
    assert "fatal: engine exploded" in evidence["stderr_tail"]
    assert evidence["stderr_bytes"] > 0
    assert done["error_code"] == "ENGINE_NO_TERMINAL_EVENT"


def test_runtime_health_degraded_after_three_hits(stub_engine):
    executor, tmp_path = stub_engine
    results = [executor.record_runtime_zero_output(
        {"GRAPE_RUNTIME_ID": "rt-5362"}, now=1000.0 + i) for i in range(3)]
    assert results[0]["runtime_health"] == "normal"
    assert results[1]["runtime_health"] == "normal"
    assert results[2]["runtime_health"] == "degraded"
    assert results[2]["zero_output_hits"] == 3


def test_run_health_degrades_after_three_zero_output_tasks(stub_engine):
    executor, tmp_path = stub_engine
    health = []
    for _ in range(3):
        done, _events = _run(executor, tmp_path, "always_zero")
        health.append(done.get("runtime_health", ""))
    # 受控重试不重复计入健康窗口：每次事件只算一次零输出命中。
    assert health[:2] == ["normal", "normal"]
    assert health[2] == "degraded"


def test_runtime_health_window_expiry(stub_engine):
    executor, _ = stub_engine
    env = {"GRAPE_RUNTIME_ID": "rt-window"}
    executor.record_runtime_zero_output(env, now=1000.0)
    executor.record_runtime_zero_output(env, now=1000.0 + 601)
    executor.record_runtime_zero_output(env, now=1000.0 + 602)
    result = executor.record_runtime_zero_output(env, now=1000.0 + 603)
    assert result["zero_output_hits"] == 3
    assert result["runtime_health"] == "degraded"


def test_build_failure_info_carries_evidence_and_health():
    from src.domains.runtime.agents.failure_info import (
        build_failure_info, failure_info_for_exit, parse_failure_info)

    evidence = {
        "exit_code": 1,
        "duration_ms": 812,
        "parsed_count": 0,
        "reader_total": 0,
        "stderr_bytes": 0,
        "stderr_tail": "Bearer fake-placeholder-123",
        "jsonl_tail": "",
        "attempt": 2,
    }
    info = build_failure_info(
        error_type="EngineProtocolError", phase="engine_protocol",
        message="engine exited", exit_code=1,
        error_code="ENGINE_EXITED_NO_OUTPUT", evidence=evidence,
        runtime_health="degraded", attempt=2)
    assert info["phase"] == "engine_protocol"
    assert info["phase_label"] == "引擎协议异常"
    assert info["error_code"] == "ENGINE_EXITED_NO_OUTPUT"
    assert info["runtime_health"] == "degraded"
    assert info["attempt"] == 2
    assert info["evidence"]["parsed_count"] == 0
    assert "fake-placeholder-123" not in info["evidence"]["stderr_tail"]
    assert "[REDACTED]" in info["evidence"]["stderr_tail"]
    # parse 往返保留新字段（读取侧不丢证据）。
    roundtrip = parse_failure_info(json.loads(json.dumps(info)))
    assert roundtrip["evidence"]["parsed_count"] == 0
    assert roundtrip["runtime_health"] == "degraded"
    assert roundtrip["attempt"] == 2

    exit_info = failure_info_for_exit(
        ["engine crashed"], "", 1,
        error_code="ENGINE_NO_TERMINAL_EVENT",
        error_type="EngineProtocolError", phase="engine_protocol",
        evidence=evidence, attempt=2)
    assert exit_info["error_code"] == "ENGINE_NO_TERMINAL_EVENT"
    assert exit_info["phase"] == "engine_protocol"
    assert exit_info["error_type"] == "EngineProtocolError"
    assert exit_info["evidence"]["exit_code"] == 1

# ── QA 复审（Required ① / F2 / F3）回归 ──

def test_invalid_health_env_values_do_not_break_module_import():
    """QA 复审 Required ①：非法窗口/阈值只回退默认值，不得打断 executor 导入。"""
    import os
    import subprocess

    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["GRAPE_RUNTIME_ZERO_OUTPUT_WINDOW"] = "10m"
    env["GRAPE_RUNTIME_ZERO_OUTPUT_THRESHOLD"] = "three"
    proc = subprocess.run(
        [sys.executable, "-c",
         "import src.domains.runtime.agents.executor as e;"
         "print(e._RUNTIME_HEALTH_WINDOW_SEC, e._RUNTIME_HEALTH_THRESHOLD)"],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().split() == ["600.0", "3"]


def test_health_key_uses_engine_host_and_runtime_id(monkeypatch):
    """QA 复审 F2：身份键复用 engine_host()（GRAPE_HOSTNAME 优先）并纳入 GRAPE_RUNTIME_ID。"""
    from src.domains.runtime.agents import executor

    monkeypatch.setenv("GRAPE_HOSTNAME", "grape-pod-a")
    monkeypatch.delenv("GRAPE_RUNTIME_ID", raising=False)
    assert executor._runtime_health_key({}) == "grape-pod-a"
    assert executor._runtime_health_key({"GRAPE_RUNTIME_ID": "42"}) == "grape-pod-a:42"
    # 同 host 多 runtime 必须分开计数（否则互相覆盖/错误归因）。
    assert (executor._runtime_health_key(
        {"GRAPE_HOSTNAME": "gn-x", "GRAPE_RUNTIME_ID": "7"}) == "gn-x:7")
    # 任务 env 缺省时进程 env 同源兜底。
    monkeypatch.setenv("GRAPE_RUNTIME_ID", "99")
    assert executor._runtime_health_key({}) == "grape-pod-a:99"


def test_degraded_metric_and_snapshot_are_queryable(stub_engine):
    """QA 复审 F3：degraded 必须有可查询面（快照 + Prometheus 指标）。"""
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    executor, _ = stub_engine
    env = {"GRAPE_HOSTNAME": "h-metric", "GRAPE_RUNTIME_ID": "rt-metric"}
    for i in range(3):
        executor.record_runtime_zero_output(env, now=1000.0 + i)

    snapshot = executor.runtime_health_snapshot(now=1000.0 + 3)
    assert snapshot["threshold"] == 3
    assert snapshot["runtimes"]["h-metric:rt-metric"] == {
        "zero_output_hits": 3, "runtime_health": "degraded"}

    metric = executor._degraded_metric()
    assert metric is not None
    from src.domains.insight.public import prometheus_registry
    text = generate_latest(prometheus_registry()).decode("utf-8")
    assert 'grape_runtime_zero_output_degraded_total{runtime="h-metric:rt-metric"}' in text
    assert "h-metric:rt-metric" in text


def test_degraded_metric_and_alert_rule_same_source(stub_engine):
    """QA 复审 F3：告警规则与指标名/标签同源（任何一侧改名即变红，先例 #3878/#3772）。"""
    pytest.importorskip("yaml")
    pytest.importorskip("prometheus_client")
    import yaml

    executor, _ = stub_engine
    root = Path(__file__).resolve().parents[2]
    doc = yaml.safe_load((root / "deploy" / "alerts.yml").read_text(encoding="utf-8"))
    rules = {r["alert"]: r for g in doc["groups"] for r in g["rules"]}
    rule = rules.get("GrapeRuntimeZeroOutputDegraded")
    assert rule is not None, "deploy/alerts.yml 缺少 GrapeRuntimeZeroOutputDegraded 规则"
    assert "grape_runtime_zero_output_degraded_total" in rule["expr"]
    assert "runtime" in rule["annotations"]["summary"]
    metric = executor._degraded_metric()
    assert metric is not None
    from prometheus_client import generate_latest
    from src.domains.insight.public import prometheus_registry
    text = generate_latest(prometheus_registry()).decode("utf-8")
    assert "grape_runtime_zero_output_degraded_total{" in text
    assert 'runtime=' in text
