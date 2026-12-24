from __future__ import annotations

import re

from src.kernel.config import log

ACCOUNT_SECURITY_BLOCKED = "ACCOUNT_SECURITY_BLOCKED"

RETRYABLE = False

ACTION_TEXT = "请到该平台完成邮箱验证、开启两步验证或绑定第三方账号后重试"

DEFAULT_ACCOUNT_LABEL = "当前用于回帖的平台账号"

_SECURITY_RE = re.compile(
    r"账号安全策略|账户安全策略|安全评级|安全策略|账号风险|账户风险"
    r"|两步验证|双重验证|双因素认证|二次验证"
    r"|\btwo[\s_-]?factor\b|\b2fa\b|\b2-step\b|\bmfa\b"
    r"|第三方账号?绑定|绑定第三方账号?|绑定\s*第三方"
    r"|邮箱未验证|未验证邮箱|unverified\s+email|email\s+not\s+verified"
    r"|account\s+security|security\s+(?:rating|level)",
    re.IGNORECASE,
)

_FAILURE_RE = re.compile(
    r"拦截|拒绝|失败|受限|禁止|无法|不能|错误|异常|"
    r"\bblocked\b|\breject(?:ed|ion)?\b|\bdenied\b|\bforbidden\b|\bunable\b|\bcannot\b|"
    r"\bfail(?:ed|ure)?\b|\bhttp[\s_/-]*[45]\d{2}\b|\bstatus[\s_:-]*[45]\d{2}\b|"
    r"\b[45]\d{2}\b",
    re.IGNORECASE,
)

_PUBLICATION_BLOCKED_RE = re.compile(
    r"(?:评论|回帖|回复|答复|留言|comment|reply|post|commenting|posting)"
    r"[^。；;，,\n]{0,30}?"
    r"(?:被|因|由于|遭到|受到|was|were|is|been|got)"
    r"[^。；;，,\n]{0,30}?"
    r"(?:账号安全|账户安全|账号风险|账户风险|account\s+security)"
    r"[^。；;，,\n]{0,40}?"
    r"(?:拦截|拒绝|受限|禁止|blocked|rejected|denied|forbidden|prevented)",
    re.IGNORECASE,
)

_SELF_FAILURE_RE = re.compile(
    r"(?:本任务|本次回帖|本次评论|本次回复|本次发布|本次投递|本次答复|"
    r"此次回帖|此次评论|此次回复|此次发布|此次投递|"
    r"当前任务|该任务|任务自身|本节点)"
    r"[^。；;，,\n]{0,12}?"
    r"(?:失败|被拦截|遭拦截|受阻|被拒绝|被拒|无法发布|无法回帖|无法回复|"
    r"未能发布|未能回帖|未能回复)"
    r"|(?:回帖|评论|回复|发布|投递)\s*(?:失败|被拦截|受阻|被拒绝|被拒)"
    r"|重试\s*(?:\d+\s*次)?\s*(?:后)?\s*(?:仍|还是|依旧)?\s*失败",
    re.IGNORECASE,
)

_SUCCESS_RE = re.compile(
    r"已修复|修复了|已上线|已解决|解决了|处理了|已处理|已核销|修复完成|"
    r"已归档|已合并|已排除|已收窄|"
    r"已成功发布|发布成功|回帖成功|评论成功|回复成功|"
    r"已发布成功|已回复成功|已评论成功|回帖正常|发布正常|评论正常|"
    r"改为\s*blocked|置\s*blocked|置为\s*blocked|标记为\s*blocked|"
    r"终态改为|状态改为|终态置|终态为\s*blocked|"
    r"测试通过|测试全部通过|全部测试通过|验收通过|已通过验收",
    re.IGNORECASE,
)

_REMEDY_NARRATIVE_RE = re.compile(
    r"(?:修复|处理|解决|排除|修正|规避|应对|改进|优化)(?:了|掉|过)"
    r"[^。；;，,\n]{0,10}?(?:失败|被拦截|受阻|被拒绝|被拒)"
    r"|(?:修复|处理|解决|排除|修正|规避|应对|改进|优化)"
    r"\s*(?:回帖|评论|回复|发布|投递)(?:的)?\s*(?:失败|被拦截|受阻|被拒绝|被拒)",
    re.IGNORECASE,
)

_ACCOUNT_PATTERNS = (
    re.compile(r"(?:受影响账号|被拦截账号|账号|账户|account)\s*[:：=]\s*"
               r"([A-Za-z0-9_.@-]{2,80})", re.IGNORECASE),
    re.compile(r"(?:user|login)\s*[:：=]\s*([A-Za-z0-9_.@-]{2,80})", re.IGNORECASE),
)

