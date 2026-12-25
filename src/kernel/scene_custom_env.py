"""场景自定义环境变量（custom_fields）共享校验规则（Issue #236）。

单元供两处复用：
- src/domains/mgmt/routes/scenes.py 保存/读取时校验与掩码；
- src/domains/runtime/pipeline/event_pipeline.py 注入 agent env 时兜底校验。

规则：
1. 变量名统一大写（[A-Z][A-Z0-9_]*）；
2. 不与系统保留变量冲突（GRAPE_* 前缀——`_PLATFORM_MANAGED_ENV` 白名单除外——+ _RESERVED_ENV_NAMES 集合）；
3. 密钥判定：命名约定后缀自动识别 + 手动 is_secret 覆盖；
4. 注入范围 scope：agent 名数组，默认 ["all"]，支持多选。
"""
import re

from src.kernel.agent_roles import ROLES, role_to_legacy

# 系统保留环境变量（显式集合 + GRAPE_ 前缀兜底）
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

# 平台前缀下允许自定义注入的白名单（Issue #4066 收窄保留语义）。
#
# 历史实现对「任何 GRAPE_ 前缀」一律判保留，导致定时任务/场景确实需要配置的
# GRAPE_ANALYSIS_MODE / GRAPE_ORG_ID / GRAPE_MANAGED_BY 被执行侧静默丢弃
# （配置意图 ≠ 运行实际，且每次执行刷 rejected WARNING）。
# 白名单**显式枚举三精确名**：前缀仍默认保留，新增项必须在此显式登记 +
# 通过敏感名单回归，避免「一放就全放开」。
_PLATFORM_MANAGED_ENV = frozenset({
    "GRAPE_ANALYSIS_MODE",   # 组织仓库分析模式（all/single）
    "GRAPE_ORG_ID",          # 组织上下文
    "GRAPE_MANAGED_BY",      # 托管归属（历史标记）
})

# 密钥命名约定后缀：名称匹配任一后缀（大小写不敏感）→ 自动判定为 secret
_SECRET_SUFFIXES = (
    "_KEY", "_SK", "_SECRET", "_TOKEN", "_PASSWORD", "_PWD", "_CREDENTIALS",
)

# 字段级注入审计原因码（Issue #5456）：
# 区分「场景/任务未配置该字段」与「已配置但注入链路丢失」，供自查/审计回传。
# 只返回字段名与状态，绝不返回字段值（密文与非密一致脱敏）。
SCENE_CUSTOM_FIELD_NOT_CONFIGURED = "scene_custom_field_not_configured"
SCENE_CUSTOM_FIELD_INJECTION_LOST = "scene_custom_field_injection_lost"
SCENE_CUSTOM_FIELD_REJECTED = "scene_custom_field_rejected"

FIELD_STATUS_INJECTED = "injected"
FIELD_STATUS_INJECTED_EMPTY = "injected_empty"
FIELD_STATUS_NOT_CONFIGURED = "not_configured"
FIELD_STATUS_INJECTION_LOST = "injection_lost"
FIELD_STATUS_SCOPE_EXCLUDED = "scope_excluded"
# 配置了但注入侧会主动跳过（非法大写 / 保留名，Issue #5456 QA 复审 Spec-Med）：
# 不属于「注入丢失」，也不得与「未配置」混同。
FIELD_STATUS_REJECTED = "rejected"
# 配置来源读取失败（DB/场景/任务读取异常）时字段注入状态未知：
# 不得把「读不到」等同「未配置」（Issue #5456 QA 复审 Standards-Low）。
FIELD_STATUS_UNKNOWN = "unknown"
FIELD_STATUS_REASON_AUDIT_UNAVAILABLE = "custom_field_audit_unavailable"

# 前端密文回显占位：这些字面量表示「未重新录入」，不能覆盖库内旧值（Issue #5456）
_SECRET_MASK_VALUES = frozenset({"********", "#####"})

