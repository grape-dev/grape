import importlib

_LAZY = {
    "AgentRuntime": (".base", "AgentRuntime"),
    "OpencodeRuntime": (".opencode", "OpencodeRuntime"),
    "CodeArtsRuntime": (".codearts", "CodeArtsRuntime"),
    "CodexRuntime": (".codex", "CodexRuntime"),
    "DshRuntime": (".dsh", "DshRuntime"),
    "AtomCodeRuntime": (".atomcode", "AtomCodeRuntime"),
    "_RUNTIMES": (".registry", "_RUNTIMES"),
    "register_runtime": (".registry", "register_runtime"),
    "get_runtime": (".registry", "get_runtime"),
    "discover_runtimes": (".registry", "discover_runtimes"),
    "validate_registration_model": (".registry", "validate_registration_model"),
    "stream_runtime": (".executor", "stream_runtime"),
    "stream_agent": (".executor", "stream_agent"),
    "stream_opencode": (".executor", "stream_opencode"),
    "consume_stream_async": (".executor", "consume_stream_async"),
    "enqueue_task": (".service", "enqueue_task"),
    "claim": (".service", "claim"),
    "get_task": (".service", "get_task"),
    "update_task_status": (".service", "update_task_status"),
    "cancel_task": (".service", "cancel_task"),
    "report_messages": (".service", "report_messages"),
    "report_progress": (".service", "report_progress"),
    "complete_task": (".service", "complete_task"),
    "fail_task": (".service", "fail_task"),
    "get_execution_mode": (".service", "get_execution_mode"),
    "set_execution_mode": (".service", "set_execution_mode"),
    "runtime_credential_id": (".service", "runtime_credential_id"),
    "runtime_execution_kind": (".service", "runtime_execution_kind"),
    "enqueue_async_report": (".service", "enqueue_async_report"),
    "start_report_ingestion_loop": (".service", "start_report_ingestion_loop"),
    "wait_task_terminal": (".service", "wait_task_terminal"),
    "load_engine_selection": (".engine_select", "load_engine_selection"),
    "pick_engine": (".engine_select", "pick_engine"),
    "resolve_default_engine": (".engine_select", "resolve_default_engine"),
    "query_engines": (".engine_select", "query_engines"),
    "resolve_local_engine": (".engine_select", "resolve_local_engine"),
    "engine_name": (".engine_select", "engine_name"),
}


def __getattr__(name):
    spec = _LAZY.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr = spec
    mod = importlib.import_module(mod_name, __name__)
    value = getattr(mod, attr)
    globals()[name] = value
    return value


def __dir__():
    return sorted(_LAZY)
