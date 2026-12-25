import inspect
import os

import pytest


_SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")


def _read_src(rel_path):
    with open(os.path.join(_SRC_DIR, rel_path), encoding="utf-8") as f:
        return f.read()



class TestGitCodePatBindingUnifiedMapping:

    def test_t13_01_gitcode_pat_writes_unified_mapping(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        assert "unified_user_mapping" in src, \
            "settings.py should write unified_user_mapping after PAT binding"
        assert "INSERT OR IGNORE INTO unified_user_mapping" in src, \
            "should use INSERT OR IGNORE (not INSERT OR REPLACE)"
        assert "UPDATE unified_user_mapping SET gitcode_user" in src, \
            "should UPDATE gitcode_user field"

    def test_t13_02_gitcode_pat_updates_existing(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        assert "INSERT OR REPLACE INTO unified_user_mapping" not in src, \
            "should NOT use INSERT OR REPLACE (would overwrite other platform fields)"
        assert "UPDATE unified_user_mapping SET gitcode_user" in src, \
            "should use UPDATE to update gitcode_user (not replace entire row)"

    def test_t13_04_gitcode_uses_gc_login_not_username(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        gc_log_idx = src.find("GitCode token saved")
        assert gc_log_idx > 0
        after_gc = src[gc_log_idx:gc_log_idx + 1200]
        assert "gc_login" in after_gc, \
            "gitcode_user should be gc_login (from GitCode API), not user['username']"
        assert 'user["id"]' in after_gc, \
            "user_id should be user['id'] (grape user id)"



class TestGitHubPatBindingUnifiedMapping:

    def test_t13_03_github_pat_writes_unified_mapping(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        gh_bind_idx = src.find("GitHub token saved")
        assert gh_bind_idx > 0, "GitHub token saved log not found"
        after_log = src[gh_bind_idx:gh_bind_idx + 800]
        assert "unified_user_mapping" in after_log, \
            "unified_user_mapping write should be after GitHub token saved"
        assert "github_login" in after_log, \
            "unified_user_mapping should write github_login"
        assert "gh_login" in after_log, \
            "unified_user_mapping should use gh_login as github_login"
        assert "INSERT OR IGNORE" in after_log, \
            "GitHub should use INSERT OR IGNORE (not INSERT OR REPLACE)"
        assert "UPDATE unified_user_mapping SET github_login" in after_log, \
            "GitHub should UPDATE github_login field"

    def test_t13_04_gitcode_uses_gc_login_not_username(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        gc_log_idx = src.find("GitCode token saved")
        assert gc_log_idx > 0
        after_gc = src[gc_log_idx:gc_log_idx + 1200]
        assert "gc_login" in after_gc, \
            "gitcode_user should be gc_login (from GitCode API), not user['username']"
        assert 'user["id"]' in after_gc, \
            "user_id should be user['id'] (grape user id)"



class TestPipelineActorLookup:

    def test_t13_05_pipeline_actor_lookup_will_match(self):
        issues_src = _read_src("api/issues_center.py")
        assert "unified_user_mapping" in issues_src, \
            "_get_user_id_by_gitcode should query unified_user_mapping"
        assert "gitcode_user" in issues_src, \
            "_get_user_id_by_gitcode should query gitcode_user field"
        assert "github_login" in issues_src, \
            "_get_user_id_by_gitcode should also query github_login field"



class TestDualPlatformNoOverwrite:

    def test_t13_06_no_insert_or_replace(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        assert "INSERT OR REPLACE INTO unified_user_mapping" not in src, \
            "must NOT use INSERT OR REPLACE for unified_user_mapping (would overwrite other platform fields)"

    def test_t13_07_gitcode_update_only_gitcode_fields(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        gc_log_idx = src.find("GitCode token saved")
        after_gc = src[gc_log_idx:gc_log_idx + 1000]
        update_idx = after_gc.find("UPDATE unified_user_mapping SET gitcode_user")
        assert update_idx > 0
        update_block = after_gc[update_idx:update_idx + 200]
        assert "github_login" not in update_block, \
            "GitCode UPDATE should NOT touch github_login field"

    def test_t13_07b_github_update_only_github_fields(self):
        src = _read_src("domains/mgmt/routes/settings.py")
        gh_log_idx = src.find("GitHub token saved")
        after_gh = src[gh_log_idx:gh_log_idx + 800]
        update_idx = after_gh.find("UPDATE unified_user_mapping SET github_login")
        assert update_idx > 0
        update_line = after_gh[update_idx:after_gh.find("\n", update_idx) + 1]
        assert "gitcode_user" not in update_line, \
            "GitHub UPDATE should NOT touch gitcode_user field"
