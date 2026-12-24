from __future__ import annotations

import json
import time

from src.kernel.ports import pipeline as _pipeline

HEARTBEAT_TIMEOUT = 90


def _ensure_table() -> None:
    _pipeline.ensure_gsb_registry_schema()


def register_service(
    name: str,
    base_url: str,
    health_url: str = "/api/health",
    metadata: dict | None = None,
    version: str | None = None,
) -> None:
    _ensure_table()
    payload = json.dumps(metadata or {}, ensure_ascii=False)
    _pipeline.gsb_register(
        name, base_url, health_url, version or "1", time.time(), payload
    )


def heartbeat_service(name: str) -> None:
    _ensure_table()
    _pipeline.gsb_heartbeat(name, time.time())


def discover_service(name: str) -> dict:
    _ensure_table()
    data = _pipeline.gsb_discover_row(name)
    if not data:
        return {}
    if time.time() - float(data.get("last_heartbeat", 0)) > HEARTBEAT_TIMEOUT:
        return {}
    return data


def list_services() -> list:
    _ensure_table()
    return _pipeline.gsb_online_services(time.time() - HEARTBEAT_TIMEOUT)


def split_key(key: str) -> tuple[str, str]:
    raw = (key or "").strip()
    if "@" not in raw:
        return raw, ""
    service, instance = raw.split("@", 1)
    return service, instance


def list_instances(service: str, include_offline: bool = False) -> list[dict]:
    _ensure_table()
    cutoff = time.time() - HEARTBEAT_TIMEOUT
    rows = _pipeline.gsb_instances(service, cutoff, include_offline=include_offline)

    now = time.time()
    for r in rows:
        base, instance = split_key(r.get("service_name", ""))
        age = max(0.0, now - float(r.get("last_heartbeat") or 0))
        r["service"] = base
        r["instance"] = instance
        r["age_seconds"] = round(age, 1)
        r["alive"] = bool(r.get("status") == "online" and age <= HEARTBEAT_TIMEOUT)
    return rows


def list_all_services(include_offline: bool = True) -> list:
    _ensure_table()
    rows = _pipeline.gsb_all_services(include_offline=include_offline)

    now = time.time()
    for r in rows:
        age = max(0.0, now - float(r.get("last_heartbeat") or 0))
        r["age_seconds"] = round(age, 1)
        r["alive"] = bool(r.get("status") == "online" and age <= HEARTBEAT_TIMEOUT)
    return rows


def purge_stale(ttl: float = HEARTBEAT_TIMEOUT) -> int:
    _ensure_table()
    return _pipeline.gsb_purge_stale(time.time() - ttl)


def deregister_service(name: str) -> None:
    _ensure_table()
    _pipeline.gsb_mark_offline(name)