_UPPER_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# 仓库绑定：owner/repo（大小写不敏感、容忍首尾斜杠），与现有 name/value 字符串契约并存
_BIND_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# 注入范围枚举（与场景 pipeline node agent 一致）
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
    """变量名是否与系统保留环境变量冲突（GRAPE_ 前缀白名单外 + 显式集合）。

    Issue #4066：`GRAPE_` 前缀不再一律保留——`_PLATFORM_MANAGED_ENV` 内的三个
    精确名（分析模式/组织上下文/托管归属）允许任务与场景自定义注入；其余
    `GRAPE_*`（含 SESSION_TOKEN/API_TOKEN/WORK_BRANCH/SERVER_URL/SCENE_ID 等）
    仍判保留。
    """
    # BOT_/USER_ 是平台凭据命名空间（BOT_GITEE_TOKEN 等）：不允许场景自定义覆盖，
    # 否则新平台的 token 键不在显式集合里就成了可被覆盖的空位。
    return ((name.startswith("GRAPE_") and name not in _PLATFORM_MANAGED_ENV)
            or name.startswith("BOT_")
            or name.startswith("USER_")
            or name in _RESERVED_ENV_NAMES)


def is_upper_name(name: str) -> bool:
    """变量名是否符合大写规范（[A-Z][A-Z0-9_]*）。"""
    return bool(_UPPER_NAME_RE.match(name or ""))


def is_secret_name(name: str) -> bool:
    """按命名约定自动识别密钥类型：结尾匹配约定后缀（大小写不敏感）。"""
    up = (name or "").upper()
    return any(up.endswith(s) for s in _SECRET_SUFFIXES)


def normalize_bind_repo(value) -> str:
    """归一化仓库绑定 owner/repo。

    - 空 / 缺省 / 非字符串 → ""（未绑定）
    - 去除首尾空白与首尾斜杠
    - 必须为 owner/repo 两段（大小写不敏感，容忍 . - _），否则 ""
    """
    if not isinstance(value, str):
        return ""
    v = value.strip().strip("/")
    if not v:
        return ""
    if not _BIND_REPO_RE.match(v):
        return ""
    return v


def bind_repo_error(value) -> str:
    """校验仓库绑定 owner/repo，返回错误描述；合法/空返回空串。"""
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
    """伴生仓库变量名：<NAME>_REPO。"""
    return f"{(name or '').strip()}_REPO"


def compute_is_secret(name: str, is_secret: bool | None = None) -> bool:
    """最终密钥判定。

    三态语义：是_secret=None（未显式指定）→ 按命名约定自动识别；
    显式 True/False → 尊重用户选择（True 强制密钥、False 强制取消自动识别）。
    """
    if is_secret is not None:
        return bool(is_secret)
    return is_secret_name(name)


def custom_env_error(name: str) -> str:
    """校验自定义变量名，返回错误描述；合法返回空串。

    校验顺序：空名 → 大写 → GRAPE_ 前缀/保留集合冲突。
    """
    n = (name or "").strip()
    if not n:
        return "自定义环境变量名不能为空"
    if not is_upper_name(n):
        return f"自定义环境变量名需使用大写字母（如 MY_API_KEY），当前：{n}"
    if is_reserved_name(n):
        return f"变量名 '{n}' 与系统保留环境变量冲突，请更换名称"
    return ""


def normalize_scope(scope) -> list:
    """归一化注入范围 scope 为 agent 名数组。

    - 空 / 缺省 / [] / [""] → ["all"]
    - 旧单值字符串 "sre" / "all" → ["sre"] / ["all"]（兼容历史数据）
    - 数组：去重、大小写归一；剔除非法项；含 "all" 时收敛为 ["all"]（all 为全域，无需再列其它）
    - 剔除后为空 → ["all"]；原始含非法值但剔除后仍有合法项 → 返回合法数组
    """
    items: list = []
    if isinstance(scope, str):
        items = [scope]
    elif isinstance(scope, (list, tuple, set)):
        items = list(scope)
    else:
        items = []
    items = [(str(x) or "").strip().lower() for x in items if x not in (None, "")]
    # 去重保序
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
    """归一化一条 custom_field：{name, value, is_secret, scope, preset}（容忍/清理多余字段）。

    输入可能来自旧数据（{key,...}）或新前端（{name,...}）；name 缺失时回退 key
    （仅作读取容错，写入侧仍以 name 为准）。
    is_secret 语义：dict 中显式存在 → 尊重该值（True/False）；未显式给 → 按命名约定自动识别。
    scope 语义：数组，默认 ["all"]；旧单值字符串自动包装。
    preset 语义：True/False，默认 False；预置参数只读（name/scope/is_secret 由场景声明锁定）。
    """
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


