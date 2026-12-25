"""事件目录：30 个业务事件 + 2 个系统事件。

与 SDK 的 catalog/events.json 同源；服务端在这里注册并做落库校验。
新增事件只改本文件 + 重启进程（会重新播种），不改表结构。

每条都带 description（一句话说明用途，不含内网地址/设备名/用户正文），
seed 时写入 grape_t_obs_track_event_catalog 全部字段，并对已存在的老行回填同步——
INSERT OR IGNORE 命中不了老行，光加文案/扩展 props 不重启不更新也看不出变化。
"""
import json
import logging

from . import ddl as _ddl

log = logging.getLogger(__name__)

EVENT_CATALOG = [
    # 页面 PV（5）—— 无 props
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

    # 接管（4）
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

    # 创建需求（2）
    {"name": "issue.create.submit", "type": "action",
     "props": {"mode": {"enum": ["execute", "takeover", "plain"]}}, "repo_ref": True,
     "description": "提交新建需求（执行/接管/普通三种模式）"},
    {"name": "issue.create.result", "type": "action",
     "props": {"ok": {"type": "boolean"},
               "code": {"enum": ["OK", "NO_TOKEN", "VALIDATION", "NO_PERMISSION",
                                 "NOT_READY", "UPSTREAM", "TIMEOUT", "UNKNOWN"]}},
     "repo_ref": True,
     "description": "新建需求结果（成败 + 错误码枚举）"},

    # 配置（1）
    {"name": "config.save", "type": "action",
     "props": {"changed_fields": {"type": "integer", "min": 0, "max": 20},
               "ok": {"type": "boolean"}},
     "description": "保存配置（变更字段数 + 是否成功）"},

    # 异常（1）—— 只采阻断性错误
    {"name": "ui.error", "type": "action",
     "props": {"surface": {"enum": ["panel", "browse", "live", "machine", "chat", "config", "takeover"]},
               "code": {"enum": ["NO_TOKEN", "TIMEOUT", "HTTP_4XX", "HTTP_5XX", "SCHEMA", "UNKNOWN"]},
               "status": {"type": "integer", "min": 0, "max": 599},
               "retry": {"type": "boolean"}},
     "description": "阻断性错误（页面 + 错误码 + HTTP 状态 + 是否重试）"},

    # 反馈（2）—— 唯一的主动反馈信号；标题/正文/步骤/期望一律不上报
    {"name": "grape.feedback.open", "type": "action",
     "description": "打开反馈入口"},
    {"name": "grape.feedback.submit", "type": "action",
     "props": {"type": {"enum": ["bug", "feature", "ux", "other"]},
               "ok": {"type": "boolean"}},
     "description": "提交反馈（类型 + 是否成功，不含正文）"},

    # 对话（2）
    {"name": "grape.chat.send", "type": "action",
     "props": {"has_image": {"type": "boolean"},
               "len_bucket": {"enum": ["lt50", "50_200", "gt200"]},
               "ok": {"type": "boolean"}},
     "repo_ref": True,
     "description": "发送消息（是否带图、长度分桶、是否成功）"},
    {"name": "grape.chat.open", "type": "action",
     "props": {"source": {"enum": ["list", "focus", "browse"]}}, "repo_ref": True,
     "description": "打开对话（来源：列表/焦点/浏览）"},

    # 观察列表 / Pin（2）
    {"name": "grape.pin.toggle", "type": "action",
     "props": {"target": {"enum": ["issue", "repo"]}, "on": {"type": "boolean"}},
     "repo_ref": True,
     "description": "切换观察项（issue/repo，开或关）"},
    {"name": "grape.pin.add", "type": "action",
     "props": {"target": {"enum": ["issue", "repo"]}}, "repo_ref": True,
     "description": "添加观察项（issue/repo）"},

    # 本机接入（3）—— 只报状态枚举；baseUrl / worker URL / 设备名一律不上报
    {"name": "grape.machine.check", "type": "action",
     "props": {"state": {"enum": ["found", "not_found", "env_mismatch", "read_error", "error"]}},
     "description": "本机环境检查（结果枚举，不含地址与设备名）"},
    {"name": "grape.machine.onboard", "type": "action",
     "props": {"phase": {"enum": ["start", "done", "failed"]}, "ok": {"type": "boolean"}},
     "description": "本机接入引导（阶段 + 是否成功）"},
    {"name": "grape.machine.worker", "type": "action",
     "props": {"action": {"enum": ["start", "restart", "logout"]}, "ok": {"type": "boolean"}},
     "description": "本机 worker 操作（启动/重启/登出 + 是否成功）"},

    # 流水线改派（2）
    {"name": "takeover.redispatch", "type": "action",
     "props": {"ok": {"type": "boolean"}}, "repo_ref": True,
     "description": "流水线改派重试（是否成功）"},
    {"name": "issue.handoff", "type": "action",
     "props": {"ok": {"type": "boolean"}, "to_scene": {"type": "string", "max": 64}},
     "repo_ref": True,
     "description": "需求交办到其他场景（成败 + 目标场景名）"},

    # dsh 宿主工具（1）—— 工具名只落限长桶，不收工具入参正文
    {"name": "tool.invoke", "type": "action",
     "props": {"tool": {"type": "string", "max": 64},
               "duration_ms": {"type": "integer", "min": 0, "max": 600000},
               "outcome": {"enum": ["ok", "error", "timeout"]},
               "channel": {"enum": ["native", "cli", "run"]}},
     "description": "宿主工具调用（工具/耗时/结果/通道）"},

    # kit 遥测（3）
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

    # cli 遥测（2）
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

    # 系统（2，不计入业务事件）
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
     "description": "客户端心跳（本地 PV/事件数/丢弃数）"},
]

