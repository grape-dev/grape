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
#provider 作用域的模板失效（平台已删模板 / 绑定停用）。不是任务配置错误：
#任务应换一个就绪引擎重试，且该 provider 必须收敛出候选（）。
REASON_PROVIDER_TEMPLATE = "provider_template_unavailable"
#provider 锚任务 fail-closed（provider 未注册/未配置/health 失败/endpoint 被拒）。
#与 agents/sandbox/errors.py 的 SandboxProviderUnavailable.code 对齐。
REASON_PROVIDER_UNAVAILABLE = "provider_unavailable"

#可重试 reason（平台容量/配额类：瞬时，等待资源回收即可；provider 不可用：换健康引擎）
RETRYABLE_REASONS = (REASON_NO_MORE_RESOURCE, REASON_QUOTA_EXCEEDED,
                     REASON_PROVIDER_UNAVAILABLE)


STATS_CODE = "SANDBOX_SETUP_STATS"
EXHAUSTED_CODE = "SANDBOX_SETUP_RETRY_EXHAUSTED"
#: 容量预检排队状态条目（与 ``sandbox_queue.QUEUE_STATE_CODE`` 同字面量；此处只读，
#: 不反向 import 以避免 sandbox_setup_retry ↔ sandbox_queue 循环）。
QUEUE_STATE_CODE = "SANDBOX_QUEUE_STATE"
#: 容量口径不一致审计条目（Issue #6924）：provider 声明 max_sandboxes 尚有余量，但池
#: 侧仍以 no_more_resource 拒绝建箱 → 声明值大于真实池容量。
INCONSISTENT_CODE = "SANDBOX_CAPACITY_INCONSISTENT"

METRIC_LOG_TAG = "[SANDBOX_SETUP_METRIC]"
ALERT_LOG_TAG = "[SANDBOX_SETUP_ALERT]"

#worker 侧失败文案里的机器可读 reason 标记（server 侧 parse_setup_reason 消费）
_REASON_TAG_RE = re.compile(r"\[reason=([a-z_]+)\]")
_RETRY_EXHAUSTED_TAG = "[retry_exhausted]"

#默认退避梯度（秒）。engine-probe 批内 3/8/15 是另一条链路，不共用、不叠加。
DEFAULT_BACKOFFS = (5, 15, 45)

#user_config（不可重试）：模板不存在 / 凭据缺失或失效 / 鉴权失败。
#但绝不能因为文本里带 "resource" 就被误判成可重试。

_USER_CONFIG_RE = re.compile(
    r"template[\s\S]{0,40}(not\s*found|does\s*not\s*exist|不存在|missing)"
    r"|no\s*such\s*template"
    r"|(credential|api[\s_-]?key|api_secret|token)[\s\S]{0,40}"
    r"(not\s*found|missing|invalid|expired|不存在|失效)"
    r"|(invalid|missing|expired|revoked)[\s\S]{0,20}(credential|api[\s_-]?key|token)"
    r"|\b401\b|\b403\b|unauthorized|forbidden",
    re.I,
)

_NO_MORE_RESOURCE_RE = re.compile(
    r"\b130597\b|no\s*more\s*resource|resource[\s\S]{0,20}(exhausted|insufficient|unavailable)"
    r"|out\s*of\s*resource",
    re.I,
)

#quota_exceeded：平台配额类（与 provider 级 max_sandboxes 流控解耦）。
_QUOTA_RE = re.compile(
    r"quota[\s\S]{0,30}(exceeded|exhausted|insufficient|limit|full)"
    r"|(exceeded|exhausted|insufficient)[\s\S]{0,20}quota",
    re.I,
)


#provider 模板失效（平台侧删除/不可见）。优先于 user_config：模板缺失归因到
#provider 作用域，由调度换引擎，而不是把任务判成「用户配置错误」直接失败。
_PROVIDER_TEMPLATE_RE = re.compile(
    r"provider\s*template\s*unavailable"
    r"|template[\s\S]{0,80}(not\s*found|does\s*not\s*exist|no\s*such|不存在|缺失|missing)"
    r"|no\s*such\s*template",
    re.I,
)


def _is_provider_unavailable(error: Any, text: str) -> bool:
    try:
        from src.domains.runtime.agents.sandbox.errors import SandboxProviderUnavailable
        if isinstance(error, SandboxProviderUnavailable):
            return True
    except Exception as _ie:  # noqa: BLE001 - 局部导入失败（循环/裁剪部署）退回文案判定
        log.warning(f"sandbox provider errors import failed, fallback to text: {_ie}")
    #文案兜底：异常类型经字符串化传输丢失时，靠稳定 code 标记识别。
    return bool(text) and "provider_unavailable" in text.lower()


