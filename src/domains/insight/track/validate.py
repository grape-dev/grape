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

#: 拒收原因的**固定枚举**（双轨 CS1：表注释、观测面板、台账聚合三处必须同一套取值；
#: 之前注释只写 3 个、代码却产出 `bad_enum:node` 这类带键名拼接值，面板按枚举过滤永远为空）。
REJECT_REASONS = frozenset({
    "unknown_event",          # 事件未在目录登记 / 已 retired
    "enum_mismatch",          # props 枚举越界（含 catalog 声明的 min/max 越界）
    "bad_type",               # props 类型不符
    "bad_shape",              # 报文/事件形状不合法（非对象、缺 page、批次超限、名字不合法）
    "too_large",              # 单事件 props 超体积
    "missing_event_id",       # 缺幂等键
    "not_allowed_on_anon",    # 匿名通道不允许的 action 事件
    "app_mismatch",           # 头部 app 与报文 app 不一致
    "clock_skew",             # 客户端时间戳偏差超窗口
})

_REASON_ALIAS = {
    "bad_enum": "enum_mismatch",
    "bad_props": "bad_shape",
    "not_object": "bad_shape",
    "bad_name": "bad_shape",
    "bad_payload": "bad_shape",
    "bad_batch": "bad_shape",
    "page_id_required": "bad_shape",
    "event_too_large": "too_large",
    "action_not_allowed_on_anon": "not_allowed_on_anon",
}


def normalize_reason(why: str) -> str:
    """把内部细粒度原因收口成 `REJECT_REASONS` 里的固定枚举。"""
    if not why:
        return "bad_shape"
    base = why.split(":", 1)[0]
    if base in REJECT_REASONS:
        return base
    return _REASON_ALIAS.get(base, "bad_shape")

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
            # CS8：catalog 里声明的 min/max 必须真的执行——只写不校验等于给下游一个假契约
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                lo, hi = rule.get("min"), rule.get("max")
                if (lo is not None and v < lo) or (hi is not None and v > hi):
                    return clean, rejected, redacted, f"bad_enum:{k}"
            # 字符串的 max 是长度上限（catalog 里 node 声明的 max:64 就是这个语义）
            if isinstance(v, str) and isinstance(rule.get("max"), int) and len(v) > rule["max"]:
                clean[k] = v[:rule["max"]]
    return clean, rejected, redacted, None


def _clamp_sample(v) -> float:
    """采样率钳制到 (0, 1]：客户端传 0/负数/超大值都不该把落库比例带偏（附加观察项）。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 1.0
    return max(0.0001, min(1.0, float(v)))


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

    # repo_ref 落 dim_repo.repo_key（VARCHAR(256)）：超长会导致每次换码都失败并逐条告警打库
    repo_ref = evt.get("repo_ref") if isinstance(evt.get("repo_ref"), str) else ""
    if len(repo_ref) > 256:
        return None, "bad_shape"

    out = {
        "event_id": evt.get("event_id"),
        "name": name,
        "type": etype,
        "client_ts": evt.get("ts") if isinstance(evt.get("ts"), int) else 0,
        "page_id": (page or {}).get("id", "")[:48] if page else "",
        "props": props,
        "repo_ref": repo_ref,
        "sample": _clamp_sample(evt.get("sample")),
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
            rejected.append((normalize_reason(why),
                             (raw or {}).get("name") if isinstance(raw, dict) else ""))
            continue
        events.append(evt)
    return meta, events, rejected