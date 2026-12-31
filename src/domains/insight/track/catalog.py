import json
import logging

from . import ddl as _ddl

log = logging.getLogger(__name__)

EVENT_CATALOG = [
    {"name": "grape.panel.live", "type": "pageview",
     "description": "工作台实时面板打开"},
    {"name": "grape.panel.browse", "type": "pageview",
     "description": "工作台浏览面板打开"},
    {"name": "grape.panel.machine", "type": "pageview",
     "description": "本机接入面板打开"},
    {"name": "grape.chat", "type": "pageview",
     "description": "对话页打开"},
    {"name": "grape.config", "type": "pageview",
     "description": "配置页打开"},

    {"name": "takeover.start", "type": "action",
     "props": {"node": {"type": "string", "max": 64}}, "repo_ref": True,
     "description": "发起人工接管（按节点名分桶）"},
    {"name": "takeover.session.open", "type": "action",
     "props": {"resumed": {"type": "boolean"}}, "repo_ref": True,
     "description": "打开接管会话（含是否恢复）"},
    {"name": "takeover.abort", "type": "action",
     "props": {"reason": {"enum": ["user_abort", "rpc_failed", "env_mismatch",
                                   "no_permission", "missing_context", "unknown"]}},
     "repo_ref": True,
     "description": "中断接管（原因枚举）"},
    {"name": "takeover.confirm_done", "type": "action",
     "props": {"node": {"type": "string", "max": 64},
               "elapsed_bucket": {"enum": ["lt5m", "5_30m", "30_2h", "2_12h", "gt12h"]}},
     "repo_ref": True,
     "description": "接管完成确认（节点 + 耗时档）"},

    {"name": "issue.create.submit", "type": "action",
     "props": {"mode": {"enum": ["execute", "takeover", "plain"]}}, "repo_ref": True,
     "description": "提交新建需求（执行/接管/普通三种模式）"},
    {"name": "issue.create.result", "type": "action",
     "props": {"ok": {"type": "boolean"},
               "code": {"enum": ["OK", "NO_TOKEN", "VALIDATION", "NO_PERMISSION",
                                 "NOT_READY", "UPSTREAM", "TIMEOUT", "UNKNOWN"]}},
     "repo_ref": True,
     "description": "新建需求结果（成败 + 错误码枚举）"},

    {"name": "config.save", "type": "action",
     "props": {"changed_fields": {"type": "integer", "min": 0, "max": 20},
               "ok": {"type": "boolean"}},
     "description": "保存配置（变更字段数 + 是否成功）"},

    {"name": "ui.error", "type": "action",
     "props": {"surface": {"enum": ["panel", "browse", "live", "machine", "chat", "config", "takeover"]},
               "code": {"enum": ["NO_TOKEN", "TIMEOUT", "HTTP_4XX", "HTTP_5XX", "SCHEMA", "UNKNOWN"]},
               "status": {"type": "integer", "min": 0, "max": 599},
               "retry": {"type": "boolean"}},
     "description": "阻断性错误（页面 + 错误码 + HTTP 状态 + 是否重试）"},

    {"name": "grape.feedback.open", "type": "action",
     "description": "打开反馈入口"},
    {"name": "grape.feedback.submit", "type": "action",
     "props": {"type": {"enum": ["bug", "feature", "ux", "other"]},
               "ok": {"type": "boolean"}},
     "description": "提交反馈（类型 + 是否成功，不含正文）"},

    {"name": "grape.chat.send", "type": "action",
     "props": {"has_image": {"type": "boolean"},
               "len_bucket": {"enum": ["lt50", "50_200", "gt200"]},
               "ok": {"type": "boolean"}},
     "repo_ref": True,
     "description": "发送消息（是否带图、长度分桶、是否成功）"},
    {"name": "grape.chat.open", "type": "action",
     "props": {"source": {"enum": ["list", "focus", "browse"]}}, "repo_ref": True,
     "description": "打开对话（来源：列表/焦点/浏览）"},

    {"name": "grape.pin.toggle", "type": "action",
     "props": {"target": {"enum": ["issue", "repo"]}, "on": {"type": "boolean"}},
     "repo_ref": True,
     "description": "切换观察项（issue/repo，开或关）"},
    {"name": "grape.pin.add", "type": "action",
     "props": {"target": {"enum": ["issue", "repo"]}}, "repo_ref": True,
     "description": "添加观察项（issue/repo）"},

    {"name": "grape.machine.check", "type": "action",
     "props": {"state": {"enum": ["found", "not_found", "env_mismatch", "read_error", "error"]}},
     "description": "本机环境检查（结果枚举，不含地址与设备名）"},
    {"name": "grape.machine.onboard", "type": "action",
     "props": {"phase": {"enum": ["start", "done", "failed"]}, "ok": {"type": "boolean"}},
     "description": "本机接入引导（阶段 + 是否成功）"},
    {"name": "grape.machine.worker", "type": "action",
     "props": {"action": {"enum": ["start", "restart", "logout"]}, "ok": {"type": "boolean"}},
     "description": "本机 worker 操作（启动/重启/登出 + 是否成功）"},

    {"name": "takeover.redispatch", "type": "action",
     "props": {"ok": {"type": "boolean"}}, "repo_ref": True,
     "description": "流水线改派重试（是否成功）"},
    {"name": "issue.handoff", "type": "action",
     "props": {"ok": {"type": "boolean"}, "to_scene": {"type": "string", "max": 64}},
     "repo_ref": True,
     "description": "需求交办到其他场景（成败 + 目标场景名）"},

    {"name": "tool.invoke", "type": "action",
     "props": {"tool": {"type": "string", "max": 64},
               "duration_ms": {"type": "integer", "min": 0, "max": 600000},
               "outcome": {"enum": ["ok", "error", "timeout"]},
               "channel": {"enum": ["native", "cli", "run"]},
               "category": {"type": "string", "max": 32},
               "write": {"type": "boolean"},
               "handoff": {"type": "boolean"},
               "err": {"type": "string", "max": 64},
               "session_kind": {"type": "string", "max": 32}},
     "repo_ref": True,
     "description": "宿主工具调用（工具/耗时/结果/通道/分类/写操作/交办/错误/会话类型）"},

    {"name": "voice.capture", "type": "action",
     "props": {"origin": {"type": "string", "max": 32},
               "kind": {"enum": ["complaint", "wish", "error_report"]},
               "ok": {"type": "boolean"}},
     "description": "语音采集（来源/类型/是否成功，不含正文）"},
    {"name": "voice.prompt", "type": "action",
     "props": {"matched": {"type": "boolean"}},
     "description": "语音提示（是否命中）"},
    {"name": "app.start", "type": "action",
     "props": {"version": {"type": "string", "max": 32},
               "first_run": {"type": "boolean"},
               "channel": {"type": "string", "max": 16}},
     "description": "应用启动（版本/是否首次/渠道）"},

    {"name": "kit.tool.invoke", "type": "action",
     "props": {"tool": {"type": "string", "max": 64},
               "duration_ms": {"type": "integer", "min": 0, "max": 600000},
               "outcome": {"enum": ["ok", "failed", "timeout"]},
               "channel": {"enum": ["native", "cli", "run"]},
               "err_class": {"enum": ["api_4xx", "api_5xx", "api_timeout",
                                      "cli_error", "local_error"]},
               "harness": {"enum": ["opencode", "workbuddy", "codearts", "officeace",
                                    "dsh", "codex", "openclaw", "hermes",
                                    "atomcode", "unknown"]},
               "app_version": {"type": "string", "max": 16}},
     "repo_ref": True,
     "description": "kit 工具调用（工具/耗时/结果/通道）"},
    {"name": "kit.tool.burst", "type": "action",
     "props": {"folded": {"type": "integer", "min": 0, "max": 200}},
     "description": "kit 突发工具调用折叠计数"},
    {"name": "kit.voice.submit", "type": "action",
     "props": {"kind": {"enum": ["complaint", "wish", "error_report"]},
               "ok": {"type": "boolean"}},
     "repo_ref": True,
     "description": "kit 语音反馈提交（类型/是否成功）"},

    {"name": "cli.cmd.exec", "type": "action",
     "props": {"command": {"type": "string", "max": 32},
               "ok": {"type": "boolean"},
               "exit_code": {"enum": ["ok", "nonzero"]},
               "duration_ms": {"type": "integer", "min": 0, "max": 600000},
               "harness": {"enum": ["claude", "cursor", "codex", "windsurf",
                                    "vscode", "terminal"]},
               "env": {"enum": ["claude", "cursor", "codex", "windsurf",
                                "vscode", "terminal"]},
               "error": {"enum": ["auth", "permission", "validation", "not_found",
                                  "conflict", "rate_limit", "server", "network",
                                  "timeout", "cancelled", "other"]}},
     "repo_ref": True,
     "description": "CLI 命令执行（命令/成败/退出码/耗时/宿主）"},
    {"name": "cli.voice.submit", "type": "action",
     "props": {"kind": {"enum": ["complaint", "wish", "error_report"]},
               "ok": {"type": "boolean"}},
     "repo_ref": True,
     "description": "CLI 语音反馈提交（类型/是否成功）"},

    {"name": "kit.session.start", "type": "sys",
     "props": {"harness": {"enum": ["opencode", "workbuddy", "codearts", "officeace",
                                    "dsh", "codex", "openclaw", "hermes",
                                    "atomcode", "unknown"]},
               "app_version": {"type": "string", "max": 16},
               "os": {"enum": ["darwin", "linux", "windows"]}},
     "description": "kit 会话启动（harness/版本/系统）"},
    {"name": "sys.heartbeat", "type": "sys",
     "props": {"local_pv": {"type": "integer", "min": 0},
               "local_events": {"type": "integer", "min": 0},
               "dropped": {"type": "integer", "min": 0},
               "local_tool_invokes": {"type": "integer", "min": 0},
               "local_tool_dropped": {"type": "integer", "min": 0}},
     "description": "客户端心跳（本地 PV/事件数/丢弃数与工具调用/工具丢弃计数）"},
]

