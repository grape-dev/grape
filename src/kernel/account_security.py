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

from src.kernel.config import log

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
    r"|邮箱未验证|未验证邮箱|unverified\s+email|email\s+not\s+verified"
    r"|account\s+security|security\s+(?:rating|level)",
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

#: 任务结论文本里的「评论/回帖发布被账号安全策略拦截」强句式（Sentence-level 精确判定）。
#:
#: 仅用于 runtime 收尾从自由文本识别——泛化的「安全词 + 失败词」匹配会把**讨论该主题的
#: 成功任务**（coding 结论 / QA 报告 / 文档）误判成被拦截并置 blocked（Issue #6026 验收 2
#: 回归失败）。这里要求同一句话里同时出现「发布动作（评论/回帖/回复…）→ 被 → 账号安全策略
#: → 拦截/拒绝」四个要素，且安全词限定为账号/账户级（不含泛化「上游安全策略」）。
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

#: 自由文本兜底要求 Agent 显式自述「本任务/本次回帖确实失败」——用于把「本任务自身
#: 回帖被拦截」与「本任务在描述/引用该机制」区分开（Issue #6026 验收 2）。
#: 仅强句式命中而缺少显式失败谓语的文本一律不作为失败证据（结构化 error_code 才是首选）。
#: 注意：**禁止**只列裸主语词（本任务/该任务/…）——成功结论「本任务完成。评论被…拦截
#: 的日志已归档」会因主语词被误判 blocked（QA 第四轮复审阻断项）。主语后必须紧接
#: 「失败/被拦截/受阻/被拒」等显式失败谓语（中间允许少量非断句字符）。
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

#: 成功语义排除（文本已声明修复/上线/发布成功时，即便含强句式或自述词也不判失败）。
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

#: 「修复/处理了某失败」式的成功叙述（Issue #6026 验收 2，QA 第五轮阻断项）。
#: 「本任务修复了回帖失败的问题」「处理了回帖失败」「修复回帖失败」把失败当作被修复
#: 的**对象**，是成功叙述而非本任务自身回帖失败。仅命中「修复动词（带时态助词）+ 同句
#: 失败词」或「修复动词紧邻回帖/评论类宾语 + 失败词」；「处理回帖时失败」这类真正的
#: 自身失败（中间有「时/中」）不匹配，仍按失败证据处理。
_REMEDY_NARRATIVE_RE = re.compile(
    r"(?:修复|处理|解决|排除|修正|规避|应对|改进|优化)(?:了|掉|过)"
    r"[^。；;，,\n]{0,10}?(?:失败|被拦截|受阻|被拒绝|被拒)"
    r"|(?:修复|处理|解决|排除|修正|规避|应对|改进|优化)"
    r"\s*(?:回帖|评论|回复|发布|投递)(?:的)?\s*(?:失败|被拦截|受阻|被拒绝|被拒)",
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
    import json

    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    body = str(value)
    # 任务 result_text 常是 json.dumps 产物（默认 ensure_ascii=True，中文被转义）；
    # 解析后按 UTF-8 重放，避免「评论被账号安全策略拦截」等中文特征因 \uXXXX 漏判。
    stripped = body.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.dumps(json.loads(stripped), ensure_ascii=False)
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            # 非合法 JSON 原样返回（显式处理，CS8-04）
            log.debug(f"account_security: non-json result_text passthrough: {e}")
    return body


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
        except (TypeError, ValueError) as e:
            # 非数值状态码已在上方 code 解析处兜底为 0，此处只记录
            log.debug(f"account_security: non-int status_code reparse skipped: {e}")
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

    判定需同时满足（缺一不可，否则「讨论/引用该机制的成功任务」会被误置 blocked，
    违反 Issue #6026 验收 2）：
    1. 命中强句式（评论/回帖发布被账号安全策略拦截）；
    2. 含「本任务/本次回帖确实失败」的显式自述标记；
    3. 不含「已修复/已上线/测试通过/已成功发布/改为 blocked」等成功语义；
    4. 失败词不是「修复/处理了某失败（的问题/场景）」式成功叙述的宾语。
    结构化信号优先由 :func:`find_structured_error` 从 agent_tasks.errors 读取；本函数
    只是结构化信号缺失时的保守兜底，宁可漏判也不误杀成功任务。
    """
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
    """从 agent_tasks.errors（list / JSON 字符串）提取 ACCOUNT_SECURITY_BLOCKED 条目。

    这是首选信号：VCS 适配层已产出结构化 error_code 时无需再猜自由文本。
    """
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
    """事件/任务可见的「原因｜事件 seq｜结论」前缀（service 与 direct 双路径共用）。"""
    _reason = dict(reason or {})
    return (f"⚠️ {_reason.get('message') or '账号安全策略拦截回帖'}"
            f"｜事件 seq={seq if seq not in (None, '') else '-'}"
            f"｜结论：{conclusion}")


def block_failure_info(reason: dict, exit_code) -> dict:
    """事件 failure_info 结构化卡片（service 与 direct 双路径共用，杜绝口径漂移）。"""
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
    """降级发布到 Issue 的文案（原因 + 结论正文，不泄漏原始 JSON）。"""
    _reason = dict(reason or {})
    return (f"{_reason.get('message') or '账号安全策略拦截回帖'}"
            f"｜结论：{conclusion}")