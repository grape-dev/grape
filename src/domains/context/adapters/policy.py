from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

from src.domains.context.aci import (
    Artifact,
    Envelope,
    Visibility,
    WriteOp,
)
from src.kernel.repo_key import same_repo_key, to_repo_key

from ..domain.scope import repo_key_from_scope, scope_for_repo

log = logging.getLogger("devops-bot")


def _principal_parts(principal: str) -> tuple[str, str, bool]:
    if principal.startswith("agent:"):
        rest = principal[len("agent:"):]
        if ":u:" in rest:
            session_key, uid = rest.rsplit(":u:", 1)
            return uid, session_key, True
        return "", rest, True
    if principal.startswith("takeover:"):
        rest = principal[len("takeover:"):]
        if ":u:" in rest:
            session_key, uid = rest.rsplit(":u:", 1)
            return uid, session_key, False
        return "", rest, False
    if principal.startswith("u:"):
        return principal[2:], "", False
    if principal.startswith("service:"):
        return principal[len("service:"):], "", False
    return principal, "", False


class RepoPolicy:
    def __init__(self, allow_services: tuple[str, ...] = ("context", "context-producer"), cache_ttl: Optional[float] = None) -> None:
        self.allow_services = set(allow_services)
        self.allow_services_review = {"context-review"}
        self._cache: dict[tuple, tuple[float, bool]] = {}
        self._cache_lock = threading.Lock()
        if cache_ttl is None:
            try:
                cache_ttl = float(os.environ.get("GRAPE_CONTEXT_POLICY_CACHE_SECONDS", "5") or 5)
            except ValueError:
                cache_ttl = 5.0
        self.cache_ttl = max(0.0, float(cache_ttl))
        try:
            self._cache_max = max(1, int(os.environ.get("GRAPE_CONTEXT_POLICY_CACHE_MAX", "1024")))
        except ValueError:
            self._cache_max = 1024

    def invalidate(self, principal: str = "", repo_key: str = "") -> None:
        with self._cache_lock:
            if not principal and not repo_key:
                self._cache.clear()
                return
            for key in list(self._cache):
                if principal and any(str(part) == principal for part in key):
                    self._cache.pop(key, None)
                    continue
                if repo_key and any(str(part) == repo_key for part in key):
                    self._cache.pop(key, None)

    def _prune_locked(self, now: float) -> None:
        stale = [k for k, v in self._cache.items() if v[0] <= now]
        for k in stale:
            self._cache.pop(k, None)
        while len(self._cache) > self._cache_max:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest, None)

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def _cached(self, key: tuple, fn) -> bool:
        if self.cache_ttl <= 0:
            return bool(fn())
        now = time.monotonic()
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry and entry[0] > now:
                return entry[1]
        value = bool(fn())
        with self._cache_lock:
            self._prune_locked(now)
            self._cache[key] = (now + self.cache_ttl, value)
        return value

    def _authz_scope(self, repo_key: str) -> str:
        from src.api.authz_pep_guard import resolve_repo_scope
        return resolve_repo_scope(repo_key)

    def _subject_for(self, uid: str, session_key: str, is_agent: bool) -> tuple[str, Optional[str], dict]:
        if is_agent:
            return f"agent:{session_key}", f"grape:{uid}", {"kind": "session", "tier": "write"}
        return f"grape:{uid}", None, {"kind": "jwt", "tier": "write"}

    def _capability(self, uid: str, session_key: str, is_agent: bool, capability: str, repo_key: str) -> bool:
        from src.api import authz_pep
        if authz_pep.mode() == "off":
            return False
        scope = self._authz_scope(repo_key)
        if not scope:
            return False
        subject, actor, credential = self._subject_for(uid, session_key, is_agent)
        try:
            allow, _res = authz_pep.authorize(
                subject=subject,
                capability=capability,
                scope=scope,
                actor=actor,
                credential=credential,
            )
            return bool(allow)
        except Exception as exc:
            log.warning(f"context policy capability check failed cap={capability} repo={repo_key}: {exc}")
            return False

    def _repo_readable(self, uid: str, repo_key: str) -> bool:
        if not uid or not repo_key:
            return False
        from src.domains.mgmt import public as mgmt
        try:
            if mgmt.has_user_repo_relation(uid, repo_key):
                return True
            if mgmt.user_can_manage_repo(uid, repo_key):
                return True
            rows = mgmt.get_managed_repos(uid) or []
            if any(same_repo_key(str(r.get("repo_key") or ""), repo_key) for r in rows):
                return True
            if mgmt.repo_readable_by_membership(uid, repo_key):
                return True
            return bool(self._capability(uid, "", False, "repo.context.read", repo_key))
        except Exception as exc:
            log.warning(f"context policy repo read check failed repo={repo_key}: {exc}")
            return False

    def _repo_writable(self, uid: str, repo_key: str) -> bool:
        if not uid or not repo_key:
            return False
        from src.domains.mgmt import public as mgmt
        try:
            if mgmt.user_can_manage_repo(uid, repo_key):
                return True
            return bool(self._capability(uid, "", False, "repo.context.write", repo_key))
        except Exception as exc:
            log.warning(f"context policy repo write check failed repo={repo_key}: {exc}")
            return False

    def _repo_org_manager(self, uid: str, repo_key: str) -> bool:
        if not uid or not repo_key:
            return False
        from src.domains.mgmt import public as mgmt
        try:
            if mgmt.user_can_manage_repo(uid, repo_key):
                return True
            org_id = str(mgmt.get_repo_org_id(repo_key) or "").strip()
            if not org_id or org_id == "0":
                return False
            return str(mgmt.org_member_role(uid, org_id) or "") in ("owner", "admin")
        except Exception as exc:
            log.warning(f"context policy org manager check failed repo={repo_key}: {exc}")
            return False

    def _session_repo(self, session_key: str) -> str:
        if not session_key:
            return ""
        from src.domains.mgmt.public import session_token_repo_by_session
        try:
            return session_token_repo_by_session(session_key) or ""
        except Exception as exc:
            log.warning(f"context policy session repo lookup failed: {exc}")
            return ""

    def default_ceiling(self, envelope: Envelope, scope: str) -> Visibility:
        raw = str(os.environ.get("GRAPE_CONTEXT_DEFAULT_CEILING") or "team").strip().lower()
        try:
            return Visibility(raw)
        except ValueError:
            return Visibility.TEAM

    def resolve_clearance(self, user: dict, scope: str, requested: Visibility) -> Visibility:
        auth = str(user.get("auth_type") or user.get("token_type") or "")
        if auth in ("internal", "admin") or user.get("is_platform_admin") or user.get("role") == "admin":
            return requested
        if auth in ("session_token", "takeover"):
            if requested == Visibility.ORG:
                return Visibility.TEAM
            return requested
        uid = str(user.get("id") or "")
        if requested != Visibility.ORG:
            return requested
        repo_key = repo_key_from_scope(scope)
        if self._cached(("orgman", uid, repo_key), lambda: self._repo_org_manager(uid, repo_key)):
            return Visibility.ORG
        return Visibility.TEAM

    def allows_read_scope(self, envelope: Envelope, scope: str) -> bool:
        if not scope.startswith("repo:"):
            return False
        repo_key = repo_key_from_scope(scope)
        if not repo_key:
            return False
        if envelope.principal.startswith("service:"):
            return envelope.principal.split(":", 1)[1] in self.allow_services
        uid, session_key, is_agent = _principal_parts(envelope.principal)
        if is_agent:
            if not session_key:
                return False
            if self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
                return True
            return bool(self._cached(("cap", "agent", uid, session_key, "read", repo_key), lambda: self._capability(uid, session_key, True, "repo.context.read", repo_key)))
        if session_key and not self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
            return False
        return bool(self._cached(("readable", uid, repo_key), lambda: self._repo_readable(uid, repo_key)))

    def readable_visibilities(self, envelope: Envelope) -> tuple[Visibility, ...]:
        uid, _session_key, is_agent = _principal_parts(envelope.principal)
        if is_agent:
            return (Visibility.TEAM, Visibility.ORG)
        repo_key = repo_key_from_scope(envelope.scope)
        from src.domains.mgmt import public as mgmt
        try:
            if self._cached(("manage", uid, repo_key), lambda: bool(mgmt.user_can_manage_repo(uid, repo_key))):
                return (Visibility.PRIV, Visibility.TEAM, Visibility.ORG)
        except Exception as exc:
            log.warning(f"context policy priv read check failed repo={repo_key}: {exc}")
        return (Visibility.TEAM, Visibility.ORG)

    def allows_read(self, envelope: Envelope, artifact: Artifact) -> bool:
        if artifact.visibility == Visibility.PRIV:
            return Visibility.PRIV in self.readable_visibilities(envelope)
        return True

    def allows_upload(self, envelope: Envelope, scope: str) -> bool:
        if not scope.startswith("repo:"):
            return False
        repo_key = repo_key_from_scope(scope)
        if not repo_key:
            return False
        if envelope.principal.startswith("service:"):
            return envelope.principal.split(":", 1)[1] in self.allow_services
        uid, session_key, is_agent = _principal_parts(envelope.principal)
        if is_agent:
            if not session_key:
                return False
            if self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
                return True
            return bool(self._cached(("cap", "agent", uid, session_key, "write", repo_key), lambda: self._capability(uid, session_key, True, "repo.context.write", repo_key)))
        if session_key and not self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
            return False
        return bool(self._repo_writable(uid, repo_key))

    def allows_write(self, envelope: Envelope, op: WriteOp, scope: str) -> bool:
        if not scope.startswith("repo:"):
            return False
        repo_key = repo_key_from_scope(scope)
        if envelope.principal.startswith("service:"):
            return envelope.principal.split(":", 1)[1] in self.allow_services
        if op in (WriteOp.STAGE, WriteOp.PUBLISH):
            return False
        uid, session_key, is_agent = _principal_parts(envelope.principal)
        if is_agent:
            if not session_key:
                return False
            if self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
                return False
            return bool(self._cached(("cap", "agent", uid, session_key, "write", repo_key), lambda: self._capability(uid, session_key, True, "repo.context.write", repo_key)))
        if session_key and not self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
            return False
        return bool(self._repo_writable(uid, repo_key))

    def allows_review(self, envelope: Envelope, scope: str) -> bool:
        repo_key = repo_key_from_scope(scope)
        if not repo_key:
            return False
        if envelope.principal.startswith("service:"):
            return envelope.principal.split(":", 1)[1] in self.allow_services_review
        uid, session_key, is_agent = _principal_parts(envelope.principal)
        if is_agent:
            return False
        if session_key and not self._cached(("session_bound", session_key, repo_key), lambda: same_repo_key(self._session_repo(session_key), repo_key)):
            return False
        from src.domains.mgmt import public as mgmt
        try:
            if bool(mgmt.user_can_manage_repo(uid, repo_key)):
                return True
            return bool(self._capability(uid, "", False, "repo.context.review", repo_key))
        except Exception as exc:
            log.warning(f"context policy review check failed repo={repo_key}: {exc}")
            return False
