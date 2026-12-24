from __future__ import annotations

import json
from datetime import datetime, timezone

from src.kernel.config import log

COMPENSATION_KEY = "_a2a_dispatch_compensation"
MAX_COMPENSATION_ATTEMPTS = 1

# A13 观测接入（架构守护终审 2026-12-08）：dispatch 补偿 claimed/applied 两计数。
# 注册失败降级 None 不阻断补偿路径；重导入经 registry 锚点复用同一实例（模式对齐
# a2a_sha_authority.py / stale_uid.py 的 _obs_counter，避免 DuplicateTimeseries）。
_A2A_COMPENSATION_ANCHOR = "_grape_runtime_a2a_dispatch_compensation_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception:  # noqa: BLE001
        pass
    return _counter


_a2a_compensation_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _a2a_compensation_total = _obs_counter(
        _A2A_COMPENSATION_ANCHOR,
        "grape_runtime_a2a_dispatch_compensation_total",
        "a2a dispatch compensation outcomes (issue #6003): claimed/applied",
        ["outcome"])
except Exception as _e:  # noqa: BLE001
    _a2a_compensation_total = None
    log.warning(f"a2a dispatch compensation counter unavailable: "
                f"{type(_e).__name__}: {_e}")


def _metrics_compensation_inc(outcome: str) -> None:
    if _a2a_compensation_total is not None:
        try:
            _a2a_compensation_total.labels(outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_event(seq: int):
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (int(seq),)).fetchone()


def _update_marker(seq: int, patch: dict) -> dict:
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return {}
        try:
            payload = json.loads(row[0] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        marker = payload.get(COMPENSATION_KEY)
        if not isinstance(marker, dict):
            marker = {}
        marker.update(patch)
        payload[COMPENSATION_KEY] = marker
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), int(seq)))
        db.commit()
        return dict(marker)


def claim_dispatch_compensation(seq: int, idempotency_key: str = "") -> dict | None:
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return None
    if _seq <= 0:
        return None
    from src.domains.runtime.event_store import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT status, payload FROM events WHERE seq=?", (_seq,)).fetchone()
        if not row:
            return None
        status = str(row[0] or "")
        if status in ("completed", "failed", "cancelled"):
            return None
        try:
            payload = json.loads(row[1] or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if isinstance(payload.get(COMPENSATION_KEY), dict):
            return None
        marker = {
            "attempts": 1,
            "max_attempts": MAX_COMPENSATION_ATTEMPTS,
            "idempotency_key": str(idempotency_key or ""),
            "phase": "dispatch",
            "claimed_at": _now_iso(),
            "outcome": "pending",
        }
        payload[COMPENSATION_KEY] = marker
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), _seq))
        db.commit()
        _metrics_compensation_inc("claimed")
        log.info(f"A2A #6003: claimed dispatch compensation seq={_seq} "
                 f"idem={marker['idempotency_key'] or '-'}")
        return dict(marker)


def _merge_superseded_error(errors_raw, seq: int) -> str:
    """在失败快照 errors 追加「已被兜底接管」结构化条目（去重、保留原判定明细）。"""
    from src.kernel.task_states import SUPERSEDED_ERROR_CODE
    try:
        parsed = json.loads(errors_raw) if errors_raw else []
    except (TypeError, ValueError):
        parsed = [str(errors_raw)] if errors_raw else []
    if not isinstance(parsed, list):
        parsed = [parsed]
    entry = {
        "error_code": SUPERSEDED_ERROR_CODE,
        "note": ("派发失败快照已由同事件兜底补偿接管；该行不再计为业务失败，"
                 "事件继续由兜底引擎执行"),
        "event_seq": int(seq),
    }
    if not any(isinstance(e, dict) and e.get("error_code") == SUPERSEDED_ERROR_CODE
               for e in parsed):
        parsed.append(entry)
    return json.dumps(parsed, ensure_ascii=False)


def reconcile_failed_snapshot(seq: int, outcome: str = "") -> int:
    """兜底成功后回写同事件的派发失败快照（Issue #6475）。

    派发期 engine_unavailable 会落一条 completed_at==created_at 的 failed 快照；
    同一事件随后被兜底引擎成功执行时，该快照若不收敛，就会与成功 event 并存，
    污染失败率与可观测性。这里把该事件下仍为 failed 的快照改判为非业务失败终态
    （cancelled + 结构化 superseded 错误码），真实执行由兜底任务行承载。
    仅 ``outcome=dispatched`` 生效；返回改判行数。
    """
    if str(outcome or "").strip().lower() != "dispatched":
        return 0
    try:
        from src.kernel.owner_db import owner_db, owner_lock
        from src.kernel.task_states import SUPERSEDED_TASK_STATUS
        db = owner_db("runtime")
        lock = owner_lock("runtime")
        now = _now_iso()
        with lock:
            c = db.cursor()
            # 只改判派发失败快照（result_text 为空、从未产出结论），真实执行失败
            # （有 result_text / 执行痕迹）不在此列，避免误伤业务失败记录。
            rows = c.execute(
                "SELECT id, errors FROM agent_tasks "
                "WHERE event_seq=? AND status='failed' "
                "AND COALESCE(result_text,'')=''",
                (int(seq),)).fetchall()
            for task_id, errors_raw in rows or []:
                c.execute(
                    "UPDATE agent_tasks SET status=?, exit_code=-1, completed_at=?, "
                    "result_text=?, errors=? WHERE id=? AND status='failed'",
                    (SUPERSEDED_TASK_STATUS, now,
                     "派发失败快照已由兜底补偿接管，事件继续执行",
                     _merge_superseded_error(errors_raw, seq), task_id))
            db.commit()
        if rows:
            log.info(f"A2A #6475: reconciled {len(rows)} failed snapshot(s) "
                     f"superseded by compensation seq={seq}")
        return len(rows or [])
    except Exception as e:  # noqa: BLE001 - 收敛失败只留痕，不回滚已成功的补偿
        log.warning(f"A2A #6475: reconcile failed snapshot failed seq={seq}: {e}")
        return 0


