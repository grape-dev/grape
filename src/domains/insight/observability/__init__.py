import logging
import os
import time

try:
    from prometheus_client import (Counter, Histogram, Gauge, CollectorRegistry,
                                   generate_latest, CONTENT_TYPE_LATEST)
    _PROMETHEUS_AVAILABLE = True
except Exception:
    _PROMETHEUS_AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

    class _NoopMetric:

        def __init__(self, *a, **k):
            pass

        def labels(self, *a, **k):
            return self

        def inc(self, *a, **k):
            pass

        def dec(self, *a, **k):
            pass

        def observe(self, *a, **k):
            pass

        def set(self, *a, **k):
            pass

    Counter = Histogram = Gauge = _NoopMetric

    class CollectorRegistry:
        def __init__(self, *a, **k):
            pass

    def generate_latest(*a, **k) -> bytes:
        return b""



def metrics_enabled() -> bool:
    return bool(os.environ.get("METRICS_ADDR", "").strip())


def metrics_addr() -> str:
    return os.environ.get("METRICS_ADDR", "").strip()



registry = CollectorRegistry()

_build_info = Gauge(
    "grape_build_info",
    "Build information for the grape server.",
    ["version", "commit"],
    registry=registry,
)
_build_info.labels(version="2.0.0", commit=os.environ.get("GIT_COMMIT", "unknown")).set(1)


HTTP_REQUESTS_TOTAL = Counter(
    "grape_http_requests_total",
    "Total HTTP requests served by the API server.",
    ["method", "route", "status"],
    registry=registry,
)

