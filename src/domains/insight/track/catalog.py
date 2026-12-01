"""事件目录：24 个业务事件 + 1 个系统心跳。

与 SDK 的 catalog/events.json 同源；服务端在这里注册并做落库校验。
新增事件只改本文件 + 重启进程（会重新播种），不改表结构。
"""

EVENT_CATALOG = [
    # 页面 PV（5）—— 无 props
    {"name": "grape.panel.live", "type": "pageview"},
    {"name": "grape.panel.browse", "type": "pageview"},
    {"name": "grape.panel.machine", "type": "pageview"},
    {"name": "grape.chat", "type": "pageview"},
    {"name": "grape.config", "type": "pageview"},

    # 接管（4）
    {"name": "takeover.start", "type": "action",
     "props": {"node": {"type": "string", "max": 64}}, "repo_ref": True},
    {"name": "takeover.session.open", "type": "action",
     "props": {"resumed": {"type": "boolean"}}, "repo_ref": True},
    {"name": "takeover.abort", "type": "action",
     "props": {"reason": {"enum": ["user_abort", "rpc_failed", "env_mismatch",
                                   "no_permission", "missing_context", "unknown"]}},
     "repo_ref": True},
    {"name": "takeover.confirm_done", "type": "action",
     "props": {"node": {"type": "string", "max": 64},
               "elapsed_bucket": {"enum": ["lt5m", "5_30m", "30_2h", "2_12h", "gt12h"]}},
     "repo_ref": True},

    # 创建需求（2）
    {"name": "issue.create.submit", "type": "action",
     "props": {"mode": {"enum": ["execute", "takeover", "plain"]}}, "repo_ref": True},
    {"name": "issue.create.result", "type": "action",
     "props": {"ok": {"type": "boolean"},
               "code": {"enum": ["OK", "NO_TOKEN", "VALIDATION", "NO_PERMISSION",
                                 "NOT_READY", "UPSTREAM", "TIMEOUT", "UNKNOWN"]}},
     "repo_ref": True},

    # 配置（1）
    {"name": "config.save", "type": "action",
     "props": {"changed_fields": {"type": "integer", "min": 0, "max": 20},
               "ok": {"type": "boolean"}}},

    # 异常（1）—— 只采阻断性错误
    {"name": "ui.error", "type": "action",
     "props": {"surface": {"enum": ["panel", "browse", "live", "machine", "chat", "config", "takeover"]},
               "code": {"enum": ["NO_TOKEN", "TIMEOUT", "HTTP_4XX", "HTTP_5XX", "SCHEMA", "UNKNOWN"]},
               "status": {"type": "integer", "min": 0, "max": 599},
               "retry": {"type": "boolean"}}},

    # 反馈（2）—— 唯一的主动反馈信号；标题/正文/步骤/期望一律不上报
    {"name": "grape.feedback.open", "type": "action"},
    {"name": "grape.feedback.submit", "type": "action",
     "props": {"type": {"enum": ["bug", "feature", "ux", "other"]},
               "ok": {"type": "boolean"}}},

    # 对话（2）
    {"name": "grape.chat.send", "type": "action",
     "props": {"has_image": {"type": "boolean"},
               "len_bucket": {"enum": ["lt50", "50_200", "gt200"]},
               "ok": {"type": "boolean"}},
     "repo_ref": True},
    {"name": "grape.chat.open", "type": "action",
     "props": {"source": {"enum": ["list", "focus", "browse"]}}, "repo_ref": True},

    # 观察列表 / Pin（2）
    {"name": "grape.pin.toggle", "type": "action",
     "props": {"target": {"enum": ["issue", "repo"]}, "on": {"type": "boolean"}},
     "repo_ref": True},
    {"name": "grape.pin.add", "type": "action",
     "props": {"target": {"enum": ["issue", "repo"]}}, "repo_ref": True},

    # 本机接入（3）—— 只报状态枚举；baseUrl / worker URL / 设备名一律不上报
    {"name": "grape.machine.check", "type": "action",
     "props": {"state": {"enum": ["found", "not_found", "env_mismatch", "read_error", "error"]}}},
    {"name": "grape.machine.onboard", "type": "action",
     "props": {"phase": {"enum": ["start", "done", "failed"]}, "ok": {"type": "boolean"}}},
    {"name": "grape.machine.worker", "type": "action",
     "props": {"action": {"enum": ["start", "restart", "logout"]}, "ok": {"type": "boolean"}}},

    # 流水线改派（2）
    {"name": "takeover.redispatch", "type": "action",
     "props": {"ok": {"type": "boolean"}}, "repo_ref": True},
    {"name": "issue.handoff", "type": "action",
     "props": {"ok": {"type": "boolean"}, "to_scene": {"type": "string", "max": 64}},
     "repo_ref": True},

    # 系统（1，不计入业务事件）
    {"name": "sys.heartbeat", "type": "sys",
     "props": {"local_pv": {"type": "integer", "min": 0},
               "local_events": {"type": "integer", "min": 0},
               "dropped": {"type": "integer", "min": 0}}},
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
    """把目录播种进 obs_track_event_catalog（幂等）。返回新增条数。

    未注册的事件在收数时只计数不入库——所以"忘了注册"是可观测的，而不是静默丢弃。
    """
    added = 0
    for e in EVENT_CATALOG:
        schema_json = "{}"
        if e.get("props"):
            import json
            schema_json = json.dumps(e["props"], ensure_ascii=False, sort_keys=True)
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO obs_track_event_catalog "
                "(name, type, owner, schema_json, status, since, description) "
                "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                (e["name"], e["type"], OWNER, schema_json, CATALOG_VERSION, ""),
            )
            added += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        except Exception:  # noqa: BLE001 - 播种失败不该阻断启动
            pass
    return added