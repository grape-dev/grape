import asyncio
import logging
import os

log = logging.getLogger(__name__)

OBS_ALERT_LOCK_KEY = "obs_alert_eval"
OBS_ALERT_LOCK_TTL = 60
OBS_ROLLUP_LOCK_KEY = "obs_rollup_catch_up"
OBS_ROLLUP_LOCK_TTL = 120
OBS_LOOPS_ENABLED_ENV = "GRAPE_OBS_LOOPS_ENABLED"
OBS_ALERT_ENABLED_ENV = "GRAPE_OBS_ALERT_ENABLED"
OBS_ROLLUP_ENABLED_ENV = "GRAPE_OBS_ROLLUP_ENABLED"


def _env_enabled(name: str) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


def obs_loops_enabled() -> bool:
    return _env_enabled(OBS_LOOPS_ENABLED_ENV)


def obs_alert_enabled() -> bool:
    return obs_loops_enabled() and _env_enabled(OBS_ALERT_ENABLED_ENV)


def obs_rollup_enabled() -> bool:
    return obs_loops_enabled() and _env_enabled(OBS_ROLLUP_ENABLED_ENV)


class LeaderLease:
    def __init__(self, lock_key: str, ttl: int):
        self.lock_key = lock_key
        self.ttl = max(1, int(ttl))
        self._leader = False
        self._renew_task = None
        self._closed = False

    @property
    def is_leader(self) -> bool:
        return self._leader

    async def acquire_or_renew(self) -> bool:
        from src.kernel.lock import acquire_lock, renew_lock
        if self._leader:
            ok = await asyncio.to_thread(renew_lock, self.lock_key, self.ttl)
            if not ok:
                self._leader = False
                log.warning(f"obs leader lease lost: key={self.lock_key}")
            return self._leader
        acquired = await asyncio.to_thread(acquire_lock, self.lock_key, self.ttl)
        if acquired:
            self._leader = True
            log.info(f"obs leader acquired: key={self.lock_key} ttl={self.ttl}")
        return self._leader

    async def _renew_loop(self) -> None:
        from src.kernel.lock import renew_lock
        interval = max(1.0, self.ttl / 3.0)
        while not self._closed:
            await asyncio.sleep(interval)
            if self._closed or not self._leader:
                continue
            try:
                ok = await asyncio.to_thread(renew_lock, self.lock_key, self.ttl)
            except Exception as e:
                log.warning(f"obs leader renew error: key={self.lock_key} {e}")
                ok = False
            if not ok and self._leader:
                self._leader = False
                log.warning(f"obs leader lease lost: key={self.lock_key}")

    def start_renewer(self) -> None:
        if self._renew_task is None and not self._closed:
            self._renew_task = asyncio.create_task(self._renew_loop())

    async def close(self) -> None:
        self._closed = True
        if self._renew_task is not None:
            self._renew_task.cancel()
            try:
                await self._renew_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._renew_task = None
        if self._leader:
            self._leader = False
            from src.kernel.lock import release_lock
            try:
                await asyncio.to_thread(release_lock, self.lock_key)
            except Exception as e:
                log.warning(f"obs leader release failed: key={self.lock_key} {e}")