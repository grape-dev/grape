"""失败归因文案构造（Issue #494：超时类失败必须有明确可读归因）。

背景：实测 agent_task 被 600s 超时硬中止后 errors 与 stderr 均为空，用户只看到
「失败」无任何原因。timeout 杀进程时 stderr 常为空，#309 的遗言尾采拿不到归因，
因此对超时特征（step stopReason=timeout / returncode=124 / SIGTERM）直接构造
显式文案，写入 agent_tasks.errors 并透出到事件流 result 与前端。

全链路复用本模块，避免各处文案口径漂移：
- hwcloud_acp / hermes_acp：stopReason=timeout 收口
- executor：CLI 后端进程退出码归因
- event_pipeline：direct 失败收口的 result 摘要兜底
"""

import logging

# 单条归因文案截断上限（与 agent_tasks.errors 既有 500 字符截断口径对齐）
ATTRIB_TEXT_MAX = 500

_log = logging.getLogger(__name__)


def _log_failure_phrasing_error(exc) -> None:
    """三段式话术生成失败时只告警降级，不阻断失败收口（回退旧摘要）。"""
    _log.warning("failure phrasing render failed, fallback to legacy summary: %s", exc)


def timeout_error_text(seconds, detail: str = "") -> str:
    """构造「执行超时（Ns）」显式归因文案。

    :param seconds: 触发超时的实际上限秒数（静默超时/全局超时的配置值）。
    :param detail: 可选补充（如触发来源 stopReason=timeout、超时类型）。
    """
    try:
        secs = int(round(float(seconds)))
    except (TypeError, ValueError):
        secs = 0
    msg = f"执行超时（{secs}s）"
    if detail:
        msg += f"：{detail}"
    return msg[:ATTRIB_TEXT_MAX]


def process_exit_attribution(returncode) -> str | None:
    """按进程退出码识别超时类死亡，返回归因文案；非超时特征返回 None。

    - 124：被 `timeout` 命令强制中止（agent 内长命令常用 timeout N 包裹）。
    - -15（SIGTERM）：进程被终止信号杀死——executor 超时强杀 / 停机中断均走
      SIGTERM，疑似执行超时（确定性低于 124，文案如实区分）。
    """
    if returncode == 124:
        return "执行超时：子进程被 timeout 命令强制中止（returncode=124）"
    if returncode == -15:
        return "进程被 SIGTERM 终止（疑似执行超时或服务停机中断）"
    return None


def build_failure_payload(errors, exit_code=None, stderr=None, limit: int = 3,
                          extra: dict | None = None) -> dict:
    """把收尾 errors/退出码/原始 stderr 归一为三段式话术的结构化入参。

    只声明「对象 + 原因 + 可选动作」所需字段，不消费任何技能自写文案；调用方
    （direct/worker 收尾、失败通知）统一交给 ``failure_phrasing`` 渲染。
    """
    parts = []
    structured = {}
    explicit_structured = False
    _structured_keys = ("tool", "path", "code", "reason", "cause")
    for e in (errors or []):
        if isinstance(e, dict):
            for key in ("tool", "code", "path", "line", "summary", "message",
                        "stderr", "resource", "reason", "cause"):
                val = e.get(key)
                if val not in (None, "") and key not in structured:
                    structured[key] = val
            if any(str(e.get(k) or "").strip() for k in _structured_keys):
                explicit_structured = True
            s = str(e.get("message") or e.get("error_code") or e.get("reason") or "").strip()
        else:
            s = str(e).strip()
        if s:
            parts.append(s[:200])
    payload = dict(structured)
    payload.update(extra or {})
    if explicit_structured:
        payload["_structured"] = True
    if parts and not payload.get("summary"):
        payload["summary"] = parts[0]
        # 从原始报错派生的摘要不是「拟改内容」，用户侧省略，仅日志侧保留。
        payload["_summary_from_error"] = True
    message = "；".join(parts[:limit])
    if exit_code is not None:
        message = f"{message} (exit_code={exit_code})" if message else f"exit_code={exit_code}"
    payload.setdefault("message", message)
    if stderr is not None:
        payload.setdefault("stderr", str(stderr or ""))
    if exit_code is not None:
        payload.setdefault("code", str(exit_code))
    return payload