OWNER = "grape-dsh"
CATALOG_VERSION = "2026-12-30"

PAGE_EVENTS = {e["name"] for e in EVENT_CATALOG if e["type"] == "pageview"}
ACTION_EVENTS = {e["name"] for e in EVENT_CATALOG if e["type"] == "action"}
ALL_EVENTS = {e["name"] for e in EVENT_CATALOG}
BY_NAME = {e["name"]: e for e in EVENT_CATALOG}

ANON_ALLOWED = PAGE_EVENTS | {"sys.heartbeat"}


def seed(conn) -> int:
    added = 0
    failed = 0
    for e in EVENT_CATALOG:
        name = e["name"]
        schema_json = "{}"
        if e.get("props"):
            schema_json = json.dumps(e["props"], ensure_ascii=False, sort_keys=True)
        desc = str(e.get("description") or "")
        vals = (e["type"], OWNER, schema_json, desc)
        try:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO {_ddl.TABLE_CATALOG} "
                "(name, type, owner, schema_json, status, since, description) "
                "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                (name, e["type"], OWNER, schema_json, CATALOG_VERSION, desc),
            )
            added += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.execute(
                f"UPDATE {_ddl.TABLE_CATALOG} "
                "SET type=?, owner=?, schema_json=?, description=? "
                "WHERE name=? AND ("
                "type IS NULL OR type <> ? OR "
                "owner IS NULL OR owner <> ? OR "
                "schema_json IS NULL OR schema_json <> ? OR "
                "description IS NULL OR description <> ?)",
                (*vals, name, *vals),
            )
        except Exception as exc:  # noqa: BLE001
            failed += 1
            log.warning(f"obs-track catalog: 播种事件 {name} 失败: {exc!r}")
    if failed:
        log.warning(f"obs-track catalog: 播种失败 {failed} 条（成功新增 {added} 条）")
    return added
