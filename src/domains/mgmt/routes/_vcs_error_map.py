"""VCS 上游错误 → HTTPException 统一映射（Issue #4169）。

背景：#383/#395 只在 `repos.py` 内联做了「上游 404/401/403 不折叠成 502」的分流，
`scenes.py` 的 /branches 端点各自 `except Exception → 502` 并把上游原文拼进 detail，
导致「仓库不存在/无权访问」与「代码托管平台网关故障」不可区分且泄露上游报文。
本模块把分流逻辑抽出共享，scenes / repos 复用同一口径。

上游错误有两种报文形态（都要支持，Issue #4169 实测）：

- `repos.py` 侧 RuntimeError（`repo_manager._req`）：
  ``GitCode API GET {url} failed (404): {body}`` → 正则 ``failed (\\d{3})``
- `VcsApiClient` 错误 dict：
  ``{"error": "HTTP 404", "status_code": 404, "detail": <上游全文>}`` → ``status_code`` 字段
  （超时/网络等非 HTTP 异常为 ``{"error": "timeout ..."}``，无 status_code → 502）

防泄露约定（#383/#395）：上游原文只落服务端 `log.warning`，一律不进响应体。

Issue #3922 补充：`map_vcs_error` 的读路径语义（无 `conflict_on` 的 409 → 502）被既有
契约用例锁定，不能直接放开 4xx 透传；因此**新增** `map_upstream_error(status_code, detail)`
作为写路径的单点映射——上游 4xx 逐档透传（400 带可读原因）、仅 5xx / 传输异常 → 502。
"""

import json
import os
import re
import threading

from fastapi import HTTPException

from src.api.oauth_token import sanitize_upstream_error
from src.kernel.config import log

# 见模块 docstring：两种上游报文形态
_UPSTREAM_FAILED_CODE_RE = re.compile(r"failed \((\d{3})\)")
_UPSTREAM_HTTP_CODE_RE = re.compile(r"HTTP (\d{3})")

# 通用文案（不含上游原文/内部 URL）
_MESSAGE_REPO_NOT_FOUND = "仓库不存在或无权访问"
_MESSAGE_PERMISSION = "Token 权限不足或已过期，请更新后重试或改用 OAuth"
_MESSAGE_UPSTREAM_502 = "托管服务暂时不可用，请稍后重试"

# 托管链路 502 重试提示（repos.py 语义；其它端点用 retry_hint 覆盖）
_RETRY_HINT_HOST = ("可稍后重试；若 webhook 已创建但托管未完成，可使用「修复托管」自愈"
                    "（POST /repos/{owner}/{repo}/repair-host）")

# Issue #5464：权限类失败可操作、不可盲重试——与「暂时不可用」彻底分开，
# 不再拼成「托管服务暂时不可用（权限不足…），请稍后重试」的混合文案。
_RETRY_HINT_HOST_PERMISSION = ("权限类错误不会因重试自行恢复：请使用仓库所有者凭据，"
                               "或将机器人提升为仓库管理员后再试")

