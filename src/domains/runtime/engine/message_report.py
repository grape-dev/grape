import json
import time

from src.kernel.config import log
from src.domains.runtime.engine.client import ReportBatchError

# 拆批深度上限：50 → 25 → 12 → … → 1 约 6 层；超限直接逐条，防止病态递归
MAX_SPLIT_DEPTH = 6

# 占位消息 data 截断长度：占位必须小到能通过触发 413 的 body 限制
_PLACEHOLDER_DATA_HEAD = 200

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
        self.terminal = False


async def split_resend(report, messages, depth: int = 0, outcome: SplitOutcome = None) -> SplitOutcome:
    if outcome is None:
        outcome = SplitOutcome()
    if not messages or outcome.terminal:
        return outcome
    if len(messages) == 1:
        try:
            resp = await report(messages)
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


async def degrade_failed_batch(report, task_id: str, batch: list, err: ReportBatchError,
                               enqueue=None) -> dict:
    outcome = await split_resend(report, batch)
    queued = 0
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
    if outcome.delivered or outcome.failed or outcome.terminal:
        log.info(f"report degrade: task={task_id} delivered={outcome.delivered} "
                 f"dropped={len(outcome.failed)} queued={queued} terminal={outcome.terminal}")
    return {"delivered": outcome.delivered, "dropped": len(outcome.failed),
            "queued": queued, "terminal": outcome.terminal}
