from __future__ import annotations

import asyncio
import json
from typing import Callable, Optional

from src.kernel.config import log


def _row_to_installation(row) -> dict:
    return {
        "installation_id": row[0],
        "id": row[0],
        "channel_type": row[1],
        "scope": row[2],
        "owner_user_id": row[3],
        "repo_key": row[4],
        "config": json.loads(row[5] or "{}"),
        "config_fingerprint": row[6],
        "status": row[7],
    }


def _list_installations_with_factory(conn_factory: Callable) -> list:
    from src.domains.mgmt import public as _mgmt_public

    conn = conn_factory()
    try:
        rows = _mgmt_public.installation_provider_rows_any(conn)
        return [_row_to_installation(r) for r in rows]
    finally:
        try:
            conn.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不掩盖正常返回（共享连接 close 为空操作）
            log.debug("im installations: close skipped: %s", exc)


class SqliteInstallationProvider:

    def __init__(self, conn_factory: Callable) -> None:
        self._conn_factory = conn_factory

    async def __call__(self) -> list:
        return await asyncio.to_thread(_list_installations_with_factory, self._conn_factory)


__all__ = ["SqliteInstallationProvider"]