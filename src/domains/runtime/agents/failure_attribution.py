
import logging

# 单条归因文案截断上限（与 agent_tasks.errors 既有 500 字符截断口径对齐）
ATTRIB_TEXT_MAX = 500

_log = logging.getLogger(__name__)


def _log_failure_phrasing_error(exc) -> None:
    _log.warning("failure phrasing render failed, fallback to legacy summary: %s", exc)


def timeout_error_text(seconds, detail: str = "") -> str:
    try:
        secs = int(round(float(seconds)))
    except (TypeError, ValueError):
        secs = 0
    msg = f"执行超时（{secs}s）"
    if detail:
        msg += f"：{detail}"
    return msg[:ATTRIB_TEXT_MAX]


def process_exit_attribution(returncode) -> str | None:
    if returncode == 124:
        return "执行超时：子进程被 timeout 命令强制中止（returncode=124）"
    if returncode == -15:
        return "进程被 SIGTERM 终止（疑似执行超时或服务停机中断）"
    return None


def build_failure_payload(errors, exit_code=None, stderr=None, limit: int = 3,
                          extra: dict | None = None) -> dict:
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
    if not payload:
        return False
    if payload.get("_structured"):
        return True
    return any(str(payload.get(k) or "").strip() for k in _EXPLICIT_STRUCTURED_KEYS)


def failure_summary(errors, exit_code=None, limit: int = 3,
                    payload: dict | None = None, scope=None,
                    stderr: str | None = None) -> str:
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
