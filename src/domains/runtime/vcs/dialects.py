from __future__ import annotations

import hashlib
import hmac as _hmac

from .base import VcsBackend
from .event_types import (
    ISSUE_OPENED, ISSUE_UPDATED, ISSUE_CLOSED, ISSUE_REOPENED,
    ISSUE_ASSIGNED, ISSUE_LABELED, ISSUE_COMMENT,
    PR_OPENED, PR_UPDATED, PR_CLOSED, PR_MERGED, PR_COMMENT, PR_REVIEW,
    PUSH, TAG_CREATED,
)


def _first(payload: dict, *keys, default=""):
    for k in keys:
        v = payload.get(k)
        if v:
            return v
    return default


def _pick_str(obj, *keys):
    if not isinstance(obj, dict):
        return ""
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def normalize_pull_identity(dialect: str, detail: dict) -> dict:
    obj = detail if isinstance(detail, dict) else {}
    head = obj.get("head") if isinstance(obj.get("head"), dict) else {}
    base = obj.get("base") if isinstance(obj.get("base"), dict) else {}
    if str(dialect or "").lower() == "gitlab":
        diff_refs = obj.get("diff_refs") if isinstance(obj.get("diff_refs"), dict) else {}
        source = (_pick_str(obj, "source_branch", "head_ref")
                  or _pick_str(head, "ref", "label", "branch"))
        target = (_pick_str(obj, "target_branch", "base_ref")
                  or _pick_str(base, "ref", "label", "branch"))
        sha = (_pick_str(head, "sha")
               or _pick_str(obj, "sha", "head_sha")
               or _pick_str(diff_refs, "head_sha"))
        base_sha = (_pick_str(base, "sha") or _pick_str(obj, "base_sha")
                    or _pick_str(diff_refs, "base_sha"))
        web = _pick_str(obj, "web_url", "html_url")
    else:
        source = (_pick_str(head, "ref", "label", "branch")
                  or _pick_str(obj, "source_branch", "head_ref", "head_branch"))
        target = (_pick_str(base, "ref", "label", "branch")
                  or _pick_str(obj, "target_branch", "base_ref"))
        sha = _pick_str(head, "sha") or _pick_str(obj, "head_sha", "sha")
        base_sha = _pick_str(base, "sha") or _pick_str(obj, "base_sha")
        web = _pick_str(obj, "html_url", "web_url")
    return {"source_branch": source or None,
            "target_branch": target or None,
            "sha": sha or None,
            "base_sha": base_sha or None,
            "web_url": web or None}


class WebhookDialect:

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        raise NotImplementedError

    def verify(self, headers: dict, raw_body: bytes, secret: str) -> "tuple[bool, str]":
        raise NotImplementedError


class GitHubDialect(WebhookDialect):

    _EVENT_MAP = {
        "push": PUSH,
        "ping": "ping",
        "issues": ISSUE_OPENED,
        "issue": ISSUE_OPENED,
        "issue_comment": ISSUE_COMMENT,
        "pull_request": PR_OPENED,
        "pull_request_review": PR_REVIEW,
        "note": ISSUE_COMMENT,
        "merge_request": PR_OPENED,
        "tag_push": "tag_push",
        "release": "release",
    }

    @staticmethod
    def _canonical_event_header(event_header: str) -> str:
        h = str(event_header or "").strip().lower()
        if h.endswith(" hook"):
            h = h[:-len(" hook")].strip()
        return h.replace(" ", "_")

    def _issue_type(self, action: str, payload: dict) -> str:
        changes = payload.get("changes") or {}
        if action in ("opened", "open", "created"):
            return ISSUE_OPENED
        if action in ("closed", "close"):
            return ISSUE_CLOSED
        if action in ("reopened", "reopen"):
            return ISSUE_REOPENED
        if action in ("updated", "update", "edit", "edited"):
            if "assignees" in changes or "assignee" in changes:
                return ISSUE_ASSIGNED
            if "labels" in changes:
                return ISSUE_LABELED
            return ISSUE_UPDATED
        if action in ("assigned", "assign", "unassigned", "unassign"):
            return ISSUE_ASSIGNED
        if action in ("labeled", "label", "unlabeled", "unlabel"):
            return ISSUE_LABELED
        return ISSUE_UPDATED

    def _pr_type(self, action: str, payload: dict) -> str:
        obj = payload.get("pull_request") or payload.get("pr") or {}
        merged = obj.get("merged") if isinstance(obj, dict) else None
        if action in ("merge", "merged"):
            return PR_MERGED
        if action in ("closed", "close"):
            return PR_MERGED if merged else PR_CLOSED
        if action in ("opened", "open"):
            return PR_OPENED
        if action in ("synchronize", "updated", "edited"):
            return PR_UPDATED
        return PR_UPDATED

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        evt_map = dict(self._EVENT_MAP)
        if event_map_overrides:
            evt_map.update(event_map_overrides)
        _canon = self._canonical_event_header(event_header)
        evt = evt_map.get(_canon, event_header)
        action = str(_first(payload, "action", default=""))

        if evt in (ISSUE_OPENED,) or _canon in ("issues", "issue"):
            evt = self._issue_type(action, payload)
        elif evt in (PR_OPENED,) or _canon in ("pull_request", "merge_request"):
            evt = self._pr_type(action, payload)
        elif evt == ISSUE_COMMENT:
            _issue_obj = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
            if (_first(payload, "pull_request_url", "pull_request")
                    or (_issue_obj and _issue_obj.get("pull_request"))):
                evt = PR_COMMENT

        repo = payload.get("repository") or {}
        repo_name = repo.get("full_name") or "/".join(
            x for x in (repo.get("owner", {}).get("login") if isinstance(repo.get("owner"), dict) else "",
                        repo.get("name")) if x) or str(_first(payload, "repo", default=""))
        sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        actor = str(sender.get("login", ""))
        branch = str(_first(payload, "ref", default="")).replace("refs/heads/", "") or \
            str(((payload.get("pull_request") or {}).get("base") or {}).get("ref", ""))
        title = str((payload.get("issue") or payload.get("pull_request") or payload.get("pr") or {}).get("title", ""))
        return {"source": source, "type": evt, "repository": repo_name,
                "branch": branch, "actor": actor, "payload": payload, "title": title}

    def verify(self, headers: dict, raw_body: bytes, secret: str) -> "tuple[bool, str]":
        _h = {str(k).lower(): v for k, v in (headers or {}).items()}
        tok = _h.get("x-gitee-token") or ""
        if tok:
            if _hmac.compare_digest(tok, secret or "\x00"):
                return True, ""
            return False, "signature mismatch"
        sig = _h.get("x-gitee-signature") or ""
        if sig:
            if _hmac.compare_digest(sig, secret or "\x00"):
                return True, ""
            return False, "signature mismatch"
        hub = _h.get("x-hub-signature-256") or ""
        if hub:
            expected = "sha256=" + _hmac.new((secret or "").encode(), raw_body, hashlib.sha256).hexdigest()
            if _hmac.compare_digest(hub, expected):
                return True, ""
            return False, "signature mismatch"
        return False, "missing signature"


