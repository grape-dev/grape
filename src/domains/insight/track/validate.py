"""收数校验 + 二次脱敏（服务端这一侧的第二道闸）。

不信任客户端已脱敏：SDK 做过一遍，这里再做一遍。
校验顺序：形状 → 目录 → props（键/类型/枚举/长度）→ 单事件体积。
"""
import json
import re

from .catalog import BY_NAME, ALL_EVENTS, ACTION_EVENTS, ANON_ALLOWED

NAME_RE = re.compile(r"^[a-z][a-z0-9_.]{2,63}$")
MAX_PROPS = 20
MAX_VALUE_LEN = 128
MAX_EVENT_BYTES = 2048
MAX_BATCH = 50
MAX_BODY = 64 * 1024

REDACTED = "[redacted]"

# 与 SDK 保持同一份黑名单（纵深防御，不是重复劳动）
KEY_HINTS = (
    "title", "body", "description", "prompt", "content", "message",
    "token", "secret", "password", "passwd", "key", "path", "file",
    "url", "email", "phone", "repo", "issue", "owner", "user",
)
SECRET_PATTERNS = [
    re.compile(r"grape_[A-Za-z0-9_-]{8,}"),
    re.compile(r"tko_[A-Za-z0-9_-]{8,}"),
    re.compile(r"rta_[A-Za-z0-9_-]{8,}"),
    re.compile(r"tk_[A-Za-z0-9_-]{8,}"),
    re.compile(r"Bearer\s+\S+", re.I),
    re.compile(r"sk-[A-Za-z0-9]{8,}"),
    re.compile(r"-----BEGIN"),
    re.compile(r"^\s*[A-Za-z]:\\"),
    re.compile(r"^\s*\\\\[^\\]+\\"),
    re.compile(r"/home/"),
    re.compile(r"/Users/"),
]


def _hinted(key: str) -> bool:
    k = key.lower()
    return any(h in k for h in KEY_HINTS)


def _secret_value(v) -> bool:
    return isinstance(v, str) and any(p.search(v) for p in SECRET_PATTERNS)


def redact_props(props, schema=None):
    """扁平化 + 脱敏 + 按 schema 校验。返回 (clean, rejected_count, redacted_count, reason)。

    props 只允许扁平标量；嵌套对象/数组整键丢弃。
    """
    clean, rejected, redacted = {}, 0, 0
    if props is None:
        return clean, 0, 0, None
    if not isinstance(props, dict):
        return clean, 1, 0, "bad_props"

    kept = 0
    for k, v in props.items():
        if kept >= MAX_PROPS:
            rejected += 1
            continue
        if isinstance(v, (dict, list)):
            rejected += 1
            continue
        if _hinted(k) or _secret_value(v):
            clean[k] = REDACTED
            kept += 1
            redacted += 1
            continue
        if isinstance(v, str) and len(v) > MAX_VALUE_LEN:
            clean[k] = v[:MAX_VALUE_LEN]
            kept += 1
            continue
        clean[k] = v
        kept += 1

    # schema 校验：只校验显式声明过的键（未声明的键保留，便于将来加字段不改协议）
    if schema:
        for k, rule in schema.items():
            if k not in clean:
                continue
            v = clean[k]
            if "enum" in rule and v not in rule["enum"]:
                if v == REDACTED:      # 已脱敏的值不参与枚举校验
                    continue
                return clean, rejected, redacted, f"bad_enum:{k}"
            t = rule.get("type")
            if t == "boolean" and not isinstance(v, bool):
                return clean, rejected, redacted, f"bad_type:{k}"
            if t == "integer" and not isinstance(v, int):
                return clean, rejected, redacted, f"bad_type:{k}"
            if t == "string" and not isinstance(v, str):
                return clean, rejected, redacted, f"bad_type:{k}"
    return clean, rejected, redacted, None


def check_event(evt, anon: bool = False):
    """校验单条事件。返回 (normalized|None, reason|None)。

    未注册事件返回 reason='unknown_event'——只计数不入库，由观测端看到。
    """
    if not isinstance(evt, dict):
        return None, "not_object"

    name = evt.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        return None, "bad_name"
    if name not in ALL_EVENTS:
        return None, "unknown_event"
    if anon and name not in ANON_ALLOWED:
        return None, "action_not_allowed_on_anon"

    etype = evt.get("type") or BY_NAME[name]["type"]
    if etype not in ("pageview", "action", "sys"):
        return None, "bad_type"

    page = evt.get("page") if isinstance(evt.get("page"), dict) else None
    if etype == "pageview" and not (page and isinstance(page.get("id"), str)):
        return None, "page_id_required"

    props, rej, red, why = redact_props(evt.get("props"), BY_NAME[name].get("props"))
    if why:
        return None, why

    out = {
        "event_id": evt.get("event_id"),
        "name": name,
        "type": etype,
        "client_ts": evt.get("ts") if isinstance(evt.get("ts"), int) else 0,
        "page_id": (page or {}).get("id", "")[:48] if page else "",
        "props": props,
        "repo_ref": evt.get("repo_ref") if isinstance(evt.get("repo_ref"), str) else "",
        "sample": evt.get("sample") if isinstance(evt.get("sample"), (int, float)) else 1,
        "rejected_props": rej,
        "redacted_props": red,
    }
    try:
        size = len(json.dumps(out["props"], ensure_ascii=False).encode("utf-8"))
    except Exception:  # noqa: BLE001
        size = MAX_EVENT_BYTES + 1
    if size > MAX_EVENT_BYTES:
        return None, "event_too_large"
    if not out["event_id"] or not isinstance(out["event_id"], str):
        return None, "missing_event_id"
    return out, None


def check_payload(payload, anon: bool = False):
    """校验整个批次。返回 (meta, events, rejected_pairs)。"""
    if not isinstance(payload, dict):
        raise ValueError("bad_payload")
    batch = payload.get("batch")
    if not isinstance(batch, list) or not batch or len(batch) > MAX_BATCH:
        raise ValueError("bad_batch")

    applied = payload.get("app") if isinstance(payload.get("app"), dict) else {}
    device = payload.get("device") if isinstance(payload.get("device"), dict) else {}

    meta = {
        "app_id": str(applied.get("id") or "")[:32],
        "app_version": str(applied.get("version") or "")[:32],
        "channel": str(applied.get("channel") or "")[:16],
        "device_id": str(device.get("device_id") or "")[:40],
        "session_id": str(device.get("session_id") or "")[:40],
    }

    events, rejected = [], []
    for raw in batch:
        evt, why = check_event(raw, anon=anon)
        if why:
            rejected.append((why, (raw or {}).get("name") if isinstance(raw, dict) else ""))
            continue
        events.append(evt)
    return meta, events, rejected