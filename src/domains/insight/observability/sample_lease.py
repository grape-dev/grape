from __future__ import annotations

from typing import Any, Dict, Optional

from src.kernel.config import log

LEASE_KEY = "obs_runtime_sampler"

LEASE_TTL_SEC = 60


def acquire_lease() -> bool:
    try:
        from src.kernel.lock import acquire_lock
        return bool(acquire_lock(LEASE_KEY, ttl=LEASE_TTL_SEC))
    except Exception as e:
        log.warning(f"obs sample lease acquire degraded (skip this tick): {e}")
        return False


def renew_lease() -> bool:
    try:
        from src.kernel.lock import renew_lock
        return bool(renew_lock(LEASE_KEY, ttl=LEASE_TTL_SEC))
    except Exception as e:
        log.warning(f"obs sample lease renew degraded (lease may be taken over): {e}")
        return False


def release_lease() -> None:
    try:
        from src.kernel.lock import release_lock
        release_lock(LEASE_KEY)
    except Exception as e:
        log.warning(f"obs sample lease release failed (TTL will expire it): {e}")


def lease_status() -> Optional[Dict[str, Any]]:
    try:
        from src.domains.runtime import public as runtime_public
        row = runtime_public.lock_lease_status_any(LEASE_KEY)
        if not row:
            return None
        return {"holder": row[0], "expires_at": int(row[1] or 0)}
    except Exception as e:
        log.debug(f"obs sample lease status unavailable: {e}")
        return None