HTTP_REQUEST_DURATION = Histogram(
    "grape_http_request_duration_seconds",
    "HTTP request duration observed by the API server.",
    ["method", "route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=registry,
)

from src.kernel.gsb.metrics import install as _install_gsb_metrics
from src.kernel.org_metrics import install as _install_org_metrics
from src.kernel.startup_metrics import install as _install_startup_metrics
from src.kernel.comment_metrics import install as _install_comment_metrics
from src.kernel.release_guard_metrics import install as _install_release_guard_metrics
from src.kernel.task_conversation_metrics import install as _install_task_conversation_metrics
from src.kernel.gsb.issue_card_metrics import install as _install_issue_card_metrics
from src.kernel.issue_id_resolve_metrics import install as _install_issue_id_resolve_metrics
from src.kernel.cascade_converge_metrics import install as _install_cascade_converge_metrics
from src.kernel.runtime_swallow_metrics import install as _install_runtime_swallow_metrics
from src.kernel.create_task_metrics import install as _install_create_task_metrics
from src.kernel.session_scope_metrics import install as _install_session_scope_metrics
from src.kernel.issue_create_metrics import install as _install_issue_create_metrics
from src.kernel.issue_entry_metrics import install as _install_issue_entry_metrics
from src.kernel.issue_read_caller_metrics import install as _install_issue_read_caller_metrics
from src.kernel.pr_read_metrics import install as _install_pr_read_metrics
from src.kernel.business_api_probe_metrics import install as _install_business_api_probe_metrics
from src.kernel.sandbox_status_metrics import install as _install_sandbox_status_metrics
from src.kernel.sandbox_orphan_metrics import install as _install_sandbox_orphan_metrics
from src.kernel.db_lock_metrics import install as _install_db_lock_metrics
from src.kernel.obs_metrics import install as _install_obs_metrics
from src.kernel.claim_metrics import install as _install_claim_metrics
from src.kernel.chat_queue_metrics import install as _install_chat_queue_metrics
from src.kernel.chat_conv_index_metrics import install as _install_chat_conv_index_metrics
from src.kernel.beta_apply_metrics import install as _install_beta_apply_metrics
from src.kernel.runs_dedupe_metrics import install as _install_runs_dedupe_metrics
from src.kernel.im_seen_metrics import install as _install_im_seen_metrics
from src.kernel.im_dedup_metrics import install as _install_im_dedup_metrics
from src.kernel.im_notify_pref_metrics import install as _install_im_notify_pref_metrics
from src.kernel.codearts_metrics import install as _install_codearts_metrics
from src.kernel.audit.metrics import install as _install_audit_metrics
from src.kernel.scene_skill_scope_metrics import install as _install_scene_skill_scope_metrics
from src.kernel.runtime_obs_metrics import install as _install_runtime_obs_metrics

_install_gsb_metrics(registry)
_install_org_metrics(registry)
_install_db_lock_metrics(registry)
from src.kernel.service_lifecycle import install_metrics as _install_service_lifecycle_metrics

_install_service_lifecycle_metrics(registry)

_install_obs_metrics(registry)
_install_audit_metrics(registry)
_install_claim_metrics(registry)
_install_chat_queue_metrics(registry)
_install_beta_apply_metrics(registry)
_install_runs_dedupe_metrics(registry)
_install_im_seen_metrics(registry)
_install_im_dedup_metrics(registry)
_install_im_notify_pref_metrics(registry)
_install_startup_metrics(registry)
_install_comment_metrics(registry)
_install_release_guard_metrics(registry)
_install_task_conversation_metrics(registry)
_install_chat_conv_index_metrics(registry)
_install_cascade_converge_metrics(registry)
_install_runtime_swallow_metrics(registry)
_install_create_task_metrics(registry)
_install_session_scope_metrics(registry)
_install_issue_create_metrics(registry)
_install_issue_entry_metrics(registry)
_install_issue_read_caller_metrics(registry)
_install_pr_read_metrics(registry)
_install_business_api_probe_metrics(registry)
_install_sandbox_status_metrics(registry)
_install_sandbox_orphan_metrics(registry)
_install_issue_card_metrics(registry)
_install_issue_id_resolve_metrics(registry)
from src.kernel.handoff_metrics import install as _install_handoff_metrics

_install_handoff_metrics(registry)
from src.domains.runtime.search_policy import install_metrics as _install_search_metrics

_install_search_metrics(registry)
from src.kernel.policy_metrics import install as _install_policy_metrics

_install_policy_metrics(registry)
from src.kernel.a2a_round_metrics import install as _install_a2a_round_metrics

_install_a2a_round_metrics(registry)
from src.kernel.agent_role_metrics import install as _install_agent_role_metrics

_install_agent_role_metrics(registry)
from src.kernel.provider_empty_metrics import install as _install_provider_empty_metrics

_install_provider_empty_metrics(registry)
from src.kernel.repo_identity_metrics import install as _install_repo_identity_metrics

_install_repo_identity_metrics(registry)
from src.kernel.agent_identity_metrics import install as _install_agent_identity_metrics

_install_agent_identity_metrics(registry)
from src.kernel.webhook_metrics import install as _install_webhook_metrics

_install_webhook_metrics(registry)
from src.kernel.batch_fault_metrics import install as _install_batch_fault_metrics

_install_batch_fault_metrics(registry)
from src.kernel.user_attribution_metrics import install as _install_user_attribution_metrics

_install_user_attribution_metrics(registry)
from src.kernel.credential_health_metrics import install as _install_credential_health_metrics

_install_credential_health_metrics(registry)
from src.kernel.pat_fallback_metrics import install as _install_pat_fallback_metrics

_install_pat_fallback_metrics(registry)
from src.kernel.waf_blocked_metrics import install as _install_waf_blocked_metrics

_install_waf_blocked_metrics(registry)
from src.kernel.repo_bot_observability import install as _install_repo_bot_observability

_install_repo_bot_observability(registry)
from src.kernel.landed_sha_metrics import install as _install_landed_sha_metrics

_install_landed_sha_metrics(registry)

from src.kernel.vcs_token_metrics import install as _install_vcs_token_metrics

_install_vcs_token_metrics(registry)

from src.kernel.qa_delta_metrics import install as _install_qa_delta_metrics

_install_qa_delta_metrics(registry)
from src.domains.insight.observability.process_memory import (
    install as _install_process_memory,
    collect_process_memory,
    log_effective_memory_limit,
)

_install_process_memory(registry)

from src.domains.insight.observability.process_fd import (
    install as _install_process_fd,
    collect_process_fd,
)
from src.domains.insight.observability.accept_guard import (
    install as _install_accept_guard_metrics,
)

_install_process_fd(registry)
_install_accept_guard_metrics(registry)

from src.domains.insight.observability.obs_trace_metrics import install as _install_trace_metrics

_install_trace_metrics(registry)

from src.domains.insight.observability.engine_exit_metrics import (
    install as _install_engine_exit_metrics,
    record_engine_exit_metric,
)

_install_engine_exit_metrics(registry)

from src.domains.insight.observability.tmp_usage import (
    install as _install_tmp_usage,
    collect_tmp_usage,
)

_install_tmp_usage(registry)

from src.domains.insight.observability.codearts_tasks import (
    install as _install_codearts_tasks,
    collect_codearts_tasks_metrics,
)

_install_codearts_tasks(registry)

from src.domains.insight.observability.proc_orphan import (
    install as _install_proc_orphan,
    collect_proc_orphan_metrics,
)

_install_proc_orphan(registry)

from src.domains.insight.observability.vcs_token_legacy import (
    install as _install_vcs_token_legacy,
    collect_vcs_legacy_auth_metrics,
)

_install_vcs_token_legacy(registry)

from src.domains.insight.observability.node_policy import (
    install as _install_node_policy,
    collect_node_policy_metrics,
)

_install_node_policy(registry)

from src.domains.insight.observability.node_disk import (
    install as _install_node_disk,
    collect_node_disk,
)

_install_node_disk(registry)

from src.domains.insight.observability.orphan_processes import (
    install as _install_orphan_processes,
    collect_orphan_processes,
)

_install_orphan_processes(registry)

from src.domains.insight.observability.worker_jobs import (
    install as _install_worker_jobs,
    collect_sandbox_worker_job_metrics,
)

_install_worker_jobs(registry)

from src.domains.insight.observability.agentsphere import (
    install as _install_agentsphere_metrics,
)

_install_agentsphere_metrics(registry)

from src.kernel.claim_disk_metrics import install as _install_claim_disk_metrics

_install_claim_disk_metrics(registry)

_install_codearts_metrics(registry)
_install_scene_skill_scope_metrics(registry)
_install_runtime_obs_metrics(registry)

from src.kernel.worker_package_metrics import install as _install_worker_package_metrics

_install_worker_package_metrics(registry)

from src.domains.insight.observability.context_engine import (
    install as _install_context_metrics,
    collect_context_metrics,
)

_install_context_metrics(registry)

HTTP_IN_FLIGHT = Gauge(
    "grape_http_in_flight_requests",
    "Current number of in-flight HTTP requests served by the API server.",
    registry=registry,
)

_HEALTH_PATHS = frozenset({"/health", "/healthz", "/readyz", "/metrics"})


def is_health_probe_path(path: str) -> bool:
    return path in _HEALTH_PATHS




def metrics_middleware(app):
    if not metrics_enabled():
        return

    from starlette.requests import Request
    from starlette.responses import Response

    @app.middleware("http")
    async def _record_http_metrics(request: Request, call_next):
        if is_health_probe_path(request.url.path):
            return await call_next(request)

        HTTP_IN_FLIGHT.inc()
        start = time.time()
        try:
            response = await call_next(request)
        except Exception:
            duration = time.time() - start
            route = _route_pattern(request)
            labels = {"method": request.method, "route": route, "status": "500"}
            HTTP_REQUESTS_TOTAL.labels(**labels).inc()
            HTTP_REQUEST_DURATION.labels(**labels).observe(duration, exemplar=_current_exemplar())
            raise
        finally:
            HTTP_IN_FLIGHT.dec()

        duration = time.time() - start
        status = str(response.status_code)
        route = _route_pattern(request)
        labels = {"method": request.method, "route": route, "status": status}
        HTTP_REQUESTS_TOTAL.labels(**labels).inc()
        HTTP_REQUEST_DURATION.labels(**labels).observe(duration, exemplar=_current_exemplar())
        return response


def _current_exemplar() -> dict | None:
    try:
        from opentelemetry import trace as _trace
        sp = _trace.get_current_span()
        if sp is None:
            return None
        ctx = sp.get_span_context()
        if ctx is None or not ctx.is_valid:
            return None
        return {
            "trace_id": format(ctx.trace_id, "032x"),
            "span_id": format(ctx.span_id, "016x"),
        }
    except Exception:
        return None


def _route_pattern(request) -> str:
    try:
        route = request.scope.get("route")
        if route and hasattr(route, "path_format"):
            return route.path_format
        if route and hasattr(route, "path"):
            return route.path
    except Exception:
        pass
    return "unmatched"




def _openmetrics_body() -> tuple[bytes, str]:
    try:
        from prometheus_client.openmetrics.exposition import (
            CONTENT_TYPE_LATEST as _OM_CT,
            generate_latest as _om_generate_latest,
        )
        return _om_generate_latest(registry), _OM_CT
    except Exception:
        return generate_latest(registry), CONTENT_TYPE_LATEST


def metrics_endpoint():
    from fastapi.responses import Response
    on_metrics_scrape()
    body, ctype = _openmetrics_body()
    return Response(content=body, media_type=ctype)



_metrics_httpd = None


def start_metrics_server():
    global _metrics_httpd
    if _metrics_httpd is not None:
        return
    if not metrics_enabled():
        return
    if not _PROMETHEUS_AVAILABLE:
        from src.kernel.config import log as _log
        _log.warning(
            "metrics: METRICS_ADDR=%s set but prometheus_client is unavailable in this "
            "process → /metrics serves an empty payload (silent). Install "
            "prometheus_client, or unset METRICS_ADDR; node-level /tmp series "
            "(grape_node_tmp_*) are still exported by the controller through the "
            "heartbeat sampler. (Issue #4445)", metrics_addr())

    from http.server import HTTPServer, BaseHTTPRequestHandler

    addr = metrics_addr()
    host, _, port = addr.rpartition(":")

    class _MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/metrics":
                on_metrics_scrape()
                want_om = "openmetrics" in (self.headers.get("Accept") or "").lower()
                body, ctype = _openmetrics_body() if want_om else (generate_latest(registry), CONTENT_TYPE_LATEST)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    try:
        _metrics_httpd = HTTPServer((host or "127.0.0.1", int(port or 9090)), _MetricsHandler)
    except OSError as _bind_err:
        from src.kernel.config import log as _log
        _log.warning(f"metrics server skipped: bind failed on {addr} ({_bind_err})")
        _metrics_httpd = None
        return

    import threading
    t = threading.Thread(target=_metrics_httpd.serve_forever, daemon=True)
    t.start()

    from src.kernel.config import log
    log.info(f"metrics server starting on {addr}")



_TASK_BUCKETS = (1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1200, 3600, 7200)

TASK_ENQUEUED = Counter(
    "grape_agent_task_enqueued_total",
    "Total agent tasks enqueued.",
    ["source", "runtime_mode"],
    registry=registry,
)

TASK_DISPATCHED = Counter(
    "grape_agent_task_dispatched_total",
    "Total agent tasks dispatched to a runtime.",
    ["source", "runtime_mode"],
    registry=registry,
)

TASK_TERMINAL = Counter(
    "grape_agent_task_terminal_total",
    "Total agent tasks that reached a terminal state.",
    ["source", "runtime_mode", "terminal_status"],
    registry=registry,
)

TASK_FAILED = Counter(
    "grape_agent_task_failed_total",
    "Total failed agent tasks by failure reason.",
    ["source", "runtime_mode", "failure_reason"],
    registry=registry,
)

TASK_QUEUE_WAIT = Histogram(
    "grape_agent_task_queue_wait_seconds",
    "Time agent tasks spent queued before dispatch.",
    ["source", "runtime_mode"],
    buckets=_TASK_BUCKETS,
    registry=registry,
)

TASK_QUEUE_STARVED = Counter(
    "grape_task_queue_starved_total",
    "Queued pool tasks whose tag+scope matched zero claimable engines (starved queue).",
    ["pool_tag", "repo_key"],
    registry=registry,
)

TASK_POOL_TAG_EMPTY = Counter(
    "grape_task_pool_tag_empty_total",
    "Queued pool tasks whose tag maps to zero engines (empty tag->engine set).",
    ["pool_tag", "repo_key", "reason"],
    registry=registry,
)

TASK_WAITING_CLAIM = Counter(
    "grape_task_waiting_claim_total",
    "Tasks stuck in dispatched-but-unclaimed / claimed-without-session past their timeout.",
    ["phase", "agent_type", "repo_key"],
    registry=registry,
)

_REPO_LEASE_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 45, 60)

