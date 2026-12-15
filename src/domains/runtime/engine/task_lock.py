import asyncio
import logging
from contextlib import asynccontextmanager

from src.kernel.config import log

logger = logging.getLogger(__name__)


class LockNotAcquired(RuntimeError):
    pass


@asynccontextmanager
async def run_with_distributed_lock(lock_key: str, ttl: int = 300, *, strict: bool = False):
    from src.kernel.lock import acquire_lock, release_lock

    acquired = await asyncio.to_thread(acquire_lock, lock_key, ttl)
    if not acquired:
        logger.debug(f"task_lock: {lock_key} held by another worker, skipping")
        if strict:
            raise LockNotAcquired(f"distributed lock {lock_key!r} is held by another worker")
        yield False
        return
    try:
        yield True
    finally:
        try:
            await asyncio.to_thread(release_lock, lock_key)
        except Exception as e:
            log.warning(f"task_lock: release {lock_key} failed: {e}")
