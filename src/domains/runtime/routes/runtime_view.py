import importlib

from fastapi import APIRouter

from src.domains.runtime.routes.runtime_id_validation import RuntimeIdGuardRoute

view_router = APIRouter(prefix="/api/runtime", tags=["runtime"],
                        route_class=RuntimeIdGuardRoute)


def _register_runtime_views() -> None:
    from src.domains.runtime.routes import runtime as _rt

    _view_endpoints = [
        ("get", "/admin/event-bus", "event_bus_debug", dict(
            operation_id="runtime_event_bus", summary="Event bus debug")),
        ("get", "/admin/machine-health", "machine_health_overview", dict(
            operation_id="runtime_machine_health",
            summary="Machine health overview",
            description=(
                "Machine health overview for all engines: {runtime_id, name, health_score, "
                "total_tasks, failed_tasks, consecutive_failures, failure_rate, "
                "health_abnormal, health_reason, last_failure_at, ...}. Issue #498: "
                "health_abnormal/health_reason expose the unified abnormality verdict "
                "(heartbeat_lost > consecutive_failures > low_score) with small-sample "
                "exemption and failure decay self-heal."))),
        ("get", "/admin/machine-health/{runtime_id}", "machine_health_detail", dict(
            operation_id="runtime_machine_health_detail",
            summary="Single runtime health detail",
            description=(
                "Health detail for a single engine. Issue #498: includes "
                "health_abnormal/health_reason (unified verdict), failed_tasks_effective "
                "(decayed-window failures) and last_failure_at for self-heal observability."))),
        ("get", "/tasks/{task_id}/status", "get_task_status", dict(
            operation_id="runtime_task_status",
            summary="Task status polling",
            description=(
                "Task status polling (chat front-end D5 typewriter fallback). Issue #539: "
                "also the authorized query path referenced by pipeline segment "
                "output.task_ref.query_path — returns full result_text for authorized "
                "callers; pipeline summaries only carry a redacted result_ref summary."))),
        ("get", "/runtimes/{runtime_id}/tasks", "list_runtime_tasks", dict(
            operation_id="runtime_tasks_list",
            summary="List runtime tasks",
            description=(
                "Tasks of a device (front-end device view). Issue #8137: each row carries "
                "`skill_bound` (bool) and `event_type` (task type / domain, e.g. "
                "`autopilot_event`); an empty `skill` with `skill_bound=false` and a "
                "non-empty `event_type` is a skill-less automation task, an empty "
                "`event_type` means the task record carries no task-type metadata."))),
        ("get", "/runtimes/{runtime_id}/sessions", "list_runtime_sessions", dict(
            operation_id="runtime_sessions_list",
            summary="List runtime sessions",
            description=(
                "Engine sessions filtered by agent_tasks.runtime_id; only sessions "
                "with matching tasks are returned."))),
        ("get", "/credentials/{cid}/tasks", "list_credential_tasks", dict(
            operation_id="runtime_credential_tasks",
            summary="Tasks aggregated by credential",
            description=(
                "Tasks aggregated by credential across all its engine instances. "
                "Issue #8137: rows carry the same `skill_bound`/`event_type` fields as the "
                "runtime task list, so an empty `skill` is distinguishable from missing "
                "task-type metadata."))),
        ("get", "/install", "runtime_install_script", {}),
        ("get", "/install.ps1", "runtime_install_script_ps1", {}),
        ("get", "/start-worker.ps1", "runtime_start_worker_script_ps1", {}),
        ("get", "/grape-worker.tar.gz", "runtime_worker_package_public", {}),
        ("get", "/engine-onboarding", "runtime_engine_onboarding", dict(
            operation_id="runtime_engine_onboarding",
            summary="Engine onboarding",
            description="Returns runtime/worker engine onboarding info for a repo.")),
        ("get", "/runtimes/{runtime_id}/role-tags", "get_runtime_tags", dict(
            operation_id="runtime_role_tags",
            summary="Runtime role tags",
            description="Role tags of an engine (web admin view).")),
        ("put", "/runtimes/{runtime_id}/tags", "set_runtime_tags", dict(
            operation_id="runtime_tags_set",
            summary="Set role tags",
            description=(
                "Sets an engine's role tags (mutual-exclusion applied). "
                "engine_capabilities is the single source; agent_tags is the derived cache. "
                "Write is restricted to the credential owner (user/org owner+admin) "
                "or platform admin (Issue #3396)."))),
        ("put", "/runtimes/{runtime_id}/broadcast", "set_runtime_broadcast", dict(
            operation_id="runtime_broadcast_set",
            summary="Set broadcast participation",
            description=(
                "Sets whether an engine participates in the broadcast pool (Issue #5326). "
                "Disabled engines stop claiming pool tasks (claim/claim_by_tag, runtime_id=0) "
                "but still receive task-level bound/directed work. Write permission is the "
                "same layered check as role-tag editing (require_runtime_owner_or_admin)."))),
        ("put", "/runtimes/{runtime_id}/max-concurrent", "set_runtime_max_concurrent", dict(
            operation_id="runtime_max_concurrent_set",
            summary="Set max concurrent",
            description="Sets the engine-level max concurrency.")),
        ("get", "/scene-tags", "list_scene_tags", dict(
            operation_id="runtime_scene_tags_list",
            summary="List scene tags",
            description=(
                "All scenes and their available role tags for the scene picker: "
                "[{name, display_name, roles: [...]}]."))),
        ("get", "/runtimes/{runtime_id}/scene-tags", "get_runtime_scene_tags", dict(
            operation_id="runtime_scene_tags_get",
            summary="Runtime scene tags",
            description="Scene tags of an engine.")),
        ("put", "/runtimes/{runtime_id}/scene-tags", "set_runtime_scene_tags", dict(
            operation_id="runtime_scene_tags_set",
            summary="Set runtime scene tags",
            description=(
                "Sets an engine's scene tags (metadata constraining selectable role tags)."))),
        ("put", "/runtimes/{runtime_id}/alias", "set_runtime_alias", dict(
            operation_id="runtime_alias_set",
            summary="Set runtime alias",
            description="Sets an engine alias; an empty string clears it.")),
    ]
    for method, path, func_name, kwargs in _view_endpoints:
        fn = getattr(_rt, func_name, None)
        if fn is None:
            continue
        decorator = getattr(view_router, method)
        decorator(path, **kwargs)(fn)


_register_runtime_views()

router = view_router
