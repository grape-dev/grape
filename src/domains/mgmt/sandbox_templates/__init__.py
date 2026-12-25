"""Sandbox template lifecycle package (functional split from mgmt public facade).

Submodules:
- governance: scope/visibility, tombstones, binding suppression
- probe_jobs: probe enqueue and automatic scheduling
- bindings: binding lifecycle helpers
- scan_reconcile: scan result reconciliation

Only public lifecycle APIs are re-exported here; underscore-prefixed helpers are
internal to their submodule.
"""
from __future__ import annotations

from .bindings import (
    bind_manual_sandbox_template_binding,
    unbind_sandbox_template_binding,
    upsert_sandbox_template_binding,
)
from .governance import (
    clear_sandbox_binding_suppression,
    clear_sandbox_template_tombstone,
    record_sandbox_binding_suppression,
    record_sandbox_template_tombstone,
    sandbox_binding_suppressed,
    sandbox_provider_scope,
    sandbox_template_tombstone_ids,
    sandbox_template_tombstoned,
    sandbox_template_visibility_for_scope,
)
from .probe_jobs import (
    enqueue_sandbox_template_probe_job,
    schedule_sandbox_template_probe_jobs,
)
from .scan_reconcile import reconcile_sandbox_scan_result

__all__ = [
    "bind_manual_sandbox_template_binding",
    "clear_sandbox_binding_suppression",
    "clear_sandbox_template_tombstone",
    "enqueue_sandbox_template_probe_job",
    "record_sandbox_binding_suppression",
    "record_sandbox_template_tombstone",
    "reconcile_sandbox_scan_result",
    "sandbox_binding_suppressed",
    "sandbox_provider_scope",
    "sandbox_template_tombstone_ids",
    "sandbox_template_tombstoned",
    "sandbox_template_visibility_for_scope",
    "schedule_sandbox_template_probe_jobs",
    "unbind_sandbox_template_binding",
    "upsert_sandbox_template_binding",
]
