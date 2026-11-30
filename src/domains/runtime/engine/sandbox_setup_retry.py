"""云沙箱建箱阶段失败 reason 归类 + 容量类退避重试（Issue #4449）。

背景：云沙箱 provider（现网占位 <provider redacted>）建箱阶段 CubeMaster 返回 `130597 / no more resource`（平台瞬时容量不足）时，
`cloud_worker._cloud_execute_task` 直接把 `_error` 交给 `_wrap` 上报 failed，任务从 claim 到
failed 只用了 ~1s，流水线断点、需人工重派（<task_id redacted>）。仓库里已有分类→退避→回队的能力
（#403 `transient_retry`、#3928 failover），但都没有接入建箱阶段；engine-probe 批内的 130597
退避（3/8/15）也只作用于模板探测。

本模块只做两件事：
1. **分类**（纯函数）：建箱异常 → reason（`no_more_resource` / `quota_exceeded` 可重试；
   `user_config` / `other` 不可重试）。白名单式匹配，未命中一律不可重试（保守面）。
2. **重试调度**（终态钩子）：在 `service.fail_task` 的判死路径之前，把可重试原因按
   5s/15s/45s（≤3 次，env `SANDBOX_SETUP_RETRY_BACKOFFS` 可调）退避回队；耗尽则写
   `retry_exhausted` 结论 + 告警日志。

为什么不复用 `client.requeue`：`service.requeue_task` 有 #1071 活跃度守卫
（`task_recently_active`，默认 600s）——建箱失败前 worker 刚写过 task_messages（claim /
sandbox_prepare 日志），客户端 requeue 会被拒收（`recycled=False`），任务反而悬在 running。
故重试调度落在 server 侧（与 #403 同位置、同 Timer 模式），可原子回队且不占 worker 并发。

指标落地：每次建箱尝试写一条累计条目 `SANDBOX_SETUP_STATS`（failed_count / retry_count /
exhausted_count，reason/provider/first_seen_at/last_seen_at），供
`runtime.public.alerts_sandbox_setup_metrics()` 按 reason/provider 聚合；
单条累计避免 `agent_tasks.errors` 5 槽截断丢历史尝试。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log

# ── reason 口径 ──────────────────────────────────────────────

REASON_NO_MORE_RESOURCE = "no_more_resource"
REASON_QUOTA_EXCEEDED = "quota_exceeded"
REASON_USER_CONFIG = "user_config"
REASON_OTHER = "other"

#: 可重试 reason（平台容量/配额类：瞬时，等待资源回收即可）
RETRYABLE_REASONS = (REASON_NO_MORE_RESOURCE, REASON_QUOTA_EXCEEDED)

# ── errors 结构化条目 error_code（指标载体）────────────────────

STATS_CODE = "SANDBOX_SETUP_STATS"
EXHAUSTED_CODE = "SANDBOX_SETUP_RETRY_EXHAUSTED"

#: 日志固定签名（Loki/值班可 `|= "[SANDBOX_SETUP_METRIC]"` / `"[SANDBOX_SETUP_ALERT]"` 检索）
METRIC_LOG_TAG = "[SANDBOX_SETUP_METRIC]"
ALERT_LOG_TAG = "[SANDBOX_SETUP_ALERT]"

#: worker 侧失败文案里的机器可读 reason 标记（server 侧 parse_setup_reason 消费）
_REASON_TAG_RE = re.compile(r"\[reason=([a-z_]+)\]")
_RETRY_EXHAUSTED_TAG = "[retry_exhausted]"

#: 默认退避梯度（秒）。engine-probe 批内 3/8/15 是另一条链路，不共用、不叠加。
DEFAULT_BACKOFFS = (5, 15, 45)

# ── 分类 ─────────────────────────────────────────────────────

#: user_config（不可重试）：模板不存在 / 凭据缺失或失效 / 鉴权失败。
#: 放在容量判断之前——这些文案里也可能出现 capacity/quota 之外的干扰词，
#: 但绝不能因为文本里带 "resource" 就被误判成可重试。
_USER_CONFIG_RE = re.compile(
    r"template[\s\S]{0,40}(not\s*found|does\s*not\s*exist|不存在|missing)"
    r"|no\s*such\s*template"
    r"|(credential|api[\s_-]?key|api_secret|token)[\s\S]{0,40}"
    r"(not\s*found|missing|invalid|expired|不存在|失效)"
    r"|(invalid|missing|expired|revoked)[\s\S]{0,20}(credential|api[\s_-]?key|token)"
    r"|\b401\b|\b403\b|unauthorized|forbidden",
    re.I,
)

#: no_more_resource：CubeMaster 130597 是实证过的容量码；同义文案一并归类。
_NO_MORE_RESOURCE_RE = re.compile(
    r"\b130597\b|no\s*more\s*resource|resource[\s\S]{0,20}(exhausted|insufficient|unavailable)"
    r"|out\s*of\s*resource",
    re.I,
)

#: quota_exceeded：平台配额类（与 provider 级 max_sandboxes 流控解耦）。
_QUOTA_RE = re.compile(
    r"quota[\s\S]{0,30}(exceeded|exhausted|insufficient|limit|full)"
    r"|(exceeded|exhausted|insufficient)[\s\S]{0,20}quota",
    re.I,
)


def classify_setup_error(error: Any) -> Dict[str, Any]:
    """建箱异常 → `{reason, retryable, matched}`（纯函数，不做 IO）。

    `matched` 仅用于日志/排障（命中的判据摘要），不参与判定。
    """
    _txt = str(error or "")
    if _txt and _USER_CONFIG_RE.search(_txt):
        return {"reason": REASON_USER_CONFIG, "retryable": False, "matched": "user_config"}
    if _txt and _NO_MORE_RESOURCE_RE.search(_txt):
        return {"reason": REASON_NO_MORE_RESOURCE, "retryable": True, "matched": "no_more_resource"}
    if _txt and _QUOTA_RE.search(_txt):
        return {"reason": REASON_QUOTA_EXCEEDED, "retryable": True, "matched": "quota_exceeded"}
    return {"reason": REASON_OTHER, "retryable": False, "matched": "other"}


def format_setup_error(error: Any, reason: str, *, retry_exhausted: bool = False) -> str:
    """建箱失败文案：保留既有 `sandbox setup failed: ...` 前缀（兼容既有日志检索/用例），
    追加机器可读 `[reason=...]`（耗尽时再加 `[retry_exhausted]`）。"""
    text = f"sandbox setup failed: {error}"
    if reason:
        text += f" [reason={reason}]"
    if retry_exhausted:
        text += f" {_RETRY_EXHAUSTED_TAG}"
    return text


def parse_setup_reason(text: Any) -> str:
    """从失败文案取 reason；非建箱失败返回空串（调用方据此不进入本机制）。"""
    _txt = str(text or "")
    if "sandbox setup failed" not in _txt.lower():
        return ""
    m = _REASON_TAG_RE.search(_txt)
    return m.group(1) if m else ""


def is_retry_exhausted_error(text: Any) -> bool:
    return _RETRY_EXHAUSTED_TAG in str(text or "")


# ── 配置 ─────────────────────────────────────────────────────

def retry_backoffs() -> List[int]:
    """退避梯度（秒）：env `SANDBOX_SETUP_RETRY_BACKOFFS="5,15,45"`，空/非法回落默认。"""
    raw = (os.environ.get("SANDBOX_SETUP_RETRY_BACKOFFS", "") or "").strip()
    if not raw:
        return list(DEFAULT_BACKOFFS)
    out: List[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(float(part))
        except Exception:
            continue
        if v >= 0:
            out.append(v)
    return out or list(DEFAULT_BACKOFFS)


def max_retries() -> int:
    return len(retry_backoffs())


def backoff_for(attempt: int) -> int:
    """第 `attempt` 次重试（1-based）的退避秒数；超出梯度取最后一档。"""
    ladder = retry_backoffs()
    idx = min(max(1, int(attempt)), len(ladder)) - 1
    return ladder[idx]


# ── 容量预检（worker 侧流控，纯函数）─────────────────────────

#: 预检 max_sandboxes 脏值/缺失兜底（不能当「恒满」，否则每次预检都回队 → 无限排队）。
#: 临时默认（env 可覆盖，登记于 docs/issue-4449/spec.md §5）
#: <undecided: 需 provider 配额分布测量定兜底值>
def _env_int(name: str, default: int, lo: int = 1) -> int:
    """env 整数解析：缺失/脏值回落 default（B2 临时默认口径的安全形态）。"""
    try:
        return max(lo, int(os.environ.get(name, str(default))))
    except Exception:  # noqa: BLE001
        return default


PRECHECK_DEFAULT_MAX = _env_int("SANDBOX_PRECHECK_DEFAULT_MAX", 10)


def precheck_effective_max(max_sandboxes: Any) -> int:
    """预检用 max：≤0 / 非数字按 `PRECHECK_DEFAULT_MAX` 兜底。"""
    try:
        _max = int(max_sandboxes or 0)
    except Exception:
        _max = 0
    return _max if _max > 0 else PRECHECK_DEFAULT_MAX


def precheck_should_queue(active: Any, max_sandboxes: Any) -> bool:
    """容量预检超限判定：`active >= max`（脏 active 按 0 计）。

    抽成纯函数是为了可行为级断言（旧实现只嵌在 `cloud_worker._cloud_execute_task`
    里，只能 `inspect.getsource` 字符串守卫）：预检超限 = 排队，不是任务失败。
    """
    try:
        _active = int(active or 0)
    except Exception:
        _active = 0
    return _active >= precheck_effective_max(max_sandboxes)


def build_metric_line(metric: str, reason: str, provider: str, **extra: Any) -> str:
    """Prometheus 风格指标行（日志载体；reason/provider 维度）。

    例：`[SANDBOX_SETUP_METRIC] sandbox_setup_failed{reason=no_more_resource,provider=<provider redacted>,attempt=1} task=t_xxx`
    """
    labels = {"reason": reason or REASON_OTHER, "provider": provider or ""}
    labels.update({k: v for k, v in extra.items() if k != "task_id"})
    body = ",".join(f"{k}={v}" for k, v in labels.items())
    line = f"{METRIC_LOG_TAG} {metric}{{{body}}}"
    if extra.get("task_id"):
        line += f" task={extra['task_id']}"
    return line


# ── errors 结构化累计条目 ─────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_task_errors(raw: Any) -> List[Any]:
    """agent_tasks.errors → list（坏 JSON 回退单元素；空回退空列表）。"""
    if not raw:
        return []
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return [str(raw)]
    return v if isinstance(v, list) else [str(v)]


def find_stats_entry(errors: Any) -> Optional[Dict[str, Any]]:
    for entry in parse_task_errors(errors):
        if isinstance(entry, dict) and entry.get("error_code") == STATS_CODE:
            return entry
    return None


def get_setup_stats(task_id: str) -> Dict[str, Any]:
    """读当前累计统计条目（无则空 dict）。DB 故障返回空 dict，不抛。"""
    if not task_id:
        return {}
    from src.kernel.session_manager import db, db_lock

    try:
        with db_lock:
            row = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception:
        return {}
    return dict(find_stats_entry(row[0] if row else None) or {})


def retries_used(task: Optional[dict]) -> int:
    """worker 侧读已调度重试次数（claim 下发的 task dict 带 errors 列）。"""
    entry = find_stats_entry((task or {}).get("errors"))
    try:
        return int((entry or {}).get("retry_count") or 0)
    except Exception:
        return 0


def record_setup_failure(task_id: str, *, reason: str, provider: str, error: str = "",
                         retryable: bool = True, retry_scheduled: bool = False,
                         exhausted: bool = False) -> Dict[str, int]:
    """累计写一条 `SANDBOX_SETUP_STATS`（就地更新，单条不增槽位）。

    返回当前累计 `{failed_count, retry_count, exhausted_count}`；DB 故障返回零值且不抛
    （指标记录不得阻断失败/重试主路径）。
    """
    out = {"failed_count": 0, "retry_count": 0, "exhausted_count": 0}
    if not task_id:
        return out
    # Prometheus 侧计数（Issue #4449）：与应用内 SANDBOX_SETUP_STATS 条目同步，
    # DB 写失败也不丢指标（先计后写）。no-op 安全：未安装指标时静默跳过。
    from src.kernel import sandbox_status_metrics as _metrics
    try:
        _metrics.record_setup_failure(reason=reason, provider=provider, exhausted=exhausted)
    except Exception:  # noqa: BLE001 - 指标不得影响主路径
        pass
    from src.kernel.session_manager import db, db_lock

    now = _now_iso()
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            entries = parse_task_errors(row[0] if row else None)
            prior = None
            kept: List[Any] = []
            for entry in entries:
                if isinstance(entry, dict) and entry.get("error_code") == STATS_CODE:
                    prior = entry          # 只保留最后一条，历史重复丢弃
                else:
                    kept.append(entry)
            prior = prior or {}
            out = {
                "failed_count": int(prior.get("failed_count") or 0) + 1,
                "retry_count": int(prior.get("retry_count") or 0) + (1 if retry_scheduled else 0),
                "exhausted_count": int(prior.get("exhausted_count") or 0) + (1 if exhausted else 0),
            }
            kept.append({
                "error_code": STATS_CODE,
                "reason": reason or REASON_OTHER,
                "provider": provider or "",
                "retryable": bool(retryable),
                "failed_count": out["failed_count"],
                "retry_count": out["retry_count"],
                "exhausted_count": out["exhausted_count"],
                "first_seen_at": prior.get("first_seen_at") or now,
                "last_seen_at": now,
                "last_error": str(error or "")[:300],
            })
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(kept[-5:], ensure_ascii=False), task_id))
            db.commit()
    except Exception as e:
        log.warning(f"sandbox_setup_retry: record failure stats failed for {task_id}: {e}")
        return {"failed_count": 0, "retry_count": 0, "exhausted_count": 0}
    return out


def _append_exhausted_entry(task_id: str, *, reason: str, provider: str, attempts: int,
                            error: str = "") -> None:
    from src.kernel.session_manager import db, db_lock

    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            entries = [e for e in parse_task_errors(row[0] if row else None)
                       if not (isinstance(e, dict) and e.get("error_code") == EXHAUSTED_CODE)]
            entries.append({
                "error_code": EXHAUSTED_CODE,
                "reason": reason,
                "provider": provider or "",
                "attempts": int(attempts),
                "max": max_retries(),
                "reason_text": str(error or "")[:300],
                "ts": _now_iso(),
            })
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(entries[-5:], ensure_ascii=False), task_id))
            db.commit()
    except Exception as e:
        log.warning(f"sandbox_setup_retry: append exhausted entry failed for {task_id}: {e}")


def exhausted_summary(task_id: str) -> str:
    """耗尽终态的对外结论（`retry_exhausted`），无条目返回空串。"""
    from src.kernel.session_manager import db, db_lock

    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception:
        return ""
    for entry in parse_task_errors(row[0] if row else None):
        if isinstance(entry, dict) and entry.get("error_code") == EXHAUSTED_CODE:
            return (f"❌ 云沙箱建箱失败（reason={entry.get('reason') or REASON_OTHER}），"
                    f"已自动重试 {entry.get('attempts')}/{entry.get('max')} 次后仍失败"
                    f"（retry_exhausted）；provider={entry.get('provider') or '-'}；"
                    f"原始错误: {str(entry.get('reason_text') or '')[:200]}")
    return ""


# ── 退避回队（server 侧，Timer 线程）──────────────────────────

def _reserve_retry(task_id: str, *, reason: str, provider: str, error: str = "") -> Dict[str, Any]:
    """在 `db_lock` 内一次完成「读累计 → 预算判定 → 占位计数」，返回调度决策。

    为什么必须原子（Issue #4449 审查 Required-1）：旧实现是「读 stats → 计数 →
    排 Timer」三段分离，同一轮建箱失败被重复上报时（legacy `/fail` retries=4、
    补报队列重放），两次上报读到同一个 `retry_count`、各计一次、各排一个 Timer；
    多余 Timer 到点会把**已重新 claim 的下一轮尝试**再打回 queued（误杀 + 白耗预算）。

    返回 `{action, attempt, delay, gen}`：
    - `scheduled`：本轮新排退避 Timer（attempt/delay/gen 有效，gen=本轮 started_at 代次）；
    - `duplicate`：同代次的重试已在途（占位未过期），只累计 failed_count，不再排 Timer；
    - `exhausted`：预算耗尽（调用方写 retry_exhausted 记录 + 告警）；
    - `skip`：任务已不在 running/dispatched（终态幂等），不干预。
    """
    from src.kernel.session_manager import db, db_lock

    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT errors, status, started_at FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
            if not row:
                return {"action": "skip", "attempt": 0, "delay": 0, "gen": None}
            errors_raw, status, started_at = row[0], row[1], row[2]
            if (status or "") not in ("running", "dispatched"):
                return {"action": "skip", "attempt": 0, "delay": 0, "gen": None}
            entries = parse_task_errors(errors_raw)
            prior = find_stats_entry(entries) or {}
            gen = started_at                      # 代次 = 本轮 claim 时间（= worker run_token）
            retry_count = int(prior.get("retry_count") or 0)
            failed_count = int(prior.get("failed_count") or 0) + 1
            exhausted_count = int(prior.get("exhausted_count") or 0)
            # 在途幂等：占位存在 ∧ 同一代次 ∧ 窗口未过期 → 视为同一轮失败的重复上报。
            pending_until = str(prior.get("retry_pending_until") or "")
            inflight = (bool(prior.get("retry_pending"))
                        and prior.get("retry_gen") == gen
                        and pending_until > now)
            entry = {
                "error_code": STATS_CODE,
                "reason": reason or REASON_OTHER,
                "provider": provider or "",
                "retryable": True,
                "failed_count": failed_count,
                "retry_count": retry_count,
                "exhausted_count": exhausted_count,
                "first_seen_at": prior.get("first_seen_at") or now,
                "last_seen_at": now,
                "last_error": str(error or "")[:300],
            }
            if retry_count >= max_retries():
                entry["exhausted_count"] = exhausted_count + 1
                entry["retry_pending"] = False
                entry["retry_pending_until"] = ""
                action, attempt, delay = "exhausted", retry_count, 0
            elif inflight:
                # 占位原样保留：同一轮重试已在途，窗口不因重复上报而延长（否则连续重放
                # 会把回队时刻一路推后，任务永远不执行）。
                entry["retry_pending"] = True
                entry["retry_gen"] = prior.get("retry_gen")
                entry["retry_pending_until"] = pending_until
                action, attempt, delay = "duplicate", retry_count, 0
            else:
                attempt = retry_count + 1
                delay = backoff_for(attempt)
                entry.update({
                    "retry_count": attempt,
                    "retry_pending": True,
                    "retry_gen": gen,
                    "retry_pending_until": (now_dt + timedelta(seconds=delay)).isoformat(),
                })
                action = "scheduled"
            kept = [e for e in entries
                    if not (isinstance(e, dict) and e.get("error_code") == STATS_CODE)]
            kept.append(entry)
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(kept[-5:], ensure_ascii=False), task_id))
            db.commit()
            return {"action": action, "attempt": attempt, "delay": delay, "gen": gen}
    except Exception as e:
        # DB 故障不得把容量类失败推回判死路径：退化为「排一次重试」（无代次校验），
        # 与旧行为上限一致（旧实现 get_setup_stats 失败 → attempts_done=0 → 排第一次）。
        log.warning(f"sandbox_setup_retry: reserve retry failed for {task_id}: {e}")
        return {"action": "scheduled", "attempt": 1, "delay": backoff_for(1), "gen": None}


def _clear_retry_pending(c, task_id: str, gen: Optional[str]) -> None:
    """清占位标记（同一事务内调用）。只清属于 `gen` 代次的占位——否则会把下一轮
    尝试刚排的 Timer 占位一起清掉，导致同一个失败被再排一次。"""
    try:
        row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        entries = parse_task_errors(row[0] if row else None)
        changed = False
        for e in entries:
            if not (isinstance(e, dict) and e.get("error_code") == STATS_CODE):
                continue
            if gen is not None and e.get("retry_gen") != gen:
                continue
            if e.get("retry_pending") or e.get("retry_pending_until"):
                e["retry_pending"] = False
                e["retry_pending_until"] = ""
                changed = True
        if changed:
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(entries[-5:], ensure_ascii=False), task_id))
    except Exception as e:
        log.warning(f"sandbox_setup_retry: clear retry pending failed for {task_id}: {e}")


def _requeue_for_retry(task_id: str, reason: str, attempt: int,
                       gen: Optional[str] = None) -> None:
    """把任务原子回队（status=queued），并释放槽位、事件回 pending。

    与 #403 `_do_requeue` 的差异：**不动 attempts**（那是 #403 的重试预算），
    累计次数在 `SANDBOX_SETUP_STATS.retry_count` 里。

    `gen`（= 排 Timer 时那一轮 `started_at`）是代次乐观条件：Timer 到点时若任务
    已被重新 claim（`started_at` 已变）或已终态，UPDATE 不命中 → 不回队，
    避免旧 Timer 误杀正在执行的下一轮尝试。
    """
    from src.domains.runtime.engine.service import release_busy_slot
    from src.kernel.session_manager import db, db_lock

    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT runtime_id, event_seq, pool_tag, pool_agent_type, agent_type "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                log.warning(f"sandbox_setup_retry: task {task_id} vanished, skip requeue")
                return
            runtime_id, event_seq, pool_tag, pool_agent_type, agent_type = row
            _tag = pool_tag or (agent_type or "")
            _pool_agent_type = pool_agent_type or (agent_type or "")
            _where = "id=? AND status IN ('running','dispatched')"
            _params: List[Any] = [_tag, _pool_agent_type, _now_iso(), task_id]
            if gen is not None:
                # 代次乐观条件：与 update_task_status(expect_started_at=...) 同款。
                _where += " AND started_at=?"
                _params.append(gen)
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, "
                "stream_ended=0, self_reported=0, exit_code=NULL, result_text='', "
                "pool_tag=?, pool_agent_type=?, created_at=? "
                f"WHERE {_where}",
                tuple(_params))
            ret = c.rowcount > 0
            _clear_retry_pending(c, task_id, gen)
            if ret:
                if runtime_id:
                    try:
                        release_busy_slot(runtime_id, cursor=c)
                    except Exception as e:
                        log.warning(f"sandbox_setup_retry: release_busy_slot {runtime_id} failed: {e}")
                if event_seq:
                    try:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            (f"云沙箱建箱容量不足（{reason}），正在自动重试"
                             f"（第 {attempt}/{max_retries()} 次）", event_seq))
                    except Exception as e:
                        log.warning(f"sandbox_setup_retry: sync event pending failed {task_id}: {e}")
            db.commit()
        if ret:
            log.info(f"sandbox_setup_retry: task {task_id} requeued for retry "
                     f"(attempt {attempt}/{max_retries()}, reason={reason})")
        else:
            log.warning(f"sandbox_setup_retry: requeue skipped for task {task_id} "
                        f"(no longer running at backoff fire time)")
    except Exception as e:
        log.warning(f"sandbox_setup_retry: requeue failed for task {task_id}: {e}", exc_info=True)


def _notify_retry(task_id: str, attempt: int, reason: str, delay: int) -> None:
    """task:retry 事件透出（前端 ↻ 橙色图标，与 #403 同通道）。"""
    try:
        from src.domains.runtime.engine.service import report_messages
        report_messages(task_id, [{
            "type": "task:retry",
            "data": f"云沙箱建箱容量不足（{reason}），{delay}s 后自动重试"
                    f"（第 {attempt}/{max_retries()} 次）；provider 资源不足非任务错误",
        }])
    except Exception as e:
        log.warning(f"sandbox_setup_retry: notify retry failed for {task_id}: {e}")


