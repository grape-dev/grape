
import os

import sys

from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

REPO_KEY = "gitcode:org/issue491"

def _perm(access_level=0, permission="", role_name="", perms_admin=False):
    return {"access_level": access_level, "permission": permission,
            "role_name": role_name,
            "permissions": {"admin": perms_admin, "push": True, "pull": True}}

class TestCheckGitcodeAdminRoleName:

    def test_custom_admin_role_name_admin(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm(access_level=20, permission="custom",
                                           role_name="Admin")) is True

    def test_role_name_admin_with_developer_level(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm(access_level=30, permission="write",
                                           role_name="Admin")) is True

    def test_role_name_developer_not_admin(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm(access_level=30, permission="write",
                                           role_name="Developer")) is False

    def test_role_name_maintainer_not_admin(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm(access_level=40, permission="write",
                                           role_name="Maintainer")) is False

    def test_role_name_case_insensitive(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm(access_level=20, permission="custom",
                                           role_name="admin")) is True

    def test_no_role_name_fallback_access_level(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(_perm(access_level=50, permission="write")) is True
        assert _is_admin_permission(_perm(access_level=20, permission="custom")) is False


class TestGithubPathUnchanged:

    def test_github_role_name_admin(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission("admin") is True
        assert _is_admin_permission("maintain") is False

    def test_generic_none_fail_closed(self):
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        assert _is_admin_permission(None) is False


class TestAdapterPortShapes:

    def test_gitcode_port_dict_shape(self):
        from src.domains.mgmt.vcs import create_provider
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        with patch("src.domains.mgmt.user.repo_manager.get_member_permission",
                   return_value=_perm(access_level=40, permission="write",
                                      role_name="Maintainer")):
            perm = create_provider("gitcode").get_collaborator_permission("t", "org", "repo", "u")
            assert _is_admin_permission(perm) is False
        with patch("src.domains.mgmt.user.repo_manager.get_member_permission",
                   return_value=_perm(access_level=20, permission="custom",
                                      role_name="Admin")):
            perm = create_provider("gitcode").get_collaborator_permission("t", "org", "repo", "u")
            assert _is_admin_permission(perm) is True

    def test_github_port_str_shape(self):
        from src.domains.mgmt.vcs import create_provider
        from src.domains.mgmt.auth.repo_roles import _is_admin_permission
        with patch("src.domains.mgmt.user.repo_manager.get_github_collaborator_permission",
                   return_value="admin"):
            perm = create_provider("github").get_collaborator_permission("t", "org", "repo", "u")
            assert _is_admin_permission(perm) is True

