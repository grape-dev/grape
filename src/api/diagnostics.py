from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import signal
import sys
import threading
import time

STALL_SECS = float(os.environ.get("GRAPE_LOOP_STALL_SECS", "10"))
_DUMP_COOLDOWN = 60.0

_beat = time.monotonic()
_installed = False


def install(log: logging.Logger | None = None) -> None:
    global _installed, _beat
    if _installed:
        return
    _installed = True
    log = log or logging.getLogger(__name__)

    if hasattr(faulthandler, "register") and hasattr(signal, "SIGUSR1"):
        try:
            faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
            log.info("[diag] faulthandler ready: kill -USR1 <pid> dumps python stacks")
        except Exception as e:
            log.warning(f"[diag] faulthandler register failed: {e}")

    async def _heartbeat() -> None:
        global _beat
        while True:
            _beat = time.monotonic()
            await asyncio.sleep(1.0)

    try:
        asyncio.get_running_loop().create_task(_heartbeat())
    except Exception as e:
        log.warning(f"[diag] heartbeat task failed: {e}")
        return

    def _watch() -> None:
        last_dump = 0.0
        while True:
            time.sleep(2.0)
            gap = time.monotonic() - _beat
            if gap < STALL_SECS:
                continue
            now = time.monotonic()
            if now - last_dump < _DUMP_COOLDOWN:
                continue
            last_dump = now
            try:
                log.error(f"[diag] event loop stalled {gap:.0f}s — dumping all thread stacks")
            except Exception:
                pass
            try:
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                sys.stderr.flush()
            except Exception:
                pass

    threading.Thread(target=_watch, name="diag-loop-watch", daemon=True).start()
    log.info(f"[diag] loop watchdog on (stall>{STALL_SECS:.0f}s → auto dump)")


__all__ = ["install", "STALL_SECS"]
