"""任务收尾结果有效性校验（Issue #6405）。

背景：任务以 ``exit 0`` / ``status=completed`` 收口，但 ``result`` 是与本单
issue/pr 编号、分支完全无关的内容（实测 seq=198232 交付了一段「试卷文档」JSON），
下游 QA 与健康分口径把零有效交付当成功继续流转。终态判定不能只看退出码。

本模块是收尾结果有效性判定的单一来源（远程 Worker ``service.complete_task`` 收尾
路径调用），判据分三个缺陷层，避免「校验不通过一律 failed」误杀可复核结果：

- ``failed``（``RESULT_STRUCTURE_INVALID``）：结果是疑似结构化输出但 JSON 损坏，
  或结构化收尾字段类型不合 schema——结构已坏，按失败收口；
- ``blocked``（``RESULT_UNRELATED_OUTPUT``）：结果是可解析的 JSON 文档，却不含
  本单编号/分支引用、也不是结构化收尾块——疑似长上下文下的模型输出退化，转人工复核；
- ``empty_delivery``（``RESULT_EMPTY_DELIVERY``）：应交付的 agent 结果为空——
  ``exit 0`` 但零有效交付。

相关性判据有意保守：普通纯文本结论（不含编号引用）按合法通过，不因「没提到本单
编号」被误杀；只有「JSON 文档 + 身份不匹配」和「空结果」这两类确定缺陷才降级，
保证正常样本 seq=198239 / seq=198221 不被误判。
"""
from __future__ import annotations

import json
import os as _b2_os
import re

from src.domains.runtime.engine.finish_reason_terms import FINISH_COMPLETED_WITH_ERRORS

# 判定结论（调用方按 outcome 决定任务终态，禁止在调用方散落硬编码字符串）。
OUTCOME_VALID = "valid"
OUTCOME_FAILED = "failed"
OUTCOME_BLOCKED = "blocked"
OUTCOME_EMPTY = "empty_delivery"
#: 收尾写操作上游错误被当作结果文本：产出已形成但未发布，不计为纯成功。
OUTCOME_POST_ERROR = FINISH_COMPLETED_WITH_ERRORS

# 机器可读错误码（写入 agent_tasks.errors，可按码聚合）。
CODE_STRUCTURE_INVALID = "RESULT_STRUCTURE_INVALID"
CODE_UNRELATED_OUTPUT = "RESULT_UNRELATED_OUTPUT"
CODE_EMPTY_DELIVERY = "RESULT_EMPTY_DELIVERY"
CODE_POST_UPSTREAM_ERROR = "RESULT_POST_UPSTREAM_ERROR"
RESULT_VALIDITY_CODES = (CODE_STRUCTURE_INVALID, CODE_UNRELATED_OUTPUT, CODE_EMPTY_DELIVERY)

# 结果有效性核实覆盖的 agent 类型（空结果降级只对这些「应交付」角色生效；路由类
# agent 正常可以只有短结论，避免把无需结构化交付的角色误杀）。
DELIVERY_AGENT_TYPES = ("coding", "issue", "qa", "sre")

# 交付物对应代码/分支的角色：身份复述校验只对它们保留。它们即使成功交办下游，
# 交办副作用也不能替代本单编号/分支匹配，否则真正退化的代码交付会被放过
# （Issue #7140）。
CODE_DELIVERY_AGENT_TYPES = ("coding", "qa")

# 结构化收尾字段（与 event_store.parse_agent_output_json 的已知字段同源）。
KNOWN_OUTPUT_FIELDS = (
    "actions", "conclusion", "artifacts", "next_step", "issue_summary", "test_evidence",
)

# 结构化收尾字段的期望类型；None = 任意类型。
_FIELD_TYPES = {
    "actions": list,
    "conclusion": str,
    "artifacts": list,
    "next_step": str,
    "issue_summary": str,
}

# 健康分聚合识别的 failure_category（与降级映射一致，供 health_scorer 独立计数）。
ZERO_DELIVERY_CATEGORIES = ("empty_delivery", "result_invalid", "result_blocked")

# 仅 ``{`` 起头才视为「结构化输出损坏」嫌疑：``[`` 起头的非 JSON 文本
# （如 ``[INFO] 修复完成``、``[1] 第一步完成``）按纯文本放行，不误判为破损 JSON。
_JSON_START_RE = re.compile(r"^\{")

