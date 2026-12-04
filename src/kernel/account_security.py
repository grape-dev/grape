"""上游账号安全策略拦截（Issue #6026）统一错误码与特征分类。

上游平台在账号安全评级不足时，会以 HTTP 400（部分平台 403/422）拒绝回帖，
响应文案包含「安全策略 / 安全评级 / 两步验证(2FA/MFA) / 绑定第三方账号 /
邮箱未验证」等特征。该类失败是确定性阻断：重试不会变好，必须归类为
``ACCOUNT_SECURITY_BLOCKED``（retryable=False），并把可执行动作与受影响账号
暴露给调用方/任务详情。

本模块只做纯文本判定与文案拼装（kernel 不依赖 domains），供：
- VCS 适配层（``VcsApiClient._do_request`` / ``git_repo_api._vcs_req``）归类错误；
- runtime 收尾（``service.complete_task`` / ``stall_observe.classify_blocking_error``）
  识别「已跑完但送达失败」的账号安全阻断。
"""
from __future__ import annotations

import re

#: 结构化错误码（任务 errors / 事件 failure_info / 接口 detail 共用）。
ACCOUNT_SECURITY_BLOCKED = "ACCOUNT_SECURITY_BLOCKED"

#: 账号安全策略属确定性阻断，任何链路都不得自动重试。
RETRYABLE = False

#: 可执行修复动作（需求硬约束：动作 + 受影响账号）。
ACTION_TEXT = "请到该平台完成邮箱验证、开启两步验证或绑定第三方账号后重试"

#: 平台/账号不可得时的兜底账号描述。
DEFAULT_ACCOUNT_LABEL = "当前用于回帖的平台账号"

#: 账号安全策略特征（强特征，单独出现即说明命中了风控语义）。
_SECURITY_RE = re.compile(
    r"账号安全策略|账户安全策略|安全评级|安全策略|账号风险|账户风险"
    r"|两步验证|双重验证|双因素认证|二次验证"
    r"|\btwo[\s_-]?factor\b|\b2fa\b|\b2-step\b|\bmfa\b"
    r"|第三方账号?绑定|绑定第三方账号?|绑定\s*第三方"
    r"|邮箱未验证|邮箱验证|未验证邮箱|unverified\s+email|email\s+not\s+verified"
    r"|account\s+security|security\s+(?:policy|rating|level)",
    re.IGNORECASE,
)

#: 失败上下文（避免把「已开启 2FA」这类成功描述误判为被拦截）。
_FAILURE_RE = re.compile(
    r"拦截|拒绝|失败|受限|禁止|无法|不能|错误|异常|"
    r"\bblocked\b|\breject(?:ed|ion)?\b|\bdenied\b|\bforbidden\b|\bunable\b|\bcannot\b|"
    r"\bfail(?:ed|ure)?\b|\bhttp[\s_/-]*[45]\d{2}\b|\bstatus[\s_:-]*[45]\d{2}\b|"
    r"\b[45]\d{2}\b",
    re.IGNORECASE,
)

#: 上游响应里显式声明的账号名（若有）。
_ACCOUNT_PATTERNS = (
    re.compile(r"(?:受影响账号|被拦截账号|账号|账户|account)\s*[:：=]\s*"
               r"([A-Za-z0-9_.@-]{2,80})", re.IGNORECASE),
    re.compile(r"(?:user|login)\s*[:：=]\s*([A-Za-z0-9_.@-]{2,80})", re.IGNORECASE),
)

#: 响应原文摘要上限（错误体可能很长，展示只保留可读要点）。
EXCERPT_LIMIT = 300


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        import json

        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return str(value)


def is_account_security_blocked(status_code=None, text: str = "") -> bool:
    """上游失败是否为「账号安全策略拦截」。

    Args:
        status_code: 上游 HTTP 状态码（可空）。给出时只接受 400/401/403/422/428，
            防止 5xx 运维故障被误归类；为空时仅按文案特征判定（供 runtime 收尾
            从自由文本识别）。
        text: 上游错误体/错误消息/任务结论。
    """
    if status_code is not None:
        try:
            code = int(status_code)
        except (TypeError, ValueError):
            code = 0
        if code and code not in (400, 401, 403, 422, 428):
            return False
    blob = _text(text)
    if not blob.strip():
        return False
    if not _SECURITY_RE.search(blob):
        return False
    # 显式传入的 4xx 失败状态码本身就是失败证据（成功文案不会被 4xx 调用传入）；
    # 无状态码时（runtime 从自由文本识别）才额外要求失败上下文，避免把
    # 「已开启两步验证」这类成功描述误判为拦截。
    if status_code is not None:
        try:
            if int(status_code) in (400, 401, 403, 422, 428):
                return True
        except (TypeError, ValueError):
            pass
    return bool(_FAILURE_RE.search(blob))


def extract_affected_account(text: str = "", default: str = "") -> str:
    """从错误文案提取受影响账号；提取不到返回 default（空则由调用方兜底）。"""
    blob = _text(text)
    for pat in _ACCOUNT_PATTERNS:
        m = pat.search(blob)
        if m:
            return m.group(1).strip()
    return default


def upstream_excerpt(text: str = "", limit: int = EXCERPT_LIMIT) -> str:
    """上游原文摘要（压平空白 + 截断，不落敏感 token）。"""
    flat = re.sub(r"\s+", " ", _text(text)).strip()
    if limit and len(flat) > limit:
        return flat[:limit]
    return flat


def build_action(account: str = "") -> str:
    """可执行文案：动作 + 受影响账号。"""
    label = (account or "").strip() or DEFAULT_ACCOUNT_LABEL
    return f"{ACTION_TEXT}（受影响账号：{label}）"


def build_message(status_code=None, text: str = "", account: str = "",
                  provider_label: str = "") -> str:
    """面向用户的结构化错误文案（状态码 + 原因 + 动作 + 账号）。"""
    _st = f"HTTP {status_code}" if status_code not in (None, "") else "上游拒绝"
    _where = f"{provider_label} " if provider_label else ""
    _excerpt = upstream_excerpt(text)
    _reason = f"：{_excerpt}" if _excerpt else ""
    return f"{_where}回帖被账号安全策略拦截（{_st}）{_reason}；{build_action(account)}"


def build_error_detail(status_code=None, text: str = "", account: str = "",
                       provider_label: str = "") -> dict:
    """接口层/任务层统一错误结构（含 error_code、retryable、action、account）。"""
    _account = (account or "").strip() or DEFAULT_ACCOUNT_LABEL
    return {
        "error_code": ACCOUNT_SECURITY_BLOCKED,
        "retryable": RETRYABLE,
        "status_code": status_code,
        "message": build_message(status_code, text, _account, provider_label),
        "action": build_action(_account),
        "account": _account,
        "upstream_excerpt": upstream_excerpt(text),
    }


def build_task_error(status_code=None, text: str = "", account: str = "",
                     provider_label: str = "", at: str = "") -> dict:
    """任务 errors 条目（机器可按 error_code 聚合，详情可见原因/动作/账号）。"""
    out = build_error_detail(status_code, text, account, provider_label)
    if at:
        out["at"] = at
    return out


def detect_in_task_text(text: str = "") -> dict | None:
    """从任务结果自由文本识别账号安全阻断 → 任务 errors 条目；未命中返回 None。

    用于 runtime 收尾：Agent 把「评论被安全策略拦截」写进 conclusion/result_text，
    但进程仍 exit 0。命中后调用方须把任务改为「需人工处理」并落 errors。
    """
    if not is_account_security_blocked(None, text):
        return None
    return build_task_error(None, text, extract_affected_account(text))