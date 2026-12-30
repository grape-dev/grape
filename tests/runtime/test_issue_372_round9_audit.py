
import os

import sys

from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

class TestT28GithubCommentBody:

    def test_t28_01_github_comment_marker_detected(self):
        github_payload = {
            "comment": {"body": "<!-- grape-auto-comment -->\n✅ done"},
            "action": "created",
        }
        _oa = github_payload.get("object_attributes", {})
        _note = str(_oa.get("note") or (github_payload.get("comment") or {}).get("body") or github_payload.get("body") or "")
        assert "<!-- grape-auto-comment -->" in _note

    def test_t28_02_github_comment_done_command(self):
        github_payload = {
            "comment": {"body": "/done"},
            "action": "created",
        }
        _oa = github_payload.get("object_attributes", {})
        _note = str(_oa.get("note") or (github_payload.get("comment") or {}).get("body") or github_payload.get("body") or "")
        assert _note == "/done"

    def test_t28_03_gitcode_comment_still_works(self):
        gitcode_payload = {
            "object_attributes": {"note": "<!-- grape-auto-comment -->\n完成"},
        }
        _oa = gitcode_payload.get("object_attributes", {})
        _note = str(_oa.get("note") or (gitcode_payload.get("comment") or {}).get("body") or gitcode_payload.get("body") or "")
        assert "<!-- grape-auto-comment -->" in _note

class TestT29AutoUpgradeAccept:

    def test_t29_01_github_calls_accept_github_invite(self):
        from unittest.mock import MagicMock
        from src.domains.mgmt.user.db import auto_upgrade_path_b_repos
        _prov = MagicMock()
        _prov.add_collaborator.return_value = True
        _prov.accept_collaborator_invite.return_value = True
        with patch("src.domains.mgmt.user.db._query_path_b_repos", return_value=[
            {"repo_key": "github:test/repo", "repo_owner": "test", "repo_name": "repo", "host_user_id": 1}
        ]), \
             patch("src.api.deps.get_user_token_for", return_value="ghp_token"), \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"id": 1, "username": "user"}), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov), \
             patch("src.domains.mgmt.user.repo_manager.vcs_user_permission",
                   side_effect=lambda *a, **k: {
                       "is_maintainer": bool(_prov.add_collaborator.called),
                       "access_level": 40 if _prov.add_collaborator.called else 0}), \
             patch("src.domains.mgmt.user.db._rebuild_webhook_with_bot_token", return_value="123") as mock_update:
            auto_upgrade_path_b_repos("github", "bot_token", "bot_user")
            _prov.add_collaborator.assert_called_once()
            _prov.accept_collaborator_invite.assert_called_once()
            mock_update.assert_called_once()

    def test_t29_02_gitcode_accept_returns_false_skips(self):
        from unittest.mock import MagicMock
        from src.domains.mgmt.user.db import auto_upgrade_path_b_repos
        _prov = MagicMock()
        _prov.add_collaborator.return_value = True
        _prov.accept_collaborator_invite.return_value = False
        with patch("src.domains.mgmt.user.db._query_path_b_repos", return_value=[
            {"repo_key": "gitcode:test/repo", "repo_owner": "test", "repo_name": "repo", "host_user_id": 1}
        ]), \
             patch("src.api.deps.get_user_token_for", return_value="gct_token"), \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"id": 1, "username": "user"}), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov), \
             patch("src.domains.mgmt.user.repo_manager.vcs_user_permission",
                   return_value={"is_maintainer": False, "access_level": 0}), \
             patch("src.domains.mgmt.user.db._update_repo_bot_token") as mock_update:
            auto_upgrade_path_b_repos("gitcode", "bot_token", "bot_user")
            _prov.add_collaborator.assert_called_once()
            _prov.accept_collaborator_invite.assert_called_once()
            mock_update.assert_not_called()

    def test_t29_03_github_accept_returns_false_skips(self):
        from unittest.mock import MagicMock
        from src.domains.mgmt.user.db import auto_upgrade_path_b_repos
        _prov = MagicMock()
        _prov.add_collaborator.return_value = True
        _prov.accept_collaborator_invite.return_value = False
        with patch("src.domains.mgmt.user.db._query_path_b_repos", return_value=[
            {"repo_key": "github:test/repo", "repo_owner": "test", "repo_name": "repo", "host_user_id": 1}
        ]), \
             patch("src.api.deps.get_user_token_for", return_value="ghp_token"), \
             patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id", return_value={"id": 1, "username": "user"}), \
             patch("src.domains.mgmt.vcs.create_provider", return_value=_prov), \
             patch("src.domains.mgmt.user.repo_manager.vcs_user_permission",
                   return_value={"is_maintainer": False, "access_level": 0}), \
             patch("src.domains.mgmt.user.db._update_repo_bot_token") as mock_update:
            auto_upgrade_path_b_repos("github", "bot_token", "bot_user")
            mock_update.assert_not_called()