_POST_ERROR_RE = re.compile(
    r"^(?:[\s\[\({\uff08\u3010\"']*)"
    r"(?:[^\n:\uff1a]{0,60}?(?:error|failed|failure|exception|fatal|"
    r"\u9519\u8bef|\u5931\u8d25|\u5f02\u5e38)"
    r"[^\n:\uff1a]{0,50}?\s*[:\uff1a\-]?\s*)?"
    r"(?:"
    r"(?:(?:http|https)(?:\s+status)?|status[\s_]?code"
    r"|response[\s_]?code|http\s+error)"
    r"\s*[:=]?\s*50[0234]\b"
    r"|50[0234]\b[\s\S]{0,40}(?:bad\s*gateway|service\s*unavailable"
    r"|gateway\s*timeout|internal\s*server\s*error)"
    r"|(?:bad\s*gateway|service\s*unavailable|gateway\s*timeout"
    r"|internal\s*server\s*error)\b"
    r"|(?:upstream|provider|service|server)\s+(?:is\s+)?"
    r"(?:unavailable|bad\s*gateway|gateway\s*timeout)\b"
    r"|(?:circuit\s*(?:breaker)?\s*(?:is\s+)?open|circuit_open)\b"
    r"|(?:credential|\u51ed\u636e)[\s\S]{0,60}"
    r"(?:circuit|503|service\s*unavailable|\u7194\u65ad)"
    r"|\u7194\u65ad(?:\u5df2)?(?:\u6253\u5f00|\u5f00\u542f)"
    r"|(?:\u5df2)?(?:\u6253\u5f00|\u5f00\u542f|\u89e6\u53d1)\s*\u7194\u65ad"
    r"|(?:result_post_upstream_error|result_post_failed)\b"
    r")",
    re.I)
_POST_ERROR_SUCCESS_RE = re.compile(
    r"(?:\u5df2\u5b8c\u6210|\u5df2\u4fee\u590d|\u5df2\u6062\u590d|\u5df2\u901a\u8fc7|\u5df2\u89e3\u51b3|\u5df2\u5904\u7406|\u5df2\u5b9a\u4f4d|\u5df2\u5207\u6362|\u5df2\u91cd\u8bd5|"
    r"\u5df2\u81ea\u52a8|\u81ea\u52a8\u6062\u590d|\u81ea\u52a8\u91cd\u8bd5|\u81ea\u52a8\u5207\u6362|\u91cd\u8bd5\u540e\u6b63\u5e38|\u6062\u590d\u6b63\u5e38|\u91cd\u8bd5\u6210\u529f|"
    r"\u4fee\u590d\u5b8c\u6210|\u5ba1\u67e5\u901a\u8fc7|\u7ed3\u8bba\s*[:\uff1a]"
    r"|\b(?:fixed|resolved|recovered|succeeded|now\s+works)\b)",
    re.I)
_POST_ERROR_NEGATION_RE = re.compile(
    r"(?:\u672a|\u5c1a\u672a|\u6ca1\u6709|\u65e0\u6cd5|\u672a\u80fd|\u5e76\u975e|\u4e0d|\u6ca1"
    r"|\b(?:not|never|no|without)\b)\s*$",
    re.I)
_CREDENTIAL_CIRCUIT_RE = re.compile(
    r"(?:circuit\s*(?:breaker)?\s*(?:is\s+)?open[\s\S]{0,40}credential"
    r"|credential[\s\S]{0,40}circuit\s*(?:breaker)?"
    r"|(?:credential|凭据)[\s\S]{0,60}(?:503|service\s*unavailable|熔断))",
    re.I)
# B2：收尾错误文本截断长度。仓内同类先例：repo_manager.py:2117 ERR_TEXT_MAX=200
# （错误文本截断单一来源，<undecided>）、audit.py:67 AUDIT_TEXT_MAX_LEN=500
# （审计文本截断，<undecided>）。600 介于两者之间，兼顾错误上下文与日志体积。
# env GRAPE_POST_ERROR_MAX_LEN 可覆盖。
_POST_ERROR_MAX_LEN = int(
    _b2_os.environ.get("GRAPE_POST_ERROR_MAX_LEN", "600") or "600")


def _has_success_assertion(text: str) -> bool:
    for match in _POST_ERROR_SUCCESS_RE.finditer(text):
        prefix = text[max(0, match.start() - 16):match.start()]
        if _POST_ERROR_NEGATION_RE.search(prefix):
            continue
        return True
    return False


def classify_completion_write_error(result_text) -> dict | None:
    """识别 result 被收尾写操作错误整体替换的形态，返回结构化错误。"""
    text = str(result_text or "").strip()
    if not text or len(text) > _POST_ERROR_MAX_LEN:
        return None
    if _has_success_assertion(text):
        return None
    if not _POST_ERROR_RE.search(text):
        return None
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
    return {
        "error_code": CODE_POST_UPSTREAM_ERROR,
        "outcome": OUTCOME_POST_ERROR,
        "message": first[:300],
        "reason": first[:300],
        "credential_circuit": bool(_CREDENTIAL_CIRCUIT_RE.search(text)),
    }