_EXPLICIT_STRUCTURED_KEYS = ("tool", "path", "reason", "cause")


def _is_structured_payload(payload: dict | None) -> bool:
    """判断 payload 是否代表「真正的结构化工具失败」。

    ``build_failure_payload`` 会把 exit_code 填进 ``code``，且总会生成 ``summary``/
    ``message``，普通超时技术失败因此看起来也「非空」——不能以非空即判结构化，否则
    「执行超时（120s）」等未归类技术失败会被误渲染成三段式并误报待确认（#494 回归，
    Issue #5454 复审 Standards 1）。只有带 ``_structured`` 显式标记，或调用方直接给出
    tool/path/reason/cause 时才算结构化；仅有 code（可能是退出码）/message 不算。
    """
    if not payload:
        return False
    if payload.get("_structured"):
        return True
    return any(str(payload.get(k) or "").strip() for k in _EXPLICIT_STRUCTURED_KEYS)


def failure_summary(errors, exit_code=None, limit: int = 3,
                    payload: dict | None = None, scope=None,
                    stderr: str | None = None) -> str:
    """失败收口的可读摘要（result_text 为空时的兜底，透出到事件 result / 前端）。

    :param errors: done 事件 errors 列表（元素可为 str/dict）。
    :param exit_code: 进程退出码（None 则不展示）。
    :param limit: 最多取前 N 条，每条截断 200 字符。
    :param payload: 可选结构化失败三要素（对象/原因/动作）；未提供时尝试从 errors 解析。
    :param scope: 话术范围（默认 pipeline）；chat/autopilot 保持既有摘要风格。
    :param stderr: 可选原始 stderr（只进日志侧，不进用户侧）。

    Issue #5454：流水线范围内，调用方显式声明的结构化失败（``payload``）统一由
    ``failure_phrasing`` 渲染三段式（三类拒绝 + 未归类通用兜底），用户侧精简、
    日志侧完整；仅从通用 errors 推导、无法确认是工具失败时，未归类仍回旧摘要
    （兼容 #494 超时等技术归因文案），chat/autopilot 保持原风格。
    """
    parts = []
    for e in (errors or []):
        s = str(e).strip()
        if s:
            parts.append(s[:200])
    if not parts and not payload:
        return ""
    try:
        from src.domains.runtime.agents import failure_phrasing as _fp
        if _fp.is_new_phrasing_scope(scope):
            if _is_structured_payload(payload):
                # 真正显式结构化失败（含 tool/path/code/reason）：未归类也走通用兜底
                # （对象/原因/重试或仅输出建议）。
                _pair = _fp.render_pair(dict(payload), scope=scope)
                _log.debug("failure phrasing log=%s", _pair["log"])
                return _pair["user"]
            _derived = build_failure_payload(errors, exit_code, stderr=stderr, limit=limit)
            _reason = _fp.classify_reason(
                code=_derived.get("code", ""),
                message=(_derived.get("message", "") + " "
                         + _derived.get("stderr", "")).strip(),
                kind=_derived.get("reason") or _derived.get("cause", ""))
            if _reason in _fp.CLASSIFIED_REASONS:
                _pair = _fp.render_pair(_derived, scope=scope)
                _log.debug("failure phrasing log=%s", _pair["log"])
                return _pair["user"]
    except Exception as e:  # noqa: BLE001 - 话术生成失败只降级，不得阻断失败收口
        _log_failure_phrasing_error(e)
    if not parts:
        return ""
    head = "；".join(parts[:limit])
    prefix = f"任务失败（exit_code={exit_code}）" if exit_code is not None else "任务失败"
    more = f"（另有 {len(parts) - limit} 条错误详情见任务 errors）" if len(parts) > limit else ""
    return f"{prefix}：{head}{more}"