def classify_setup_error(error: Any) -> Dict[str, Any]:
    _txt = str(error or "")
    #fail-closed：有 provider 锚的任务云沙箱不可用不是任务配置错误——回池换一个
    #健康引擎即可继续，必须可重试（与 SandboxProviderConfigError 同一语义）。
    #类型优先（errors.SandboxProviderUnavailable.code），文案 code 标记只作兜底。
    if _is_provider_unavailable(error, _txt):
        return {"reason": REASON_PROVIDER_UNAVAILABLE, "retryable": True,
                "matched": "provider_unavailable"}
    if _txt and _PROVIDER_TEMPLATE_RE.search(_txt):
        return {"reason": REASON_PROVIDER_TEMPLATE, "retryable": True,
                "matched": "provider_template_unavailable"}
    if _txt and _USER_CONFIG_RE.search(_txt):
        return {"reason": REASON_USER_CONFIG, "retryable": False, "matched": "user_config"}
    if _txt and _NO_MORE_RESOURCE_RE.search(_txt):
        return {"reason": REASON_NO_MORE_RESOURCE, "retryable": True, "matched": "no_more_resource"}
    if _txt and _QUOTA_RE.search(_txt):
        return {"reason": REASON_QUOTA_EXCEEDED, "retryable": True, "matched": "quota_exceeded"}
    return {"reason": REASON_OTHER, "retryable": False, "matched": "other"}


def format_setup_error(error: Any, reason: str, *, retry_exhausted: bool = False) -> str:
    text = f"sandbox setup failed: {error}"
    if reason:
        text += f" [reason={reason}]"
    if retry_exhausted:
        text += f" {_RETRY_EXHAUSTED_TAG}"
    return text


def parse_setup_reason(text: Any) -> str:
    _txt = str(text or "")
    if "sandbox setup failed" not in _txt.lower():
        return ""
    m = _REASON_TAG_RE.search(_txt)
    return m.group(1) if m else ""


def is_retry_exhausted_error(text: Any) -> bool:
    return _RETRY_EXHAUSTED_TAG in str(text or "")



def retry_backoffs() -> List[int]:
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
    ladder = retry_backoffs()
    idx = min(max(1, int(attempt)), len(ladder)) - 1
    return ladder[idx]


#预检 max_sandboxes 脏值/缺失兜底（不能当「恒满」，否则每次预检都回队 → 无限排队）。
#临时默认（env 可覆盖，登记于 docs/issue-4449/spec.md §5）
#<undecided: 需 provider 配额分布测量定兜底值>

def _env_int(name: str, default: int, lo: int = 1) -> int:
    try:
        return max(lo, int(os.environ.get(name, str(default))))
    except Exception:  # noqa: BLE001
        return default


PRECHECK_DEFAULT_MAX = _env_int("SANDBOX_PRECHECK_DEFAULT_MAX", 10)


def precheck_effective_max(max_sandboxes: Any) -> int:
    try:
        _max = int(max_sandboxes or 0)
    except Exception:
        _max = 0
    return _max if _max > 0 else PRECHECK_DEFAULT_MAX


def precheck_should_queue(active: Any, max_sandboxes: Any) -> bool:
    try:
        _active = int(active or 0)
    except Exception:
        _active = 0
    return _active >= precheck_effective_max(max_sandboxes)


def build_metric_line(metric: str, reason: str, provider: str, **extra: Any) -> str:
    labels = {"reason": reason or REASON_OTHER, "provider": provider or ""}
    labels.update({k: v for k, v in extra.items() if k != "task_id"})
    body = ",".join(f"{k}={v}" for k, v in labels.items())
    line = f"{METRIC_LOG_TAG} {metric}{{{body}}}"
    if extra.get("task_id"):
        line += f" task={extra['task_id']}"
    return line



def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_task_errors(raw: Any) -> List[Any]:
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
    entry = find_stats_entry((task or {}).get("errors"))
    try:
        return int((entry or {}).get("retry_count") or 0)
    except Exception:
        return 0


