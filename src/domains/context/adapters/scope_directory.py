from __future__ import annotations

import base64
import binascii
import os
import threading
import time
from typing import Optional

from ..domain.scope import SCOPE_ORG, SCOPE_REPO, scope_for_org, scope_for_repo, scope_kind

MAX_LIMIT = 200
DEFAULT_LIMIT = 50


class InvalidCursor(ValueError):
    pass


def encode_cursor(scope: str) -> str:
    return base64.urlsafe_b64encode(scope.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> str:
    raw = str(cursor or "").strip()
    if not raw:
        return ""
    padded = raw + "=" * ((4 - len(raw) % 4) % 4)
    try:
        decoded = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        return decoded.decode("utf-8")
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidCursor("invalid cursor") from exc


class ScopeDirectory:
    def __init__(self, store, max_limit: int = MAX_LIMIT,
                 candidate_ttl: Optional[float] = None) -> None:
        self.store = store
        self.max_limit = max(1, int(max_limit))
        if candidate_ttl is None:
            try:
                candidate_ttl = float(
                    os.environ.get("GRAPE_CONTEXT_SCOPE_DISCOVERY_CACHE_SECONDS", "5") or 5)
            except ValueError:
                candidate_ttl = 5.0
        self.candidate_ttl = max(0.0, float(candidate_ttl))
        try:
            self.candidate_cache_max = max(
                1, int(os.environ.get("GRAPE_CONTEXT_SCOPE_DISCOVERY_CACHE_MAX", "1024") or 1024))
        except ValueError:
            self.candidate_cache_max = 1024
        self._candidates: dict[tuple[str, str], tuple[float, list[str]]] = {}
        self._candidates_lock = threading.Lock()

    def _candidate_scopes(self, uid: str, wanted_kind: str) -> list[str]:
        if self.candidate_ttl <= 0:
            return self._load_candidate_scopes(uid, wanted_kind)
        key = (uid, wanted_kind)
        now = time.monotonic()
        with self._candidates_lock:
            entry = self._candidates.get(key)
            if entry and entry[0] > now:
                return entry[1]
        value = self._load_candidate_scopes(uid, wanted_kind)
        with self._candidates_lock:
            stale = [k for k, v in self._candidates.items() if v[0] <= now]
            for k in stale:
                self._candidates.pop(k, None)
            while len(self._candidates) >= self.candidate_cache_max:
                oldest = min(self._candidates, key=lambda k: self._candidates[k][0])
                self._candidates.pop(oldest, None)
            self._candidates[key] = (now + self.candidate_ttl, value)
        return value

    @staticmethod
    def _load_candidate_scopes(uid: str, wanted_kind: str) -> list[str]:
        from src.domains.mgmt import public as mgmt

        scopes: set[str] = set()
        if wanted_kind in ("", SCOPE_ORG):
            for org_id in mgmt.member_org_ids(uid) or ():
                scope = scope_for_org(str(org_id))
                if scope:
                    scopes.add(scope)
        if wanted_kind in ("", SCOPE_REPO):
            for repo_key in mgmt.user_context_repo_keys(uid) or ():
                scope = scope_for_repo(str(repo_key))
                if scope:
                    scopes.add(scope)
        return sorted(scopes)

    def list_scopes(
        self, user_id: str, *, kind: str = "", cursor: str = "",
        limit: int = DEFAULT_LIMIT, scope_filter=None,
    ) -> tuple[list[dict], Optional[str], bool]:
        uid = str(user_id or "").strip()
        if not uid:
            return [], None, False
        wanted_kind = str(kind or "").strip().lower()
        if wanted_kind not in ("", SCOPE_REPO, SCOPE_ORG):
            raise ValueError(f"invalid scope kind: {kind!r}")
        bounded = max(0, min(int(limit if limit is not None else DEFAULT_LIMIT), self.max_limit))
        if bounded <= 0:
            return [], None, False
        after = decode_cursor(cursor)
        candidates = self._candidate_scopes(uid, wanted_kind)
        if not candidates:
            return [], None, False
        accepted: list[tuple[str, str, Optional[int]]] = []
        has_more = False
        while True:
            page_rows, page_more = self.store.published_scopes(
                candidates, after=after, limit=bounded + 1)
            for row in page_rows:
                if scope_filter is not None and not scope_filter(row[0]):
                    continue
                accepted.append(row)
            if len(accepted) > bounded:
                has_more = True
                accepted = accepted[:bounded]
                break
            if not page_more:
                break
            advanced = page_rows[-1][0] if page_rows else after
            if advanced <= after:
                break
            after = advanced
        items = [
            {
                "scope": scope,
                "kind": scope_kind(scope),
                "current_version": current_version,
                "ceiling": ceiling,
            }
            for scope, ceiling, current_version in accepted
        ]
        next_cursor = encode_cursor(items[-1]["scope"]) if has_more and items else None
        return items, next_cursor, has_more
