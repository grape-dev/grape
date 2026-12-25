import hashlib
import hmac
import re
from datetime import datetime, timezone

CERT_NONE = "none"
CERT_OFFICIAL = "official"

CERT_AUDIT_TABLE = "grape_t_plugin_certification_audit"

_PLUGIN_NAME_NS_RE = re.compile(r"^@([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)$")


class NamespaceViolationError(PermissionError):
    pass


def parse_plugin_name(name: str) -> tuple:
    name = (name or "").strip()
    m = _PLUGIN_NAME_NS_RE.match(name)
    if m:
        return m.group(1), m.group(2)
    return "", name


def ensure_namespace_ownership(name: str, publisher: str) -> tuple:
    ns_owner, bare = parse_plugin_name(name)
    if ns_owner and ns_owner.casefold() != (publisher or "").strip().casefold():
        raise NamespaceViolationError(
            f"命名空间 @{ns_owner} 不属于发布者 {publisher or ''}，拒绝发布（防抢注）")
    return ((publisher or "").strip() if ns_owner else ""), bare


def certification_projection(certification: str) -> dict:
    cert = certification or CERT_NONE
    return {"certification": cert, "certified": cert == CERT_OFFICIAL}


def compute_content_hash(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def verify_content_hash(expected: str, data: bytes) -> bool:
    if not (expected or "").strip():
        return True
    return hmac.compare_digest(expected.strip(), compute_content_hash(data))


def set_certification(plugin_id: int, certified: bool, operator: str) -> dict:
    from src.kernel.session_manager import db, db_lock
    if not (operator or "").strip():
        raise ValueError("operator required")
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        if c.execute("SELECT 1 FROM grape_t_plugin WHERE id=?", (plugin_id,)).fetchone() is None:
            raise LookupError(f"plugin not found: {plugin_id}")
        if certified:
            c.execute(
                "UPDATE grape_t_plugin SET certification=?, certified_by=?, certified_at=?, "
                "revoked_at='', updated_at=datetime('now') WHERE id=?",
                (CERT_OFFICIAL, operator.strip(), now, plugin_id))
            action = "certify"
        else:
            c.execute(
                "UPDATE grape_t_plugin SET certification=?, certified_by='', certified_at='', "
                "revoked_at=?, updated_at=datetime('now') WHERE id=?",
                (CERT_NONE, now, plugin_id))
            action = "revoke"
        c.execute(
            f"INSERT INTO {CERT_AUDIT_TABLE} (plugin_id, action, operator, detail, created_at) "
            "VALUES (?,?,?,?,?)",
            (plugin_id, action, operator.strip(),
             f"certification -> {CERT_OFFICIAL if certified else CERT_NONE}", now))
        db.commit()
    proj = certification_projection(CERT_OFFICIAL if certified else CERT_NONE)
    proj.update({"certified_by": operator.strip() if certified else "",
                 "certified_at": now if certified else ""})
    return proj