OWNER = "grape-dsh"
CATALOG_VERSION = "2026-12-01"

PAGE_EVENTS = {e["name"] for e in EVENT_CATALOG if e["type"] == "pageview"}
ACTION_EVENTS = {e["name"] for e in EVENT_CATALOG if e["type"] == "action"}
ALL_EVENTS = {e["name"] for e in EVENT_CATALOG}
BY_NAME = {e["name"]: e for e in EVENT_CATALOG}

#: 允许走匿名通道的事件（只收页面事件 + 心跳，动作事件一律拒绝）
ANON_ALLOWED = PAGE_EVENTS | {"sys.heartbeat"}


def seed(conn) -> int:
    """把目录播种进 grape_t_obs_track_event_catalog（幂等）。返回新增条数。

    未注册的事件在收数时只计数不入库——所以"忘了注册"是可观测的，而不是静默丢弃。

    目录以本文件为准：新行随 INSERT 写入；老行（INSERT OR IGNORE 命中不了）另跑一条
    UPDATE 同步 schema_json / type / owner / status / since / description，值不同才写——
    改目录（新增事件、扩展既有事件 props、改文案）只需改本文件 + 重启，不必手改库。
    """
    added = 0
    failed = 0
    for e in EVENT_CATALOG:
        name = e["name"]
        schema_json = "{}"
        if e.get("props"):
            schema_json = json.dumps(e["props"], ensure_ascii=False, sort_keys=True)
        desc = str(e.get("description") or "")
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
                "SET type=?, owner=?, schema_json=?, status='active', since=?, description=? "
                "WHERE name=? AND ("
                "type IS NULL OR type <> ? OR "
                "owner IS NULL OR owner <> ? OR "
                "schema_json IS NULL OR schema_json <> ? OR "
                "status IS NULL OR status <> 'active' OR "
                "since IS NULL OR since <> ? OR "
                "description IS NULL OR description <> ?)",
                (e["type"], OWNER, schema_json, CATALOG_VERSION, desc, name,
                 e["type"], OWNER, schema_json, CATALOG_VERSION, desc),
            )
        except Exception as exc:  # noqa: BLE001 - 播种失败不该阻断启动，但必须留痕
            failed += 1
            log.warning(f"obs-track catalog: 播种事件 {name} 失败: {exc!r}")
    if failed:
        # 目录为空会让所有事件被判 unknown_event 整批拒收，静默失败会把故障藏起来
        log.warning(f"obs-track catalog: 播种失败 {failed} 条（成功新增 {added} 条）")
    return added