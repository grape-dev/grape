import json
import time

from src.kernel.config import log
from src.kernel.waf_blocked_metrics import record_waf_blocked
from src.domains.runtime.engine.client import (
    CredentialRevokedError,
    ReportBatchError,
    WafBlockedError,
)

# 拆批深度上限：50 → 25 → 12 → … → 1 约 6 层；超限直接逐条，防止病态递归
MAX_SPLIT_DEPTH = 6

# 占位消息 data 截断长度：占位必须小到能通过触发 413 的 body 限制
_PLACEHOLDER_DATA_HEAD = 200

# 418 占位里保留的受影响步骤上限：只用于定位「哪一步被拦」，不是完整执行轨迹
_WAF_STEP_LIMIT = 5

# 418 占位 hint 保留的线索头上限（响应头已由 client 侧白名单截断）
_WAF_HINT_HEADER_COUNT = 4

MSG_ENTRY_ID_SEP = "#msg-"


def build_msg_entry_id(task_id: str, ts: float, index: int) -> str:
    return f"{task_id}{MSG_ENTRY_ID_SEP}{ts}-{index}"


def real_task_id(entry_task_id: str, task_field: str = "") -> str:
    if task_field:
        return task_field
    return (entry_task_id or "").split(MSG_ENTRY_ID_SEP, 1)[0]


class SplitOutcome:

    def __init__(self):
        self.delivered = 0
        self.failed: list = []
        # 命中 418 的子批次：内容型拦截不拆批、不回落 dropped，交由 418 专用降级。
        self.blocked: list = []
        self.terminal = False


async def split_resend(report, messages, depth: int = 0, outcome: SplitOutcome = None) -> SplitOutcome:
    if outcome is None:
        outcome = SplitOutcome()
    if not messages or outcome.terminal:
        return outcome
    if len(messages) == 1:
        try:
            resp = await report(messages)
        except WafBlockedError as e:
            outcome.blocked.append(([messages[0]], e))
            return outcome
        except ReportBatchError:
            outcome.failed.append(messages[0])
            return outcome
        if resp is None:
            outcome.terminal = True
            return outcome
        if isinstance(resp, dict) and resp.get("status") == "ok":
            outcome.delivered += 1
            return outcome
        # 网络错误：单条保留，交由调用方落补报队列
        outcome.failed.append(messages[0])
        return outcome
    if depth >= MAX_SPLIT_DEPTH:
        for m in messages:
            await split_resend(report, [m], depth + 1, outcome)
            if outcome.terminal:
                return outcome
        return outcome
    half = len(messages) // 2
    for part in (messages[:half], messages[half:]):
        if outcome.terminal:
            return outcome
        try:
            resp = await report(part)
        except WafBlockedError as e:
            # 子批次按自身异常类型处理：413 拆出的半批若命中 418，不得折叠回首批
            # 的 dropped 分支（否则会把被拦原文写回 data_head）。
            outcome.blocked.append((part, e))
            continue
        except ReportBatchError:
            await split_resend(report, part, depth + 1, outcome)
            continue
        if resp is None:
            outcome.terminal = True
            return outcome
        if isinstance(resp, dict) and resp.get("status") == "ok":
            outcome.delivered += len(part)
            continue
        # 网络错误：整段保留，交由调用方落补报队列
        outcome.failed.extend(part)
    return outcome


def build_dropped_placeholder(failed: list, err: ReportBatchError) -> dict:
    first = failed[0] if failed else {}
    first_data = first.get("data") if isinstance(first, dict) else first
    try:
        head = str(first_data)[:_PLACEHOLDER_DATA_HEAD]
    except Exception:
        head = ""
    return {
        "type": "log",
        "data": json.dumps({
            "dropped": True,
            "count": len(failed),
            "reason": f"http {getattr(err, 'status', '?')}",
            "first_type": str(first.get("type", "")) if isinstance(first, dict) else "",
            "data_head": head,
        }, ensure_ascii=False),
    }


