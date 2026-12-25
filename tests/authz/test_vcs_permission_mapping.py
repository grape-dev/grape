"""VCS 角色映射的三平台 fixture：不依赖真实个人凭据。"""

from __future__ import annotations

from src.domains.mgmt.user import repo_manager


def test_gitee_role_mapping(monkeypatch):
    class _Adapter:
        permission_probe_returns_role_dict = True

        def __init__(self, role, level):
            self.role = role
            self.level = level

        def get_collaborator_permission(self, token, owner, repo, login):
            return {"role": self.role, "access_level": self.level}

    import src.domains.mgmt.vcs.factory as factory
    import src.domains.mgmt.vcs.capabilities as caps
    monkeypatch.setattr(caps, "can_probe_permission", lambda _p: True)

    for role, level, maintainer in (("admin", 40, True), ("write", 30, False), ("read", 20, False)):
        monkeypatch.setattr(factory, "resolve_provider", lambda _p, r=role, l=level: _Adapter(r, l))
        got = repo_manager.vcs_user_permission_status("gitee", "t", "o", "r", "u")
        assert got["state"] == "ok"
        assert got["is_maintainer"] is maintainer
        assert got["role"] == role


def test_github_role_mapping(monkeypatch):
    cases = [
        ({"status": 200, "role": "admin"}, "ok", True, "admin"),
        ({"status": 200, "role": "maintain"}, "ok", True, "maintain"),
        ({"status": 200, "role": "push"}, "ok", False, "push"),
        ({"status": 404, "role": ""}, "denied", False, ""),
        ({"status": 500, "role": ""}, "unknown", False, ""),
    ]
    for raw, state, maintainer, role in cases:
        monkeypatch.setattr(repo_manager, "get_github_collaborator_permission_status",
                            lambda *a, raw=raw: raw)
        got = repo_manager.vcs_user_permission_status("github", "t", "o", "r", "u")
        assert got["state"] == state
        assert got["is_maintainer"] is maintainer
        assert got["role"] == role


def test_gitcode_role_mapping(monkeypatch):
    cases = [
        ({"status": 200, "data": {"access_level": 40, "permission": "admin"}}, "ok", True, 40),
        ({"status": 200, "data": {"access_level": 30, "permission": "write"}}, "ok", False, 30),
        ({"status": 403, "data": {}}, "denied", False, 0),
        ({"status": 429, "data": {}}, "unknown", False, 0),
    ]
    for raw, state, maintainer, level in cases:
        monkeypatch.setattr(repo_manager, "get_member_permission_status",
                            lambda *a, raw=raw: raw)
        got = repo_manager.vcs_user_permission_status("gitcode", "t", "o", "r", "u")
        assert got["state"] == state
        assert got["is_maintainer"] is maintainer
        assert got["access_level"] == level