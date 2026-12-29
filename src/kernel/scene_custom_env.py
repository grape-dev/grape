import logging
import re

from src.kernel.agent_roles import ROLES, role_to_legacy

log = logging.getLogger(__name__)

_RESERVED_ENV_NAMES = {
    "PATH", "HOME", "USER", "USERNAME", "SHELL", "LANG", "LANGUAGE",
    "LC_ALL", "LC_CTYPE", "PWD", "OLDPWD", "HOSTNAME", "HOST", "TERM",
    "TMPDIR", "TMP", "TEMP", "EDITOR", "VISUAL", "SHLVL", "PS1",
    "OSTYPE", "MACHTYPE", "LOGNAME", "MAIL", "WINDIR", "SYSTEMROOT",
    "COMSPEC", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "REPO_FULL_NAME", "ACCOUNT", "BOT_USERNAME", "ISSUE_NUMBER", "AGENT_NAME",
    "PR_NUMBER", "GIT_ASKPASS", "GRAPE_SERVER_URL", "GRAPE_WORK_BRANCH",
    "GRAPE_SCENE_ID", "GRAPE_SESSION_TOKEN", "GRAPE_CLI_MODE",
    "BOT_GITCODE_TOKEN", "USER_ID", "CONVERSATION_ID",
    "RUNTIME_SERVER_URL",
}

_PLATFORM_MANAGED_ENV = frozenset({
    "GRAPE_ANALYSIS_MODE",
    "GRAPE_ORG_ID",
    "GRAPE_MANAGED_BY",
})

_SECRET_SUFFIXES = (
    "_KEY", "_SK", "_SECRET", "_TOKEN", "_PASSWORD", "_PWD", "_CREDENTIALS",
)

SCENE_CUSTOM_FIELD_NOT_CONFIGURED = "scene_custom_field_not_configured"
SCENE_CUSTOM_FIELD_INJECTION_LOST = "scene_custom_field_injection_lost"
SCENE_CUSTOM_FIELD_REJECTED = "scene_custom_field_rejected"

FIELD_STATUS_INJECTED = "injected"
FIELD_STATUS_INJECTED_EMPTY = "injected_empty"
FIELD_STATUS_NOT_CONFIGURED = "not_configured"
FIELD_STATUS_INJECTION_LOST = "injection_lost"
FIELD_STATUS_SCOPE_EXCLUDED = "scope_excluded"
FIELD_STATUS_REJECTED = "rejected"
FIELD_STATUS_UNKNOWN = "unknown"
FIELD_STATUS_REASON_AUDIT_UNAVAILABLE = "custom_field_audit_unavailable"

_SECRET_MASK_VALUES = frozenset({"********", "#####"})
_SECRET_ENC_PREFIX = "enc:"

_UPPER_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

_BIND_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_SCOPE_AGENTS = ("all",) + tuple(role_to_legacy(r) for r in ROLES)
_SCOPE_SET = set(_SCOPE_AGENTS)

# 声明项类型（Issue #6890）：区分部署业务变量 / 组织上下文 / 模型配置 / 运行期变量。
# 未显式声明时由变量名前缀推断，存量场景无需改写即可参与派发注入。
_DECLARATION_KINDS = ("deploy", "org", "model", "runtime")


def normalize_declaration(value) -> str:
    """归一化声明项类型：仅认白名单枚举，其余（含缺省/非法）返回空串。"""
    kind = str(value or "").strip().lower()
    return kind if kind in _DECLARATION_KINDS else ""

# Issue #6146：任务自定义变量显式放行清单（平台注入，值为本次 env_extra 中实际
# 注入的自定义变量名 JSON 数组）。executor 的 ACP 白名单据此放行 is_secret=true
# 的自定义字段——自定义字段名不受 GRAPE_/REPO_ 前缀约束，不能靠谓词识别；该清单
# 由调度/事件注入侧生成，用户 custom_fields 无法写入（GRAPE_ 前缀属保留名）。
CUSTOM_ENV_ALLOW_KEY = "GRAPE_CUSTOM_ENV_ALLOW"


def is_reserved_name(name: str) -> bool:
    return ((name.startswith("GRAPE_") and name not in _PLATFORM_MANAGED_ENV)
            or name.startswith("BOT_")
            or name.startswith("USER_")
            or name in _RESERVED_ENV_NAMES)


def is_upper_name(name: str) -> bool:
    return bool(_UPPER_NAME_RE.match(name or ""))


def is_secret_name(name: str) -> bool:
    up = (name or "").upper()
    return any(up.endswith(s) for s in _SECRET_SUFFIXES)


