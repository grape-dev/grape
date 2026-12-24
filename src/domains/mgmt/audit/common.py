from __future__ import annotations

import ipaddress
import re
from datetime import datetime
from typing import Any

from src.kernel.audit.config import IP_KEYWORD_MAX_CANDIDATES, IPV4_MASK_PREFIX
from src.kernel.audit.privacy import (
    USER_TARGET_TYPES,
    encrypt_field,
    unprotect_row,
)
from src.kernel.config import log

_SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2})?$")
KEYWORD_FIELDS = (
    "event_type", "event_uid", "operation_id", "route", "method",
    "target_type", "repo_key", "trace_id", "request_id", "domain",
    "result", "op_type", "source",
)


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_time(value: str, *, end: bool = False) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if not _SINCE_RE.fullmatch(s):
        raise ValueError("time must be YYYY-MM-DD or YYYY-MM-DD HH:MM:SS")
    s = s.replace("T", " ")
    fmt = "%Y-%m-%d" if len(s) == 10 else "%Y-%m-%d %H:%M:%S"
    try:
        datetime.strptime(s, fmt)
    except ValueError as exc:
        raise ValueError("time must be a real YYYY-MM-DD[ HH:MM:SS]") from exc
    return s + (" 23:59:59" if end else " 00:00:00") if fmt == "%Y-%m-%d" else s


def decrypt_row(raw: dict[str, Any]) -> dict[str, Any]:
    return unprotect_row(raw)


def map_row(raw: dict[str, Any], fields: dict[str, str]) -> dict[str, Any]:
    plain = decrypt_row(raw)
    return {out: plain.get(source) for out, source in fields.items()}


def add_in(where: list[str], params: list[Any], column: str, value: str) -> None:
    if not value:
        return
    values = [item.strip() for item in str(value).split(",") if item.strip()]
    if not values:
        return
    where.append(f"{column} IN ({','.join('?' for _ in values)})")
    params.extend(values)


def add_eq(where: list[str], params: list[Any], column: str, value: str) -> None:
    if value and str(value).strip():
        where.append(f"{column} = ?")
        params.append(str(value).strip())


def add_eq_encrypted(where: list[str], params: list[Any], column: str, value: str) -> None:
    if not value or not str(value).strip():
        return
    raw = str(value).strip()
    encrypted = encrypt_field(raw)
    if encrypted and encrypted != raw:
        where.append(f"({column} = ? OR {column} = ?)")
        params.extend([raw, encrypted])
    else:
        where.append(f"{column} = ?")
        params.append(raw)


def matching_account_ids(conn: Any, like: str) -> list[str]:
    try:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT id FROM grape_accounts WHERE username LIKE ? OR id LIKE ?",
                (like, like),
            )
            return [str(row[0]) for row in cur.fetchall()]
        finally:
            cur.close()
    except Exception as exc:
        log.warning(f"audit query account lookup failed: {exc}")
        return []


def encrypted_account_ids(conn: Any, like: str, exact: str = "") -> list[str]:
    ids: list[str] = []
    if exact:
        encrypted = encrypt_field(exact)
        if encrypted:
            ids.append(encrypted)
    for account_id in matching_account_ids(conn, like):
        encrypted = encrypt_field(account_id)
        if encrypted and encrypted not in ids:
            ids.append(encrypted)
    return ids


def add_actor_filter(conn: Any, where: list[str], params: list[Any], actor: str) -> None:
    like = f"%{actor.strip()}%"
    encrypted_ids = encrypted_account_ids(conn, like, actor.strip())
    if not encrypted_ids:
        where.append("1=0")
        return
    placeholders = ",".join("?" for _ in encrypted_ids)
    where.append(
        f"(actor_id IN ({placeholders})"
        f" OR operator_id IN ({placeholders})"
        f" OR subject_id IN ({placeholders}))"
    )
    params.extend(encrypted_ids * 3)


def ip_candidates(term: str) -> list[str]:
    text = term.strip().rstrip("*").rstrip(".")
    if not text:
        return []
    try:
        return [str(ipaddress.ip_address(text))]
    except ValueError:
        pass
    if IPV4_MASK_PREFIX >= ipaddress.IPv4Address("0.0.0.0").max_prefixlen:
        return []
    try:
        network = ipaddress.ip_network(f"{text}.0/{IPV4_MASK_PREFIX}", strict=False)
    except ValueError:
        return []
    if network.num_addresses > IP_KEYWORD_MAX_CANDIDATES:
        return []
    return [str(host) for host in network]


def keyword_condition(conn: Any, term: str) -> tuple[str, list[Any]]:
    like = f"%{term}%"
    clauses = [f"{field} LIKE ?" for field in KEYWORD_FIELDS]
    params: list[Any] = [like] * len(clauses)
    encrypted_ids = encrypted_account_ids(conn, like, term.strip())
    if encrypted_ids:
        placeholders = ",".join("?" for _ in encrypted_ids)
        for column in ("actor_id", "operator_id", "subject_id", "target_id"):
            clauses.append(f"{column} IN ({placeholders})")
            params.extend(encrypted_ids)
    target_types = sorted(USER_TARGET_TYPES)
    type_placeholders = ",".join("?" for _ in target_types)
    clauses.append(
        f"((target_type IS NULL OR target_type NOT IN ({type_placeholders}))"
        " AND target_id LIKE ?)"
    )
    params.extend(target_types)
    params.append(like)
    encrypted_ips = [
        encrypted for candidate in ip_candidates(term)
        for encrypted in [encrypt_field(candidate)]
        if encrypted
    ]
    if encrypted_ips:
        placeholders = ",".join("?" for _ in encrypted_ips)
        clauses.append(f"ip IN ({placeholders})")
        params.extend(encrypted_ips)
    return "(" + " OR ".join(clauses) + ")", params