def capacity_wait_reason(task: Optional[dict], now: Optional[datetime] = None) -> str:
    """当前任务因容量不足而等待的原因码，无等待返回 ``""``。

    ``running`` 任务在退避重试占位有效期内（``retry_pending`` 且未过期）不是「静默卡死」，
    而是等沙箱槽位；STALL 观测据此豁免。``queued`` 任务的连续 throttle 状态同样是
    容量排队。占位过期后不再豁免——那是退避 Timer 未兑现的异常，需按停摆暴露。
    """
    entries = parse_task_errors((task or {}).get("errors"))
    _now = now or datetime.now(timezone.utc)
    now_iso = _now.isoformat()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        code = entry.get("error_code")
        if code == STATS_CODE:
            reason = str(entry.get("reason") or "")
            if reason not in RETRYABLE_REASONS or not entry.get("retry_pending"):
                continue
            until = str(entry.get("retry_pending_until") or "")
            if until and until <= now_iso:
                continue
            return reason
        if code == QUEUE_STATE_CODE:
            try:
                streak = int(entry.get("throttle_streak") or 0)
            except (TypeError, ValueError):
                streak = 0
            if streak > 0:
                return str(entry.get("reason") or "")
    return ""


def note_capacity_inconsistency(task_id: str, *, provider: str, active: Any,
                                max_sandboxes: Any, error: str = "") -> bool:
    """记录「声明容量与实际池容量不一致」（Issue #6924）。

    provider 声明 ``max_sandboxes`` 尚有槽位（``active < max_sandboxes``），池侧却仍以
    ``no_more_resource`` 拒绝建箱 → 声明值大于真实容量。返回是否命中不一致。
    """
    try:
        _active = int(active or 0)
        _max = int(max_sandboxes or 0)
    except (TypeError, ValueError):
        return False
    if _max <= 0 or _active >= _max:
        return False
    from src.kernel import sandbox_status_metrics as _metrics
    try:
        _metrics.record_capacity_inconsistent(provider=provider)
    except Exception:  # noqa: BLE001 - 指标不得影响主路径
        log.warning(f"{ALERT_LOG_TAG} failed to record capacity inconsistency "
                    f"for provider {provider or '-'}", exc_info=True)
    log.warning(f"{ALERT_LOG_TAG} provider {provider or '-'} declared max_sandboxes={_max} "
                f"but only active={_active} and pool still returned no_more_resource "
                f"(task {task_id}) — declared capacity exceeds real pool capacity; "
                f"verify max_sandboxes or expand the pool")
    if not task_id:
        return True
    from src.kernel.session_manager import db, db_lock

    now = _now_iso()
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            entries = parse_task_errors(row[0] if row else None)
            prior: Dict[str, Any] = {}
            kept: List[Any] = []
            for entry in entries:
                if isinstance(entry, dict) and entry.get("error_code") == INCONSISTENT_CODE:
                    prior = entry
                else:
                    kept.append(entry)
            kept.append({
                "error_code": INCONSISTENT_CODE,
                "provider": provider or "",
                "active_count": _active,
                "max_sandboxes": _max,
                "inconsistent_count": int(prior.get("inconsistent_count") or 0) + 1,
                "first_seen_at": prior.get("first_seen_at") or now,
                "last_seen_at": now,
                "last_error": str(error or "")[:300],
            })
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(kept[-5:], ensure_ascii=False), task_id))
            db.commit()
    except Exception as e:  # noqa: BLE001 - 审计条目失败不得阻断重试主路径
        log.warning(f"sandbox_setup_retry: record capacity inconsistency failed "
                    f"for {task_id}: {e}")
    return True


def record_setup_failure(task_id: str, *, reason: str, provider: str, error: str = "",
                         retryable: bool = True, retry_scheduled: bool = False,
                         exhausted: bool = False) -> Dict[str, int]:
    out = {"failed_count": 0, "retry_count": 0, "exhausted_count": 0}
    if not task_id:
        return out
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
                    prior = entry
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
            gen = started_at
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
                             f"（第 {attempt}/{max_retries()} 次）[queue_reason={reason}]",
                             event_seq))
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
    try:
        from src.domains.runtime.engine.service import report_messages
        report_messages(task_id, [{
            "type": "task:retry",
            "data": f"云沙箱建箱容量不足（{reason}），{delay}s 后自动重试"
                    f"（第 {attempt}/{max_retries()} 次）；provider 资源不足非任务错误",
        }])
    except Exception as e:
        log.warning(f"sandbox_setup_retry: notify retry failed for {task_id}: {e}")


def provider_template_retry_limit() -> int:
    try:
        return max(1, int(os.environ.get("SANDBOX_PROVIDER_TEMPLATE_RETRY_LIMIT", "2")))
    except (TypeError, ValueError):
        return 2