# Issue #6160：上游账号级 429 限流是「等待后可恢复」的暂时性错误，必须与
# 「托管服务暂时不可用」分开——用户既要知道是频率问题，也要知道等多久。
# 文案唯一生成点是 `rate_limited_message()`（按 Retry-After 动态出分钟数），
# 不再保留固定文案常量（复审 CS1-17：固定常量无引用，会与动态文案分叉）。
# 数值口径（复审 B2，五源规则）：
# - 60s 兜底：`<undecided: 上游 429 缺 Retry-After 时的真实恢复分布>`，当前取值来自
#   Issue #6160 的明确业务要求（缺头时提示「1 分钟」）；
# - 钳制边界（下界/上界）**不再有代码内默认值**：无上游实测/厂商文档依据的数值不得作为
#   生效的最终值，默认改为「按上游 Retry-After 原值执行」，需要收窄时由运维经 env 显式配置。
#   两个 env 与当前缺的测量登记在 docs/issue-6160/pending-values.md。
_SECONDS_PER_MINUTE = 60
_RATE_LIMIT_DEFAULT_SECONDS = _SECONDS_PER_MINUTE
_RATE_LIMIT_MIN_ENV = "GRAPE_HOST_RATE_LIMIT_MIN_SECONDS"
_RATE_LIMIT_MAX_ENV = "GRAPE_HOST_RATE_LIMIT_MAX_SECONDS"
# 环境变量按请求现读（改 env 免重启），但告警按「变量名 + 原值」限频：
# 上游持续 429 时误配不该把日志淹掉（复审 Informational-3）。
_RATE_LIMIT_ENV_WARNED = set()
_RATE_LIMIT_ENV_LOCK = threading.Lock()
# 告警去重集合的容量上限（防误配把内存/日志拖长；纯日志卫生，不影响退避行为）。
# 见 docs/issue-6160/pending-values.md 的登记行。
_RATE_LIMIT_WARN_CAP = 64
# 被告知等待后盲重试只会继续消耗账号配额。
_RETRY_HINT_RATE_LIMITED = ("上游平台对当前账号限流：请按提示等待后再试；"
                            "连续重试会继续消耗该账号配额")

# Issue #3922：4xx（客户端错误）透传的口径——文案兜底 + 重试提示（盲重试无效）
_MESSAGE_CLIENT_ERROR = "请求参数有误，请检查输入后重试"
_RETRY_HINT_CLIENT = "请按提示修正输入后重试；此类错误重试无效"

# 4xx 里允许重试的特例：408（请求超时）/429（限流）属暂时性错误，稍后重试可恢复
_RETRYABLE_CLIENT_CODES = (408, 429)
_RETRY_HINT_TRANSIENT = "请求暂时无法处理，请稍后重试"

# 上游可读 message 的取值键（顺序即优先级）；`VcsApiClient` 把说明放在 detail 里
_MESSAGE_KEYS = ("error_message", "message", "msg", "detail",
                 "error_description", "reason", "error")

# 上游报文里的凭据字段：透传前必须脱敏（URL 由 sanitize_upstream_error 剥离）
# - 不再要求「值 ≥8 字符」（短凭据如 `token=abc123` 同样是秘密）；
# - 键后允许一个引号再跟分隔符，覆盖 JSON 形态 `"token":"value"`（#3922 复审 Required）；
# - `Authorization: Bearer <token>` 只遮令牌、保留 Bearer；
# - 用占位词白名单保住 "token: required" 这类可读原因。
_SECRET_RE = re.compile(
    r"(?i)\b(access_token|private_token|refresh_token|token|authorization)\b"
    r"(\s*\"?\s*[=:]\s*)(\"?)((?:bearer\s+)?)([^\s&\"',;}]+)")
_SECRET_MASK = "***"
_SECRET_PLACEHOLDERS = frozenset({
    "required", "missing", "invalid", "expired", "absent", "none", "null",
    "true", "false", "empty", "unknown",
})


def _mask_secret(match: "re.Match") -> str:
    """按需遮盖凭据值：占位词保持原样（保留可读原因），其余值替换为 ``***``。

    空值不匹配正则，因此无需特判；`Authorization: Bearer x` 只替换令牌部分。
    """
    value = match.group(5)
    if value.lower() in _SECRET_PLACEHOLDERS:
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{match.group(3)}{match.group(4)}{_SECRET_MASK}"

# 纯状态码形态（"HTTP 400"）不含语义，不能当作可读原因透传
_BARE_STATUS_RE = re.compile(r"(?i)HTTP\s+\d{3}")

# 上游 detail 里嵌套报文的最大解析层数（防畸形深嵌套）
_MAX_MESSAGE_DEPTH = 3