def preserve_custom_field_values(new_fields, old_fields, keep_names=None) -> list:
    """更新 custom_fields 时保留未重新录入的密文/掩码字段旧值（Issue #5456）。

    场景与自动化任务共用同一口径：
    - `keep_value=true` 或名字在 `keep_names` → 用户未修改，保留旧值；
    - `is_secret` 且 value 为空/掩码占位（`********` / `#####`）→ 保留旧值；
    - 承载旧值的来源是同名 `old_fields` 项。
    返回新列表并剔除 `keep_value` 控制字段；不修改入参。
    """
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
    """把 custom_fields 归一到 {name: 归一字段}（忽略空名/非 dict）。

    注入审计只关心「声明了哪些字段」，值只在内部用于判定是否注入成功，
    绝不进入返回结构（Issue #5456）；调用方无需暴露该映射。
    """
    out: dict = {}
    for f in (fields or []):
        if not isinstance(f, dict):
            continue
        nf = normalize_custom_field(f)
        if nf.get("name"):
            out[nf["name"]] = nf
    return out


def scope_excluded_field_names(fields, agent_type: str) -> list:
    """返回配置了但 scope 不适用当前 agent 的字段名（Issue #5456）。

    与 `_inject_scene_env` 的 scope 过滤同口径：scope 含 "all" 或含当前
    agent_type 才适用。这些字段不属于「注入丢失」，审计时应标注
    scope_excluded 而不是 injection_lost。
    """
    if not agent_type:
        return []
    out: list = []
    for name, nf in _configured_field_map(fields).items():
        scope = normalize_scope(nf.get("scope"))
        if "all" not in scope and agent_type not in scope:
            out.append(name)
    return out


def rejected_field_names(fields) -> list:
    """返回配置了但注入侧会拒绝的字段名（非法大写/保留名，Issue #5456）。

    与 `event_pipeline` / `scheduler` 注入前过滤同口径：`is_upper_name` 且
    `not is_reserved_name`。审计侧据此把存量非法字段归类为 rejected，而不是
    误报 injection_lost。
    """
    out: list = []
    for name in _configured_field_map(fields).keys():
        if not is_upper_name(name) or is_reserved_name(name):
            out.append(name)
    return out


def audit_custom_field_injection(names, configured_fields, injected_env,
                                 scope_excluded_names=(), rejected_names=()) -> list:
    """字段级注入审计（Issue #5456）。

    `names` 为空时审计全部已配置字段；显式给 names 时按名字审计（含未配置项，
    这样调用方可以问「我需要的字段为什么没有」并得到可区分原因）。
    返回每项：name / configured / injected / is_secret / status / reason_code。

    - 配置了但 scope 不适用当前 agent → status=scope_excluded（不计丢失）；
    - 配置了但注入侧会拒绝（非法大写/保留名）→ status=rejected（不计丢失）；
    - 未配置 → status=not_configured + reason_code=scene_custom_field_not_configured；
    - 已配置且 env 中存在非空值 → status=injected（reason_code 空）；
    - 已配置且 env 中存在但值为空 → status=injected_empty（空值是合法注入结果，不计丢失）；
    - 已配置但 env 中完全没有该键 → status=injection_lost + scene_custom_field_injection_lost。
    输出不含 value，密文/非密路径同构（脱敏）。
    """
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
    """从审计结果提取「已配置但注入链路丢失」的字段名（Issue #5456）。"""
    return [a["name"] for a in (audit or [])
            if a.get("status") == FIELD_STATUS_INJECTION_LOST]


def log_injection_audit(log, context: str, audit) -> list:
    """统一记录字段级注入审计（Issue #5456）。

    丢失项单条 WARNING（只含字段名/原因码，不含值）；无丢失时 debug 汇总。
    返回丢失字段名，供调用方复用，避免 event_pipeline / scheduler 各写一份。
    """
    lost = injection_lost_names(audit)
    if lost:
        log.warning("%s: custom env injection incomplete fields=%s reason_code=%s",
                    context, ",".join(lost), SCENE_CUSTOM_FIELD_INJECTION_LOST)
    else:
        log.debug("%s: custom env injection ok injected=%d", context, len(audit or []))
    return lost
