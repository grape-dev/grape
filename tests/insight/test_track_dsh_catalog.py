"""Issue #7962：dsh 宿主工具事件 + 心跳扩展 + cli 目录漂移修正的目录契约。"""
import pathlib
import time

from src.domains.insight.track import catalog
from src.domains.insight.track import validate as val

ROOT = pathlib.Path(__file__).resolve().parents[2]
DOC = ROOT / "docs/track-ingest-budget.md"

TOOL_OUTCOME = ["ok", "error", "timeout"]
TOOL_CHANNEL = ["native", "cli", "run"]
CLI_ENV = ["claude", "cursor", "codex", "windsurf", "vscode", "terminal"]
CLI_ERROR = ["auth", "permission", "validation", "not_found", "conflict",
             "rate_limit", "server", "network", "timeout", "cancelled", "other"]


def _evt(name, props):
    return {"event_id": f"e-{name}", "name": name, "ts": int(time.time() * 1000),
            "props": props}


def _ok(name, props):
    evt, why = val.check_event(_evt(name, props))
    assert evt is not None and why is None, why
    return evt


def _reject(name, props):
    evt, why = val.check_event(_evt(name, props))
    assert evt is None, f"{name} 应被拒收"
    return val.normalize_reason(why)


def test_tool_invoke_catalog_entry_matches_dsh_contract():
    entry = catalog.BY_NAME.get("tool.invoke")
    assert entry is not None, "tool.invoke 未播种"
    assert entry["type"] == "action"
    assert entry.get("repo_ref") is True
    assert entry["props"]["tool"] == {"type": "string", "max": 64}
    assert entry["props"]["duration_ms"] == {"type": "integer", "min": 0, "max": 600000}
    assert entry["props"]["outcome"] == {"enum": TOOL_OUTCOME}
    assert entry["props"]["channel"] == {"enum": TOOL_CHANNEL}
    assert set(entry["props"]) == {
        "tool", "duration_ms", "outcome", "channel",
        "category", "write", "handoff", "err", "session_kind",
    }
    desc = entry.get("description") or ""
    assert desc.strip(), "tool.invoke description 为空"
    for bad in ("http://", "https://", "/home/", "/Users/", "\\"):
        assert bad not in desc, f"tool.invoke description 含敏感内容: {bad}"


def test_tool_invoke_shape_and_rejections():
    _ok("tool.invoke", {"tool": "read_file", "duration_ms": 0, "outcome": "ok",
                        "channel": "native"})
    _ok("tool.invoke", {"tool": "apply_patch", "duration_ms": 600000,
                        "outcome": "timeout", "channel": "cli"})
    truncated = _ok("tool.invoke", {"tool": "x" * 80, "duration_ms": 10,
                                    "outcome": "error", "channel": "run"})
    assert truncated["props"]["tool"] == "x" * 64
    assert _reject("tool.invoke", {"tool": "bash", "duration_ms": 0,
                                   "outcome": "failed", "channel": "native"}) == "enum_mismatch"
    for bad_ms in (-1, 600001):
        assert _reject("tool.invoke", {"tool": "bash", "duration_ms": bad_ms,
                                       "outcome": "ok", "channel": "native"}) == "enum_mismatch"
    assert _reject("tool.invoke", {"tool": "bash", "duration_ms": 0,
                                   "outcome": "ok", "channel": "other"}) == "enum_mismatch"


def test_sys_heartbeat_registers_local_tool_counters():
    props = catalog.BY_NAME["sys.heartbeat"]["props"]
    for key in ("local_pv", "local_events", "dropped", "local_tool_invokes",
                "local_tool_dropped"):
        assert key in props, f"sys.heartbeat 缺少 {key}"
    for key in ("local_pv", "local_events", "dropped", "local_tool_invokes",
                "local_tool_dropped"):
        assert props[key] == {"type": "integer", "min": 0}, key
    _ok("sys.heartbeat", {"local_pv": 1, "local_events": 2, "dropped": 0,
                          "local_tool_invokes": 3, "local_tool_dropped": 0})
    assert _reject("sys.heartbeat", {"local_tool_invokes": -1}) == "enum_mismatch"
    assert _reject("sys.heartbeat", {"local_tool_dropped": "x"}) == "bad_type"


def test_cli_cmd_exec_registers_env_and_error_declared_by_client():
    props = catalog.BY_NAME["cli.cmd.exec"]["props"]
    assert set(props) == {"command", "ok", "exit_code", "duration_ms",
                          "harness", "env", "error"}
    assert props["env"] == {"enum": CLI_ENV}
    assert props["error"] == {"enum": CLI_ERROR}
    assert catalog.BY_NAME["cli.cmd.exec"].get("repo_ref") is True
    base = {"command": "grape git status", "ok": True, "exit_code": "ok",
            "duration_ms": 0, "harness": "terminal"}
    for env in CLI_ENV:
        _ok("cli.cmd.exec", {**base, "env": env})
    for err in CLI_ERROR:
        _ok("cli.cmd.exec", {**base, "ok": False, "exit_code": "nonzero", "error": err})
    _ok("cli.cmd.exec", base)
    assert _reject("cli.cmd.exec", {**base, "env": "other"}) == "enum_mismatch"
    assert _reject("cli.cmd.exec", {**base, "error": "other2"}) == "enum_mismatch"


def test_budget_doc_registers_grape_dsh_row():
    doc = DOC.read_text(encoding="utf-8")
    rows = [line for line in doc.splitlines() if line.startswith("| `grape-dsh`")]
    assert len(rows) == 1, "grape-dsh 应有且仅有一行预算登记"
    row = rows[0]
    for token in ("1 事件", "60s", "队列", "折叠"):
        assert token in row, f"grape-dsh 预算行缺少数值/口径: {token}"
    assert row.count("rationale：") >= 3, "grape-dsh 每个数值都要带一句 rationale"