def _message_from_text(value, depth: int = 0) -> str:
    """文本候选 → 可读原因；形似 JSON 但解析不出可读原因时返回空串。

    返回原文会把上游报文碎片（如 ``{"code":"x","url":"`` ）透给客户端（#3922 复审 Required），
    因此解析失败一律回空、由调用方兜底文案接管。
    """
    text = str(value).strip()
    if not text:
        return ""
    if text[0] in "{[":
        try:
            return _pick_message(json.loads(text), depth + 1)
        except (ValueError, TypeError):
            return ""
    # 异常形态 ``... failed (400): {json}`` → 只取报文尾部再解析，避免前缀噪声进用户文案
    match = _UPSTREAM_FAILED_CODE_RE.search(text)
    if match:
        tail = text[match.end():].lstrip(": ").strip()
        if tail and tail != text:
            return _pick_message(tail, depth + 1)
    return text


def _pick_message(value, depth: int = 0) -> str:
    """从上游 detail（dict / JSON 字符串 / 异常）里抽出面向用户的可读 message。

    抽不出可读原因时一律返回空串，绝不回吐原始报文（明文/截断 JSON 都算不可读）。
    """
    if value is None or depth > _MAX_MESSAGE_DEPTH:
        return ""
    if isinstance(value, dict):
        for key in _MESSAGE_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                # 候选本身可能是嵌套 JSON（如 VcsApiClient 的 detail 字段），
                # 直接 return 会把原始报文回吐给用户，必须先递归解析出可读原因
                return _message_from_text(candidate, depth + 1)
        for key in _MESSAGE_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, (dict, list)):
                nested = _pick_message(candidate, depth + 1)
                if nested:
                    return nested
        return ""
    return _message_from_text(value, depth)


def upstream_error_message(detail) -> str:
    """上游 detail → 可透传的短消息（剥离内部 URL、脱敏凭据、截断）。

    Args:
        detail: 上游错误 dict / 原始报文 / 异常对象。
    """
    message = sanitize_upstream_error(_pick_message(detail))
    if _BARE_STATUS_RE.fullmatch(message):
        # 只有 "HTTP 400" 这类状态码时不算「可读原因」，交给调用方兜底文案
        return ""
    message = _SECRET_RE.sub(_mask_secret, message)
    return message.strip()[:300]


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _error_text(err_or_data) -> str:
    """错误对象 -> 用于匹配的文本（dict 拼接 error/detail）。"""
    if isinstance(err_or_data, dict):
        return " ".join(
            str(err_or_data.get(k) or "") for k in ("error", "detail"))
    return str(err_or_data or "")


def upstream_status_code(err_or_data) -> int:
    """提取上游 HTTP 状态码；非 HTTP 错误（超时/网络/无码）返回 0。

    状态码字段优先（VcsApiClient 错误 dict 自带 `status_code`），再按
    ``failed (404)``（repos 形态）/ ``HTTP 404``（scenes 形态）双正则兜底。

    Args:
        err_or_data: 上游异常（Exception）或 `VcsApiClient` 错误 dict。
    """
    if isinstance(err_or_data, dict):
        code = _as_int(err_or_data.get("status_code"))
        if code:
            return code
        # dict 只用 error 文本兜底：detail 是上游全文，其中数字可能被误判成状态码
        text = str(err_or_data.get("error") or "")
    else:
        text = str(err_or_data or "")
    for pattern in (_UPSTREAM_FAILED_CODE_RE, _UPSTREAM_HTTP_CODE_RE):
        match = pattern.search(text)
        if match:
            return _as_int(match.group(1))
    return 0


def host_permission_detail(stage: str, message: str = "", upstream_status: int = 0,
                           host_status: str = "partial", missing: list | None = None,
                           step: str = "", retry_hint: str = "") -> dict:
    """构造权限类失败的 403 detail（Issue #5464 错误分层）。

    权限不足是**可操作**错误（换所有者凭据 / 提权），不是上游暂时不可用：
    - HTTP 403 + error_code=PERMISSION_DENIED，前端可直接给出处理入口；
    - retryable=False，避免前端渲染「请稍后重试」的误导性指引；
    - retry_hint 明确告诉用户重试不会自行恢复权限。
    """
    return {
        "code": 403,
        "error_code": "PERMISSION_DENIED",
        "message": message or _MESSAGE_PERMISSION,
        "host_status": host_status,
        "missing": list(missing or []),
        "step": step or stage,
        "upstream": {"stage": stage, "status": upstream_status or None,
                     "retryable": False},
        "retryable": False,
        "retry_hint": retry_hint or _RETRY_HINT_HOST_PERMISSION,
    }


