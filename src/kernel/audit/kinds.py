from __future__ import annotations

import re

_SPLIT = re.compile(r"[^a-z0-9]+")

QUERY_TOKENS = frozenset({
    "search", "query", "list", "overview", "summary", "stats", "statistics",
    "history", "timeline", "preview", "inspect", "validate", "check", "exists",
    "lookup", "resolve", "diff", "compare", "export", "download", "count",
    "counts", "latest", "recent", "trend", "distribution",
})
LOGIN_TOKENS = frozenset({"login", "logout", "signin", "signup"})
UPLOAD_TOKENS = frozenset({"upload", "import", "zip", "attachment"})
CREATE_TOKENS = frozenset({
    "create", "add", "register", "apply", "submit", "fork", "copy", "duplicate",
    "clone", "publish",
})
UPDATE_TOKENS = frozenset({
    "update", "edit", "set", "patch", "rename", "move", "pin", "star", "toggle",
    "enable", "disable", "revoke", "reissue", "bind", "unbind", "assign", "grant",
    "mark", "reset", "sync",
})
ACTION_TOKENS = frozenset({
    "run", "start", "stop", "retry", "refresh", "clean", "recover", "cancel",
    "confirm", "ack", "approve", "reject", "merge", "close", "reopen", "notify",
    "claim", "complete", "fail", "handoff", "renew", "trust", "transfer",
})


def _tokens(method: str, route: str, handler: str) -> set[str]:
    raw = f"{route} {handler}"
    return {t for t in _SPLIT.split(raw.lower()) if t}


def classify(method: str, route: str = "", handler: str = "") -> str:
    method = (method or "").upper()
    toks = _tokens(method, route, handler)
    if toks & QUERY_TOKENS:
        return "query"
    if toks & LOGIN_TOKENS:
        return "login"
    if toks & UPLOAD_TOKENS:
        return "upload"
    if method == "DELETE":
        return "delete"
    if toks & CREATE_TOKENS:
        return "create"
    if toks & UPDATE_TOKENS:
        return "update"
    if toks & ACTION_TOKENS:
        return "action"
    return "write"


def is_query(method: str, route: str = "", handler: str = "") -> bool:
    return classify(method, route, handler) == "query"