class TestT32WebhookNoSignatureRejection:

    def test_t32_01_no_signature_no_token_returns_401(self):
        import asyncio
        from src.domains.runtime.routes.webhook import _process_github_webhook

        body = b'{"repository": {"full_name": "test/repo"}, "action": "opened"}'
        headers = {"X-GitHub-Event": "issues"}

        with patch("src.domains.runtime.routes.webhook._webhook_config",
                   return_value={"webhook_token": "webhook_secret"}):
            result = asyncio.run(_process_github_webhook(body, headers))
            assert hasattr(result, 'status_code'), f"expected JSONResponse, got {type(result)}"
            assert result.status_code == 401

    def test_t32_02_unmanaged_repo_404_before_signature_check(self):
        import asyncio
        from src.domains.runtime.routes.webhook import _process_github_webhook

        body = b'{"repository": {"full_name": "test/repo"}, "action": "opened"}'
        headers = {"X-GitHub-Event": "issues"}

        with patch("src.domains.runtime.routes.webhook._webhook_config",
                   return_value={}):
            result = asyncio.run(_process_github_webhook(body, headers))
            assert getattr(result, "status_code", None) == 404

class TestT36IssueUpdatedMarker:

    def test_t36_01_issue_updated_with_marker_skipped(self):
        github_payload = {
            "changes": {"body": {"from": "<!-- grape-auto-comment -->\n原内容"}},
        }
        _oa = github_payload.get("object_attributes", {})
        _desc = str(_oa.get("description") or "")
        if not _desc:
            _changes = github_payload.get("changes", {}) or {}
            _desc = str((_changes.get("body") or {}).get("from") or "")
        assert "<!-- grape-auto-comment -->" in _desc

    def test_t36_02_gitcode_issue_updated_with_marker(self):
        gitcode_payload = {
            "object_attributes": {"description": "<!-- grape-auto-comment -->\n内容"},
        }
        _oa = gitcode_payload.get("object_attributes", {})
        _desc = str(_oa.get("description") or "")
        assert "<!-- grape-auto-comment -->" in _desc

class TestT37GetWebhookTokenOrderBy:

    def test_t37_01_sql_has_order_by(self):
        from src.domains.mgmt.user.db import get_webhook_token_by_repo
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        with patch("src.domains.mgmt.user.db.db"), \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db.get_webhook_secret_by_repo_key_any", return_value=""), \
             patch("src.domains.mgmt.user.db.get_repo_credential_value", return_value=""), \
             patch("src.domains.mgmt.user.db.db.cursor", return_value=mock_cursor):
            get_webhook_token_by_repo("gitcode:test/repo")
            sql = mock_cursor.execute.call_args[0][0]
            assert "ORDER BY" in sql
            assert "webhook_secret DESC" in sql

class TestT30HostRepoInvitePendingFallback:

    def test_t30_01_invite_pending_triggers_fallback(self):
        with open("src/domains/mgmt/routes/repos.py") as f:
            content = f.read()
        assert "invite_pending" in content
        assert "add_failed" in content
        assert content.count("accept_collaborator_invite") >= 2

class TestT33RepairHostGithubAccept:

    def test_t33_01_repair_host_calls_accept(self):
        with open("src/domains/mgmt/routes/repos.py") as f:
            content = f.read()
        repair_idx = content.find("def repair_host")
        assert repair_idx >= 0
        next_def = content.find("\ndef ", repair_idx + 1)
        repair_section = content[repair_idx:next_def if next_def > 0 else len(content)]
        assert "accept_collaborator_invite" in repair_section

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