def error_entries(entries) -> list:
    """Parse raw ``errors`` field into a list of entries (shared helper).

    Single source for result_validity and finish_reason — Issue #4571 CS1-14.
    """
    if isinstance(entries, str):
        text = entries.strip()
        if text[:1] in "[{":
            try:
                entries = json.loads(text)
            except (TypeError, ValueError):
                pass
    if isinstance(entries, dict):
        return [entries]
    if isinstance(entries, (list, tuple, set)):
        return list(entries)
    return [entries] if entries is not None else []


def is_completion_write_error_category(value) -> bool:
    return str(value or "").strip().lower() == OUTCOME_POST_ERROR


def has_completion_write_error_signal(*, failure_category="", result_text="",
                                      errors=None, failure_info=None) -> bool:
    if is_completion_write_error_category(failure_category):
        return True
    info = failure_info if isinstance(failure_info, dict) else {}
    if is_completion_write_error_category(info.get("finish_reason")):
        return True
    if info.get("error_code") == CODE_POST_UPSTREAM_ERROR:
        return True
    for entry in error_entries(errors):
        if (isinstance(entry, dict)
                and entry.get("error_code") == CODE_POST_UPSTREAM_ERROR):
            return True
    return bool(classify_completion_write_error(result_text))


def _issue_number(issue_id) -> int:
    """从 issue_id 解析本单编号；``#pr_<n>_<scene>`` 伪 id 返回 0。"""
    text = str(issue_id or "").strip().lstrip("#")
    if not text or text.lower().startswith("pr"):
        return 0
    digits = "".join(ch for ch in text if ch.isdigit())
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


def _pr_number_of(issue_id, pr_number) -> int:
    """PR 编号：显式传入优先；否则从 ``#pr_<n>_<scene>`` 伪 id 解析。"""
    try:
        if pr_number:
            return int(pr_number)
    except (TypeError, ValueError):
        pass
    text = str(issue_id or "").strip().lstrip("#").lower()
    if text.startswith("pr"):
        m = re.match(r"pr[_\-]?(\d+)", text)
        if m:
            return int(m.group(1))
    return 0


def _mentions_identity(text: str, issue_number: int, pr_number: int, branch: str) -> bool:
    """结果文本是否引用本单编号 / PR 编号 / 分支。"""
    low = (text or "").lower()
    if not low:
        return False
    for num in (issue_number, pr_number):
        if num and re.search(rf"(?<!\d)#?{num}(?![0-9])", low):
            return True
    b = (branch or "").strip().lower()
    return bool(b) and b in low