def handle_task_failure(task_id: str, task: Optional[dict], error: Any,
                        exit_code: int = -1) -> Optional[str]:
    """`service.fail_task` 判死钩子入口。

    返回值语义：
    - `"scheduled"`：可重试且预算未耗尽，已安排退避回队 → 调用方跳过终态写入；
    - `"exhausted"`：可重试但预算耗尽（已写 retry_exhausted 记录 + 告警）→ 调用方继续判死；
    - `"classified"`：不可重试（user_config/other），仅记指标 → 继续判死；
    - `None`：不是建箱失败，不干预。
    """
    reason = parse_setup_reason(error)
    if not reason:
        return None
    # 只处理仍在跑的任务（终态幂等由 fail_task 前置判定保证；此处再兜一层，
    # 避免对已 cancelled/failed 的任务写指标/排 Timer）。
    if (task or {}).get("status") not in (None, "running", "dispatched"):
        return None
    _provider = ""
    try:
        _ctx_provider = str((task or {}).get("sandbox_provider") or "")
        _provider = _ctx_provider
    except Exception:
        _provider = ""
    if not _provider:
        try:
            from src.domains.runtime.agents.sandbox.sandbox_context import build_context
            _provider = getattr(build_context(task or {}), "sandbox_provider", "") or ""
        except Exception:
            _provider = ""

    retryable = reason in RETRYABLE_REASONS
    if not retryable:
        stats = record_setup_failure(task_id, reason=reason, provider=_provider,
                                     error=str(error), retryable=False)
        log.info(f"sandbox_setup_retry: task {task_id} setup failed reason={reason} "
                 f"(not retryable, failed={stats.get('failed_count')}), continue fail path")
        return "classified"

    # 预算判断、占位与计数必须一次原子写（见 `_reserve_retry`）：两次分离的
    # 「读 retry_count → 计数 → 排 Timer」在重复失败上报下会排多个 Timer。
    decision = _reserve_retry(task_id, reason=reason, provider=_provider, error=str(error))
    action = decision.get("action")
    if action == "skip":
        return None
    if action == "exhausted":
        attempts_done = int(decision.get("attempt") or max_retries())
        _append_exhausted_entry(task_id, reason=reason, provider=_provider,
                                attempts=attempts_done, error=str(error))
        log.error(f"{ALERT_LOG_TAG} task {task_id} sandbox setup retry exhausted "
                  f"(reason={reason}, provider={_provider or '-'}, "
                  f"attempts={attempts_done}/{max_retries()}, repo={(task or {}).get('repo_key') or '-'})"
                  f" — 平台容量/配额持续不足，需扩容或排查泄漏沙箱；原始错误: {str(error or '')[:200]}")
        return "exhausted"

    attempt = int(decision.get("attempt") or 1)
    delay = int(decision.get("delay") or backoff_for(attempt))
    if action == "duplicate":
        # 同一轮尝试的重复失败上报：重试已在途，不得再排 Timer、不得回退到判死。
        log.info(f"sandbox_setup_retry: task {task_id} duplicate setup failure within retry "
                 f"window (attempt {attempt}/{max_retries()}, reason={reason}) — retry already "
                 f"scheduled, skip re-scheduling")
        return "scheduled"
    _notify_retry(task_id, attempt, reason, delay)
    log.info(f"sandbox_setup_retry: task {task_id} reason={reason} provider={_provider or '-'} "
             f"-> retry in {delay}s (attempt {attempt}/{max_retries()})")
    t = threading.Timer(delay, _requeue_for_retry,
                        args=(task_id, reason, attempt, decision.get("gen")))
    t.daemon = True
    t.start()
    return "scheduled"