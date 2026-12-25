import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock

STATE_COLUMNS = ("healthy", "probe_status", "probe_fail_count", "probe_error")
STATE_COLUMNS_WITH_SPAWN = ("healthy", "probe_status", "probe_fail_count",
                            "probe_spawn_fail_count", "probe_error")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def insert_credential(prefix: str = "cred", token_prefix: str = "h") -> int:
    name = f"{prefix}-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status, last_seen_at) "
            "VALUES (?, ?, ?, 'global', '', 'active', ?)",
            (f"{token_prefix}_{name}", name, f"dev-{name}", now_iso()))
        cid = c.lastrowid
        db.commit()
    return cid


def insert_runtime(cid, name, healthy=1, probe_fail_count=0) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, scope, last_seen_at, "
            "probe_fail_count, probe_status, probe_last) "
            "VALUES (?, ?, 'online', ?, 1, 'global', ?, ?, 'ok', '')",
            (cid, name, healthy, now_iso(), probe_fail_count))
        rid = c.lastrowid
        db.commit()
    return rid


def cleanup(cid) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def state(name, cid, columns=STATE_COLUMNS):
    _cols = ", ".join(columns)
    with db_lock:
        row = db.cursor().execute(
            f"SELECT {_cols} FROM agent_runtimes WHERE name=? AND credential_id=?",
            (name, cid)).fetchone()
    return tuple(row) if row else None


class FakeRequest:
    headers = {}
    client = None


def heartbeat(probe_results, runtime_ids, cid):
    from src.domains.runtime.routes.runtime import runtime_heartbeat, HeartbeatBody
    body = HeartbeatBody(runtime_ids=runtime_ids, probe_results=probe_results)
    return asyncio.run(runtime_heartbeat(body, FakeRequest(), credential_id=cid))


def observation(name, status, seq):
    return {name: {"status": status, "latency": 0.2,
                   "last_probe": f"2026-11-17T00:00:{seq:02d}+00:00",
                   "error": "" if status == "ok" else "engine not ready"}}