def _strip_code_fence(text: str) -> str:
    """去掉 markdown 代码围栏，保留围栏内正文。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _find_json_document(text: str):
    """定位并解析文本中的 JSON 容器（允许前置说明文字）。

    Returns ``(obj, error, found)``：``found=False`` 表示文本中不存在 JSON 容器；
    ``found=True`` 且 ``obj is None`` 表示容器起始但解析失败。从首个 ``{``/``[``
    起用 ``raw_decode`` 解析整段容器，覆盖「一行说明 + JSON」的退化输出；正文里
    零散括号解析失败不会判为 JSON，避免误伤正常纯文本。
    """
    s = _strip_code_fence(text)
    if not s:
        return None, "", False
    try:
        obj = json.loads(s)
    except (TypeError, ValueError) as full_err:
        err = str(full_err)
    else:
        # 只认 JSON 容器（对象/数组）；裸标量按纯文本处理，避免误判正常结论。
        return obj, "", isinstance(obj, (dict, list))
    # ``[`` 起头但整段不是合法 JSON → 纯文本放行（如 ``[INFO] 修复完成``、
    # ``[1] 第一步完成``）。仅 ``{`` 起头才按「结构化输出损坏」嫌疑处理。
    if s[0] == "[":
        return None, err, False
    start = next((i for i, ch in enumerate(s) if ch in "{["), -1)
    if start < 0:
        return None, err, False
    try:
        obj, _end = json.JSONDecoder().raw_decode(s[start:])
    except (TypeError, ValueError):
        return None, err, bool(_JSON_START_RE.match(s))
    return obj, "", True


def _looks_like_json(text: str) -> bool:
    """文本是否包含可解析的 JSON 容器（允许前置说明文字）。"""
    return _find_json_document(text)[2]


def _parse_json_document(text: str):
    """解析 JSON 文档：返回 ``(obj, error)``；``obj`` 为 None 时 ``error`` 说明原因。"""
    obj, err, found = _find_json_document(text)
    if obj is None or not found:
        return None, err
    return obj, ""


def validate_structured_output_schema(output) -> dict:
    """校验结构化收尾输出的字段类型（JSON schema 的收尾子集）。

    Returns ``{"ok": bool, "reason": str}``；``output`` 为 None 视为无结构化输出，
    ``ok=True``（由其他判据决定）。只校验已知字段的类型，宽松容忍额外字段。
    """
    if output is None:
        return {"ok": True, "reason": ""}
    if not isinstance(output, dict):
        return {"ok": False, "reason": f"结构化输出应为对象，实际 {type(output).__name__}"}
    for field, expected in _FIELD_TYPES.items():
        if (field in output and output[field] is not None
                and not isinstance(output[field], expected)):
            return {"ok": False,
                    "reason": f"字段 {field} 期望 {expected.__name__}，"
                              f"实际 {type(output[field]).__name__}"}
    return {"ok": True, "reason": ""}


def _result(outcome: str, code: str, reason: str, valid: bool) -> dict:
    return {"applies": True, "valid": valid, "outcome": outcome,
            "code": code, "reason": reason}


def assess_result_validity(result_text, *, issue_id="", pr_number=None, branch="",
                           structured_output=None, agent_type="",
                           skip_identity: bool = False,
                           a2a_handoff_ok: bool = False) -> dict:
    """评估收尾结果是否与本单有效相关（纯函数）。

    Args:
        result_text: 任务终态 ``result_text``。
        issue_id: 本单 issue_id（``#6405`` / ``#pr_123_scene``）。
        pr_number: 本单 PR 编号（可选）。
        branch: 本单分支（可选，命中即视为相关）。
        structured_output: 已解析的结构化收尾 dict（``parse_agent_output_json``）。
        agent_type: 任务 agent 类型（决定空结果是否属于「应交付」角色，以及成功
            交办下游时是否放行身份复述校验）。
        skip_identity: 跳过编号匹配（身份复述）判定——交付核实已通过或任务无交付
            义务时由调用方置 True。schema 校验和空交付判定不受此 flag 影响（始终
            覆盖所有 DELIVERY_AGENT_TYPES），仅跳过 BLOCKED(UNRELATED) 结局。
        a2a_handoff_ok: 本单是否已成功 A2A 交办下游（``handoff_guard`` 一手证据）。
            路由/门控类节点的合法收尾就是「交办下游」，未必复述本单编号/分支；
            成功交办即替代证据，放行身份复述校验。代码交付角色
            （``CODE_DELIVERY_AGENT_TYPES``）不受此放行——交办不能替代分支/单号
            匹配，否则真正退化的代码交付会被放过（Issue #7140）。

    Returns:
        ``{"applies", "valid", "outcome", "code", "reason"}``。``applies=False``
        表示无可校验的目标身份且结果非缺陷形态（放行）。
    """
    issue_number = _issue_number(issue_id)
    pr = _pr_number_of(issue_id, pr_number)
    has_identity = bool(issue_number or pr or (branch or "").strip())
    _agent = (agent_type or "").strip().lower()
    # 成功交办下游只替代路由/门控类节点的身份复述，代码交付角色的身份匹配必须保留。
    _handoff_released = a2a_handoff_ok and _agent not in CODE_DELIVERY_AGENT_TYPES
    # 身份复述判定是否生效：有目标身份、调用方未要求跳过、且未由交办副作用放行。
    check_identity = (has_identity and not skip_identity and not _handoff_released)

    # 结构化收尾块：字段类型不合 schema → 结构损坏（failed）；否则视为有效交付。
    if structured_output is not None:
        schema = validate_structured_output_schema(structured_output)
        if not schema["ok"]:
            return _result(OUTCOME_FAILED, CODE_STRUCTURE_INVALID,
                           f"结构化收尾字段损坏：{schema['reason']}", False)
        # Issue #6405：结构化收尾字段也走编号匹配判定，
        # 避免结构正确但内容与本单无关的退化输出被放行。
        _text = str(result_text or "").strip()
        if check_identity and not _mentions_identity(_text, issue_number, pr, branch):
            return _result(OUTCOME_BLOCKED, CODE_UNRELATED_OUTPUT,
                           "结构化收尾字段存在但与本单编号/分支无关联，疑似输出退化",
                           False)
        return _result(OUTCOME_VALID, "", "", True)

    text = str(result_text or "").strip()
    # 空结果：仅「应交付」角色算零有效交付，路由类角色正常可只有短结论。
    if not text:
        if (agent_type or "").strip().lower() in DELIVERY_AGENT_TYPES:
            return _result(OUTCOME_EMPTY, CODE_EMPTY_DELIVERY,
                           "任务收尾结果为空，exit 0 但零有效交付", False)
        return _result(OUTCOME_VALID, "", "", True)

    if _looks_like_json(text):
        obj, err = _parse_json_document(text)
        if err:
            return _result(OUTCOME_FAILED, CODE_STRUCTURE_INVALID,
                           f"疑似结构化输出但 JSON 解析失败：{err[:160]}", False)
        if isinstance(obj, dict) and any(k in obj for k in KNOWN_OUTPUT_FIELDS):
            schema = validate_structured_output_schema(obj)
            if not schema["ok"]:
                return _result(OUTCOME_FAILED, CODE_STRUCTURE_INVALID,
                               f"结构化收尾字段损坏：{schema['reason']}", False)
            # Issue #6405：结构化收尾字段也走编号匹配判定，
            # 避免结构正确但内容与本单无关的退化输出被放行。
            if check_identity and not _mentions_identity(text, issue_number, pr, branch):
                return _result(OUTCOME_BLOCKED, CODE_UNRELATED_OUTPUT,
                               "结构化收尾字段存在但与本单编号/分支无关联，疑似输出退化",
                               False)
            return _result(OUTCOME_VALID, "", "", True)
        # 可解析 JSON 文档但既非结构化收尾、又不引用本单身份 → 疑似退化输出。
        if check_identity and not _mentions_identity(text, issue_number, pr, branch):
            return _result(OUTCOME_BLOCKED, CODE_UNRELATED_OUTPUT,
                           "结果为 JSON 文档但与本单编号/分支无关联，疑似输出退化", False)
        # 无目标身份可核对（如内部任务）→ 无法判相关，放行由其他判据兜底。
        return _result(OUTCOME_VALID, "", "", True)

    # Issue #6583：仅开场白/计划句（尚未开始实际工作）不得算有效交付。
    # 只对「应交付」角色生效，路由类 agent 的短结论保持放行。
    if (agent_type or "").strip().lower() in DELIVERY_AGENT_TYPES:
        from src.domains.runtime.pipeline.dispatch_closure import is_opening_only
        if is_opening_only(text):
            return _result(OUTCOME_EMPTY, CODE_EMPTY_DELIVERY,
                           "任务结果仅为开场白/计划句，无实际产出", False)

    # 纯文本结论：无法机械判定相关性，按合法通过（避免误杀正常样本）。
    return _result(OUTCOME_VALID, "", "", True)


def is_result_invalid(result) -> bool:
    """是否命中降级（``valid=False`` 才算；``applies=False`` 不算）。"""
    return bool(result) and result.get("valid") is False


def result_validity_demotion(result) -> dict:
    """降级映射：outcome → 任务终态 + failure_category。

    ``blocked`` 转人工复核；``failed`` / ``empty_delivery`` 按失败收口。
    """
    r = result or {}
    outcome = r.get("outcome") or ""
    if outcome == OUTCOME_BLOCKED:
        return {"task_status": "blocked", "failure_category": "result_blocked"}
    if outcome == OUTCOME_EMPTY:
        return {"task_status": "failed", "failure_category": "empty_delivery"}
    return {"task_status": "failed", "failure_category": "result_invalid"}


def result_validity_error_entry(result, skill: str = "") -> dict:
    """构造 agent_tasks.errors 结构化错误项（错误码 + 结论码 + 原因 + skill）。"""
    r = result or {}
    return {"error_code": r.get("code") or "",
            "code": r.get("outcome") or "",
            "message": r.get("reason") or "",
            "skill": skill or ""}


def result_validity_message(result) -> str:
    """事件 result 展示前缀（用户/机器一眼可判无效交付原因）。"""
    r = result or {}
    labels = {
        OUTCOME_FAILED: "结果结构损坏",
        OUTCOME_BLOCKED: "结果疑似与本单无关",
        OUTCOME_EMPTY: "零有效交付",
    }
    label = labels.get(r.get("outcome") or "", "结果无效")
    return f"⚠️ {label}（{r.get('code') or r.get('outcome') or 'invalid'}）：{r.get('reason') or ''}"


def zero_delivery_categories() -> tuple:
    """健康分独立计数维度识别的 failure_category 清单。"""
    return ZERO_DELIVERY_CATEGORIES
