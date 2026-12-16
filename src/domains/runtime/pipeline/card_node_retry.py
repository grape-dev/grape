"""PR 订阅卡片节点重派的有界重试策略。

卡片节点派发失败后由 pipeline 自动重派。本模块在派发前给出结论：**放行** / **退避未到**
（本次不派发，到点再派）/ **熔断**（连败达上限，停止自动重派直到人工恢复）。三个结论由
:func:`evaluate` 返回，派发、收口与到点重派留在调用方（事件管道持有域连接与派发入口）。

计数来源是事件表的终态行（单卡片 + 单节点维度），不新增表也不新增计数列：最近一条节点
终态不是失败即视为复位，因此**成功执行天然清零**，不需要额外写状态。回执行与本模块自己
写下的拦截行也落在同一维度，必须先排除（:func:`node_rows_filter`）——它们占用扫描窗口
会把真实失败行挤出去，连败归零后熔断随即失效。计数与退避的算术只有
``failure_accounting`` 一份实现。

本模块只做纯计算与文案，DB 读取留在调用方。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from src.domains.runtime.engine.failure_accounting import (
    DEFAULT_BACKOFF_BASE_SECONDS,
    DEFAULT_BACKOFF_CAP_SECONDS,
    compute_backoff_seconds,
    next_consecutive,
)

#: 默认上限：同一卡片同一节点连续同因失败达该次数即熔断。
DEFAULT_RETRY_LIMIT = 3

#: 事件终态里算作「失败」的状态（timeout 也是没跑成的失败终态）。
FAILURE_STATUSES = ("failed", "timeout")

#: 同维度里不是「节点执行」的事件（失败回执、审计、告警摘录等）。它们带着
#: ``completed`` 终态写进同一 (卡片, 节点) 维度，若参与连败链会把链误判成「已复位」，
#: 让熔断永不触发。
NON_NODE_EVENT_TYPES = ("runtime_blocked", "admin_action", "receipt", "system_note")

#: 本策略自己拦下派发时写入的 error_code。计数时必须显式跳过这些行，否则
#: 「被拦下的派发」会被当成又一次失败，逼着计数自增把卡片永久锁死（自回吐陷阱）。
GATE_ERROR_CODE_BACKOFF = "CARD_RETRY_BACKOFF"
GATE_ERROR_CODE_CIRCUIT = "CARD_RETRY_CIRCUIT"
GATE_ERROR_CODES = (GATE_ERROR_CODE_BACKOFF, GATE_ERROR_CODE_CIRCUIT)


def _env_int(name: str, default: int) -> int:
    try:
        raw = os.environ.get(name, "")
        if str(raw).strip() == "":
            return default
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def retry_limit() -> int:
    """熔断阈值（``GRAPE_CARD_NODE_RETRY_LIMIT``，默认 3）。

    ``<= 0`` 表示关闭本策略（运维应急开关），派发不受退避与熔断约束。
    """
    return _env_int("GRAPE_CARD_NODE_RETRY_LIMIT", DEFAULT_RETRY_LIMIT)


def backoff_base_seconds() -> int:
    return _env_int("GRAPE_CARD_NODE_BACKOFF_BASE_SECONDS", DEFAULT_BACKOFF_BASE_SECONDS)


def backoff_cap_seconds() -> int:
    return _env_int("GRAPE_CARD_NODE_BACKOFF_CAP_SECONDS", DEFAULT_BACKOFF_CAP_SECONDS)


def scan_window(limit: int) -> int:
    """连败现算的扫描行数上限：由熔断阈值推出，不设独立常量。

    非节点行与拦截行已由 :func:`node_rows_filter` 排除，窗口内只剩真实节点终态：
    走完一条连败链并看到让它断掉的那一行，所需行数不超过 ``limit + 1``。
    """
    return max(int(limit or 0) + 1, 2)


def node_rows_filter() -> tuple:
    """SQL 片段 + 参数：只保留真实节点执行行。

    失败回执/审计行（``completed`` 终态）与本策略自己写下的拦截行（``CARD_RETRY_*``）
    和真实节点行同 (卡片, 节点) 维度，却不属于执行链。它们若进入扫描窗口，持续拦截
    会把真实失败行挤出窗口、连败归零 → 熔断放行并再次派发。
    """
    types = NON_NODE_EVENT_TYPES
    clauses = [f"event_type NOT IN ({','.join('?' for _ in types)})"]
    params: list = list(types)
    for code in GATE_ERROR_CODES:
        clauses.append("IFNULL(failure_info,'') NOT LIKE ?")
        params.append(f"%{code}%")
    return " AND ".join(clauses), tuple(params)


def error_code_of(failure_info) -> str:
    """从事件 ``failure_info`` 取失败类别（dict 或 JSON 文本；缺失返回空串）。

    空串与其它空串同因——没有分类信息时不做「异因即断链」的区分，宁可多算连败。
    """
    data = failure_info
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data or "{}")
        except (TypeError, ValueError):
            return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("error_code") or data.get("code") or "").strip()


def account_from_rows(rows) -> dict:
    """把同卡片同节点的终态行折成连续失败账。

    ``rows``：含 ``seq`` / ``status`` / ``failure_info`` / ``completed_at`` 的**节点**终态
    行（调用方按 :func:`node_rows_filter` 取行），顺序随意（内部按 seq 倒序）。返回::

        {"consecutive": int, "last_error_code": str,
         "last_failed_seq": int, "last_failed_at": str}

    规则：从最近一条终态往回走——非失败终态即停（成功复位）；失败行按失败类别连加，
    遇到不同类别即停（换了原因的失败不算同一条连败链）。计数归一用
    ``failure_accounting.next_consecutive``，与 autopilot 执行记账同一把尺。
    """
    ordered = sorted(
        (r for r in (rows or []) if isinstance(r, dict)),
        key=lambda r: int(r.get("seq") or 0), reverse=True)
    consecutive = 0
    last_code = ""
    last_seq = 0
    last_at = ""
    for row in ordered:
        status = str(row.get("status") or "").strip()
        if status not in FAILURE_STATUSES:
            break                      # 最近一条终态不是失败 → 连败链已复位
        code = error_code_of(row.get("failure_info"))
        if consecutive and code != last_code:
            break                      # 换了原因的失败不算同一条连败链
        consecutive = next_consecutive(last_code, consecutive, code)
        if consecutive == 1:
            last_code = code
            last_seq = int(row.get("seq") or 0)
            last_at = str(row.get("completed_at") or "")
    return {"consecutive": consecutive, "last_error_code": last_code,
            "last_failed_seq": last_seq, "last_failed_at": last_at}


def _parse_ts(raw) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    dt = None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def evaluate(account: dict, now: datetime | None = None, *,
             limit: int | None = None, base_seconds: int | None = None,
             cap_seconds: int | None = None) -> dict:
    """派发判定结论：放行 / 退避未到 / 熔断。

    返回::

        {"allow": bool, "circuit": bool, "reason": "ok|backoff|circuit|disabled",
         "consecutive": int, "limit": int, "backoff_seconds": int,
         "retry_after_seconds": int, "backoff_until": str, "last_error_code": str}

    - 计数为 0：放行（首派不受任何延迟影响）；
    - 未达上限且已过退避窗口：放行；
    - 未达上限但退避窗口未过：不放行，``reason=backoff``，带剩余秒数（调用方据此
      安排到点重派）；
    - 达上限：熔断，``reason=circuit``。
    """
    _limit = retry_limit() if limit is None else int(limit)
    _base = backoff_base_seconds() if base_seconds is None else int(base_seconds)
    _cap = backoff_cap_seconds() if cap_seconds is None else int(cap_seconds)
    consecutive = int((account or {}).get("consecutive") or 0)
    out = {"allow": True, "circuit": False, "reason": "ok",
           "consecutive": consecutive, "limit": _limit,
           "backoff_seconds": 0, "retry_after_seconds": 0, "backoff_until": "",
           "last_error_code": str((account or {}).get("last_error_code") or "")}
    if _limit <= 0:
        out["reason"] = "disabled"
        return out
    if consecutive <= 0:
        return out
    if consecutive >= _limit:
        out.update({"allow": False, "circuit": True, "reason": "circuit"})
        return out
    delay = compute_backoff_seconds(consecutive, _base, _cap)
    _now = now if now is not None else datetime.now(timezone.utc)
    if _now.tzinfo is None:
        _now = _now.replace(tzinfo=timezone.utc)
    _since = _parse_ts((account or {}).get("last_failed_at"))
    out["backoff_seconds"] = delay
    if _since is None:
        # 时间不可解析 → 不拿不可信的窗口拦派发（计数与熔断仍然生效）。
        return out
    until = _since + timedelta(seconds=delay)
    out["backoff_until"] = until.isoformat()
    remaining = int((until - _now).total_seconds())
    if remaining > 0:
        out.update({"allow": False, "reason": "backoff",
                    "retry_after_seconds": remaining})
    return out


def rejection_text(card_id: str, agent_type: str, decision: dict) -> str:
    """拦截回执文案（事件侧可见，供值班按卡片定位熔断/退避原因与次数）。"""
    _card = str(card_id or "—")
    _node = str(agent_type or "—")
    count = int((decision or {}).get("consecutive") or 0)
    limit = int((decision or {}).get("limit") or 0)
    if (decision or {}).get("circuit"):
        return (f"卡片节点重派熔断：卡片 {_card} 节点 {_node} 连续同因失败 {count} 次"
                f"（上限 {limit}），已停止自动重派，需人工确认后恢复。"
                f"最近失败类别：{(decision or {}).get('last_error_code') or '未分类'}")
    remaining = int((decision or {}).get("retry_after_seconds") or 0)
    until = str((decision or {}).get("backoff_until") or "")
    return (f"卡片节点重派退避中：卡片 {_card} 节点 {_node} 连续同因失败 {count} 次"
            f"（上限 {limit}），本次未派发，退避剩余 {remaining}s"
            f"（可派发时间 {until or '—'}）。")