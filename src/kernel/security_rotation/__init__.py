# ruff: noqa: F401
"""安全密钥轮换（包入口）。

原 ``security_rotation.py`` 按职责拆为 policy/plan/shared/storage/results/status/engine/scheduler 子模块；
本文件仅做公共 API 与历史私有符号导出，不放置业务逻辑。
"""
from __future__ import annotations

import os
import secrets

from . import hooks as _hooks

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover
    fcntl = None

from .contract import RotationError
from .contract import _coerce_now
from .contract import _iso
from .contract import _parse_iso
from .contract import _as_bool
from .contract import _as_number
from .contract import log
from .contract import DOMAINS
from .contract import KID_PREFIXES
from .contract import ENV_SECRET_NAMES
from .contract import _DEFAULT_CHECK_MINUTES
from .contract import _DEFAULT_INTERVAL_DAYS
from .contract import _DEFAULT_GRACE_DAYS
from .contract import _DEFAULT_GRACE_MINUTES
from .contract import _DEFAULT_PROPAGATION_SECONDS
from .contract import _SECONDS_PER_MINUTE
from .contract import _DEFAULT_LOCK_TTL_SECONDS
from .contract import _LEADER_TTL_MIN_SECONDS
from .contract import _LEADER_TTL_MARGIN_SECONDS
from .contract import _DEFAULT_STOP_TIMEOUT_SECONDS
from .contract import _ISO_FMT
from .contract import _BACKUP_SUFFIX
from .contract import _LOCK_SUFFIX
from .contract import _SCHEDULER_MIN_SLEEP
from .contract import _SCHEDULER_ENV
from .contract import _GENERATE_RETRIES
from .contract import _EPOCH_RE
from .contract import _MODE_SINGLE
from .contract import _MODE_SHARED
from .contract import _LEADER_LOCK_PREFIX
from .contract import _PENDING_KEYS
from .contract import _LOCK_REGISTRY
from .contract import _LOCK_REGISTRY_GUARD
from .contract import _PROCESS_LOCK_WARNED
from .contract import _LEADER_LOCAL_LOCKS
from .contract import _LEADER_LOCAL_GUARD
from .locks import acquire_lock
from .locks import release_lock
from .locks import _sleep
from .policy import _SHARED_WARNED
from .policy import _SHARED_WARN_GUARD
from .policy import _resolve_config_path
from .policy import _read_config
from .policy import _llm_ticket_ttl_seconds
from .policy import _rotation_warnings
from .policy import _storage_is_db
from .policy import _parse_domain_policy
from .policy import _parse_rotation_policy
from .policy import _auto_mode_error
from .policy import _manual_mode_error
from .policy import _rotation_armed
from .policy import _is_shared
from .policy import _ensure_policy_mode_unchanged
from .policy import _warn_once
from .policy import _shared_backend_warning
from .policy import _secret_keys_raw
from .policy import _read_retire_after
from .policy import _read_last_rotated
from .policy import _read_pending
from .policy import _set_pending
from .policy import _clear_pending
from .policy import _pending_since_iso
from .policy import _read_domain_state
from .policy import _write_domain_fields
from .policy import _cleanup_pending_state
from .policy import _collect_known_secrets
from .plan import _generate_kid
from .plan import _generate_secret
from .plan import _plan_rotate_block
from .plan import _apply_prune
from .plan import _plan_rotate_for_cfg
from .plan import _plan_prune_for_cfg
from .plan import _plan_auto_domain
from .plan import _plan_run_due
from .plan import _validate_write_config
from .plan import _base_domain_info
from .plan import _pending_is_due
from .plan import _shared_pending_info
from .plan import _shared_plan_baseline
from .plan import _shared_plan_prune_state
from .plan import _shared_plan_stage
from .plan import _shared_plan_finalize
from .plan import _shared_plan
from .plan import _shared_finalize_after_stage
from .plan import _combine_stage_finalize
from .plan import _shared_auto_has_work
from .plan import _shared_leader_skip_details
from .shared import _leader_lock_key
from .shared import _leader_lock_ttl
from .shared import _get_leader_local_lock
from .shared import _is_port_not_bound
from .shared import _no_leader_meta
from .shared import _leader_lease
from .shared import _shared_execute_domain
from .storage import _get_process_lock
from .storage import _file_lock
from .storage import _fsync_dir
from .storage import _existing_owner
from .storage import _apply_temp_owner
from .storage import _atomic_write_bytes
from .storage import _reload_runtime
from .storage import _write_config_atomic
from .results import _rotate_result
from .results import _prune_result
from .results import _run_due_result
from .status import _domain_status
from .status import rotation_status
from .engine import _metrics_outcome
from .engine import _instrument_rotation
from .engine import _validate_domain
from .engine import _validate_rotate_target
from .engine import rotate_domain
from .engine import prune_domain
from .engine import _run_due_shared
from .engine import run_due_rotations
from .scheduler import _scheduler_lock
from .scheduler import _scheduler_interval_seconds
from .scheduler import _scheduler_cycle
from .scheduler import _scheduler_loop
from .scheduler import start_rotation_scheduler
from .scheduler import stop_rotation_scheduler

__all__ = [
    "DOMAINS",
    "ENV_SECRET_NAMES",
    "KID_PREFIXES",
    "RotationError",
    "acquire_lock",
    "prune_domain",
    "release_lock",
    "rotate_domain",
    "rotation_status",
    "run_due_rotations",
    "start_rotation_scheduler",
    "stop_rotation_scheduler",
]


def __getattr__(name: str):
    """动态转发调度器可变全局，避免门面按值缓存初始 None。"""
    if name in {"_scheduler_thread", "_scheduler_stop_event"}:
        from . import scheduler as _scheduler_module
        return getattr(_scheduler_module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