REPO_DISPATCH_LEASE_WAIT = Histogram(
    "grape_repo_dispatch_lease_wait_seconds",
    "Seconds spent waiting for the repo-dispatch lease before enqueue succeeded or gave up.",
    ["repo"],
    buckets=_REPO_LEASE_BUCKETS,
    registry=registry,
)

REPO_DISPATCH_BUSY = Counter(
    "grape_repo_dispatch_busy_total",
    "Repo-dispatch lease waits that exhausted their budget (task enqueue busy).",
    ["repo"],
    registry=registry,
)

WEBHOOK_TOKEN_MISMATCH_TOTAL = Counter(
    "grape_webhook_token_mismatch_total",
    "Webhook requests rejected because the provided token did not match the managed repo secret.",
    ["repo"],
    registry=registry,
)

API_LATENCY_INSERT_FAILED_TOTAL = Counter(
    "grape_api_latency_insert_failed_total",
    "Frontend API latency report entries dropped during insert.",
    registry=registry,
)

RUNTIME_CREDENTIAL_REJECTED_TOTAL = Counter(
    "grape_runtime_credential_reject_by_reason",
    "Runtime API requests rejected because the provided rta_ credential was invalid or inactive.",
    ["reason"],
    registry=registry,
)

PLUGIN_MISSING_REPORT_METRIC = "grape_plugin_missing_report_total"

PLUGIN_MISSING_REPORT = Counter(
    PLUGIN_MISSING_REPORT_METRIC,
    "Agent report-missing submissions by result (submitted|degraded).",
    ["result"],
    registry=registry,
)

PLUGIN_AGENT_UNIMPLEMENTED_METRIC = "grape_plugin_agent_unimplemented_total"

PLUGIN_AGENT_UNIMPLEMENTED = Counter(
    PLUGIN_AGENT_UNIMPLEMENTED_METRIC,
    "Requests to plugin-agent paths this build does not implement (answered 501).",
    ["method"],
    registry=registry,
)

TASK_RUN_SECONDS = Histogram(
    "grape_agent_task_run_seconds",
    "Time agent tasks spent running before a terminal state.",
    ["source", "runtime_mode", "terminal_status"],
    buckets=_TASK_BUCKETS,
    registry=registry,
)

TASK_TOTAL_SECONDS = Histogram(
    "grape_agent_task_total_seconds",
    "Total time from agent task creation to terminal state.",
    ["source", "runtime_mode", "terminal_status"],
    buckets=_TASK_BUCKETS,
    registry=registry,
)

TASK_IN_PROGRESS = Gauge(
    "grape_agent_task_in_progress",
    "Current agent tasks dispatched by this process and not yet terminal.",
    ["source", "runtime_mode"],
    registry=registry,
)


ACP_STATE_DB_BYTES = Gauge(
    "grape_acp_state_db_bytes",
    "Largest hermes ACP state.db observed on a worker host.",
    ["host"],
    registry=registry,
)

ACP_STATE_DB_CLEANUP_TOTAL = Gauge(
    "grape_acp_state_db_cleanup_total",
    "Cumulative ACP state.db cleanup attempts by result.",
    ["host", "result"],
    registry=registry,
)

ACP_STATE_DB_BYTES_FREED_TOTAL = Gauge(
    "grape_acp_state_db_bytes_freed_total",
    "Cumulative bytes freed by ACP state.db cleanup.",
    ["host"],
    registry=registry,
)

ACP_RESUME_SKIPPED_TOTAL = Gauge(
    "grape_acp_resume_skipped_total",
    "Cumulative ACP resume attempts skipped because state.db stayed too large.",
    ["host"],
    registry=registry,
)

_acp_cleanup_results: dict[str, set] = {}