def record_compensation_outcome(seq: int, outcome: str, *,
                                status: str = "", error: str = "") -> dict:
    patch = {
        "outcome": str(outcome or ""),
        "finished_at": _now_iso(),
    }
    if status:
        patch["dispatch_status"] = str(status)
    if error:
        patch["error"] = str(error)[:500]
    _updated = _update_marker(seq, patch)
    if str(outcome or "").strip() == "dispatched":
        _metrics_compensation_inc("applied")
        # Issue #6475：兜底成功 → 回写原派发失败快照终态，消除失败/成功并存。
        reconcile_failed_snapshot(seq, outcome)
    return _updated


def compensation_marker(seq: int) -> dict:
    try:
        row = _load_event(int(seq or 0))
    except Exception:
        return {}
    if not row:
        return {}
    try:
        payload = json.loads(row[1] or "{}")
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    marker = payload.get(COMPENSATION_KEY)
    return dict(marker) if isinstance(marker, dict) else {}


def manual_redispatch_hint(seq: int) -> str:
    return (f"POST /api/events/{int(seq or 0)}/redispatch "
            f"(operation_id=events_redispatch)")


#: Issue #6407：下游取消（dispatch 层 task_cancelled / dispatch is cancelled）。
#: 文案标记只保留下游取消的明确措辞，避免「dispatch cancelled」这类宽子串
#: 把普通失败误判成可重试取消。
_CANCEL_STATUSES = ("cancelled", "canceled", "task_cancelled", "task_canceled")
_CANCEL_MARKERS = ("task_cancelled", "task_canceled", "dispatch is cancelled",
                   "dispatch is canceled", "dispatch_cancelled")

CANCEL_DIAG_KEY = "_a2a_dispatch_cancelled"


def is_dispatch_cancelled(*texts) -> bool:
    """判定派发结果是否属于下游取消（status 或错误文案命中，Issue #6407）。"""
    for text in texts:
        value = str(text or "").strip().lower()
        if not value:
            continue
        if value in _CANCEL_STATUSES:
            return True
        if any(marker in value for marker in _CANCEL_MARKERS):
            return True
    return False


def record_dispatch_cancelled(seq: int, reason: str, *, target_agent: str = "",
                              code: str = "a2a_dispatch_cancelled") -> dict:
    """Issue #6407：下游取消 → 事件收敛为 cancelled 并显式标可重试。

    不写 failed：取消不是执行失败，且终态需与「下游无任务」一致（消除半创建任务）。
    ``cancelled`` 终态不落 failure_info，重试标记落在 payload 的
    ``_a2a_dispatch_cancelled`` 中，随事件详情/巡检可查。
    """
    _seq = int(seq or 0)
    if _seq <= 0:
        return {}
    hint = manual_redispatch_hint(_seq)
    message = str(reason or "dispatch cancelled downstream")
    result = f"[{code}] {message}；下游取消，可重试，建议命令: {hint}"
    record = {
        "outcome": "cancelled",
        "retryable": True,
        "reason": message[:500],
        "target_agent": str(target_agent or ""),
        "compensation": "retryable",
        "suggested_command": hint,
        "recorded_at": _now_iso(),
    }
    try:
        from src.domains.runtime.event_store import update_event_complete, merge_event_payload
        update_event_complete(_seq, "cancelled", exit_code=1, result=result[:1000])
        merge_event_payload(_seq, {
            CANCEL_DIAG_KEY: record,
            "_fail_diag": {
                "code": code,
                "phase": "dispatch",
                "target_stage": str(target_agent or ""),
                "retryable": True,
                "suggested_command": hint,
            },
        })
        log.info(f"A2A #6407: dispatch cancelled seq={_seq} "
                 f"target={target_agent or '-'} retryable=true")
    except Exception as exc:  # noqa: BLE001 - 取消收口失败只留痕
        log.warning(f"A2A #6407: record dispatch cancelled failed seq={_seq}: {exc}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(_seq, "cancelled")
        except Exception as exc:  # noqa: BLE001 - 兜底失败也留痕，保持 fail-open
            log.warning(f"A2A #6407: fallback update_event_status failed "
                        f"seq={_seq}: {exc}")
    try:
        from src.kernel.handoff_metrics import observe_dispatch_cancel
        observe_dispatch_cancel("cancelled")
    except Exception as exc:  # noqa: BLE001 - 埋点失败不阻断取消收敛
        log.warning(f"A2A #6407: observe_dispatch_cancel failed seq={_seq}: {exc}")
    return record
