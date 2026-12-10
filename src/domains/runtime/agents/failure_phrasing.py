from __future__ import annotations

import os
import re

SCOPE_PIPELINE = "pipeline"
SCOPE_CHAT = "chat"
SCOPE_AUTOPILOT = "autopilot"
DEFAULT_SCOPE = SCOPE_PIPELINE
SCOPE_ENV = "GRAPE_FAILURE_PHRASING_SCOPE"
_NEW_PHRASING_SCOPES = (SCOPE_PIPELINE, "")

REASON_READONLY = "readonly_protected"
REASON_PERMISSION = "permission"
REASON_SECURITY_POLICY = "security_policy"
REASON_UNCLASSIFIED = "unclassified"

REASONS = (REASON_READONLY, REASON_PERMISSION, REASON_SECURITY_POLICY, REASON_UNCLASSIFIED)
CLASSIFIED_REASONS = (REASON_READONLY, REASON_PERMISSION, REASON_SECURITY_POLICY)

REASON_LABELS = {
    REASON_READONLY: "该位置是只读副本或受保护路径",
    REASON_PERMISSION: "当前权限不足",
    REASON_SECURITY_POLICY: "触发了安全策略",
    REASON_UNCLASSIFIED: "发生了未能归类的失败",
}

ACTION_SETS = {
    REASON_READONLY: (
        "授权修改仓库源文件并提交 PR",
        "仅输出修改建议，由你手工提交",
    ),
    REASON_PERMISSION: (
        "说明所需授权级别并等待授权",
        "仅输出补丁，由你提交",
    ),
    REASON_SECURITY_POLICY: (
        "给出可读策略名与等价替代做法后重试",
        "改为仅输出建议",
    ),
    REASON_UNCLASSIFIED: (
        "重试一次",
        "仅输出建议",
    ),
}

_SECURITY_PATTERNS = (
    "security policy", "policy guard", "blocked by policy", "policy_denied",
    "forbidden by policy", "安全策略", "策略拦截", "命中策略", "规则拦截",
    "guard_denied", "policy_blocked",
)
_PERMISSION_PATTERNS = (
    "permission denied", "permission-denied", "eacces", "eperm",
    "unauthorized", "not authorized", "write permission", "no write access",
    "权限不足", "无权", "没有权限", "缺少权限", "写权限",
)
_READONLY_PATTERNS = (
    "read-only", "readonly", "read only", "erofs", "只读", "受保护",
    "protected path", "protected file", "reserved copy", "immutable",
)

_CODE_MAP = {
    "EROFS": REASON_READONLY,
    "EACCES": REASON_PERMISSION,
    "EPERM": REASON_PERMISSION,
    "403": REASON_PERMISSION,
    "READONLY": REASON_READONLY,
    "READ_ONLY": REASON_READONLY,
    "PROTECTED": REASON_READONLY,
    "POLICY": REASON_SECURITY_POLICY,
    "SECURITY_POLICY": REASON_SECURITY_POLICY,
}

_KIND_MAP = {key.lower(): value for key, value in _CODE_MAP.items()}

_TARGET_RE = re.compile(r"(?P<path>[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+):(?P<line>\d+)")
_TARGET_LINE_RE = re.compile(r"(?P<path>[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+)\s*(?:第)?\s*(?P<line>\d+)\s*行")
_ISSUE_WORKSPACE_RE = re.compile(r"[/\\]issues[/\\][^/\\]+[/\\][^/\\]+[/\\]")
_WORKSPACES_RE = re.compile(r"[/\\]workspaces[/\\]")


# 注：与 review_materials._clip_env_int / event_store._env_int 为同口径三副本；
# 仓库既有约定是每文件本地小 helper（全库 ~20 处同形），跨文件抽公共件收益小
# 且会新增横切 import，故不复用、保持本地。
def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except Exception:
        return default


# 数值口径（架构守护 B2 占位法，policy bound 非实测最终值）：
#   _SUMMARY_MAX=120 <undecided: 需要失败事件摘要长度分布（p95）实测>
#   _LOG_TEXT_MAX=8000 <undecided: 需要失败日志尾部长度与卡片渲染成本分布实测>
# 均有 env override（GRAPE_FAILURE_*），测量到位后收敛最终值
# （见 docs/issue-5416/pending-values.md 代登记节）。
_SUMMARY_MAX = _env_int("GRAPE_FAILURE_SUMMARY_MAX", 120)
_LOG_TEXT_MAX = _env_int("GRAPE_FAILURE_LOG_TEXT_MAX", 8000)


def resolve_scope(scope=None) -> str:
    if scope is not None and str(scope).strip():
        return str(scope).strip().lower()
    env = (os.environ.get(SCOPE_ENV) or "").strip().lower()
    return env or DEFAULT_SCOPE


def is_new_phrasing_scope(scope=None) -> bool:
    return resolve_scope(scope) in _NEW_PHRASING_SCOPES


def classify_reason(code="", message="", path="", kind="") -> str:
    explicit = str(kind or "").strip().lower()
    if explicit in REASONS:
        return explicit
    if explicit in _KIND_MAP:
        return _KIND_MAP[explicit]
    code_key = str(code or "").strip().upper()
    if code_key in _CODE_MAP:
        return _CODE_MAP[code_key]
    haystack = " ".join(str(x or "") for x in (code, message, path)).lower()
    if any(p in haystack for p in _SECURITY_PATTERNS):
        return REASON_SECURITY_POLICY
    if any(p in haystack for p in _READONLY_PATTERNS):
        return REASON_READONLY
    if any(p in haystack for p in _PERMISSION_PATTERNS):
        return REASON_PERMISSION
    return REASON_UNCLASSIFIED


