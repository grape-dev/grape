from __future__ import annotations

from src.domains.mgmt import (
    org_context_repo,
    org_provision,
    org_repo_inventory,
    org_repo_map,
)


def test_org_context_repo_locks_are_bounded():
    for i in range(200):
        with org_context_repo._org_lock(f"org-7982-{i}"):
            pass
        with org_context_repo._content_lock(f"org-7982-{i}"):
            pass
    with org_context_repo._org_lock("org-7982-combined"):
        with org_context_repo._content_lock("org-7982-combined"):
            pass
    assert len(org_context_repo._SYNC_LOCKS) == 0
    assert len(org_context_repo._CONTENT_LOCKS) == 0


def test_org_provision_org_locks_are_reentrant_and_bounded():
    for i in range(100):
        with org_provision._org_lock(f"org-7982-{i}"):
            pass
    with org_provision._org_lock("org-7982-reentrant"):
        with org_provision._org_lock("org-7982-reentrant"):
            pass
    assert len(org_provision._ORG_LOCKS) == 0


def test_org_repo_inventory_lock_timeout_and_bounded():
    key = "org-7982-inventory"
    first = org_repo_inventory._org_lock(key)
    second = org_repo_inventory._org_lock(key)
    assert first.acquire(timeout=0.5)
    try:
        assert second.acquire(timeout=0.05) is False
    finally:
        first.release()
    assert len(org_repo_inventory._LOCKS) == 0


def test_org_repo_map_nonblocking_lock_and_bounded():
    key = "org-7982-map"
    first = org_repo_map._org_lock(key)
    second = org_repo_map._org_lock(key)
    assert first.acquire(blocking=False)
    try:
        assert second.acquire(blocking=False) is False
    finally:
        first.release()
    assert len(org_repo_map._ORG_LOCKS) == 0