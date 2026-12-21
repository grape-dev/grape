"""共享后台定时任务生命周期与阻塞批次收尾。

webhook alignment 与 webhook rotation 各自的 15min 调度器共用：
- ``start_periodic_task`` / ``stop_periodic_tasks``：任务注册、取消与等待；
- ``run_blocking_cycle``：在线程中跑同步批次，取消时显式等待在飞批次结束
  （有界等待，分布式锁 TTL 仍兜底），避免进程关闭后后台线程继续改上游。
"""
import asyncio

from src.kernel.config import log

#: 关闭时等待在飞同步批次收尾的上限（秒）；超过后记 warning，锁 TTL 兜底回收
STOP_DRAIN_TIMEOUT = 30.0


async def run_blocking_cycle(work):
    """在线程中执行同步批次；任务被取消时等待在飞线程收尾再退出。"""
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
            except Exception as e:  # noqa: BLE001 - 收尾失败只告警，不阻断关闭
                log.warning(f"scheduler stop: in-flight batch drain failed: "
                            f"{type(e).__name__}: {e}")
        raise


async def run_periodic_loop(label: str, interval: float, initial_delay: float, cycle):
    """按固定间隔执行异步 cycle；单轮异常不终止调度。"""
    await asyncio.sleep(initial_delay)
    while True:
        try:
            await cycle()
        except asyncio.CancelledError:
            log.info(f"{label} cancelled")
            raise
        except Exception as e:  # noqa: BLE001 - 单轮失败不终止调度
            log.warning(f"{label} error: {e}")
        await asyncio.sleep(interval)


def start_periodic_task(name: str, coro_factory, tasks: set, label: str):
    """在当前事件循环注册后台任务；无事件循环时告警返回 None。

    ``coro_factory`` 为无参可调用（返回 coroutine），避免无事件循环时创建未 await 的协程。
    """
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
    """取消并等待一组后台任务退出。"""
    for t in list(tasks):
        t.cancel()
    if tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)
    log.info(f"{label} stopped")