def action_set(reason: str) -> tuple:
    return ACTION_SETS.get(reason, ACTION_SETS[REASON_UNCLASSIFIED])


def needs_user_decision(payload: dict) -> bool:
    return _norm_payload(payload)["reason"] in CLASSIFIED_REASONS


def _norm_payload(payload) -> dict:
    data = dict(payload) if isinstance(payload, dict) else {}
    reason = classify_reason(
        code=data.get("code", ""), message=data.get("message") or data.get("stderr", ""),
        path=data.get("path", ""), kind=data.get("reason") or data.get("cause") or data.get("kind", ""))
    return {
        "tool": str(data.get("tool") or ""),
        "code": str(data.get("code") or ""),
        "path": str(data.get("path") or ""),
        "line": data.get("line") or "",
        "summary": str(data.get("summary") or data.get("content_summary") or ""),
        # 「摘要」若只是从原始报错派生（非技能显式声明的拟改内容摘要），用户侧省略，
        # 日志侧照常保留（Issue #5454 复审 Standards 2/4）。
        "summary_from_error": bool(data.get("_summary_from_error")),
        "message": str(data.get("message") or ""),
        "stderr": str(data.get("stderr") or ""),
        "resource": str(data.get("resource") or ""),
        "legacy_text": str(data.get("legacy_text") or data.get("text") or ""),
        "scope": data.get("scope", ""),
        "reason": reason,
    }


def _public_path(path: str) -> str:
    p = str(path or "").strip().replace("\\", "/")
    if not p:
        return ""
    if _ISSUE_WORKSPACE_RE.search(p):
        p = _ISSUE_WORKSPACE_RE.split(p, maxsplit=1)[-1]
    elif _WORKSPACES_RE.search(p):
        p = _WORKSPACES_RE.split(p, maxsplit=1)[-1]
        p = re.sub(r"^(?:[^/]+/)*?issues/[^/]+/[^/]+/", "", p)
    p = p.lstrip("/")
    return p.removeprefix("./")


def _public_summary(summary: str) -> str:
    s = " ".join(str(summary or "").split())
    # 用户侧脱敏：剥掉内部工位前缀（/data/workspaces/.../issues/.../），
    # 仅保留可能出现的仓库内相对路径（Issue #5454 复审 Standards 4）。
    s = _ISSUE_WORKSPACE_RE.sub("", s)
    s = _WORKSPACES_RE.sub("", s)
    if len(s) > _SUMMARY_MAX:
        s = s[: _SUMMARY_MAX - 1] + "…"
    return s


def _extract_target(path: str, message: str) -> tuple:
    public = _public_path(path)
    if public:
        return public, ""
    for text in (message, ""):
        if not text:
            continue
        m = _TARGET_RE.search(str(text))
        if m:
            return _public_path(m.group("path")), m.group("line")
        m = _TARGET_LINE_RE.search(str(text))
        if m:
            return _public_path(m.group("path")), m.group("line")
    return "", ""


def _target_label(path: str, line, resource: str) -> str:
    public = _public_path(path)
    if public:
        return f"{public}:{line}" if str(line).strip() else public
    if resource:
        return _public_path(resource)
    return "当前任务的目标资源"


def render_user(payload: dict, scope=None) -> str:
    data = _norm_payload(payload)
    if not is_new_phrasing_scope(scope if scope is not None else data["scope"]):
        return data["legacy_text"]
    reason = data["reason"]
    path, line = _extract_target(data["path"], data["message"])
    target = _target_label(path, line or data["line"], data["resource"])
    summary = "" if data["summary_from_error"] else _public_summary(data["summary"])
    clause = f"（{summary}）" if summary else ""
    actions = action_set(reason)
    action_text = "；".join(f"{_circled(i)} {a}" for i, a in enumerate(actions))
    return (
        f"想修改 {target}{clause}，但{REASON_LABELS[reason]}。\n"
        f"需要你选：{action_text}。\n"
        "在收到选择前我不会继续；这是需要你确认的判断项，不代表你已否决方案。"
    )


def render_log(payload: dict) -> str:
    data = _norm_payload(payload)
    parts = [
        (f"failure tool={data['tool'] or '—'} code={data['code'] or '—'} "
         f"reason={data['reason']} path={data['path'] or '—'} line={data['line'] or '—'}")
    ]
    if data["summary"]:
        parts.append(f"summary: {data['summary']}")
    if data["message"]:
        parts.append(f"message: {data['message'][:_LOG_TEXT_MAX]}")
    if data["stderr"]:
        parts.append(f"stderr: {data['stderr'][:_LOG_TEXT_MAX]}")
    return "\n".join(parts)


def render_pair(payload: dict, scope=None) -> dict:
    user = render_user(payload, scope=scope)
    log = render_log(payload)
    return {"user": user, "log": log, "reason": _norm_payload(payload)["reason"]}


def awaiting_input_questions(payload: dict, scope=None) -> str:
    return render_user(payload, scope=scope)


def awaiting_input_payload(payload: dict, scope=None) -> dict:
    data = _norm_payload(payload)
    return {
        "questions": awaiting_input_questions(payload, scope=scope),
        "reason": REASON_LABELS.get(data["reason"], ""),
    }


def _circled(index: int) -> str:
    marks = "①②③④⑤⑥⑦⑧⑨⑩"
    return marks[index] if 0 <= index < len(marks) else f"{index + 1}."
