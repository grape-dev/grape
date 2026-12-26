import asyncio

from src.kernel.config import log

STOP_DRAIN_TIMEOUT = 30.0


async def run_blocking_cycle(work):
    fut = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        if not fut.done():
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=STOP_DRAIN_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning(f"scheduler stop: in-flight batch still running after "
                            f"{STOP_DRAIN_TIMEOUT:.0f}s; lock TTL will reclaim")
            except Exception as e:
                log.warning(f"scheduler stop: in-flight batch drain failed: "
                            f"{type(e).__name__}: {e}")
        raise


async def run_periodic_loop(label: str, interval: float, initial_delay: float, cycle):
    await asyncio.sleep(initial_delay)
    while True:
        try:
            await cycle()
        except asyncio.CancelledError:
            log.info(f"{label} cancelled")
            raise
        except Exception as e:
            log.warning(f"{label} error: {e}")
        await asyncio.sleep(interval)


def start_periodic_task(name: str, coro_factory, tasks: set, label: str):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning(f"{label}: no running event loop, skipped")
        return None
    if not callable(coro_factory):
        log.warning(f"{label}: coro_factory is not callable, skipped")
        return None
    coro = coro_factory()
    t = loop.create_task(coro, name=name)
    tasks.add(t)
    t.add_done_callback(tasks.discard)
    log.info(f"{label} started")
    return t


async def stop_periodic_tasks(tasks: set, label: str) -> None:
    for t in list(tasks):
        t.cancel()
    if tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)
    log.info(f"{label} stopped")
