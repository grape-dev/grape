from __future__ import annotations

import asyncio
import threading
import time

from src.api import event_archive
from src.domains.mgmt import (
    org_context_repo,
    org_provision,
    org_repo_inventory,
    org_repo_map,
)
from src.domains.runtime import event_store
from src.domains.runtime.engine import repogit
from src.domains.runtime.vcs import oauth_401_retry


def test_oauth_refresh_locks_are_bounded_and_serialize():
    for i in range(200):
        with oauth_401_retry._lock_for(f"u-7982-{i}", "gitcode"):
            pass
    assert len(oauth_401_retry._refresh_locks) == 0

    entered = 0
    active = 0
    guard = threading.Lock()

    def worker():
        nonlocal entered, active
        for _ in range(20):
            with oauth_401_retry._lock_for("u-7982-shared", "gitcode"):
                with guard:
                    active += 1
                    overlap = active > 1
                assert not overlap
                time.sleep(0.001)
                with guard:
                    active -= 1
                    entered += 1

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert all(not t.is_alive() for t in threads)
    assert entered == 80
    assert len(oauth_401_retry._refresh_locks) == 0


def test_event_archive_repo_locks_are_bounded():
    for i in range(200):
        with event_archive._lock_for(f"gitcode:org/repo-{i}"):
            pass
    assert len(event_archive._repo_locks) == 0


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


def test_repogit_repo_locks_are_bounded_and_release_reacquire_works():
    for i in range(100):
        with repogit._repo_lock(f"/tmp/grape-issue-7982-repo-{i}"):
            pass
    assert len(repogit._repo_locks) == 0

    base = "/tmp/grape-issue-7982-repo-released"
    lock = repogit._repo_lock(base)
    assert lock.acquire()
    try:
        with repogit._repo_lock_released(base):
            assert not repogit._repo_lock(base).locked()
        assert lock.locked()
    finally:
        lock.release()
    assert len(repogit._repo_locks) == 0


def test_event_store_repo_locks_are_bounded_and_serialize():
    async def _run():
        for i in range(200):
            async with event_store.acquire_repo_lock(f"issue-7982-repo-{i}"):
                pass
        assert len(event_store._repo_locks) == 0

        order = []
        lock = event_store.acquire_repo_lock("issue-7982-serial")

        async def worker(name):
            async with lock:
                order.append(f"in-{name}")
                await asyncio.sleep(0.01)
                order.append(f"out-{name}")

        await asyncio.gather(worker("a"), worker("b"))
        assert order == ["in-a", "out-a", "in-b", "out-b"]
        assert len(event_store._repo_locks) == 0

    asyncio.run(_run())