def _provider_template_context(task: Optional[dict]) -> tuple:
    """task → (provider_id, engine_type, template_id)。读 mgmt 运行时行派生。"""
    _rid = 0
    try:
        _rid = int((task or {}).get("runtime_id") or 0)
    except (TypeError, ValueError):
        _rid = 0
    if _rid <= 0:
        return ("", "", "")
    try:
        from src.domains.runtime.public import engine_provider_template
        return tuple(engine_provider_template(_rid) or ("", "", ""))
    except Exception as e:  # noqa: BLE001
        log.warning(f"sandbox_setup_retry: provider template resolve failed "
                    f"(runtime={_rid}): {e}")
        return ("", "", "")


def _handle_provider_template_failure(task_id: str, task: Optional[dict],
                                      error: Any) -> str:
    """provider 模板失效：收敛该 provider 的模板/绑定 → 回池换引擎重试。

    Issue #24：失效模板不再按 user_config 把任务判死，也不再让该 provider 继续
    作为次副本被调度（收敛后 claim 侧模板闸门会跳过它）。
    """
    _pid, _eng, _tid = _provider_template_context(task)
    if _pid and _tid:
        try:
            from src.domains.contracts.sandbox_registry_contract import sandbox_template_unavailable
            _n = sandbox_template_unavailable(_pid, _tid, str(error))
            log.warning(f"sandbox_setup_retry: provider template converged "
                        f"(provider={_pid} template={_tid} rows={_n})")
        except Exception as e:  # noqa: BLE001 - 收敛失败仍要回队换引擎
            log.warning(f"sandbox_setup_retry: provider template converge failed "
                        f"(provider={_pid} template={_tid}): {e}")
    _used = 0
    try:
        _used = int((task or {}).get("attempts") or 0)
    except (TypeError, ValueError):
        _used = 0
    _limit = provider_template_retry_limit()
    if _used >= _limit:
        record_setup_failure(task_id, reason=REASON_PROVIDER_TEMPLATE,
                             provider=_pid or "", error=str(error), retryable=True,
                             exhausted=True)
        log.error(f"{ALERT_LOG_TAG} task {task_id} provider template unavailable "
                  f"retry exhausted (provider={_pid or '-'} template={_tid or '-'} "
                  f"attempts={_used}/{_limit}) — 无就绪引擎可用，需修复模板绑定")
        return "exhausted"
    record_setup_failure(task_id, reason=REASON_PROVIDER_TEMPLATE,
                         provider=_pid or "", error=str(error), retryable=True,
                         retry_scheduled=True)
    # 立即回池（不排退避 Timer）：失效 provider 已收敛，换一个就绪引擎即可继续。
    _requeue_for_retry(task_id, REASON_PROVIDER_TEMPLATE, _used + 1)
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET attempts=COALESCE(attempts,0)+1 "
                      "WHERE id=?", (task_id,))
            db.commit()
    except Exception as e:  # noqa: BLE001 - 计数失败只留痕，上限判断退化不影响正确性
        log.warning(f"sandbox_setup_retry: provider template attempts bump failed "
                    f"{task_id}: {e}")
    log.info(f"sandbox_setup_retry: task {task_id} provider template unavailable "
             f"(provider={_pid or '-'} template={_tid or '-'}) → requeued to pool "
             f"(attempt {_used + 1}/{_limit})")
    return "requeued"


def handle_task_failure(task_id: str, task: Optional[dict], error: Any,
                        exit_code: int = -1) -> Optional[str]:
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

    if reason == REASON_PROVIDER_TEMPLATE:
        return _handle_provider_template_failure(task_id, task, error)

    #provider_unavailable 也在名单内：fail-closed 的 provider 不可用按退避回队换引擎，
    #绝不能落到下面「不可重试 → 判死」分支（provider 作用域不得判死任务）。
    retryable = reason in RETRYABLE_REASONS
    if retryable and reason == REASON_NO_MORE_RESOURCE and _provider:
        # Issue #6924：no_more_resource 属容量类——若声明容量尚有槽位却仍被拒，说明
        # max_sandboxes 与真实池容量不一致，留审计条目 + 告警，供运维扩容/下调。
        try:
            from src.domains.runtime.engine import sandbox_capacity as _cap
            note_capacity_inconsistency(
                task_id, provider=_provider,
                active=_cap.provider_active_count(_provider),
                max_sandboxes=_cap.provider_max_sandboxes(_provider),
                error=str(error))
        except Exception as _ce:  # noqa: BLE001 - 一致性审计失败不得阻断重试
            log.warning(f"sandbox_setup_retry: capacity consistency check failed "
                        f"for {task_id}: {_ce}")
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
