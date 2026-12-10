from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.config import log

ALIGNMENT_STATUSES = ("ok", "misaligned", "unreachable", "skipped")

_STATUS_MAP = {
    "ok": "ok",
    "misaligned": "misaligned",
    "unreachable": "unreachable",
    "disabled": "skipped",
    "no_config": "skipped",
    "no_validatable_target": "skipped",
    "not_applicable": "skipped",
}

CONSECUTIVE_FAILURE_ALERT_THRESHOLD = 3

_COLUMNS = ("model_alignment", "model_alignment_reason", "model_checked_at")


def normalize_status(status: str | None) -> str:
    return _STATUS_MAP.get(str(status or "").strip().lower(), "skipped")


def normalize(reported) -> dict:
    if not isinstance(reported, dict) or not reported.get("status"):
        return {"status": "", "reason": "", "checked_at": "", "consecutive_failures": 0}
    try:
        streak = int(reported.get("consecutive_failures") or 0)
    except Exception:
        streak = 0
    return {
        "status": normalize_status(reported.get("status")),
        "reason": str(reported.get("reason") or "")[:255],
        "checked_at": str(reported.get("checked_at") or
                          datetime.now(timezone.utc).isoformat())[:64],
        "consecutive_failures": max(0, streak),
    }


def apply_registration_state(c, runtime_id: int, engine_name: str,
                             reported=None) -> dict:
    state = normalize(reported)
    if not state["status"]:
        return {"engine": (engine_name or "").strip(), "status": "",
                "reason": "worker did not report model alignment", "applied": False}
    reason = state["reason"]
    if (state["status"] == "misaligned"
            and state["consecutive_failures"] >= CONSECUTIVE_FAILURE_ALERT_THRESHOLD):
        marker = "consecutive_failures=%d" % state["consecutive_failures"]
        keep = max(0, 255 - len(marker) - 1)
        reason = (reason[:keep] + ";" if reason else "") + marker
        reason = reason[:255]
    try:
        c.execute(
            "UPDATE agent_runtimes SET model_alignment=?, model_alignment_reason=?, "
            "model_checked_at=?, healthy=CASE WHEN ?='misaligned' THEN 0 ELSE healthy END "
            "WHERE id=?",
            (state["status"], reason, state["checked_at"], state["status"], runtime_id))
    except Exception as e:  # noqa: BLE001 - 落库失败不阻断注册主链路
        log.warning(f"model_alignment: apply registration state failed "
                    f"(runtime={runtime_id}, engine={engine_name}): {e}")
        return {**state, "engine": (engine_name or "").strip(), "applied": False}
    if state["status"] == "misaligned":
        log.error(f"model_alignment: engine={engine_name} runtime={runtime_id} "
                  f"misaligned → healthy=0 (only this engine is blocked): {reason[:200]}")
    else:
        log.info(f"model_alignment: engine={engine_name} runtime={runtime_id} "
                 f"status={state['status']}")
    return {**state, "reason": reason, "engine": (engine_name or "").strip(),
            "applied": True}


def verify_alignment_columns(conn) -> None:
    from src.kernel.ddl_safety import table_columns

    present = set(table_columns(conn.cursor(), "agent_runtimes"))
    missing = [c for c in _COLUMNS if c not in present]
    if missing:
        raise RuntimeError(
            f"202611270006 post_check 未收敛：agent_runtimes 缺列 {missing}")
    log.info("202611270006 post_check 通过：agent_runtimes 模型对齐三列在位")
