"""Sandbox template lifecycle package (functional split from mgmt public facade).

Submodules:
- governance: scope/visibility, tombstones, binding suppression
- probe_jobs: probe enqueue and automatic scheduling
- bindings: binding lifecycle helpers
- scan_reconcile: scan result reconciliation
"""
from __future__ import annotations

from .governance import (
    sandbox_provider_scope,
    sandbox_template_visibility_for_scope,
    sandbox_template_tombstoned,
    sandbox_template_tombstone_ids,
    _exec_ignore,
    record_sandbox_template_tombstone,
    _ignore_verb,
    clear_sandbox_template_tombstone,
    _suppression_query_with,
    _suppression_clear_with,
    sandbox_binding_suppressed,
    record_sandbox_binding_suppression,
    clear_sandbox_binding_suppression,
)
from .probe_jobs import (
    enqueue_sandbox_template_probe_job,
    schedule_sandbox_template_probe_jobs,
)
from .bindings import (
    _binding_suppressed_with,
    _upsert_sandbox_binding_with,
    upsert_sandbox_template_binding,
    _bind_manual_sandbox_template_binding_with,
    bind_manual_sandbox_template_binding,
    _unbind_sandbox_template_binding_with,
    unbind_sandbox_template_binding,
)
from .scan_reconcile import (
    reconcile_sandbox_scan_result,
)

__all__ = [
    "sandbox_provider_scope",
    "sandbox_template_visibility_for_scope",
    "sandbox_template_tombstoned",
    "sandbox_template_tombstone_ids",
    "_exec_ignore",
    "record_sandbox_template_tombstone",
    "_ignore_verb",
    "clear_sandbox_template_tombstone",
    "_suppression_query_with",
    "_suppression_clear_with",
    "sandbox_binding_suppressed",
    "record_sandbox_binding_suppression",
    "clear_sandbox_binding_suppression",
    "enqueue_sandbox_template_probe_job",
    "schedule_sandbox_template_probe_jobs",
    "_binding_suppressed_with",
    "_upsert_sandbox_binding_with",
    "upsert_sandbox_template_binding",
    "_bind_manual_sandbox_template_binding_with",
    "bind_manual_sandbox_template_binding",
    "_unbind_sandbox_template_binding_with",
    "unbind_sandbox_template_binding",
    "reconcile_sandbox_scan_result",
]
