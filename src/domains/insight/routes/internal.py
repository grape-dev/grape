from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter

from src.kernel.gsb.provider import get_local_service as _get_local

router = APIRouter(prefix="/internal", tags=["internal-insight"])


@router.post("/logs", operation_id="insight_logs_ingest", include_in_schema=False)
def log_obs(body: dict) -> dict:
    return _get_local("insight").log_obs(body)


@router.post("/llm-usage", operation_id="insight_llm_usage_ingest", include_in_schema=False)
def log_llm_usage(body: dict) -> dict:
    return _get_local("insight").log_llm_usage(body)


@router.post("/latency", operation_id="insight_latency_ingest", include_in_schema=False)
def log_latency(body: dict) -> dict:
    return _get_local("insight").log_api_latency(body)


@router.post("/llm-usage/aggregate", operation_id="insight_llm_usage_aggregate", include_in_schema=False)
def aggregate_llm_usage(body: dict) -> dict:
    from src.domains.insight.public import aggregate_llm_usage as _agg
    rows = [list(r) for r in _agg([int(x) for x in (body.get("engine_ids") or []) if x])]
    return {"rows": rows}


@router.get("/metrics/{repo_key}", operation_id="insight_metrics_get", include_in_schema=False)
def get_metrics(repo_key: str, window: str = "1h") -> list:
    return _get_local("insight").query_metrics(repo_key, window)


@router.get("/slo/{repo_key}", operation_id="insight_slo_get", include_in_schema=False)
def get_slo(repo_key: str) -> list:
    return _get_local("insight").query_slo(repo_key)


@router.get("/alerts/{repo_key}", operation_id="insight_alerts_list", include_in_schema=False)
def get_alerts(repo_key: str) -> list:
    return _get_local("insight").query_alerts(repo_key)


@router.get("/dashboard/overview", operation_id="insight_dashboard_overview", include_in_schema=False)
def get_dashboard_overview() -> dict:
    return _get_local("insight").aggregate_runtime_stats()


@router.post("/xwrite/apply", operation_id="insight_xwrite_apply", include_in_schema=False)
@audited
async def xwrite_apply(body: dict) -> dict:
    from src.kernel import cross_write as xw

    from src.domains.insight.public import record_api_latency, record_merge_gate_log

    body = body or {}
    action = str(body.get("action") or "")
    key = str(body.get("idempotency_key") or "")
    payload = dict(body.get("payload") or {})
    if not action or not key:
        return {"status": "rejected", "error": "action and idempotency_key are required"}
    handlers = {
        "api_latency_record": lambda p: {"id": record_api_latency(
            str(p.get("request_id", "")), str(p.get("method", "")), str(p.get("path", "")),
            int(p.get("status", 0)), float(p.get("duration_ms", 0)),
            str(p.get("repo_key", "")), str(p.get("user_id", "")),
            str(p.get("source", "")), str(p.get("created_at", "")))},
        "merge_gate_log_record": lambda p: {"id": record_merge_gate_log(
            str(p.get("repo_key", "")), int(p.get("pr_number", 0)), str(p.get("phase", "")),
            str(p.get("decision", "")), str(p.get("hits_json", "")),
            str(p.get("created_at", "")))},
    }
    fn = handlers.get(action)
    if fn is None:
        return {"status": "rejected", "error": f"unregistered xwrite action: {action!r}"}
    if not xw.claim_applied(key, action):
        return {"status": "duplicate", "action": action, "idempotency_key": key}
    try:
        return {"status": "applied", "action": action, "result": fn(payload)}
    except Exception as exc:
        return {"status": "failed", "error": str(exc)[:300]}