# 418 占位 hint 只采信入口侧已按白名单截断的线索头（client._waf_hint_headers）。
# 响应体是 CloudWAF 回显，可能原样带回被拦内容；把它拼进对外占位即等于二次外发。
def _waf_hint(err) -> str:
    """418 命中线索摘要：仅白名单响应头，不含响应体与被拦内容。"""
    headers = getattr(err, "headers", None) or {}
    return "; ".join(f"{k}={v}" for k, v in list(headers.items())[:_WAF_HINT_HEADER_COUNT])


def _message_kinds(messages: list) -> dict:
    kinds: dict = {}
    for m in messages or []:
        if isinstance(m, dict):
            t = str(m.get("type") or "log")
            kinds[t] = kinds.get(t, 0) + 1
    return kinds


def _affected_steps(messages: list, limit: int = _WAF_STEP_LIMIT) -> list:
    """从被拦批次里提取受影响步骤，只保留不含正文的定位符。

    ``step_start`` 的 data 是执行叙事（可能命中 WAF 的原文），落对外占位等于把
    被拦内容二次外发；这里只记固定标记。``tool_use`` 只取工具标识并过滤掉非常规字符。
    """
    steps = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        t = m.get("type")
        data = m.get("data")
        if t == "step_start":
            steps.append("step")
        elif t == "tool_use":
            tool = data.get("tool") if isinstance(data, dict) else ""
            if tool:
                safe = "".join(c for c in str(tool)[:40] if c.isalnum() or c in "_.-")
                if safe:
                    steps.append(f"tool:{safe}")
        if len(steps) >= limit:
            break
    return steps


def build_waf_blocked_placeholder(failed: list, err: ReportBatchError,
                                  minimal: bool = False) -> dict:
    """418 显式环境阻断占位（Issue #6849）。

    与 413 的 ``dropped`` 占位相反：这里必须让「被拦」可见，且**不携带被拦原文**
    ——内容是命中 WAF 规则的原因，原样重发只会再次 418。``minimal=True`` 只留状态码
    与条数，用于摘要占位也被拦时的兜底。
    """
    first = failed[0] if failed else {}
    status = int(getattr(err, "status", 418) or 418)
    payload = {
        "blocked": True,
        "error_kind": "environment_blocked",
        "status": status,
        "count": len(failed),
        "reason": f"cloudwaf {status}",
    }
    if not minimal:
        first_data = first.get("data") if isinstance(first, dict) else ""
        payload.update({
            "first_type": str(first.get("type", "")) if isinstance(first, dict) else "",
            "data_len": len(first_data) if isinstance(first_data, str) else 0,
            "types": _message_kinds(failed),
            "affected_steps": _affected_steps(failed),
            "hint": _waf_hint(err),
        })
    return {"type": "log", "data": json.dumps(payload, ensure_ascii=False)}


def truncate_message(message: dict, data_limit: int = 4000) -> dict:
    try:
        m = dict(message)
        d = m.get("data")
        if d is None:
            return m
        if isinstance(d, str) and len(d) > data_limit:
            m["data"] = d[:data_limit] + "…[truncated]"
            return m
        if isinstance(d, dict):
            s = json.dumps(d, ensure_ascii=False)
            if len(s) > data_limit:
                m["data"] = {"_truncated": True, "head": s[:data_limit]}
        return m
    except Exception:
        return {"type": "log", "data": "[unserializable message]"}


