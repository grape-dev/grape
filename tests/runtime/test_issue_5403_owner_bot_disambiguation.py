import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, SRC)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC, "data", "test_sessions.db"))

from src.kernel import repo_key as rk

STALE = {"username": "same-name-owner", "id": "999999", "type": "user", "verified": False}
REAL_BOT = {"username": "same-name-owner", "id": "3799191", "type": "bot", "verified": True}


class TestValidateOwnerRepoDisambiguation:
    NOT_OWNER = {"owner_id": REAL_BOT["id"], "owner_owns_repo": False}
    OWNS_REPO = {"owner_id": REAL_BOT["id"], "owner_owns_repo": True}

    def test_same_name_stale_bot_entry_passes(self):
        assert rk.validate_owner_repo("same-name-owner", "demo-repo", [STALE],
                                      **self.NOT_OWNER) == ""

    def test_provider_prefix_owner_is_normalized(self):
        assert rk.validate_owner_repo("gitcode:same-name-owner", "demo-repo", [STALE],
                                      **self.NOT_OWNER) == ""

    def test_real_bot_still_rejected(self):
        assert (rk.validate_owner_repo("same-name-owner", "demo-repo", [REAL_BOT],
                                       **self.NOT_OWNER)
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_real_bot_with_prefix_still_rejected(self):
        assert (rk.validate_owner_repo("gitcode:same-name-owner", "demo-repo", [REAL_BOT],
                                       **self.NOT_OWNER)
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_different_account_id_passes(self):
        bot = dict(REAL_BOT, id="5000123")
        assert rk.validate_owner_repo("same-name-owner", "demo-repo", [bot],
                                      **self.NOT_OWNER) == ""

    def test_owner_owning_the_repo_passes_even_with_matching_id(self):
        assert rk.validate_owner_repo("same-name-owner", "demo-repo", [REAL_BOT],
                                      **self.OWNS_REPO) == ""

    def test_reported_non_bot_type_does_not_exempt_a_real_bot(self):
        bot = dict(REAL_BOT, type="user")
        assert (rk.validate_owner_repo("same-name-owner", "demo-repo", [bot],
                                       **self.NOT_OWNER)
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_legacy_plain_name_list_still_rejects(self):
        assert (rk.validate_owner_repo("grape_dev_bot", "eos-cloud-album",
                                       ["grape_dev_bot"])
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_unrelated_owner_passes(self):
        assert rk.validate_owner_repo("someone_else", "demo-repo", [REAL_BOT],
                                      **self.NOT_OWNER) == ""

    def test_org_repo_owner_zero_regression(self):
        assert rk.validate_owner_repo("grape-dev", "grape", [REAL_BOT],
                                      **self.NOT_OWNER) == ""


class TestRepoTokenDisambiguation:
    def _token_result(self, owner, records, repo="demo-repo", fact=None):
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        g._bot_identity_cache.clear()
        with patch.object(g, "_bot_account_usernames", return_value=records), \
             patch.object(g, "_probe_owner_account", return_value=fact):
            try:
                g._repo_token(owner, repo, {"auth_type": "api_key"}, "gitcode")
                return None
            except HTTPException as e:
                return e

    def test_bare_owner_same_name_passes_validation(self):
        e = self._token_result("same-name-owner", [REAL_BOT],
                               fact={"id": "777", "owns_repo": False})
        assert e is not None and e.status_code == 424, "越过 400 后应停在 424 凭据层"

    def test_prefixed_owner_same_name_passes_validation(self):
        e = self._token_result("gitcode:same-name-owner", [REAL_BOT],
                               fact={"id": "777", "owns_repo": False})
        assert e is not None and e.status_code == 424, "越过 400 后应停在 424 凭据层"

    def test_real_bot_owner_rejected_400(self):
        e = self._token_result("same-name-owner", [REAL_BOT],
                               fact={"id": REAL_BOT["id"], "owns_repo": False})
        assert e is not None and e.status_code == 400
        assert e.detail.get("error_code") == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT

    def test_org_repo_zero_regression(self):
        e = self._token_result("grape-dev", [REAL_BOT], repo="grape", fact=None)
        assert e is not None and e.status_code == 424, "越过 400 后应停在 424 凭据层"

    def _capture_ident_and_rk(self, owner, records, repo="demo-repo"):
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        seen = {}

        def _breaker(ident):
            seen["ident"] = ident
            return False

        def _scope(user, target):
            seen["rk"] = target
            raise HTTPException(status_code=403, detail={"code": 403, "message": "stop"})

        g._bot_identity_cache.clear()
        with patch.object(g, "_bot_account_usernames", return_value=records), \
             patch.object(g, "_probe_owner_account", return_value=None), \
             patch.object(g, "_repo_404_breaker_open", side_effect=_breaker), \
             patch.object(g, "check_session_repo_scope", side_effect=_scope):
            try:
                g._repo_token(owner, repo, {"auth_type": "session_token"}, "gitcode")
            except HTTPException:
                pass
        return seen

    def test_prefixed_owner_yields_no_double_prefix_key(self):
        bare = self._capture_ident_and_rk("same-name-owner", [STALE])
        prefixed = self._capture_ident_and_rk("gitcode:same-name-owner", [STALE])
        assert bare["ident"] == prefixed["ident"] == "gitcode:same-name-owner/demo-repo"
        assert bare["rk"] == prefixed["rk"] == "gitcode:same-name-owner/demo-repo"
        assert "gitcode:gitcode:" not in prefixed["rk"]
        assert not prefixed["rk"].startswith("gitcode:gitcode:")


class TestBotIdentityResolutionFailOpen:
    def test_probe_failure_yields_unverified_record(self):
        from unittest.mock import patch
        from src.api import git_repo_api as g

        g._bot_names_cache.update({"ts": 0.0, "provider": "", "names": []})
        g._bot_identity_cache.clear()
        with patch("src.domains.mgmt.public.get_global_bot_usernames_for",
                   return_value=["same-name-owner"]), \
             patch("src.domains.mgmt.public.get_global_bot_account_identity",
                   return_value=None):
            records = g._bot_account_usernames("gitcode", "same-name-owner")
        assert records and records[0]["username"] == "same-name-owner"
        assert records[0]["verified"] is False
        assert rk.validate_owner_repo("same-name-owner", "demo-repo", records) == ""

    def test_mgmt_facade_returns_none_without_bot_token(self):
        from unittest.mock import patch
        from src.domains.mgmt import public as p

        with patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value=""):
            assert p.get_global_bot_account_identity("gitcode", "same-name-owner") is None

    def test_mgmt_facade_marks_mismatched_registration_as_user(self):
        from unittest.mock import patch
        from src.domains.mgmt import public as p

        class _Prov:
            def verify_token(self, token):
                return {"login": "real_bot_account", "id": "42"}

        with patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value="tok"), \
             patch("src.domains.mgmt.vcs.factory.create_provider",
                   return_value=_Prov()):
            rec = p.get_global_bot_account_identity("gitcode", "same-name-owner")
        assert rec == {"username": "same-name-owner", "type": "user", "verified": False}

    def test_mgmt_facade_logs_resolution_failure_without_credential(self):
        from unittest.mock import MagicMock, patch
        from src.domains.mgmt import public as p

        class _Prov:
            def verify_token(self, token):
                raise RuntimeError("upstream 500")

        fake_log = MagicMock()
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value="SECRET-TOKEN-VALUE"), \
             patch("src.domains.mgmt.vcs.factory.create_provider",
                   return_value=_Prov()), \
             patch.object(p, "log", fake_log):
            assert p.get_global_bot_account_identity("gitcode", "same-name-owner") is None
        assert fake_log.debug.called, "resolution failure must leave a log record"
        _msg = " ".join(str(a) for a in fake_log.debug.call_args_list[0][0])
        assert "gitcode" in _msg and "same-name-owner" in _msg
        assert "SECRET-TOKEN-VALUE" not in _msg, "log must never carry the bot token"

    def test_mgmt_facade_logs_token_lookup_failure(self):
        from unittest.mock import MagicMock, patch
        from src.domains.mgmt import public as p

        fake_log = MagicMock()
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   side_effect=RuntimeError("db down")), \
             patch.object(p, "log", fake_log):
            assert p.get_global_bot_account_identity("gitcode", "same-name-owner") is None
        assert fake_log.debug.called
        _msg = " ".join(str(a) for a in fake_log.debug.call_args_list[0][0])
        assert "gitcode" in _msg and "same-name-owner" in _msg