def host_502_detail(stage: str, err_or_data, message: str = "",
                    host_status: str = "partial", missing: list | None = None,
                    step: str = "", retry_hint: str = "") -> dict:
    """构造带上下文的 502 detail（Issue #455 / #2126 / #4169）。

    - 不把上游内部 URL/报文透出给客户端（Issue #383/#395 防泄露约束），原文仅落日志；
    - 401/403/404 为权限/资源类错误，不标记 retryable（盲重试无意义）；
    - 网络类/5xx 标记 retryable，并给出重试路径提示；
    - 统一携带 host_status / missing / step，前端可直接渲染缺失项。

    Args:
        retry_hint: 面向用户的重试提示；缺省为托管链路文案（场景/分支等其它端点自传）。
    """
    code = upstream_status_code(err_or_data)
    retryable = code not in (401, 403, 404)
    return {
        "code": 502,
        "error_code": f"UPSTREAM_{stage.upper()}" + (f"_{code}" if code else ""),
        "message": message or _MESSAGE_UPSTREAM_502,
        "host_status": host_status,
        "missing": list(missing or []),
        "step": step or stage,
        "upstream": {"stage": stage, "status": code or None, "retryable": retryable},
        "retryable": retryable,
        "retry_hint": retry_hint or _RETRY_HINT_HOST,
    }


def _warn_once(key, message: str) -> None:
    """按 key 限频告警：同一 (变量, 原值) 只打一行（Issue #6160 复审：env 按请求现读）。

    模块级 set 只做去重，容量上限 64 防止误配把内存/日志拖长；读改写加锁，
    避免多线程检-清-加交错丢条目（双轨第 5 轮 CS7-10）。
    """
    with _RATE_LIMIT_ENV_LOCK:
        if key in _RATE_LIMIT_ENV_WARNED:
            return
        if len(_RATE_LIMIT_ENV_WARNED) > _RATE_LIMIT_WARN_CAP:
            _RATE_LIMIT_ENV_WARNED.clear()
        _RATE_LIMIT_ENV_WARNED.add(key)
    log.warning(message)


def _rate_limit_bound(env_name: str):
    """取一个可选的退避边界：未配置返回 ``None``（= 该方向不钳制）。

    边界值属于「缺上游实测/厂商文档依据」的数值，因此**没有代码内默认值**：
    只有运维显式配置 env 才生效；非法值（非整数/≤0）告警并退回「不钳制」，
    绝不用一个未验证的数字静默生效（复审 B2）。
    """
    raw = os.environ.get(env_name)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        _warn_once((env_name, str(raw)),
                   f"{env_name}={raw!r} 非整数，忽略该边界（按上游 Retry-After 原值）")
        return None
    if value <= 0:
        _warn_once((env_name, str(raw)),
                   f"{env_name}={value} 非正值，忽略该边界（按上游 Retry-After 原值）")
        return None
    return value


def _rate_limit_bounds() -> tuple:
    """当前生效的钳制区间 ``(min|None, max|None)``：未配置 env 的方向不钳制（复审 B2）。

    两个边界都是「待实测/待业务确认」的数值，缺源就不写最终值：默认完全按上游
    ``Retry-After`` 执行；只有运维显式设 env 才收窄，矛盾配置（min > max）两者都忽略。
    """
    low = _rate_limit_bound(_RATE_LIMIT_MIN_ENV)
    high = _rate_limit_bound(_RATE_LIMIT_MAX_ENV)
    if low is not None and high is not None and low > high:
        _warn_once(("bounds", low, high),
                   f"限流边界配置矛盾（min={low}s > max={high}s），忽略两个边界（按上游原值）")
        return None, None
    return low, high