def collect_acp_state_db_metrics():
    try:
        import json as _json

        from src.domains.runtime import public as _rt_public
        rows = _rt_public.read_all_any("runtime_credentials_acp_state_rows")
    except Exception:
        return
    best: dict[str, tuple] = {}
    for row in rows or []:
        values = list(row) + [None] * 6
        device_name, name, db_bytes, cleanup_counts, freed, skipped = values[:6]
        host = str(device_name or name or "unknown")
        try:
            rank = float(db_bytes or 0)
        except (TypeError, ValueError):
            rank = 0.0
        current = best.get(host)
        if current is None or rank > current[0]:
            best[host] = (rank, cleanup_counts, freed, skipped)
    for host, (_db_bytes, cleanup_counts, freed, skipped) in best.items():
        ACP_STATE_DB_BYTES.labels(host=host).set(float(_db_bytes or 0))
        ACP_STATE_DB_BYTES_FREED_TOTAL.labels(host=host).set(float(freed or 0))
        ACP_RESUME_SKIPPED_TOTAL.labels(host=host).set(float(skipped or 0))
        counts = {}
        try:
            parsed = _json.loads(cleanup_counts or "{}")
            if isinstance(parsed, dict):
                counts = {str(k): int(v or 0) for k, v in parsed.items()}
        except (TypeError, ValueError):
            counts = {}
        known = _acp_cleanup_results.setdefault(host, set())
        known.update(counts)
        for result in known:
            ACP_STATE_DB_CLEANUP_TOTAL.labels(host=host, result=result).set(
                float(counts.get(result, 0)))



_VALID_SOURCES = frozenset({"chat", "issue", "webhook", "manual", "api", "vod", "autopilot", "other"})
_VALID_MODES = frozenset({"local", "remote", "unknown"})
_VALID_TERMINAL = frozenset({"completed", "failed", "cancelled"})


def _normalize_source(source: str) -> str:
    s = (source or "").strip().lower()
    return s if s in _VALID_SOURCES else "other"


def _normalize_mode(mode: str) -> str:
    m = (mode or "").strip().lower()
    return m if m in _VALID_MODES else "unknown"


def _normalize_terminal(status: str) -> str:
    s = (status or "").strip().lower()
    return s if s in _VALID_TERMINAL else "unknown"


def _runtime_mode(runtime_id: int) -> str:
    try:
        from src.domains.runtime.public import runtime_credential_id
        cid = runtime_credential_id(runtime_id)
        if cid is None:
            return "unknown"
        return "remote" if cid > 0 else "local"
    except Exception:
        return "unknown"



_in_progress_tracker: dict[str, dict] = {}


def record_task_enqueued(task_id: str, source: str, runtime_id: int):
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    TASK_ENQUEUED.labels(source=s, runtime_mode=m).inc()
    _in_progress_tracker[task_id] = {"source": s, "runtime_mode": m}


def record_task_dispatched(task_id: str, source: str, runtime_id: int, queue_wait_seconds: float = -1):
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    TASK_DISPATCHED.labels(source=s, runtime_mode=m).inc()
    if queue_wait_seconds >= 0:
        TASK_QUEUE_WAIT.labels(source=s, runtime_mode=m).observe(queue_wait_seconds)
    _in_progress_tracker[task_id] = {"source": s, "runtime_mode": m}


def record_task_terminal(task_id: str, source: str, runtime_id: int,
                         terminal_status: str, run_seconds: float = -1, total_seconds: float = -1):
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    ts = _normalize_terminal(terminal_status)
    TASK_TERMINAL.labels(source=s, runtime_mode=m, terminal_status=ts).inc()
    if run_seconds >= 0:
        TASK_RUN_SECONDS.labels(source=s, runtime_mode=m, terminal_status=ts).observe(run_seconds)
    if total_seconds >= 0:
        TASK_TOTAL_SECONDS.labels(source=s, runtime_mode=m, terminal_status=ts).observe(total_seconds)
    _in_progress_tracker.pop(task_id, None)


def record_task_failed(task_id: str, source: str, runtime_id: int, failure_reason: str = ""):
    s = _normalize_source(source)
    m = _normalize_mode(_runtime_mode(runtime_id))
    TASK_FAILED.labels(source=s, runtime_mode=m, failure_reason=failure_reason or "unknown").inc()


TASK_FAILURE_LAYER_TOTAL = Counter(
    "grape_agent_task_failure_layer_total",
    "Failed agent tasks split by classified failure layer and anomaly flag.",
    ["failure_layer", "anomaly"],
    registry=registry,
)

TASK_FAILURE_ANOMALY_TOTAL = Counter(
    "grape_agent_task_failure_anomaly_total",
    "Failure anomalies for daily review (egress_blocked without detail, "
    "unknown_termination misreport).",
    ["kind"],
    registry=registry,
)


def record_task_failure_layer(failure_layer: str = "other", anomaly: str = "none"):
    _layer = (str(failure_layer or "").strip() or "other")[:60]
    _anomaly = (str(anomaly or "").strip() or "none")[:60]
    TASK_FAILURE_LAYER_TOTAL.labels(failure_layer=_layer, anomaly=_anomaly).inc()
    if _anomaly != "none":
        TASK_FAILURE_ANOMALY_TOTAL.labels(kind=_anomaly).inc()


def record_task_queue_starved(pool_tag: str, repo_key: str) -> None:
    try:
        TASK_QUEUE_STARVED.labels(
            pool_tag=(pool_tag or "unknown"),
            repo_key=(repo_key or "unknown"),
        ).inc()
    except Exception:
        return


def record_task_pool_tag_empty(pool_tag: str, repo_key: str,
                               reason: str = "tag_map_empty") -> None:
    try:
        TASK_POOL_TAG_EMPTY.labels(
            pool_tag=(pool_tag or "unknown"),
            repo_key=(repo_key or "unknown"),
            reason=(reason or "tag_map_empty"),
        ).inc()
    except Exception:
        return


def record_task_waiting_claim(phase: str, agent_type: str, repo_key: str) -> None:
    try:
        TASK_WAITING_CLAIM.labels(
            phase=(phase or "unknown"),
            agent_type=(agent_type or "unknown"),
            repo_key=(repo_key or "unknown"),
        ).inc()
    except Exception:
        return


def record_repo_dispatch_lease_wait(repo_key: str, seconds: float):
    try:
        _repo = (repo_key or "").strip() or "unknown"
        _secs = float(seconds)
        if _secs < 0:
            return
        REPO_DISPATCH_LEASE_WAIT.labels(repo=_repo).observe(_secs)
    except Exception:
        return


def record_repo_dispatch_busy(repo_key: str):
    try:
        _repo = (repo_key or "").strip() or "unknown"
        REPO_DISPATCH_BUSY.labels(repo=_repo).inc()
    except Exception:
        return



LLM_TOKENS = Counter(
    "grape_llm_tokens_total",
    "Total LLM tokens by provider, model, and token type.",
    ["provider", "model", "token_type"],
    registry=registry,
)

LLM_REQUESTS = Counter(
    "grape_llm_request_total",
    "Total LLM usage reports by provider and model.",
    ["provider", "model"],
    registry=registry,
)


