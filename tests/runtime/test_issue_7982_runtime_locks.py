from __future__ import annotations

import asyncio
import threading
import time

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