def _clamp_retry_after(seconds) -> int:
    """把等待秒数按**已配置**的边界收窄（未配置 env 时原样返回上游值）。

    Issue #6160 复审 B2 / CS1-14：429 的三条读路径（`upstream_retry_after` /
    `rate_limited_message` / `host_rate_limited_detail`）共用本函数；默认不引入任何
    「经验上限」，只有 ``GRAPE_HOST_RATE_LIMIT_{MIN,MAX}_SECONDS`` 显式配置才生效。
    """
    value = _as_int(seconds) or 0
    low, high = _rate_limit_bounds()
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _retry_after_header_value(headers):
    """从响应头映射里取 Retry-After（键名大小写不敏感）。

    支持普通 dict 与 ``email.message.Message`` 类（均有 ``items()``）；
    取不到返回 None，交由调用方走文本/缺省兜底。
    """
    if not headers:
        return None
    try:
        items = headers.items()
    except (AttributeError, TypeError):
        return None
    for key, value in items:
        if str(key).strip().lower() == "retry-after":
            return value
    return None


def upstream_retry_after(err_or_data, default: int = _RATE_LIMIT_DEFAULT_SECONDS) -> int:
    """从上游 429 错误里提取 Retry-After 秒数（Issue #6160）。

    取值优先级（Issue #6160 复审 B2，第 4 轮追加）：
    0. 本模块 detail 形态里**已经算好**的 ``retry_after`` 字段（``host_rate_limited_detail``
       的产物，或同名字段/属性）——上游 429 被转成 ``HTTPException`` 后，调用方手里只剩
       detail dict，此时再从 headers/文本重算是拿不到 `Retry-After` 的，会静默回落 60s，
       让落库的 ``host_error`` 与 429 响应体的分钟数分叉；
    1. ``err.headers``（``UpstreamAPIError`` 已保留上游响应头）里的 Retry-After；
    2. 错误文本内嵌的 ``Retry-After: N``（部分链路只把报文拼进异常串）；
    3. ``default``（缺省 60s）。

    非数字（如 HTTP-date 形态）或非正值一律回落到 ``default``；最终按**已配置**的
    ``GRAPE_HOST_RATE_LIMIT_{MIN,MAX}_SECONDS`` 收窄（未配置则按上游原值，不引入本地
    「经验上限」——边界值尚缺实测依据，见 docs/issue-6160/pending-values.md）。
    """
    precomputed = None
    if isinstance(err_or_data, dict):
        precomputed = err_or_data.get("retry_after")
    else:
        precomputed = getattr(err_or_data, "retry_after", None)
    if _as_int(precomputed) or 0:
        return _clamp_retry_after(precomputed)
    raw = _retry_after_header_value(getattr(err_or_data, "headers", None))
    if raw is None and isinstance(err_or_data, dict):
        raw = _retry_after_header_value(err_or_data.get("headers"))
    if raw is None:
        match = re.search(r"(?i)retry-after\s*[:=]\s*([0-9]+)", str(err_or_data or ""))
        if match:
            raw = match.group(1)
    seconds = _as_int(raw) if raw is not None else 0
    if seconds <= 0:
        seconds = _as_int(default) or _RATE_LIMIT_DEFAULT_SECONDS
    return _clamp_retry_after(seconds)