def normalize_bind_repo(value) -> str:
    if not isinstance(value, str):
        return ""
    v = value.strip().strip("/")
    if not v:
        return ""
    if not _BIND_REPO_RE.match(v):
        return ""
    return v


def bind_repo_error(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        return f"bind_repo 需为字符串，当前：{value!r}"
    v = value.strip().strip("/")
    if not v:
        return ""
    if not _BIND_REPO_RE.match(v):
        return f"bind_repo 格式应为 owner/repo，当前：{value}"
    return ""


def companion_repo_name(name: str) -> str:
    return f"{(name or '').strip()}_REPO"


def compute_is_secret(name: str, is_secret: bool | None = None) -> bool:
    if is_secret is not None:
        return bool(is_secret)
    return is_secret_name(name)


def custom_env_error(name: str) -> str:
    n = (name or "").strip()
    if not n:
        return "自定义环境变量名不能为空"
    if not is_upper_name(n):
        return f"自定义环境变量名需使用大写字母（如 MY_API_KEY），当前：{n}"
    if is_reserved_name(n):
        return f"变量名 '{n}' 与系统保留环境变量冲突，请更换名称"
    return ""


def normalize_scope(scope) -> list:
    items: list = []
    if isinstance(scope, str):
        items = [scope]
    elif isinstance(scope, (list, tuple, set)):
        items = list(scope)
    else:
        items = []
    items = [(str(x) or "").strip().lower() for x in items if x not in (None, "")]
    seen = []
    for x in items:
        if x not in seen:
            seen.append(x)
    items = seen
    valid = [x for x in items if x in _SCOPE_SET]
    if not valid:
        return ["all"]
    if "all" in valid:
        return ["all"]
    return valid


def normalize_custom_field(f: dict) -> dict:
    name = ((f.get("name") or f.get("key") or "") if isinstance(f, dict) else "") or ""
    value = (f.get("value") or "") if isinstance(f, dict) else ""
    is_secret = compute_is_secret(name, f.get("is_secret") if isinstance(f, dict) else None)
    scope = normalize_scope(f.get("scope") if isinstance(f, dict) else None)
    preset = bool(f.get("preset")) if isinstance(f, dict) else False
    default_value = (f.get("default_value") or "") if isinstance(f, dict) else ""
    description = (f.get("description") or "") if isinstance(f, dict) else ""
    bind_repo = normalize_bind_repo(f.get("bind_repo") if isinstance(f, dict) else None)
    declaration = normalize_declaration(f.get("declaration") if isinstance(f, dict) else None)
    name = name.strip()
    return {
        "name": name, "value": value, "is_secret": is_secret,
        "scope": scope, "preset": preset, "default_value": default_value,
        "description": description, "bind_repo": bind_repo,
        "declaration": declaration,
    }


def is_encrypted_secret(value) -> bool:
    return isinstance(value, str) and value.startswith(_SECRET_ENC_PREFIX)


def encrypt_secret_value(value: str) -> str:
    if not isinstance(value, str) or not value:
        return value
    if value in _SECRET_MASK_VALUES or is_encrypted_secret(value):
        return value
    from src.kernel import crypto
    return _SECRET_ENC_PREFIX + crypto.encrypt(value)


def decrypt_secret_value(value: str) -> str:
    if not is_encrypted_secret(value):
        return value
    from src.kernel import crypto
    try:
        return crypto.decrypt(value[len(_SECRET_ENC_PREFIX):])
    except Exception as exc:
        log.warning("scene custom field decrypt failed, returning empty value: %s",
                    type(exc).__name__)
        return ""


def encrypt_custom_field(field: dict) -> dict:
    if not isinstance(field, dict):
        return field
    name = str(field.get("name") or field.get("key") or "").strip()
    is_secret = compute_is_secret(name, field.get("is_secret") if "is_secret" in field else None)
    if not is_secret:
        return field
    changed = False
    item = dict(field)
    for key in ("value", "default_value"):
        val = item.get(key, "")
        if isinstance(val, str) and val and val not in _SECRET_MASK_VALUES:
            enc = encrypt_secret_value(val)
            if enc != val:
                item[key] = enc
                changed = True
    return item if changed else field


def decrypt_custom_field(field: dict) -> dict:
    if not isinstance(field, dict):
        return field
    name = str(field.get("name") or field.get("key") or "").strip()
    is_secret = compute_is_secret(name, field.get("is_secret") if "is_secret" in field else None)
    if not is_secret:
        return field
    changed = False
    item = dict(field)
    for key in ("value", "default_value"):
        val = item.get(key, "")
        if is_encrypted_secret(val):
            item[key] = decrypt_secret_value(val)
            changed = True
    return item if changed else field


def encrypt_custom_fields(fields) -> list:
    return [encrypt_custom_field(f) for f in (fields or [])]


def decrypt_custom_fields(fields) -> list:
    return [decrypt_custom_field(f) for f in (fields or [])]


def preserve_custom_field_values(new_fields, old_fields, keep_names=None) -> list:
    old_map: dict = {}
    for f in (old_fields or []):
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "").strip()
        if name:
            old_map[name] = f.get("value", "")
    keep = {str(n or "").strip() for n in (keep_names or []) if str(n or "").strip()}
    merged: list = []
    for f in (new_fields or []):
        if not isinstance(f, dict):
            merged.append(f)
            continue
        item = {k: v for k, v in f.items() if k != "keep_value"}
        name = str(item.get("name") or "").strip()
        if name and name in old_map:
            is_secret = compute_is_secret(
                name, item.get("is_secret") if "is_secret" in item else None)
            value = item.get("value")
            blank_secret = is_secret and (not value or value in _SECRET_MASK_VALUES)
            if bool(f.get("keep_value")) or name in keep or blank_secret:
                item["value"] = old_map[name]
        merged.append(item)
    return merged


