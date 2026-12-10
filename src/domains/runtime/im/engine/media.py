from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from ..channel.message import MediaRef

log = logging.getLogger(__name__)

PROCESSED_MAX = 2000


class MediaWorkQueue:

    def __init__(
        self,
        describe: Callable[..., Awaitable[str]],
        on_result: Callable[..., Awaitable[None]],
        *,
        concurrency: int = 4,
    ) -> None:
        self._describe = describe
        self._on_result = on_result
        self._queue: asyncio.Queue = asyncio.Queue()
        self._concurrency = concurrency
        self._workers: list[asyncio.Task] = []
        self.processed: list = []

    def enqueue(self, installation_id: str, binding_key: str,
                media_refs: list[MediaRef], context: dict | None = None) -> None:
        for ref in media_refs or []:
            self._queue.put_nowait((installation_id, binding_key, ref, context or {}))

    async def start(self) -> None:
        for i in range(self._concurrency):
            self._workers.append(asyncio.get_running_loop().create_task(
                self._worker(), name=f"media-worker-{i}"))

    async def stop(self) -> None:
        for t in self._workers:
            t.cancel()
        for t in self._workers:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._workers.clear()

    async def drain(self) -> None:
        await self._queue.join()

    async def _worker(self) -> None:
        while True:
            installation_id, binding_key, ref, context = await self._queue.get()
            try:
                description = await self._describe(ref, context)
                await self._on_result(installation_id, binding_key, ref, description)
                self.processed.append((installation_id, binding_key, ref.storage_key, description))
                if len(self.processed) > PROCESSED_MAX:
                    del self.processed[: int(PROCESSED_MAX / 2)]
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("media describe failed for %s: %r", ref.storage_key, e)
            finally:
                self._queue.task_done()

    @property
    def pending(self) -> int:
        return self._queue.qsize()


__all__ = ["MediaWorkQueue"]
