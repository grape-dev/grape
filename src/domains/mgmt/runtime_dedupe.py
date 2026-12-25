from __future__ import annotations


def runtime_device_key(rt: dict) -> str:
    dn = str(rt.get("device_name") or "").strip().lower()
    if not dn:
        dn = str(rt.get("host_name") or rt.get("source_device_name") or "").strip().lower()
    if dn:
        return "dev:" + dn
    return f"cred:{int(rt.get('credential_id') or rt.get('source_credential_id') or 0)}"


def engine_dedupe_key(rt: dict) -> str:
    from src.domains.runtime.engine.instances import (
        canonical_engine_of_runtime,
        normalize_engine_name,
    )
    raw = str(rt.get("engine") or rt.get("name") or "")
    canon = canonical_engine_of_runtime(raw, rt.get("runtime_info"))
    if canon:
        return canon.lower()
    return (normalize_engine_name(raw) or raw).strip().lower()


def runtime_source_view(rt: dict) -> dict:
    return {
        "id": rt.get("id"),
        "name": rt.get("name") or "",
        "version": rt.get("version") or "",
        "status": rt.get("status") or "offline",
        "health": rt.get("health") or rt.get("status") or "offline",
        "effective": bool(rt.get("effective")),
        "last_seen_at": rt.get("last_seen_at") or "",
        "credential_id": int(rt.get("credential_id") or rt.get("source_credential_id") or 0),
        "credential_name": rt.get("credential_name") or rt.get("source_credential_name") or rt.get("worker_name") or "",
        "device_name": rt.get("device_name") or rt.get("source_device_name") or "",
    }


def runtime_health(rt: dict, now: float) -> str:
    from src.domains.runtime.public import derive_runtime_health
    if rt.get("credential_id"):
        return derive_runtime_health(rt.get("status") or "offline", rt.get("last_seen_at"), now)
    if rt.get("installed") and rt.get("healthy"):
        return "online"
    return "offline"


def runtime_effective_online(rt: dict, now: float) -> bool:
    _health = rt.get("health") or runtime_health(rt, now)
    return (_health == "online"
            and bool(rt.get("installed", True))
            and bool(rt.get("healthy", True)))


def runtime_primary_rank(rt: dict, now: float) -> tuple:
    from src.domains.runtime.public import parse_dt
    return (
        1 if runtime_effective_online(rt, now) else 0,
        parse_dt(rt.get("last_seen_at")) or 0.0,
        int(rt.get("id") or 0),
    )


def dedupe_runtime_rows(items: list, now: float) -> list:
    groups: dict = {}
    for rt in items:
        key = (runtime_device_key(rt), engine_dedupe_key(rt))
        groups.setdefault(key, []).append(rt)
    out = []
    for group in groups.values():
        primary = max(group, key=lambda rt: runtime_primary_rank(rt, now))
        sources = [runtime_source_view(rt) for rt in group]
        row = dict(primary)
        row["sources"] = sources
        row["duplicate_count"] = len(group)
        row["merged_from_ids"] = [
            src["id"] for src in sources if src["id"] != primary.get("id")
        ]
        row["display_only"] = True
        row["dedupe_scope"] = "display_only"
        out.append(row)
    return out


def device_primary_rank(d: dict, now: float) -> tuple:
    from src.domains.runtime.public import parse_dt
    runs = d.get("runtimes") or []
    ts = parse_dt(d.get("last_seen_at")) or 0.0
    for rt in runs:
        _ts = parse_dt(rt.get("last_seen_at")) or 0.0
        if _ts > ts:
            ts = _ts
    cid = int(d.get("credential_id") or 0)
    return (
        1 if any(rt.get("effective") for rt in runs) else 0,
        ts,
        1 if cid > 0 else 0,
        -cid,
    )


def merge_device_rows(devices: list, now: float) -> list:
    groups: dict = {}
    for d in devices:
        key = runtime_device_key({
            "device_name": d.get("device_name"),
            "credential_id": d.get("credential_id"),
            "host_name": d.get("host_name"),
        })
        groups.setdefault(key, []).append(d)
    merged = []
    for group in groups.values():
        primary = dict(max(group, key=lambda d: device_primary_rank(d, now)))
        cred_sources = []
        all_runtimes = []
        for d in group:
            cred_sources.append({
                "credential_id": int(d.get("credential_id") or 0),
                "name": d.get("name") or "",
                "device_name": d.get("device_name") or "",
                "scope": d.get("scope") or "",
                "owner": d.get("owner") or "",
                "cred_type": d.get("cred_type") or "worker",
                "credential_status": d.get("credential_status") or "active",
                "health": d.get("health") or "offline",
                "last_seen_at": d.get("last_seen_at") or "",
                "runtime_count": len(d.get("runtimes") or []),
            })
            for rt in d.get("runtimes") or []:
                item = dict(rt)
                item["credential_id"] = int(
                    rt.get("credential_id") or rt.get("source_credential_id")
                    or d.get("credential_id") or 0)
                item["credential_name"] = (
                    rt.get("credential_name") or rt.get("source_credential_name")
                    or d.get("name") or "")
                item["device_name"] = (
                    rt.get("device_name") or rt.get("source_device_name")
                    or d.get("device_name") or "")
                item["worker_name"] = item["credential_name"]
                item["worker_ip"] = rt.get("worker_ip") or d.get("worker_ip") or ""
                if d is not group[0] or d.get("credential_id") != primary.get("credential_id"):
                    item.setdefault("source_credential_id", d.get("credential_id") or 0)
                    item.setdefault("source_credential_name", d.get("name") or "")
                    item.setdefault("source_device_name", d.get("device_name") or "")
                all_runtimes.append(item)
        primary["runtimes"] = dedupe_runtime_rows(all_runtimes, now)
        primary["sources"] = cred_sources
        primary["source_count"] = len(cred_sources)
        primary["credential_ids"] = sorted({
            s["credential_id"] for s in cred_sources if s.get("credential_id") is not None
        })
        primary["display_only"] = True
        primary["dedupe_scope"] = "display_only"
        merged.append(primary)
    return merged


def archive_policy() -> dict:
    from src.domains.runtime.engine.engine_select import engine_archive_policy
    return engine_archive_policy()
