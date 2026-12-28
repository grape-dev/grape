"""VCS 角色映射与绑定来源常量。"""

from __future__ import annotations

VCS_ROLE_BUNDLE = {
    "admin": "repo-admin",
    "owner": "repo-admin",
    "maintainer": "repo-maintainer",
    "maintain": "repo-maintainer",
    "developer": "repo-developer",
    "write": "repo-developer",
    "push": "repo-developer",
    "read": "repo-viewer",
    "pull": "repo-viewer",
    "triage": "repo-viewer",
    "reporter": "repo-viewer",
}
REPO_ROLE_BUNDLES = ("repo-viewer", "repo-developer", "repo-maintainer", "repo-admin")
_SYNC_SOURCE = "vcs-role-sync"
_LEGACY_SOURCE = "link-org"


def canonical_role(snapshot: dict) -> str:
    """把快照/上游权限结果归一成 admin/maintainer/developer/read/none。"""
    raw = str(snapshot.get("vcs_role") or snapshot.get("role") or "").strip().lower()
    if raw in ("admin", "owner"):
        return "admin"
    if raw in ("maintain", "maintainer"):
        return "maintainer"
    if raw in ("developer", "write", "push"):
        return "developer"
    if raw in ("read", "pull", "triage", "reporter"):
        return "read"
    if raw in ("none", "denied", "no_access"):
        return "none"
    try:
        level = int(snapshot.get("access_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if level >= 50:
        return "admin"
    if level >= 40:
        return "maintainer"
    if level >= 30:
        return "developer"
    if level >= 20:
        return "read"
    return "none"


def project_snapshot(snapshot: dict) -> tuple[str, str | None]:
    """返回 (state, target_bundle)。state ∈ ok / denied / unknown。"""
    state = str(snapshot.get("state") or snapshot.get("vcs_status") or "").strip().lower()
    if state == "unknown":
        return "unknown", None
    if state in ("denied", "none"):
        return "denied", None
    if state != "ok":
        # 缺 state 的旧调用按角色推断；仍无法确认则 fail-safe unknown。
        role = canonical_role(snapshot)
        if not snapshot.get("vcs_role") and not snapshot.get("role") and not snapshot.get("access_level"):
            return "unknown", None
        if role == "none":
            return "denied", None
        return "ok", VCS_ROLE_BUNDLE.get(role)
    role = canonical_role(snapshot)
    if role == "none":
        return "denied", None
    return "ok", VCS_ROLE_BUNDLE.get(role)