def record_llm_usage(provider: str, model: str, input_tokens: int, output_tokens: int, cache_tokens: int = 0):
    p = (provider or "unknown").strip().lower() or "unknown"
    m = (model or "unknown").strip().lower() or "unknown"
    if input_tokens > 0:
        LLM_TOKENS.labels(provider=p, model=m, token_type="input").inc(input_tokens)
    if output_tokens > 0:
        LLM_TOKENS.labels(provider=p, model=m, token_type="output").inc(output_tokens)
    if cache_tokens > 0:
        LLM_TOKENS.labels(provider=p, model=m, token_type="cache").inc(cache_tokens)
    LLM_REQUESTS.labels(provider=p, model=m).inc()



CONTRACT_GUARD_FAILURES_METRIC = "grape_contract_guard_failures_total"

ENV_VISIBILITY_BLOCKS = Counter(
    "grape_env_visibility_blocks_total",
    "Task claims refused by the env-visibility gate (worker-measured contract mismatch).",
    ["reason"],
    registry=registry,
)

SESSION_TOKEN_LEAKS = Counter(
    "grape_session_token_leaks_total",
    "Session token plaintext detected in task output (outcome=revoked|unverified).",
    ["outcome"],
    registry=registry,
)


def record_env_visibility_block(reason: str = "fail"):
    r = (reason or "fail").strip().lower()
    if r not in ("fail", "contract_fail"):
        r = "fail"
    ENV_VISIBILITY_BLOCKS.labels(reason=r).inc()


def record_session_token_leak(outcome: str = "revoked"):
    o = (outcome or "revoked").strip().lower()
    if o not in ("revoked", "unverified"):
        o = "unverified"
    SESSION_TOKEN_LEAKS.labels(outcome=o).inc()


CONTRACT_GUARD_OUTCOMES = ("degraded", "rebuild_failed")

CONTRACT_GUARD_FAILURES = Counter(
    CONTRACT_GUARD_FAILURES_METRIC,
    "Contract guard failure signals reported by workers: CLI contract cache "
    "degradation detected (outcome=degraded) or full-contract rebuild failed "
    "(outcome=rebuild_failed).",
    ["outcome"],
    registry=registry,
)


def record_contract_guard_failure(outcome: str, detail: str = ""):
    o = (outcome or "").strip().lower()
    if o not in CONTRACT_GUARD_OUTCOMES:
        o = "unknown"
    CONTRACT_GUARD_FAILURES.labels(outcome=o).inc()


RUNTIME_TAGS_PROBE_FAILURES_METRIC = "grape_runtime_tags_probe_failure_total"

RUNTIME_TAGS_PROBE_REASONS = ("id_missing", "unauthorized", "not_found", "no_tags", "other")

RUNTIME_TAGS_PROBE_FAILURES = Counter(
    RUNTIME_TAGS_PROBE_FAILURES_METRIC,
    "Runtime tags probe failure signals reported by workers, by host and reason: "
    "id_missing = worker has no valid runtime id (registration not backfilled), "
    "unauthorized = 401 on probe (config/ownership, not revocation), "
    "not_found = runtime row deleted or in re-derive window, "
    "no_tags = registered engine without any claimable tags, "
    "other = non-contract failure (e.g. HTTP 403/422) bucketed by the worker.",
    ["host", "reason"],
    registry=registry,
)


ENGINE_PROBE_FAILURES_METRIC = "grape_engine_probe_failure_total"

ENGINE_PROBE_REASONS = ("cli_missing", "enospc", "edquot", "disk_io_error", "other")

ENGINE_PROBE_FAILURES = Counter(
    ENGINE_PROBE_FAILURES_METRIC,
    "Runtime backend capability probe failures classified by terminal/transient reason: "
    "cli_missing = engine CLI permanently absent (terminal), others are transient.",
    ["host", "reason"],
    registry=registry,
)


def record_engine_probe_failure(reason: str = "other", host: str | None = None) -> None:
    r = (reason or "").strip().lower()
    if r not in ENGINE_PROBE_REASONS:
        r = "other"
    h = (str(host or "").strip()[:120]) or _metric_host()
    ENGINE_PROBE_FAILURES.labels(host=h, reason=r).inc()


def _metric_host() -> str:
    import socket
    try:
        return (socket.gethostname() or "").strip()[:120] or "unknown"
    except Exception:
        return "unknown"


ENGINE_INSTALL_DENIED_METRIC = "grape_engine_install_denied_total"

ENGINE_INSTALL_DENIED = Counter(
    ENGINE_INSTALL_DENIED_METRIC,
    "Engine claim denials because the remote runtime reports installed=0 "
    "(shadow counter for the installed gate).",
    registry=registry,
)


def record_engine_install_denied() -> None:
    ENGINE_INSTALL_DENIED.inc()


NO_PROGRESS_SCAN_FAILURES_METRIC = "grape_no_progress_scan_failures_total"

NO_PROGRESS_SCAN_FAILURES = Counter(
    NO_PROGRESS_SCAN_FAILURES_METRIC,
    "No-progress detection scan failures reported by the runtime scheduler.",
    registry=registry,
)


NO_PROGRESS_REDISPATCH_TOTAL_METRIC = "grape_runtime_no_progress_redispatch_total"

NO_PROGRESS_REDISPATCH_TOTAL = Counter(
    NO_PROGRESS_REDISPATCH_TOTAL_METRIC,
    "No-progress tasks re-dispatched after a stall, labelled by whether the engine switched.",
    ["engine_switched"],
    registry=registry,
)

NO_PROGRESS_REDISPATCH_SUCCESS_RATIO_METRIC = \
    "grape_runtime_no_progress_redispatch_success_ratio"

NO_PROGRESS_REDISPATCH_SUCCESS_RATIO = Gauge(
    NO_PROGRESS_REDISPATCH_SUCCESS_RATIO_METRIC,
    "Share of re-dispatched no-progress tasks that later reached status=completed.",
    registry=registry,
)


def record_no_progress_redispatch(engine_switched: bool = False) -> None:
    NO_PROGRESS_REDISPATCH_TOTAL.labels(
        engine_switched="1" if engine_switched else "0").inc()


def set_no_progress_redispatch_success_ratio(ratio) -> None:
    try:
        value = max(0.0, float(ratio))
    except (TypeError, ValueError):
        value = 0.0
    NO_PROGRESS_REDISPATCH_SUCCESS_RATIO.set(value)



ENV_EXTRA_PLAINTEXT_ROWS_METRIC = "grape_env_extra_plaintext_rows_total"

ENV_EXTRA_PLAINTEXT_OUTCOMES = (
    "healed", "heal_skipped", "report_only", "heal_failed", "unparseable", "write_refused")

