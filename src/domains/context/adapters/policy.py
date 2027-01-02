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
from src.kernel.repo_key import parse_repo_key, same_repo_key, to_repo_key

from ..domain.scope import (
    SCOPE_ORG,
    SCOPE_REPO,
    org_id_from_scope,
    repo_key_from_scope,
    scope_for_repo,
    scope_kind,
)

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


class ContextPolicy:
    def __init__(self, allow_services: tuple[str, ...] = ("context", "context-producer"), cache_ttl: Optional[float] = None) -> None:
        self.allow_services = set(allow_services)
        self.allow_services_review = {"context-review"}
        self._cache: dict[tuple, tuple[float, object]] = {}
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

    def _cached_value(self, key: tuple, fn):
        if self.cache_ttl <= 0:
            return fn()
        now = time.monotonic()
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry and entry[0] > now:
                return entry[1]
        value = fn()
        with self._cache_lock:
            self._prune_locked(now)
            self._cache[key] = (now + self.cache_ttl, value)
        return value

    def _cached(self, key: tuple, fn) -> bool:
        return bool(self._cached_value(key, fn))

    def _subject_for(self, uid: str, session_key: str, is_agent: bool) -> tuple[str, Optional[str], dict]:
        if is_agent:
            return f"agent:{session_key}", f"grape:{uid}", {"kind": "session", "tier": "write"}
        return f"grape:{uid}", None, {"kind": "jwt", "tier": "write"}

    def _authz_scopes(self, scope: str) -> list[str]:
        from src.api.authz_pep_guard import resolve_repo_scope

        kind = scope_kind(scope)
        if kind == SCOPE_ORG:
            org_id = org_id_from_scope(scope)
            return [f"org:{org_id}"] if org_id else []
        if kind != SCOPE_REPO:
            return []
        repo_key = repo_key_from_scope(scope)
        if not repo_key:
            return []
        scopes: list[str] = []
        primary = resolve_repo_scope(repo_key)
        if primary:
            scopes.append(primary)
        _provider, _owner, repo_name = parse_repo_key(to_repo_key(repo_key))
        for org_id in self._repo_org_ids_cached(repo_key):
            candidate = f"org:{org_id}/repo:{repo_name}"
            if candidate not in scopes:
                scopes.append(candidate)
        return scopes

    def _capability(self, uid: str, session_key: str, is_agent: bool, action: str, scope: str) -> bool:
        from src.api import authz_pep

        prefix = "org" if scope_kind(scope) == SCOPE_ORG else "repo"
        capability = f"{prefix}.context.{action}"
        if authz_pep.mode_for(capability) != "enforce":
            return False
        subject, actor, credential = self._subject_for(uid, session_key, is_agent)
        for authz_scope in self._authz_scopes(scope):
            try:
                allow, _res = authz_pep.authorize(
                    subject=subject,
                    capability=capability,
                    scope=authz_scope,
                    actor=actor,
                    credential=credential,
                )
            except Exception as exc:
                log.warning(f"context policy capability check failed cap={capability} scope={authz_scope}: {exc}")
                continue
            if allow:
                return True
        return False

    def _org_role(self, uid: str, org_id: str) -> str:
        if not uid or not org_id:
            return ""
        from src.domains.mgmt import public as mgmt
        try:
            return str(mgmt.org_member_role(uid, org_id) or "")
        except Exception as exc:
            log.warning(f"context policy org role check failed org={org_id}: {exc}")
            return ""

    def _scope_cache_key(self, scope: str) -> str:
        if scope_kind(scope) == SCOPE_ORG:
            return f"org:{org_id_from_scope(scope)}"
        return repo_key_from_scope(scope) or scope

    def _org_member(self, uid: str, org_id: str) -> bool:
        return self._cached(("orgmember", uid, org_id), lambda: bool(self._org_role(uid, org_id)))

    def _org_manager(self, uid: str, org_id: str) -> bool:
        return self._cached(("orgmanager", uid, org_id),
                            lambda: self._org_role(uid, org_id) in ("owner", "admin"))

    def _repo_org_ids_cached(self, repo_key: str) -> tuple[str, ...]:
        def _load() -> tuple[str, ...]:
            from src.domains.mgmt import public as mgmt
            try:
                return tuple(mgmt.repo_org_ids(repo_key) or ())
            except Exception as exc:
                log.warning(f"context policy repo org lookup failed repo={repo_key}: {exc}")
                return ()

        return self._cached_value(("repoorg", repo_key), _load)

    def _repo_manager(self, uid: str, repo_key: str) -> bool:
        if not uid or not repo_key:
            return False
        from src.domains.mgmt import public as mgmt
        try:
            if mgmt.user_can_manage_repo(uid, repo_key):
                return True
        except Exception as exc:
            log.warning(f"context policy repo manager check failed repo={repo_key}: {exc}")
        return any(self._org_manager(uid, org_id) for org_id in self._repo_org_ids_cached(repo_key))

    def _scope_manager(self, uid: str, scope: str) -> bool:
        kind = scope_kind(scope)
        if kind == SCOPE_ORG:
            return self._org_manager(uid, org_id_from_scope(scope))
        if kind == SCOPE_REPO:
            return self._repo_manager(uid, repo_key_from_scope(scope))
        return False

    def _scope_manager_for(self, uid: str, scope: str) -> bool:
        return self._cached(
            ("manage", uid, self._scope_cache_key(scope)),
            lambda: self._scope_manager(uid, scope),
        )

    def _repo_readable(self, uid: str, repo_key: str) -> bool:
        if not uid or not repo_key:
            return False
        from src.domains.mgmt import public as mgmt
        try:
            if mgmt.has_user_repo_relation(uid, repo_key):
                return True
            if mgmt.user_can_manage_repo(uid, repo_key):
                return True
            if mgmt.repo_readable_by_membership(uid, repo_key):
                return True
            if any(self._org_member(uid, org_id) for org_id in self._repo_org_ids_cached(repo_key)):
                return True
            return bool(self._capability(uid, "", False, "read", scope_for_repo(repo_key)))
        except Exception as exc:
            log.warning(f"context policy repo read check failed repo={repo_key}: {exc}")
            return False

    def _repo_writable(self, uid: str, repo_key: str) -> bool:
        if not uid or not repo_key:
            return False
        try:
            if self._repo_manager(uid, repo_key):
                return True
            return bool(self._capability(uid, "", False, "write", scope_for_repo(repo_key)))
        except Exception as exc:
            log.warning(f"context policy repo write check failed repo={repo_key}: {exc}")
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

    def _session_bound_repo(self, session_key: str, repo_key: str) -> bool:
        return self._cached(
            ("session_bound", session_key, repo_key),
            lambda: same_repo_key(self._session_repo(session_key), repo_key),
        )

    def _session_bound_org(self, session_key: str, org_id: str) -> bool:
        def _check() -> bool:
            bound_repo = self._session_repo(session_key)
            if not bound_repo:
                return False
            return org_id in self._repo_org_ids_cached(bound_repo)

        return self._cached(("session_org_bound", session_key, org_id), _check)

    def default_ceiling(self, envelope: Envelope, scope: str) -> Visibility:
        raw = str(os.environ.get("GRAPE_CONTEXT_DEFAULT_CEILING") or "team").strip().lower()
        try:
            return Visibility(raw)
        except ValueError:
            return Visibility.TEAM

    def _org_audience(self, uid: str, scope: str) -> bool:
        if scope_kind(scope) == SCOPE_ORG:
            return self._org_member(uid, org_id_from_scope(scope))
        if scope_kind(scope) == SCOPE_REPO:
            repo_key = repo_key_from_scope(scope)
            return any(self._org_member(uid, org_id) for org_id in self._repo_org_ids_cached(repo_key))
        return False

    def resolve_clearance(self, user: dict, scope: str, requested: Visibility) -> Visibility:
        auth = str(user.get("auth_type") or user.get("token_type") or "")
        if auth in ("internal", "admin") or user.get("is_platform_admin") or user.get("role") == "admin":
            return requested
        uid = str(user.get("id") or "")
        if auth in ("session_token", "takeover"):
            if requested == Visibility.ORG:
                return Visibility.TEAM
            return requested
        if not uid or not scope_kind(scope):
            return Visibility.TEAM
        if requested == Visibility.PRIV:
            return Visibility.PRIV if self._scope_manager_for(uid, scope) else Visibility.TEAM
        if requested == Visibility.ORG:
            if self._scope_manager_for(uid, scope):
                return Visibility.ORG
            if self._cached(("orgaud", uid, scope), lambda: self._org_audience(uid, scope)):
                return Visibility.ORG
            return Visibility.TEAM
        return Visibility.TEAM

    def _authorize(self, envelope: Envelope, scope: str, action: str) -> bool:
        kind = scope_kind(scope)
        if not kind:
            return False
        if envelope.principal.startswith("service:"):
            services = self.allow_services_review if action == "review" else self.allow_services
            return envelope.principal.split(":", 1)[1] in services
        uid, session_key, is_agent = _principal_parts(envelope.principal)
        if not uid:
            return False
        if action == "review" and is_agent:
            return False
        if is_agent and not session_key:
            return False
        if kind == SCOPE_ORG:
            org_id = org_id_from_scope(scope)
            if not org_id:
                return False
            if is_agent:
                in_org = self._session_bound_org(session_key, org_id)
                if action == "read":
                    if in_org and self._org_member(uid, org_id):
                        return True
                    return self._capability(uid, session_key, True, "read", scope)
                if action in ("upload", "write"):
                    if in_org and self._org_manager(uid, org_id):
                        return True
                    return self._capability(uid, session_key, True, "write", scope)
                return self._capability(uid, session_key, True, "write", scope)
            if session_key and not self._session_bound_org(session_key, org_id):
                return False
            if action == "read":
                return self._org_member(uid, org_id) or self._capability(uid, "", False, "read", scope)
            if action in ("upload", "write"):
                return self._org_manager(uid, org_id) or self._capability(uid, "", False, "write", scope)
            return self._org_manager(uid, org_id) or self._capability(uid, "", False, "review", scope)
        repo_key = repo_key_from_scope(scope)
        if not repo_key:
            return False
        if is_agent:
            bound = self._session_bound_repo(session_key, repo_key)
            if action in ("read", "upload"):
                if bound:
                    return True
                return self._capability(
                    uid, session_key, True, "read" if action == "read" else "write", scope)
            if bound:
                return False
            return self._capability(uid, session_key, True, "write", scope)
        if session_key and not self._session_bound_repo(session_key, repo_key):
            return False
        if action == "read":
            return self._cached(("readable", uid, repo_key), lambda: self._repo_readable(uid, repo_key))
        if action in ("upload", "write"):
            return self._repo_writable(uid, repo_key)
        return self._repo_manager(uid, repo_key) or self._capability(uid, "", False, "review", scope)

    def allows_read_scope(self, envelope: Envelope, scope: str) -> bool:
        return self._authorize(envelope, scope, "read")

    def allows_discover_scope(self, envelope: Envelope, scope: str) -> bool:
        uid, session_key, is_agent = _principal_parts(envelope.principal)
        return self._cached(
            ("discover", uid, session_key, is_agent, scope),
            lambda: self._discover_scope_allowed(envelope, scope, uid, session_key, is_agent),
        )

    def _discover_scope_allowed(
        self, envelope: Envelope, scope: str, uid: str, session_key: str, is_agent: bool,
    ) -> bool:
        if not self.allows_read_scope(envelope, scope):
            return False
        from src.api import authz_pep

        prefix = "org" if scope_kind(scope) == SCOPE_ORG else "repo"
        if authz_pep.mode_for(f"{prefix}.context.read") != "enforce":
            return True
        if not uid:
            return False
        return self._capability(uid, session_key, is_agent, "read", scope)

    def readable_visibilities(self, envelope: Envelope) -> tuple[Visibility, ...]:
        uid, _session_key, is_agent = _principal_parts(envelope.principal)
        if is_agent:
            return (Visibility.TEAM, Visibility.ORG)
        if self._scope_manager_for(uid, envelope.scope):
            return (Visibility.PRIV, Visibility.TEAM, Visibility.ORG)
        return (Visibility.TEAM, Visibility.ORG)

    def allows_read(self, envelope: Envelope, artifact: Artifact) -> bool:
        if artifact.visibility == Visibility.PRIV:
            return Visibility.PRIV in self.readable_visibilities(envelope)
        return True

    def allows_upload(self, envelope: Envelope, scope: str) -> bool:
        return self._authorize(envelope, scope, "upload")

    def allows_write(self, envelope: Envelope, op: WriteOp, scope: str) -> bool:
        if not scope_kind(scope):
            return False
        if envelope.principal.startswith("service:"):
            return envelope.principal.split(":", 1)[1] in self.allow_services
        if op in (WriteOp.STAGE, WriteOp.PUBLISH):
            return False
        return self._authorize(envelope, scope, "write")

    def allows_review(self, envelope: Envelope, scope: str) -> bool:
        return self._authorize(envelope, scope, "review")