def _configured_field_map(fields) -> dict:
    out: dict = {}
    for f in (fields or []):
        if not isinstance(f, dict):
            continue
        nf = normalize_custom_field(f)
        if nf.get("name"):
            out[nf["name"]] = nf
    return out


def scope_excluded_field_names(fields, agent_type: str) -> list:
    if not agent_type:
        return []
    out: list = []
    for name, nf in _configured_field_map(fields).items():
        scope = normalize_scope(nf.get("scope"))
        if "all" not in scope and agent_type not in scope:
            out.append(name)
    return out


def rejected_field_names(fields) -> list:
    out: list = []
    for name in _configured_field_map(fields).keys():
        if not is_upper_name(name) or is_reserved_name(name):
            out.append(name)
    return out


def audit_custom_field_injection(names, configured_fields, injected_env,
                                 scope_excluded_names=(), rejected_names=()) -> list:
    conf = _configured_field_map(configured_fields)
    env = injected_env if isinstance(injected_env, dict) else {}
    excluded = {str(n or "").strip() for n in (scope_excluded_names or [])
                if str(n or "").strip()}
    rejected = {str(n or "").strip() for n in (rejected_names or [])
                if str(n or "").strip()}
    requested: list = []
    if names:
        for n in names:
            _n = str(n or "").strip()
            if _n and _n not in requested:
                requested.append(_n)
    else:
        requested = list(conf.keys())
    audit: list = []
    for name in requested:
        field = conf.get(name)
        configured = field is not None
        injected = name in env
        is_secret = bool(field.get("is_secret")) if configured else compute_is_secret(name)
        if configured and name in excluded:
            status, reason = FIELD_STATUS_SCOPE_EXCLUDED, ""
        elif configured and name in rejected:
            status, reason = FIELD_STATUS_REJECTED, SCENE_CUSTOM_FIELD_REJECTED
        elif not configured:
            status, reason = FIELD_STATUS_NOT_CONFIGURED, SCENE_CUSTOM_FIELD_NOT_CONFIGURED
        elif not injected:
            status, reason = FIELD_STATUS_INJECTION_LOST, SCENE_CUSTOM_FIELD_INJECTION_LOST
        elif str(env.get(name) or "").strip():
            status, reason = FIELD_STATUS_INJECTED, ""
        else:
            status, reason = FIELD_STATUS_INJECTED_EMPTY, ""
        audit.append({
            "name": name,
            "configured": configured,
            "injected": injected,
            "is_secret": is_secret,
            "status": status,
            "reason_code": reason,
        })
    return audit


def injection_lost_names(audit) -> list:
    return [a["name"] for a in (audit or [])
            if a.get("status") == FIELD_STATUS_INJECTION_LOST]


def log_injection_audit(log, context: str, audit) -> list:
    lost = injection_lost_names(audit)
    if lost:
        log.warning("%s: custom env injection incomplete fields=%s reason_code=%s",
                    context, ",".join(lost), SCENE_CUSTOM_FIELD_INJECTION_LOST)
    else:
        log.debug("%s: custom env injection ok injected=%d", context, len(audit or []))
    return lost