ENV_EXTRA_PLAINTEXT_ROWS = Counter(
    ENV_EXTRA_PLAINTEXT_ROWS_METRIC,
    "agent_tasks.env_extra 存量明文行事件：healed（就地自愈成功）/ heal_skipped"
    "（行已被并发处理，按收敛计）/ report_only（report 策略或无行 id，按设计不自愈）/"
    " heal_failed（自愈失败）/ unparseable（坏值）/ write_refused（写侧拒绝明文回落）。",
    ["outcome"],
    registry=registry,
)

ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC = "grape_env_extra_plaintext_rows_remaining"

ENV_EXTRA_PLAINTEXT_ROWS_GAUGE = Gauge(
    ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC,
    "当前 agent_tasks.env_extra 中「非空且非 enc:v1:」的明文行数；周期增量重加密"
    "（Issue #4444）修复后应恒为 0。",
    registry=registry,
)


def set_env_extra_plaintext_rows(count) -> None:
    try:
        value = max(0, int(count))
    except (TypeError, ValueError):
        value = 0
    ENV_EXTRA_PLAINTEXT_ROWS_GAUGE.set(value)


def record_runtime_tags_probe_failure(host: str, reason: str, detail: str = ""):
    h = (host or "").strip()[:120] or "unknown"
    r = (reason or "").strip().lower()
    if r not in RUNTIME_TAGS_PROBE_REASONS:
        r = "unknown"
    RUNTIME_TAGS_PROBE_FAILURES.labels(host=h, reason=r).inc()


def record_no_progress_scan_failure():
    NO_PROGRESS_SCAN_FAILURES.inc()
def record_env_extra_plaintext_row(outcome: str = "heal_failed"):
    o = (outcome or "").strip().lower()
    if o not in ENV_EXTRA_PLAINTEXT_OUTCOMES:
        o = "unknown"
    ENV_EXTRA_PLAINTEXT_ROWS.labels(outcome=o).inc()



ENV_EXTRA_DECRYPT_FAILURES_METRIC = "grape_env_extra_decrypt_failures_total"

ENV_EXTRA_DECRYPT_FAILURE_CODES = ("env_extra_unknown_kid", "env_extra_decrypt_failed")

ENV_EXTRA_DECRYPT_FAILURES = Counter(
    ENV_EXTRA_DECRYPT_FAILURES_METRIC,
    "agent_tasks.env_extra decrypt failures handled as empty env, by code and kid: "
    "env_extra_unknown_kid = envelope kid missing from the local key ring (kid=dev rows "
    "are sealed with the public built-in constant and never decryptable), "
    "env_extra_decrypt_failed = other decrypt errors. Tasks silently continue with an "
    "empty env; credentials must be re-issued (Issue #4367).",
    ["code", "kid"],
    registry=registry,
)


REPO_CREDENTIAL_DECRYPT_FAILURES_METRIC = "grape_repo_credential_decrypt_failures_total"

REPO_CREDENTIAL_DECRYPT_FAILURES = Counter(
    REPO_CREDENTIAL_DECRYPT_FAILURES_METRIC,
    "Repo/webhook credential field decrypt failures handled as empty, by field/provider. "
    "Increase after keyring change means tokens/webhook secrets are being read as unset.",
    ["field", "provider"],
    registry=registry,
)


def record_repo_credential_decrypt_failure(field: str = "unknown", provider: str = "unknown"):
    f = (field or "").strip()[:40] or "unknown"
    p = (provider or "").strip().lower()[:40] or "unknown"
    REPO_CREDENTIAL_DECRYPT_FAILURES.labels(field=f, provider=p).inc()


def record_env_extra_decrypt_failure(code: str = "env_extra_decrypt_failed", kid: str = ""):
    c = (code or "").strip().lower()
    if c not in ENV_EXTRA_DECRYPT_FAILURE_CODES:
        c = "unknown"
    k = (kid or "").strip()[:40] or "unknown"
    ENV_EXTRA_DECRYPT_FAILURES.labels(code=c, kid=k).inc()



RUNTIME_ENV_CONTRACT_MISSING_METRIC = "grape_runtime_env_contract_missing_total"

RUNTIME_ENV_CONTRACT_MISSING = Counter(
    RUNTIME_ENV_CONTRACT_MISSING_METRIC,
    "Runtime env contract variables still missing after the fallback chain, by "
    "backend / agent_type / variable name. Increase => issue tasks are running with a "
    "degraded env (missing GRAPE_ISSUE_ID / GRAPE_WORK_BRANCH / ACCOUNT).",
    ["backend", "agent_type", "var"],
    registry=registry,
)


RUNTIME_ENV_CONTRACT_NOT_APPLICABLE_METRIC = "grape_runtime_env_contract_not_applicable_total"

RUNTIME_ENV_CONTRACT_NOT_APPLICABLE = Counter(
    RUNTIME_ENV_CONTRACT_NOT_APPLICABLE_METRIC,
    "Runtime env contract variables judged structurally not applicable (PR pseudo card / "
    "repo without scene branch), by backend / agent_type / variable name. Compare with "
    "grape_runtime_env_contract_missing_total: a sudden rise here can indicate a real "
    "lookup failure being graded as not applicable.",
    ["backend", "agent_type", "var"],
    registry=registry,
)


def _runtime_env_contract_labels(backend: str = "", agent_type: str = "",
                                 var: str = "") -> tuple:
    b = (backend or "").strip().lower()[:40] or "unknown"
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    v = (var or "").strip().upper()[:48] or "UNKNOWN"
    return b, a, v


def record_runtime_env_contract_missing(backend: str = "", agent_type: str = "",
                                        var: str = ""):
    RUNTIME_ENV_CONTRACT_MISSING.labels(
        *(_runtime_env_contract_labels(backend, agent_type, var))).inc()


def record_runtime_env_contract_not_applicable(backend: str = "", agent_type: str = "",
                                               var: str = ""):
    RUNTIME_ENV_CONTRACT_NOT_APPLICABLE.labels(
        *(_runtime_env_contract_labels(backend, agent_type, var))).inc()



RUNTIME_AUTH_READY_METRIC = "grape_runtime_auth_ready_total"

RUNTIME_AUTH_READY = Counter(
    RUNTIME_AUTH_READY_METRIC,
    "Runtime GRAPE_AUTH_READY publication outcomes, by backend / agent_type / "
    "credential channel / reason. Increase with reason!=ok => tasks run without a "
    "usable credential channel (Issue #6562).",
    ["backend", "agent_type", "channel", "reason"],
    registry=registry,
)


def record_runtime_auth_ready(backend: str = "", agent_type: str = "",
                              channel: str = "", reason: str = "") -> None:
    b = (backend or "").strip().lower()[:40] or "unknown"
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    c = (channel or "").strip().lower()[:16] or "unknown"
    r = (reason or "").strip().lower()[:32] or "unknown"
    RUNTIME_AUTH_READY.labels(backend=b, agent_type=a, channel=c, reason=r).inc()



QA_DELIVERY_ENV_BUILD_FAILED_METRIC = "grape_qa_delivery_env_build_failed_total"