async def _degrade_waf_blocked(report, task_id: str, batch: list,
                               err: WafBlockedError, enqueue=None) -> dict:
    """418 专用降级：不拆批、不静默丢弃、不入补报队列（Issue #6849）。

    拆批对内容型拦截无效，重放同一内容也必然再次 418；本路径只把「哪些消息被拦、
    影响哪一步、命中线索」送达。摘要占位若也被拦，退到最小占位；两次都没送达时把
    最小占位入补报队列（或向调用方报 ``retry``），避免把「未送达」当成「已处理」。
    """
    delivered = False
    try:
        await report([build_waf_blocked_placeholder(batch, err)])
        delivered = True
    except CredentialRevokedError:
        raise
    except Exception as e:
        log.warning(f"report waf-blocked: task={task_id} summary placeholder send failed: {e}")
        try:
            await report([build_waf_blocked_placeholder(batch, err, minimal=True)])
            delivered = True
        except CredentialRevokedError:
            raise
        except Exception as _e:
            log.warning(f"report waf-blocked: task={task_id} minimal placeholder send failed: {_e}")
    placeholder = build_waf_blocked_placeholder(batch, err, minimal=True)
    queued = 0
    retry = False
    if not delivered:
        if enqueue:
            try:
                # enqueue 落盘失败只返回 False（不抛），必须据此判定是否真入队；
                # 未入队即事实未落地，向调用方报 retry 保留下轮重投。
                if enqueue({
                    "kind": "messages",
                    "task_id": build_msg_entry_id(task_id, time.time(), 0),
                    "task": task_id,
                    "message": placeholder,
                }):
                    queued = 1
                else:
                    retry = True
            except Exception as e:
                log.warning(f"report waf-blocked: task={task_id} placeholder enqueue failed: {e}")
                retry = True
        else:
            retry = True
    try:
        record_waf_blocked(getattr(err, "status", 418), "messages",
                           count=len(batch), task_id=task_id, hint=_waf_hint(err))
    except Exception as e:  # pragma: no cover - 指标不得影响上报主流程
        log.warning(f"report waf-blocked: task={task_id} metric record failed: {e}")
    log.warning(f"report waf-blocked: task={task_id} count={len(batch)} "
                f"status={getattr(err, 'status', 418)} "
                f"placeholder={'delivered' if delivered else 'queued' if queued else 'failed'} "
                f"types={json.dumps(_message_kinds(batch), ensure_ascii=False)}")
    return {"delivered": 0, "dropped": 0, "blocked": len(batch), "queued": queued,
            "terminal": False, "retry": retry, "error_kind": "environment_blocked",
            "placeholder": placeholder if retry else None}


async def degrade_failed_batch(report, task_id: str, batch: list, err: ReportBatchError,
                               enqueue=None) -> dict:
    if isinstance(err, WafBlockedError):
        return await _degrade_waf_blocked(report, task_id, batch, err, enqueue)
    outcome = await split_resend(report, batch)
    blocked = 0
    queued = 0
    retry = False
    retry_placeholder = None
    for part, werr in outcome.blocked:
        res = await _degrade_waf_blocked(report, task_id, part, werr, enqueue)
        blocked += res.get("blocked", 0)
        queued += res.get("queued", 0)
        if res.get("retry"):
            retry = True
            retry_placeholder = retry_placeholder or res.get("placeholder")
    if outcome.failed:
        placeholder = build_dropped_placeholder(outcome.failed, err)
        try:
            await report([placeholder])
            log.warning(
                f"report degrade: task={task_id} dropped={len(outcome.failed)} "
                f"reason=http {getattr(err, 'status', '?')} placeholder=delivered")
        except Exception as e:
            log.warning(f"report degrade: task={task_id} placeholder send failed: {e}")
        if enqueue:
            _ts = time.time()
            for i, m in enumerate(outcome.failed):
                try:
                    enqueue({
                        "kind": "messages",
                        "task_id": build_msg_entry_id(task_id, _ts, i),
                        "task": task_id,
                        "message": truncate_message(m),
                    })
                    queued += 1
                except Exception as e:
                    log.warning(f"report degrade: task={task_id} enqueue failed: {e}")
    if outcome.delivered or outcome.failed or outcome.blocked or outcome.terminal:
        log.info(f"report degrade: task={task_id} delivered={outcome.delivered} "
                 f"dropped={len(outcome.failed)} blocked={blocked} "
                 f"queued={queued} terminal={outcome.terminal}")
    result = {"delivered": outcome.delivered, "dropped": len(outcome.failed),
              "blocked": blocked, "queued": queued, "terminal": outcome.terminal,
              "retry": retry, "placeholder": retry_placeholder if retry else None}
    if blocked and not outcome.failed:
        result["error_kind"] = "environment_blocked"
    return result
