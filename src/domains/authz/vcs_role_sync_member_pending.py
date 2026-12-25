"""成员事件解析与待处理队列存储。"""

from __future__ import annotations

import hashlib
import json
import time

from src.domains.authz import db
from src.domains.authz.vcs_role_sync_common import _canonical_repo_key, _row_pair
from src.kernel.config import log

_MEMBER_EVENT_TOKENS = ("member", "membership", "repository_member", "repo_member")


def _canon_event_header(event_header: str) -> str:
    text = str(event_header or "").strip().lower()
    if text.endswith(" hook"):
        text = text[:-5].strip()
    return text.replace(" ", "_")


def parse_member_event(provider: str, repo_key: str, event_header: str,
                       payload: dict) -> dict | None:
    if not isinstance(payload, dict):
        return None
    canon = _canon_event_header(event_header)
    object_kind = str(payload.get("object_kind") or "").strip().lower()
    if not (any(tok in canon for tok in _MEMBER_EVENT_TOKENS)
            or object_kind in _MEMBER_EVENT_TOKENS):
        return None
    obj = payload.get("object_attributes")
    obj = obj if isinstance(obj, dict) else {}
    action = str(payload.get("action") or obj.get("action")
                 or payload.get("event") or "").strip().lower()
    login = ""
    for key in ("member", "user", "target_user", "assignee", "object_attributes"):
        candidate = payload.get(key)
        if not isinstance(candidate, dict):
            continue
        for field_name in ("login", "username", "name", "external_login"):
            value = str(candidate.get(field_name) or "").strip()
            if value:
                login = value
                break
        if login:
            break
    if not login:
        for field_name in ("member_login", "username", "user_name", "login"):
            value = str(payload.get(field_name) or "").strip()
            if value:
                login = value
                break
    return {"provider": str(provider or "").strip().lower(),
            "repo_key": repo_key, "action": action or "update", "login": login}


_MEMBER_PENDING_PREFIX = "vcs_member_pending:"
_MEMBER_PENDING_MAX = 500
_MEMBER_PENDING_TTL_SECONDS = 7 * 24 * 3600


def _member_pending_key(provider: str, repo_key: str, login: str) -> str:
    raw = f"{provider}\x00{repo_key}\x00{login.lower()}".encode("utf-8")
    return _MEMBER_PENDING_PREFIX + hashlib.sha1(raw).hexdigest()[:32]


def _encode_member_pending(provider: str, repo_key: str, login: str,
                           action: str, at: int) -> str:
    return json.dumps({
        "p": str(provider or "").lower()[:16],
        "r": str(repo_key or "")[:90],
        "l": str(login or "").strip()[:64],
        "a": str(action or "update")[:24],
        "t": int(at),
    }, separators=(",", ":"))


def _decode_member_pending(raw) -> dict | None:
    try:
        data = json.loads(str(raw or ""))
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    provider = str(data.get("p") or "").strip().lower()
    repo_key = str(data.get("r") or "").strip()
    login = str(data.get("l") or "").strip()
    if not provider or not repo_key or not login:
        return None
    try:
        at = int(data.get("t") or 0)
    except (TypeError, ValueError):
        at = 0
    return {"provider": provider, "repo_key": repo_key, "login": login,
            "action": str(data.get("a") or "update"), "at": at}


def _list_member_pending() -> list[tuple[str, dict]]:
    try:
        rows = db.conn().execute(
            "SELECT k, v FROM grape_t_auth_meta WHERE k LIKE ?",
            (_MEMBER_PENDING_PREFIX + "%",),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending read failed: {exc}")
        return []
    now = time.time()
    out: list[tuple[str, dict]] = []
    for row in rows:
        key, raw = _row_pair(row)
        data = _decode_member_pending(raw)
        if not data:
            continue
        if data["at"] and now - data["at"] > _MEMBER_PENDING_TTL_SECONDS:
            continue
        out.append((str(key), data))
    return sorted(out, key=lambda item: (item[1]["at"], item[0]))


def _delete_member_pending(keys) -> None:
    keys = [str(k) for k in keys or () if k]
    if not keys:
        return
    try:
        conn = db.conn()
        for key in keys:
            conn.execute("DELETE FROM grape_t_auth_meta WHERE k=?", (key,))
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending delete failed: {exc}")


def _prune_member_pending() -> None:
    try:
        conn = db.conn()
        rows = conn.execute(
            "SELECT k, v FROM grape_t_auth_meta WHERE k LIKE ?",
            (_MEMBER_PENDING_PREFIX + "%",),
        ).fetchall()
        now = time.time()
        entries: list[tuple[int, str]] = []
        stale: list[str] = []
        for row in rows:
            key, raw = _row_pair(row)
            data = _decode_member_pending(raw)
            if not data or (data["at"] and now - data["at"] > _MEMBER_PENDING_TTL_SECONDS):
                stale.append(str(key))
                continue
            entries.append((data["at"], str(key)))
        entries.sort()
        if len(entries) > _MEMBER_PENDING_MAX:
            stale.extend(k for _, k in entries[:len(entries) - _MEMBER_PENDING_MAX])
        if stale:
            for key in stale:
                conn.execute("DELETE FROM grape_t_auth_meta WHERE k=?", (key,))
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending prune failed: {exc}")


def _record_member_pending(provider: str, repo_key: str, login: str,
                           action: str) -> bool:
    try:
        rk = _canonical_repo_key(str(repo_key or ""))
        key = _member_pending_key(provider, rk, login)
        value = _encode_member_pending(provider, rk, login, action, int(time.time()))
        conn = db.conn()
        cur = conn.execute("SELECT k FROM grape_t_auth_meta WHERE k=?", (key,)).fetchone()
        if cur:
            conn.execute("UPDATE grape_t_auth_meta SET v=? WHERE k=?", (value, key))
        else:
            conn.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES(?,?)", (key, value))
        conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending write failed repo={repo_key}: {exc}")
        return False


def _user_provider_logins(uid: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        for ident in get_user_identities_with_tokens(str(uid)):
            provider = str(ident.get("provider") or "").strip().lower()
            if not provider:
                continue
            for field in ("external_login", "username", "external_name"):
                login = str(ident.get(field) or "").strip().lower()
                if login:
                    out.add((provider, login))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] identity lookup failed uid={uid}: {exc}")
    return out