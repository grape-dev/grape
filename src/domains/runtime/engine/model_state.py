
from src.kernel.task_states import ACTIVE_TASK_STATUSES, TERMINAL_TASK_STATUSES

MODEL_PENDING_TASK_STATES = frozenset(ACTIVE_TASK_STATUSES)
MODEL_INTERRUPTED_TASK_STATES = frozenset(TERMINAL_TASK_STATUSES) - {"completed"}


def _canonical_engine_key(name: str) -> str:
    from src.domains.runtime.engine.descriptor import get_registry
    n = (name or "").strip().lower()
    if not n:
        return ""
    reg = get_registry()
    exact = reg.get(n)
    if exact is not None:
        return exact["canonical"]
    best_key = ""
    best_val = ""
    for canonical, desc in reg.all().items():
        for candidate in [canonical, *desc.get("aliases", [])]:
            if n.startswith(candidate) and len(candidate) > len(best_key):
                best_key, best_val = candidate, canonical
    return best_val if best_key else ""


def engine_model_state(task_status: str, task_id: str, models: list,
                       engine_name: str, usage_present: bool = False) -> str:
    if models:
        return "collected"
    if usage_present:
        return "no_model"
    if not task_id or not task_status:
        return "unknown"
    if task_status in MODEL_PENDING_TASK_STATES:
        return "pending"
    if not engine_name:
        return "unknown"
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        _key = _canonical_engine_key(engine_name)
        if not _key or reg.get(_key) is None:
            return "unknown"
        mode = reg.usage_mode(_key)
    except Exception as _e:
        import logging as _logging
        _logging.getLogger("engine.model_state").debug(
            "usage_mode lookup failed for %s: %s", engine_name, _e)
        return "unknown"
    if mode in ("", "none"):
        return "unsupported"
    return "interrupted" if task_status in MODEL_INTERRUPTED_TASK_STATES else "missing"