def rate_limited_message(retry_after: int = _RATE_LIMIT_DEFAULT_SECONDS) -> str:
    """429 限流的唯一用户文案（Issue #6160）。

    分钟数按 Retry-After 向上取整且至少 1 分钟：60s →「请 1 分钟后重试」，
    120s →「请 2 分钟后重试」。三入口（托管 / 修复托管 / 创建并托管）共用本函数，
    保证话术一致且不含账号名、令牌、上游报文、内部地址。
    """
    seconds = _clamp_retry_after(_as_int(retry_after) or _RATE_LIMIT_DEFAULT_SECONDS)
    minutes = max(1, (seconds + _SECONDS_PER_MINUTE - 1) // _SECONDS_PER_MINUTE)
    return f"操作过于频繁，请 {minutes} 分钟后重试"


def host_rate_limited_detail(stage: str, err_or_data=None, message: str = "",
                             retry_after: int = _RATE_LIMIT_DEFAULT_SECONDS,
                             step: str = "precheck_permission",
                             host_status: str = "partial",
                             missing: list | None = None,
                             retry_hint: str = "") -> dict:
    """构造上游 429 限流的 detail（Issue #6160）。

    与 ``host_502_detail`` 的差别是语义而非仅状态码：限流是「等待后可恢复」，
    客户端应按下发的 ``retry_after`` 退避，而不是当成「平台整体不可用」。

    - HTTP 429 + ``error_code=RATE_LIMITED``；
    - 结构化 ``retry_after``（秒；默认取上游 ``Retry-After`` 原值，仅当
      ``GRAPE_HOST_RATE_LIMIT_{MIN,MAX}_SECONDS`` 显式配置边界时才收窄）与文案分钟数同源；
    - 仅携带阶段/状态码等结构化字段，不拼接上游 URL/报文/账号名（#383/#395 防泄露）。

    Args:
        stage: 上游链路阶段（用于 ``upstream.stage``）。
        err_or_data: 上游异常/错误 dict；仅用于语义归类，不读其原文入响应体。
        message: 面向用户的文案；缺省按 ``retry_after`` 生成统一频率文案。
        retry_after: 建议等待秒数；默认按上游原值，仅当 env 边界显式配置时收窄。
        step: 落库/前端使用的诊断步骤，缺省 ``precheck_permission``。
    """
    seconds = _clamp_retry_after(_as_int(retry_after) or _RATE_LIMIT_DEFAULT_SECONDS)
    return {
        "code": 429,
        "error_code": "RATE_LIMITED",
        "message": message or rate_limited_message(seconds),
        "host_status": host_status,
        "missing": list(missing or []),
        "step": step or stage,
        "upstream": {"stage": stage, "status": 429, "retryable": True},
        "retryable": True,
        "retry_after": seconds,
        "retry_hint": retry_hint or _RETRY_HINT_RATE_LIMITED,
    }


def map_vcs_error(err_or_data, *, conflict_on: tuple = (), conflict_markers: tuple = (),
                  stage: str = "vcs", message: str = "",
                  conflict_message: str = "分支已存在",
                  permission_message: str = "",
                  log_prefix: str = "", host_status: str = "partial",
                  missing: list | None = None, step: str = "",
                  retry_hint: str = "") -> HTTPException:
    """把上游错误映射为语义化 HTTPException（调用方 `raise` 即可）。

    - 上游 404 → 404「仓库不存在或无权访问」（业务语义，而非网关故障）；
    - 上游 401/403 → 403 `TOKEN_PERMISSION_INSUFFICIENT`（供前端统一映射）；
    - `conflict_on`/`conflict_markers` 命中 → 409 `conflict_message`（仅创建类端点传）；
    - 其余（网络/超时/上游 5xx/无码）→ 502 `host_502_detail`（不含上游原文）。

    副作用仅一条 `log.warning`（上游原文只落服务端日志）。

    Args:
        err_or_data: 上游异常或 `VcsApiClient` 错误 dict。
        conflict_on: 视为「已存在」冲突的上游状态码（GET 不传，POST 传 (409, 422)）。
        conflict_markers: 报文文本标记（上游忽略状态码只给文案时兜底）。
    """
    code = upstream_status_code(err_or_data)
    log.warning(f"{log_prefix or 'vcs upstream'} failed (status={code or 'unknown'}): {err_or_data}")
    if code == 404:
        return HTTPException(status_code=404, detail={"code": 404, "message": _MESSAGE_REPO_NOT_FOUND})
    if code in (401, 403):
        return HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
            "message": permission_message or _MESSAGE_PERMISSION,
        })
    if code in tuple(conflict_on):
        return HTTPException(status_code=409, detail={"code": 409, "message": conflict_message})
    if conflict_markers:
        text = _error_text(err_or_data)
        if any(marker and marker in text for marker in conflict_markers):
            return HTTPException(status_code=409, detail={"code": 409, "message": conflict_message})
    return HTTPException(status_code=502, detail=host_502_detail(
        stage, err_or_data, message=message, host_status=host_status,
        missing=missing, step=step, retry_hint=retry_hint))