class GitLabDialect(WebhookDialect):

    def _map(self, object_kind: str, action: str, payload: dict) -> str:
        changes = payload.get("changes") or {}
        if object_kind == "push":
            return PUSH
        if object_kind == "tag_push":
            return TAG_CREATED
        if object_kind == "issue":
            if action == "open":
                return ISSUE_OPENED
            if action == "close":
                return ISSUE_CLOSED
            if action == "reopen":
                return ISSUE_REOPENED
            if action == "update":
                if "assignees" in changes or "assignee_id" in changes:
                    return ISSUE_ASSIGNED
                if "labels" in changes:
                    return ISSUE_LABELED
                return ISSUE_UPDATED
            return ISSUE_UPDATED
        if object_kind == "note":
            obj = payload.get("object_attributes") or {}
            return PR_COMMENT if str(obj.get("noteable_type", "")) == "MergeRequest" else ISSUE_COMMENT
        if object_kind == "merge_request":
            if action == "merge" or (not action and
                                     (payload.get("object_attributes") or {}).get("state") == "merged"):
                return PR_MERGED
            if action == "close":
                return PR_CLOSED
            if action == "reopen":
                return PR_OPENED
            if action == "open":
                return PR_OPENED
            return PR_UPDATED
        return object_kind

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        kind = str(payload.get("object_kind", ""))
        obj = payload.get("object_attributes") or {}
        action = str(obj.get("action", "")).lower()
        evt = ""
        if event_map_overrides and kind in event_map_overrides:
            evt = str(event_map_overrides[kind])
        if not evt:
            evt = self._map(kind, action, payload)
        repo = ((payload.get("project") or {}).get("path_with_namespace")
                or (payload.get("repository") or {}).get("url", ""))
        actor = str((payload.get("user") or {}).get("username", ""))
        branch = str(obj.get("source_branch", "")) or str(_first(payload, "ref", default="")).replace("refs/heads/", "")
        return {"source": source, "type": evt, "repository": repo,
                "branch": branch, "actor": actor, "payload": payload,
                "title": str(obj.get("title", ""))}

    def verify(self, headers: dict, raw_body: bytes, secret: str) -> "tuple[bool, str]":
        _h = {str(k).lower(): v for k, v in (headers or {}).items()}
        token = _h.get("x-gitlab-token") or ""
        if not token:
            return False, "missing signature"
        if _hmac.compare_digest(token, secret or "\x00"):
            return True, ""
        return False, "signature mismatch"


_DIALECTS = {"github": GitHubDialect, "gitlab": GitLabDialect}


def get_dialect(name: str) -> "WebhookDialect | None":
    cls = _DIALECTS.get(name)
    return cls() if cls else None


class GenericBackend(VcsBackend):

    def __init__(self, card, dialect: WebhookDialect):
        self.card = card
        self.dialect = dialect
        self.name = card.provider
        self.webhook_path = card.webhook_path
        self.event_header_key = card.event_header

    def normalize(self, raw, event_header) -> dict:
        payload = self.decode_payload(raw)
        evt = self.dialect.normalize(payload, event_header, self.card.provider,
                                      self.card.event_map_overrides)
        from .canonical import build_canonical
        return build_canonical(self.card.provider, evt,
                               str(payload.get("action") or ""), card=self.card)

    def verify(self, headers: dict, raw_body: bytes, secret: str) -> "tuple[bool, str]":
        return self.dialect.verify(headers, raw_body, secret)