QA_DELIVERY_ENV_BUILD_FAILED = Counter(
    QA_DELIVERY_ENV_BUILD_FAILED_METRIC,
    "QA delivery env assembly failures (Issue #4423), by agent_type. The four "
    "GRAPE_CASE_DIR / GRAPE_DELIVERY_REF / GRAPE_DELIVERY_SHA / GRAPE_DELIVERY_WORKSPACE "
    "keys were NOT injected into the inspector task env; the task keeps running without "
    "a delivery baseline input. Increase => silent degradation of the QA delivery guard.",
    ["agent_type"],
    registry=registry,
)


def record_qa_delivery_env_build_failed(agent_type: str = ""):
    a = (agent_type or "").strip().lower()[:40] or "unknown"
    QA_DELIVERY_ENV_BUILD_FAILED.labels(agent_type=a).inc()



DB_THREADS_CONNECTED = Gauge(
    "grape_db_threads_connected",
    "MySQL Threads_connected: current connected threads.",
    registry=registry,
)

DB_THREADS_RUNNING = Gauge(
    "grape_db_threads_running",
    "MySQL Threads_running: active threads executing queries.",
    registry=registry,
)

DB_THREADS_CREATED = Counter(
    "grape_db_threads_created_total",
    "MySQL Threads_created: total threads created since server start.",
    registry=registry,
)

DB_THREADS_CACHED = Gauge(
    "grape_db_threads_cached",
    "MySQL Threads_cached: threads in the thread cache.",
    registry=registry,
)

DB_MAX_USED_CONNECTIONS = Gauge(
    "grape_db_max_used_connections",
    "MySQL Max_used_connections: HISTORICAL PEAK of simultaneous connections since server "
    "start. NOT the configured limit — do not use it as an alert denominator (see "
    "grape_db_max_connections).",
    registry=registry,
)

DB_MAX_CONNECTIONS = Gauge(
    "grape_db_max_connections",
    "MySQL max_connections: the configured connection ceiling (SHOW VARIABLES). "
    "Use this as the denominator for pool-usage alerts.",
    registry=registry,
)

DB_ABORTED_CONNECTS = Counter(
    "grape_db_aborted_connects_total",
    "MySQL Aborted_connects: failed connection attempts.",
    registry=registry,
)

DB_MDL_WAITING_SESSIONS = Gauge(
    "grape_db_mdl_waiting_sessions",
    "MySQL sessions currently in state 'Waiting for table metadata lock' "
    "(information_schema.processlist). >0 means a DDL (or lock holder) is blocking "
    "MDL acquisition for all new sessions on that table (Issue #4501).",
    registry=registry,
)

DB_MDL_MAX_WAIT_SECONDS = Gauge(
    "grape_db_mdl_max_wait_seconds",
    "Longest time (s) among sessions waiting for table metadata lock "
    "(MAX(processlist.time) of MDL waiters, Issue #4501).",
    registry=registry,
)

_COUNTER_LAST: dict = {}


def _inc_by_delta(counter, name: str, value: int) -> None:
    prev = _COUNTER_LAST.get(name)
    if prev is None or value < prev:
        counter.inc(value)
    else:
        counter.inc(value - prev)
    _COUNTER_LAST[name] = value


def _collect_mdl_queue_metrics():
    """采集 processlist 中 MDL 等待会话数与最长等待时长（锁外只读连接，失败静默）。"""
    from src.kernel import db_registry
    try:
        with db_registry.cursor_for("insight", hold_process_lock=False) as c:
            c.execute(
                "SELECT COUNT(*), COALESCE(MAX(time), 0) "
                "FROM information_schema.processlist "
                "WHERE state LIKE '%metadata lock%'")
            _row = c.fetchone()
            if _row:
                DB_MDL_WAITING_SESSIONS.set(int(_row[0] or 0))
                DB_MDL_MAX_WAIT_SECONDS.set(float(_row[1] or 0))
    except Exception as _e:
        from src.kernel.config import log as _mdl_log
        _mdl_log.debug(f"mysql mdl queue probe skipped: {_e}")


def collect_mysql_metrics():
    """采集 MySQL SHOW STATUS 指标，同时采集 processlist 中 MDL 排队判据。

    仅 MySQL 后端时有效；SQLite 后端跳过。MDL 判据走锁外只读连接，失败静默，
    不影响其余 MySQL 指标。
    """
    try:
        from src.kernel.session_manager import _is_mysql_backend
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        if not _is_mysql_backend():
            return
        with db_lock:
            c = db.cursor()
            c.execute("SHOW STATUS WHERE Variable_name IN "
                      "('Threads_connected','Threads_running','Threads_created',"
                      "'Threads_cached','Max_used_connections','Aborted_connects')")
            for row in c.fetchall():
                name, value = row[0], int(row[1])
                if name == "Threads_connected":
                    DB_THREADS_CONNECTED.set(value)
                elif name == "Threads_running":
                    DB_THREADS_RUNNING.set(value)
                elif name == "Threads_created":
                    _inc_by_delta(DB_THREADS_CREATED, name, value)
                elif name == "Threads_cached":
                    DB_THREADS_CACHED.set(value)
                elif name == "Max_used_connections":
                    DB_MAX_USED_CONNECTIONS.set(value)
                elif name == "Aborted_connects":
                    _inc_by_delta(DB_ABORTED_CONNECTS, name, value)
            try:
                c.execute("SHOW VARIABLES WHERE Variable_name='max_connections'")
                _r = c.fetchone()
                if _r and _r[1] is not None:
                    DB_MAX_CONNECTIONS.set(int(_r[1]))
            except Exception:
                pass
        _collect_mdl_queue_metrics()
    except Exception:
        pass



import threading as _threading

_sampler_cache: dict = {"snapshot": None, "taken_at": 0}
_sampler_lock = _threading.Lock()
_SAMPLER_CACHE_TTL = 8


def _stuck_minutes() -> int:
    from src.kernel.config import get_stuck_threshold_minutes
    return get_stuck_threshold_minutes()


def _no_progress_minutes() -> int:
    from src.kernel.config import get_task_no_progress_threshold_minutes
    return get_task_no_progress_threshold_minutes()


_Gauge = Gauge

SAMPLER_TASK_QUEUED = _Gauge(
    "grape_task_queued",
    "Current agent_tasks rows in queued status. Sampled from DB.",
    ["source"],
    registry=registry,
)

SAMPLER_TASK_RUNNING = _Gauge(
    "grape_task_running",
    "Current agent_tasks rows in dispatched/running status. Sampled from DB.",
    ["source"],
    registry=registry,
)

SAMPLER_TASK_STUCK = _Gauge(
    "grape_task_stuck",
    "Current running agent_tasks beyond the derived stuck threshold with no recent progress. Sampled from DB.",
    ["source"],
    registry=registry,
)

