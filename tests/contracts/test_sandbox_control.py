"""Sandbox control contract: runtime-facing wrappers delegate to mgmt public lazily."""
import inspect

import pytest

import src.domains.contracts.sandbox_control as sc
import src.domains.mgmt.public as mg


def test_contract_delegates_to_mgmt_public(monkeypatch):
    monkeypatch.setattr(mg, "sandbox_provider_ids_by_credential", lambda cid: ["p1"])
    monkeypatch.setattr(mg, "sandbox_provider_owner_context", lambda pid: {"runtime_credential_id": 7})
    assert sc.sandbox_provider_ids_by_credential(1) == ["p1"]
    assert sc.sandbox_provider_owner_context("p1")["runtime_credential_id"] == 7


def test_runtime_does_not_import_sandbox_functions_from_mgmt_public():
    import src.domains.runtime.routes.runtime as rr
    src = inspect.getsource(rr)
    for name in ("sandbox_provider_ids_by_credential", "sandbox_probe_job_context",
                 "sandbox_probe_job_provider", "sandbox_provider_owner_context",
                 "claim_sandbox_probe_job", "renew_sandbox_probe_job",
                 "report_sandbox_probe_job", "sandbox_provider_by_credential",
                 "update_sandbox_provider", "insert_sandbox_provider"):
        assert f"from src.domains.mgmt.public import {name}" not in src


def test_port_dto_shapes():
    job = sc.SandboxProbeJob(job_id="j", provider_id="p")
    assert job.claim_credential_id == 0
    ref = sc.SandboxProviderRef(provider_id="p", runtime_credential_id=7)
    assert ref.runtime_credential_id == 7