from datetime import datetime, timedelta, timezone

_CST = timezone(timedelta(hours=8), "CST")

# epoch 秒/毫秒分界：>= 1e11 视为毫秒时间戳（约 1973-03 之后的毫秒值；秒级远低于此界限）。
_EPOCH_MILLISECOND_THRESHOLD = 10**11


def _db_backend() -> str:
    try:
        from src.kernel.mysql_compat import get_db_backend
        return get_db_backend()
    except Exception:
        return "sqlite"


def _parse_to_utc(raw) -> datetime:
    s = str(raw).strip()
    if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
        n = int(s)
        if n <= 0:
            raise ValueError(f"non-positive epoch: {s}")
        ts = n / 1000.0 if n >= _EPOCH_MILLISECOND_THRESHOLD else float(n)
        return datetime.fromtimestamp(ts, timezone.utc)
    if s.endswith("Z"):
        dt = datetime.fromisoformat(s[:-1] + "+00:00")
    elif len(s) > 10 and ("+" in s[10:] or "-" in s[10:]):
        dt = datetime.fromisoformat(s)
    else:
        dt = datetime.fromisoformat(s.replace(" ", "T"))
        dt = dt.replace(tzinfo=_CST if _db_backend() == "mysql" else timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_event_time(raw) -> str:
    if not raw:
        return raw
    s = str(raw).strip()
    if not s:
        return s
    try:
        return _parse_to_utc(s).isoformat()
    except Exception:
        return s


def parse_event_time(raw) -> datetime:
    if raw is None or not str(raw).strip():
        raise ValueError(f"empty time value: {raw!r}")
    return _parse_to_utc(raw)


def db_now_str(offset_seconds: int = 0) -> str:
    from datetime import datetime as _dt, timezone as _tz
    ts = _dt.now(_tz.utc).timestamp() + offset_seconds
    if _db_backend() == "mysql":
        return _dt.fromtimestamp(ts, _CST).strftime("%Y-%m-%d %H:%M:%S")
    return _dt.fromtimestamp(ts, _tz.utc).strftime("%Y-%m-%d %H:%M:%S")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_attachments(attachments) -> list:
    if not isinstance(attachments, (list, tuple)):
        return []
    out = []
    seen = set()
    for item in attachments:
        if isinstance(item, str):
            raw_url, raw_name, raw_size = item.strip(), "", ""
        elif isinstance(item, dict):
            raw_url = str(item.get("url") or item.get("href") or "").strip()
            raw_name = str(item.get("name") or item.get("filename") or "").strip()
            raw_size = item.get("size")
            raw_size = "" if raw_size in (None, "") else str(raw_size).strip()
        else:
            continue
        if not raw_url and not raw_name:
            continue
        entry = {"url": raw_url, "name": raw_name or raw_url, "size": raw_size}
        key = (entry["url"], entry["name"], entry["size"])
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    out.sort(key=lambda a: (a["url"], a["name"], a["size"]))
    return out