class TestBotIdentityProbeScope:
    def test_non_matching_owner_does_not_probe(self):
        from unittest.mock import patch
        from src.api import git_repo_api as g

        g._bot_names_cache.update({"ts": __import__("time").monotonic(),
                                   "provider": "gitcode", "names": ["same-name-owner"]})
        g._bot_identity_cache.clear()
        with patch("src.domains.mgmt.public.get_global_bot_account_identity",
                   side_effect=AssertionError("must not probe non-matching owner")):
            assert g._bot_account_usernames("gitcode", "someone_else") == []

    def test_owner_blank_returns_legacy_name_list(self):
        from src.api import git_repo_api as g

        g._bot_names_cache.update({"ts": __import__("time").monotonic(),
                                   "provider": "gitcode", "names": ["same-name-owner"]})
        assert g._bot_account_usernames("gitcode") == ["same-name-owner"]


class TestRepoTokenRealResolutionChain:

    @staticmethod
    def _reset_caches(g):
        g._bot_names_cache.update({"ts": 0.0, "provider": "", "names": []})
        g._bot_identity_cache.clear()

    def _resolve(self, credential_login, owner_fact=None):
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        class _Prov:
            def verify_token(self, token):
                return {"login": credential_login, "id": "3799191"}

        self._reset_caches(g)
        with patch("src.domains.mgmt.public.get_global_bot_usernames_for",
                   return_value=["same-name-owner"]), \
             patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value="SECRET-TOKEN-VALUE"), \
             patch("src.domains.mgmt.vcs.factory.create_provider",
                   return_value=_Prov()), \
             patch("src.domains.mgmt.public.get_owner_account_identity",
                   return_value=owner_fact):
            try:
                g._repo_token("same-name-owner", "demo-repo", {"auth_type": "api_key"}, "gitcode")
                return None
            except HTTPException as e:
                return e

    def test_registered_name_equals_credential_login_passes_when_owner_owns_repo(self):
        e = self._resolve("same-name-owner", {"id": "3799191", "owns_repo": True})
        assert e is not None and e.status_code == 424, "越过 400 后应停在 424 凭据层"

    def test_registered_name_equals_credential_login_rejected_when_repo_not_under_it(self):
        e = self._resolve("same-name-owner", {"id": "3799191", "owns_repo": False})
        assert e is not None and e.status_code == 400
        assert e.detail.get("error_code") == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT

    def test_registered_name_differs_from_credential_login_passes(self):
        e = self._resolve("grape_bot")
        assert e is not None and e.status_code == 424, "越过 400 后应停在 424 凭据层"


class TestBotIdentityCacheBound:
    def test_expired_entries_are_trimmed_and_cache_is_bounded(self):
        from src.api import git_repo_api as g

        g._bot_identity_cache.clear()
        now = 1000.0
        g._bot_identity_cache[("gitcode", "stale")] = (None, now - 1.0)
        for i in range(g._BOT_IDENTITY_CACHE_MAX + 100):
            g._bot_identity_cache[("gitcode", f"u{i}")] = (None, now + 60.0)

        g._bot_identity_cache_trim(now)

        assert len(g._bot_identity_cache) < g._BOT_IDENTITY_CACHE_MAX
        assert ("gitcode", "stale") not in g._bot_identity_cache
        g._bot_identity_cache.clear()