EXCERPT_LIMIT = 300


def _text(value) -> str:
    if value is None:
        return ""
    import json

    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    body = str(value)
    stripped = body.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.dumps(json.loads(stripped), ensure_ascii=False)
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            log.debug(f"account_security: non-json result_text passthrough: {e}")
    return body


def is_account_security_blocked(status_code=None, text: str = "") -> bool:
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
    if status_code is not None:
        try:
            if int(status_code) in (400, 401, 403, 422, 428):
                return True
        except (TypeError, ValueError) as e:
            log.debug(f"account_security: non-int status_code reparse skipped: {e}")
    return bool(_FAILURE_RE.search(blob))


def extract_affected_account(text: str = "", default: str = "") -> str:
    blob = _text(text)
    for pat in _ACCOUNT_PATTERNS:
        m = pat.search(blob)
        if m:
            return m.group(1).strip()
    return default


def upstream_excerpt(text: str = "", limit: int = EXCERPT_LIMIT) -> str:
    flat = re.sub(r"\s+", " ", _text(text)).strip()
    if limit and len(flat) > limit:
        return flat[:limit]
    return flat


def build_action(account: str = "") -> str:
    label = (account or "").strip() or DEFAULT_ACCOUNT_LABEL
    return f"{ACTION_TEXT}（受影响账号：{label}）"


def build_message(status_code=None, text: str = "", account: str = "",
                  provider_label: str = "") -> str:
    _st = f"HTTP {status_code}" if status_code not in (None, "") else "上游拒绝"
    _where = f"{provider_label} " if provider_label else ""
    _excerpt = upstream_excerpt(text)
    _reason = f"：{_excerpt}" if _excerpt else ""
    return f"{_where}回帖被账号安全策略拦截（{_st}）{_reason}；{build_action(account)}"


def build_error_detail(status_code=None, text: str = "", account: str = "",
                       provider_label: str = "") -> dict:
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
    out = build_error_detail(status_code, text, account, provider_label)
    if at:
        out["at"] = at
    return out


def detect_in_task_text(text: str = "") -> dict | None:
    blob = _text(text)
    if not blob.strip() or not _PUBLICATION_BLOCKED_RE.search(blob):
        return None
    if _SUCCESS_RE.search(blob):
        return None
    if _REMEDY_NARRATIVE_RE.search(blob):
        return None
    if not _SELF_FAILURE_RE.search(blob):
        return None
    return build_task_error(None, blob, extract_affected_account(blob))


def find_structured_error(entries) -> dict | None:
    if not entries:
        return None
    items = entries
    if isinstance(entries, str):
        import json

        try:
            items = json.loads(entries)
        except (json.JSONDecodeError, TypeError):
            items = [entries]
    if not isinstance(items, list):
        items = [items]
    for item in items:
        if isinstance(item, dict):
            if str(item.get("error_code") or "") != ACCOUNT_SECURITY_BLOCKED:
                continue
            out = dict(item)
            out.setdefault("retryable", RETRYABLE)
            out.setdefault("message", build_message(None, str(item.get("message") or "")))
            out.setdefault("action", build_action(str(item.get("account") or "")))
            out.setdefault("account", (str(item.get("account") or "").strip()
                                       or DEFAULT_ACCOUNT_LABEL))
            return out
        elif ACCOUNT_SECURITY_BLOCKED in str(item):
            return build_task_error(None, str(item))
    return None


def block_result_text(reason: dict, seq, conclusion: str = "") -> str:
    _reason = dict(reason or {})
    return (f"⚠️ {_reason.get('message') or '账号安全策略拦截回帖'}"
            f"｜事件 seq={seq if seq not in (None, '') else '-'}"
            f"｜结论：{conclusion}")


def block_failure_info(reason: dict, exit_code) -> dict:
    _reason = dict(reason or {})
    return {
        "error_type": "AccountSecurityBlocked",
        "phase": "completion_gate",
        "phase_label": "完成校验阶段",
        "error_code": _reason.get("error_code"),
        "message": _reason.get("message") or "",
        "action": _reason.get("action") or "",
        "account": _reason.get("account") or "",
        "retryable": False,
        "exit_code": exit_code,
    }


def block_post_text(reason: dict, conclusion: str = "") -> str:
    _reason = dict(reason or {})
    return (f"{_reason.get('message') or '账号安全策略拦截回帖'}"
            f"｜结论：{conclusion}")
