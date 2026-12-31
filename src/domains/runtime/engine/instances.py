import re


def sanitize_device(device_name: str, max_len: int = 24) -> str:
    s = (device_name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    if len(s) <= max_len:
        return s
    m = re.search(r"(\d+)$", s)
    tail = m.group(1) if m else s[-3:]
    head = s[: max(1, max_len - len(tail) - 1)]
    return f"{head}-{tail}".strip("-")[:max_len].strip("-")


ENGINE_DISPLAY_NAMES = {
    "hwcloud": "aishell",
}

def _descriptor_prefix_map() -> dict[str, str]:
    from src.domains.runtime.engine.descriptor import get_registry
    return get_registry().prefix_map()

ENGINE_CANONICAL_PREFIXES = _descriptor_prefix_map()


def canonical_engine(engine_name: str | None) -> str:
    name = (engine_name or "").strip().lower()
    best_key = ""
    best_val = ""
    for prefix, canonical in ENGINE_CANONICAL_PREFIXES.items():
        if name.startswith(prefix) and len(prefix) > len(best_key):
            best_key, best_val = prefix, canonical
    return best_val if best_key else "opencode"


def canonical_engine_exact(engine_name: str | None) -> str:
    from src.domains.runtime.engine.descriptor import get_registry
    n = (engine_name or "").strip().lower()
    if not n:
        return ""
    return get_registry().resolve(n.split(":", 1)[0])


def normalize_engine_name(engine_name: str | None) -> str:
    raw = (engine_name or "").strip()
    if not raw:
        return raw
    canonical = canonical_engine_exact(raw)
    if not canonical:
        return raw
    _, sep, tail = raw.partition(":")
    return f"{canonical}{sep}{tail}" if sep else canonical


def engine_uid_seed_name(engine_name: str | None) -> str:
    return normalize_engine_name(engine_name)


def canonical_engine_of_runtime(name: str | None, runtime_info=None) -> str:
    import json
    ri = runtime_info
    if isinstance(ri, str):
        try:
            ri = json.loads(ri) if ri.strip() else {}
        except (ValueError, TypeError):
            ri = {}
    hint = ri.get("engine_type") if isinstance(ri, dict) else ""
    from src.domains.runtime.engine.descriptor import get_registry
    reg = get_registry()
    resolved = reg.resolve(str(hint or ""))
    if resolved:
        return resolved
    return canonical_engine_exact(name)


def page_type_of_instance(engine_name: str | None) -> str:
    n = (engine_name or "").strip().lower()
    if not n:
        return ""
    from src.domains.runtime.engine.descriptor import get_registry
    _pt = get_registry().page_type
    c = canonical_engine(n)
    if c == "aishell-dsh":
        return "aishell-dsh"
    if c == "hwcloud":
        return "aishell"
    if ":" in n:
        return c
    if c != "opencode":
        return _pt(c)
    if "aishell-dsh" in n:
        return _pt("aishell-dsh")
    if "aishell" in n or "hwcloud" in n:
        return _pt("hwcloud")
    if "hermes" in n:
        return _pt("hermes")
    if "opencode" in n:
        return _pt("opencode")
    if "codearts" in n:
        return _pt("codearts")
    if "codex" in n:
        return _pt("codex")
    if "atomcode" in n:
        return _pt("atomcode")
    return ""


def _descriptor_usage_retry() -> set[str]:
    from src.domains.runtime.engine.descriptor import get_registry
    return {c for c, d in get_registry().all().items() if d.get("usage_retry")}

USAGE_RETRY_ENGINES = _descriptor_usage_retry()


def usage_retry_engine(engine_name: str | None) -> bool:
    return canonical_engine(engine_name) in USAGE_RETRY_ENGINES


def engine_display_name(engine_type: str) -> str:
    et = (engine_type or "engine").strip().lower()
    return ENGINE_DISPLAY_NAMES.get(et, et)


def to_display(name: str) -> str:
    et = (name or "").strip().lower()
    dn = ENGINE_DISPLAY_NAMES.get(et, "")
    if not dn:
        return name or ""
    return dn.upper() if dn == "aishell" else dn


def local_engine_device_name(host_name: str | None, local_hostname: str | None = None) -> str:
    if not local_hostname:
        try:
            from src.kernel.host_identity import engine_host
            local_hostname = engine_host()
        except Exception:
            local_hostname = ""
    return (host_name or local_hostname or "").strip()


def engine_mounts_to_credential(credential_id, host_name: str | None,
                                cred_device_name: str | None) -> bool:
    if (credential_id or 0) != 0:
        return False
    dev = (cred_device_name or "").strip()
    if not dev:
        return False
    return local_engine_device_name(host_name) == dev


def instance_name(engine_type: str, device_name: str, credential_id) -> str:
    et = engine_display_name(engine_type)
    suffix = sanitize_device(device_name)
    if not suffix:
        suffix = f"cred{credential_id or 0}"
    return f"{et}-{suffix}"


def resolve_instance_id(engine_name: str, scope: str | None = None) -> int | None:
    if not engine_name:
        return None
    target = engine_name.strip().lower()
    from src.domains.runtime import public as _rt_inst

    if scope:
        _rows = _rt_inst.read_all_any("runtimes_for_instance_scan_scope", (scope,))
    else:
        _rows = _rt_inst.read_all_any("runtimes_for_instance_scan")
    for rid, et, cid, dev, cst in _rows:
        _new = instance_name(et, dev or "", cid)
        _old = f"{(et or 'engine').strip().lower()}-{sanitize_device(dev or '') or f'cred{cid or 0}'}"
        if _new == target or (_new != _old and _old == target):
            if (cid or 0) == 0 or cst is None or cst == "active":
                return rid
    return None


def runtime_instance_name(runtime_id) -> str:
    if not runtime_id:
        return ""
    try:
        from src.domains.runtime import public as _rt_name

        row = _rt_name.read_one_any("runtime_instance_row", (runtime_id,))
        if row:
            return instance_name(row[0], row[1] or "", row[2] or 0)
    except Exception:
        pass
    return ""


def _coerce_runtime_id(val) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def runtime_instance_names(runtime_ids) -> dict[int, str]:
    """批量派生引擎 instance_name（一次扫描替代逐台查询）。"""
    ids = []
    for i in runtime_ids or ():
        v = _coerce_runtime_id(i)
        if v:
            ids.append(v)
    if not ids:
        return {}
    wanted = set(ids)
    out: dict[int, str] = {}
    try:
        from src.domains.runtime import public as _rt_names

        rows = _rt_names.read_all_any("runtimes_for_instance_scan") or []
    except Exception:
        return {rid: runtime_instance_name(rid) for rid in ids}
    for rid, et, cid, dev, _cst in rows:
        _rid = _coerce_runtime_id(rid)
        if _rid in wanted and _rid not in out:
            out[_rid] = instance_name(et, dev or "", cid or 0)
    return out


def scope_of_runtime(rid: int) -> str | None:
    if not rid:
        return None
    from src.domains.runtime import public as _rt_scope

    row = _rt_scope.read_one_any("runtime_credential_id", (rid,))
    if not row:
        return None
    cid = row[0] or 0
    if not cid:
        return "global"
    r2 = _rt_scope.read_one_any("runtime_credential_scope", (cid,))
    return r2[0] if r2 else "global"


def engine_type_of_runtime(rid: int) -> str:
    if not rid:
        return ""
    try:
        from src.domains.runtime import public as _rt_type

        row = _rt_type.read_one_any("agent_runtime_name_by_id", (rid,))
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _lock():
    from src.kernel.session_manager import db_lock
    return db_lock


def _db():
    from src.kernel.session_manager import db
    return db
