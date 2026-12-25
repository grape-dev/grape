
TERMINAL_TASK_STATUSES = ("completed", "failed", "cancelled", "timeout_failed", "blocked")
ACTIVE_TASK_STATUSES = ("queued", "dispatched", "running", "pending_self_report")
SLOT_OCCUPYING_TASK_STATUSES = tuple(s for s in ACTIVE_TASK_STATUSES if s != "queued")

SUPERSEDED_TASK_STATUS = "cancelled"
SUPERSEDED_ERROR_CODE = "DISPATCH_COMPENSATION_SUPERSEDED"