SAMPLER_RUNTIME_ONLINE = _Gauge(
    "grape_runtime_online",
    "Count of agent_runtimes with last_seen_at within heartbeat window. Sampled from DB.",
    ["mode"],
    registry=registry,
)

SAMPLER_IN_PROGRESS = _Gauge(
    "grape_task_in_progress",
    "Current agent_tasks dispatched+running. Sampled from DB.",
    registry=registry,
)


_known_sources: set[str] = set()


def _apply_source_gauges(queued: dict, running: dict, stuck: dict) -> set[str]:
    _known_sources.update(set(queued) | set(running) | set(stuck))
    for src in _known_sources:
        SAMPLER_TASK_QUEUED.labels(source=src).set(queued.get(src, 0))
        SAMPLER_TASK_RUNNING.labels(source=src).set(running.get(src, 0))
        SAMPLER_TASK_STUCK.labels(source=src).set(stuck.get(src, 0))
    return set(_known_sources)


def collect_business_sampler():
    import time as _time

    now = _time.time()
    with _sampler_lock:
        snap = _sampler_cache["snapshot"]
        if snap is not None and now - _sampler_cache["taken_at"] < _SAMPLER_CACHE_TTL:
            return

    try:
        from src.domains.runtime import public as runtime_public
        from src.domains.runtime.public import derive_runtime_health
        from datetime import datetime, timezone, timedelta

        now_ts = _time.time()
        stuck_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=_stuck_minutes())).isoformat()
        progress_cutoff = (datetime.now(timezone.utc) - timedelta(
            minutes=_no_progress_minutes())).isoformat()

        snap = runtime_public.task_sampler_snapshot_any(stuck_cutoff, progress_cutoff)
        queued_by_source = snap["queued"]
        running_by_source = snap["running"]
        stuck_by_source = snap["stuck"]

        online_local = 0
        online_remote = 0
        for r in snap["runtimes"]:
            h = derive_runtime_health(r[0] or "offline", r[1], now_ts)
            if h == "online":
                if (r[2] or 0) > 0:
                    online_remote += 1
                else:
                    online_local += 1

        _apply_source_gauges(queued_by_source, running_by_source, stuck_by_source)

        SAMPLER_RUNTIME_ONLINE.labels(mode="local").set(online_local)
        SAMPLER_RUNTIME_ONLINE.labels(mode="remote").set(online_remote)

        in_progress = sum(running_by_source.values())
        SAMPLER_IN_PROGRESS.set(in_progress)

        with _sampler_lock:
            _sampler_cache["snapshot"] = {
                "queued": queued_by_source,
                "running": running_by_source,
                "stuck": stuck_by_source,
                "online_local": online_local,
                "online_remote": online_remote,
                "in_progress": in_progress,
            }
            _sampler_cache["taken_at"] = now
    except Exception:
        pass


OBS_ROLLUP_LAG_MINUTES = Gauge(
    "obs_rollup_lag_minutes",
    "Minutes between now and the newest obs_metric_rollup bucket (read-side lag).",
    registry=registry,
)

OBS_ROLLUP_AVAILABLE = Gauge(
    "obs_rollup_available",
    "1 when the insight rollup owner DB is readable from this process, else 0.",
    registry=registry,
)

OBS_ROLLUP_USAGE_FETCH_SECONDS = Histogram(
    "obs_rollup_usage_fetch_duration_seconds",
    "Time spent reading obs_llm_usage rows for one rollup fetch, by resolution.",
    ["resolution"],
    registry=registry,
)

OBS_ROLLUP_USAGE_FETCH_ROWS = Counter(
    "obs_rollup_usage_fetch_rows",
    "Rows returned by rollup fetches of obs_llm_usage, by resolution.",
    ["resolution"],
    registry=registry,
)


def collect_rollup_metrics():
    try:
        from src.domains.insight.observability import metric_rollup as _mr
        status = _mr.rollup_status()
        OBS_ROLLUP_AVAILABLE.set(1 if status.get("available") else 0)
        lag = status.get("lag_minutes")
        if lag is not None:
            OBS_ROLLUP_LAG_MINUTES.set(float(lag))
    except Exception:
        pass


_log = logging.getLogger("devops-bot")
_ROTATION_PENDING_WARN_INTERVAL_SECONDS = 300.0
_rotation_pending_warn_last: float | None = None


def _refresh_security_rotation_pending() -> None:
    global _rotation_pending_warn_last
    stage = "rotation_status"
    try:
        from src.kernel.security_rotation import rotation_status
        status = rotation_status()
        stage = "record_pending_status"
        from src.kernel.security_rotation_metrics import record_pending_status
        record_pending_status(status)
    except Exception as exc:
        now = time.monotonic()
        if (_rotation_pending_warn_last is not None
                and now - _rotation_pending_warn_last < _ROTATION_PENDING_WARN_INTERVAL_SECONDS):
            return
        _rotation_pending_warn_last = now
        _log.warning(
            "security rotation pending metrics refresh failed at %s: %s: %s",
            stage, type(exc).__name__, exc,
        )


def on_metrics_scrape():
    collect_mysql_metrics()
    collect_business_sampler()
    collect_acp_state_db_metrics()
    collect_rollup_metrics()
    collect_process_memory()
    collect_process_fd()
    collect_tmp_usage()
    collect_codearts_tasks_metrics()
    collect_proc_orphan_metrics()
    collect_vcs_legacy_auth_metrics()
    collect_node_policy_metrics()
    collect_node_disk()
    collect_orphan_processes()
    collect_sandbox_worker_job_metrics()
    collect_context_metrics()
    _refresh_security_rotation_pending()

from src.kernel.security_rotation_metrics import install as _install_security_rotation_metrics
from src.kernel.endpoint_guard_metrics import install as _install_endpoint_guard_metrics
from src.kernel.account_mirror_metrics import install as _install_account_mirror_metrics
from src.kernel.ttl_cache_metrics import install as _install_ttl_cache_metrics

_install_security_rotation_metrics(registry)
_install_endpoint_guard_metrics(registry)
_install_account_mirror_metrics(registry)
_install_ttl_cache_metrics(registry)

# Issue #7692: issue backfill batch/item metrics.
ISSUE_BACKFILL_BATCH = Counter(
    "grape_issue_backfill_batch_total",
    "Issue backfill batch lifecycle events.",
    ["status"],
    registry=registry,
)

ISSUE_BACKFILL_ITEM = Counter(
    "grape_issue_backfill_item_total",
    "Issue backfill per-item outcomes.",
    ["status"],
    registry=registry,
)

ISSUE_BACKFILL_STALE_RECLAIMED = Counter(
    "grape_issue_backfill_stale_reclaimed_total",
    "Issue backfill stale batches reclaimed (zombie heartbeat timeout).",
    registry=registry,
)

# Issue #7705: engine session lifecycle metrics.
ENGINE_SESSION = Counter(
    "grape_engine_session_total",
    "Engine session lifecycle events.",
    ["status"],
    registry=registry,
)