def _detail_with_status(code: int, detail):
    """给 502 映射补上已知状态码（detail 自身取不到时以调用方传入的 `code` 为准）。"""
    if not code or upstream_status_code(detail) == code:
        return detail
    return {"error": f"HTTP {code}", "status_code": code, "detail": detail}


def map_upstream_error(status_code, detail="", *, stage: str = "vcs", message: str = "",
                       permission_message: str = "",
                       conflict_on: tuple = (), conflict_markers: tuple = (),
                       conflict_message: str = "分支已存在",
                       retry_hint: str = "", log_prefix: str = "",
                       host_status: str = "partial", missing: list | None = None,
                       step: str = "") -> HTTPException:
    """上游错误 → 语义化 HTTPException（Issue #3922 写路径单点映射）。

    与 `map_vcs_error` 的差别只有一条：**4xx 逐档透传**而不是折叠成 502——
    「用户输入非法 / 参数错误」属于客户端错误，映射成网关故障既误导用户又污染 5xx 告警口径。

    判定顺序（先冲突后透传：上游常以 400 + "already exists" 表达冲突）：
    1. `conflict_markers` 文本命中 / `conflict_on` 命中 → 409 `conflict_message`；
    2. 404 → 404「仓库不存在或无权访问」；
    3. 401/403 → 403 `TOKEN_PERMISSION_INSUFFICIENT`；
    4. 其余 4xx（400/405/406/410/413/415/422/429 ...）→ **同码透传**，message 取上游可读
       原因并强制经 `upstream_error_message()` 脱敏（无可用原因时用 `message` 兜底）；
    5. 5xx / 传输异常（无状态码）→ 502 `host_502_detail`（不含上游原文）。

    副作用仅一条 `log.warning`（上游原文只落服务端日志，不进响应体）。

    Args:
        status_code: 上游 HTTP 状态码（0/None = 超时/网络等非 HTTP 异常）。
        detail: 上游错误 dict / 原始报文 / 异常对象（其可读 message 会脱敏后透传）。
        stage: 链路阶段（用于 `error_code` 前缀与日志）。
        message: 4xx 无可用上游原因时的兜底文案 / 502 的面向用户文案。
        permission_message: 401/403 的面向用户文案（缺省用通用 Token 提示）。
        conflict_on: 视为「已存在」冲突的上游状态码（仅创建类端点传）。
        conflict_markers: 报文文本标记（上游忽略状态码只给文案时兜底）。
        conflict_message: 409 的面向用户文案。
        retry_hint: 面向用户的重试提示（4xx 默认「此类错误重试无效」）。
        log_prefix: 日志前缀。
        host_status / missing / step: 透传给 `host_502_detail` 的结构化字段。
    """
    code = _as_int(status_code)
    log.warning(f"{log_prefix or 'vcs upstream'} failed (status={code or 'unknown'}): {detail}")
    if conflict_markers:
        text = _error_text(detail)
        if any(marker and marker in text for marker in conflict_markers):
            return HTTPException(status_code=409,
                                 detail={"code": 409, "message": conflict_message})
    if code in tuple(conflict_on):
        return HTTPException(status_code=409,
                             detail={"code": 409, "message": conflict_message})
    if code == 404:
        return HTTPException(status_code=404,
                             detail={"code": 404, "message": _MESSAGE_REPO_NOT_FOUND})
    if code in (401, 403):
        return HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
            "message": permission_message or _MESSAGE_PERMISSION,
        })
    if 400 <= code < 500:
        # 408/429 是暂时性错误（超时/限流），允许稍后重试；其余 4xx 盲重试无效
        retryable = code in _RETRYABLE_CLIENT_CODES
        return HTTPException(status_code=code, detail={
            "code": code,
            "error_code": f"UPSTREAM_{stage.upper()}_{code}",
            "message": upstream_error_message(detail) or message or _MESSAGE_CLIENT_ERROR,
            "upstream": {"stage": stage, "status": code, "retryable": retryable},
            "retryable": retryable,
            "retry_hint": retry_hint or (
                _RETRY_HINT_TRANSIENT if retryable else _RETRY_HINT_CLIENT),
        })
    return HTTPException(status_code=502, detail=host_502_detail(
        stage, _detail_with_status(code, detail), message=message,
        host_status=host_status, missing=missing, step=step, retry_hint=retry_hint))


