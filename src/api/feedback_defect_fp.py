from __future__ import annotations

import hashlib
import re

_FIELD_RE = re.compile(
    r"(source_agent|skill_version|skill_scope|skill|env|cli|os|repo|evidence|repro|expected|actual)"
    r"\s*=\s*([^;]*)")

_IDENT_RE = re.compile(r"[a-z_][a-z0-9_\-]{2,}")
_FLAG_RE = re.compile(r"--[a-z][a-z0-9\-]{2,}")
_HTTP_RE = re.compile(r"\b(?:http|status(?:\s*code)?|code)\s*[:=]?\s*([45]\d\d)\b")

_GENERIC = {
    "source", "agent", "feedback", "grape", "skill", "skills", "skill_dir", "runbook",
    "step", "issue", "issues", "pr", "pulls", "status", "state", "json", "cli", "env",
    "repo", "worker", "error", "errors", "failed", "failure", "http", "https", "url",
    "localhost", "server", "token", "auth", "file", "files", "path", "command", "cmd",
    "output", "result", "test", "tests", "true", "false", "none", "null", "http500",
    "from", "import", "name", "cannot", "line", "lock", "wait", "timeout", "while",
}

_FP_HEX_LEN = 16

_MIN_ANCHORS = 2


def parse_fields(description: str) -> dict:
    out: dict = {}
    for m in _FIELD_RE.finditer(description or ""):
        out.setdefault(m.group(1), (m.group(2) or "").strip())
    return out


def anchors_of(text: str) -> tuple:
    if not text:
        return ()
    t = (text or "").lower()
    codes = {"http" + c for c in _HTTP_RE.findall(t)}
    t = re.sub(r"\b(sha|commit|build|version|rev|line|id)\s*[=:]\s*[0-9a-z_.\-]*", " ", t)
    t = re.sub(r"\b[0-9a-f]{8,}\b", " ", t)
    t = re.sub(r"[A-Za-z0-9_.\-]*/[A-Za-z0-9_./\-]*", " /path ", t)
    t = re.sub(r"\d+", " ", t)
    found = set(_IDENT_RE.findall(t)) | set(_FLAG_RE.findall(t)) | codes
    return tuple(sorted(a for a in found if a not in _GENERIC and len(a) > 2))


def _signature_text(desc_fields: dict) -> str:
    for key in ("actual", "evidence", "repro"):
        val = (desc_fields.get(key) or "").strip()
        if val:
            return val
    return ""


def has_hard_anchor(anchors) -> bool:
    return any(("_" in a or a.startswith("--")) for a in anchors)


def defect_fingerprint(target_repo: str, skill_name: str, description: str) -> str:
    anchors = anchors_of(_signature_text(parse_fields(description)))
    if len(anchors) < _MIN_ANCHORS or not has_hard_anchor(anchors):
        return ""
    sig = f"{target_repo or ''}|{skill_name or ''}|{','.join(anchors)}"
    return hashlib.sha1(sig.encode("utf-8")).hexdigest()[:_FP_HEX_LEN]