# ── Issue #7037 D4：仓库访问失败的四类结果语义 ──────────────────────────────
# 上游 403/404 在托管链路里有四种真实原因，文案与下一步动作各不相同；前端与日志
# 只读 result 语义值，不再把 ``POST .../hooks failed (404)`` 原文透给用户。
# GitHub 对「无权限访问私有仓」按设计回 404（与「仓库不存在」同形），因此 404 默认
# 归「无 admin」而不是删除——只有报文明确带 deleted/removed 才判删除。
RESULT_NO_ADMIN = "no_admin"
RESULT_REPO_MOVED = "repo_moved"
RESULT_REPO_DELETED = "repo_deleted"
RESULT_CREDENTIAL_REJECTED = "credential_rejected"

_RESULT_MESSAGES = {
    RESULT_NO_ADMIN: ("平台账号不是该仓库管理员，需用仓库管理员的账号重新托管"),
    RESULT_REPO_MOVED: "仓库已转移或改名，请按新地址重新托管",
    RESULT_REPO_DELETED: "仓库已删除，由仓库所有者显式解除托管",
    RESULT_CREDENTIAL_REJECTED: "凭据被上游拒绝（已过期或已撤销），请重新绑定凭据",
}

_RESULT_HOST_STATUS = {
    RESULT_NO_ADMIN: "admin_required",
    RESULT_REPO_MOVED: "repo_moved",
    RESULT_REPO_DELETED: "repo_deleted",
    RESULT_CREDENTIAL_REJECTED: "credential_denied",
}

_MOVED_MARKERS = ("moved", "renamed", "transferred", "redirect")
_DELETED_MARKERS = ("deleted", "removed", "gone", "no longer exists")
_CREDENTIAL_MARKERS = ("bad credentials", "token expired", "invalid token",
                       "unauthorized", "credential", "revoked")


def classify_repo_failure(status_code, detail="") -> dict:
    """上游失败 → 四类结果语义（``{result, message, host_status}``），无法归类返回空。"""
    code = _as_int(status_code)
    text = str(detail or "").lower()
    result = ""
    if code in (401, 403) or any(m in text for m in _CREDENTIAL_MARKERS):
        # 凭据本身被拒优先：重新绑定是唯一修复动作。
        if code == 401 or any(m in text for m in
                              ("bad credentials", "token expired", "invalid token",
                               "unauthorized", "revoked")):
            result = RESULT_CREDENTIAL_REJECTED
    if not result and any(m in text for m in _MOVED_MARKERS):
        result = RESULT_REPO_MOVED
    if not result and any(m in text for m in _DELETED_MARKERS):
        result = RESULT_REPO_DELETED
    if not result and code in (403, 404):
        # 403 = 明确的权限不足；404 = GitHub 对无权限的伪 404，按无 admin 处理。
        result = RESULT_NO_ADMIN
    if not result:
        return {}
    return {
        "result": result,
        "message": _RESULT_MESSAGES[result],
        "host_status": _RESULT_HOST_STATUS[result],
        "upstream_status": code,
    }
