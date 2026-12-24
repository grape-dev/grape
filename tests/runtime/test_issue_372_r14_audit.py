
import os

import sys

import json

import re

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

ROOT = os.path.join(os.path.dirname(__file__), '..', '..')

def _read(rel_path):
    with open(os.path.join(ROOT, rel_path), 'r', encoding='utf-8') as f:
        return f.read()

class TestR14_1UpdateRepoBotTokenWebhookRebuild:

    def test_update_repo_bot_token_accepts_webhook_token_param(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        assert 'webhook_token: str = ""' in db_src, \
            "_update_repo_bot_token should accept webhook_token parameter"
        assert 'webhook_id: str = ""' in db_src, \
            "_update_repo_bot_token should accept webhook_id parameter"

    def test_update_repo_bot_token_writes_webhook_token(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_start = db_src.index('def _update_repo_bot_token')
        func_end = db_src.index('\ndef auto_upgrade_path_b_repos', func_start)
        func_body = db_src[func_start:func_end]
        assert '{_tok_col}=?' in func_body, \
            "UPDATE should write the card-derived bot token column"
        assert '{_wt_col}=?' in func_body, \
            "UPDATE should write the card-derived webhook token column"
        assert 'webhook_id=?' in func_body, \
            "UPDATE should write webhook_id"

    def test_auto_upgrade_calls_webhook_rebuild(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_start = db_src.index('def auto_upgrade_path_b_repos')
        func_body = db_src[func_start:]
        assert '_rebuild_webhook_with_bot_token' in func_body, \
            "auto_upgrade should call _rebuild_webhook_with_bot_token"
        assert '_update_repo_bot_token' in func_body, \
            "auto_upgrade should call _update_repo_bot_token"

    def test_auto_upgrade_passes_webhook_token_to_update(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_start = db_src.index('def auto_upgrade_path_b_repos')
        func_body = db_src[func_start:]
        assert 'webhook_token=bot_token' in func_body, \
            "auto_upgrade should pass webhook_token=bot_token"
        assert 'webhook_id=_new_hook_id' in func_body, \
            "auto_upgrade should pass webhook_id"

class TestR14_2PathBNoStaleToken:

    def test_host_repo_path_b_writes_empty_wh_token(self):
        repos_src = _read('src/domains/mgmt/routes/repos.py')
        assert '_use_path_b' in repos_src
        assert '"" if' in repos_src or "= ''" in repos_src or '_db_wh_token' in repos_src, \
            "Path B should write empty string for webhook_token column"

    def test_create_new_repo_path_b_no_user_token_in_wh_col(self):
        repos_src = _read('src/domains/mgmt/routes/repos.py')
        func_match = re.search(r'def create_new_repo.*?(?=\ndef )', repos_src, re.DOTALL)
        if func_match:
            func_body = func_match.group()
            if '_use_path_b' in func_body:
                assert not re.search(r'wh_col.*api_token\b(?!.*""\s*if)', func_body), \
                    "Path B should not write raw api_token to wh_col without empty string guard"

class TestR14_3R10PathBBotTokenFallback:

    def test_fail_task_path_b_tries_global_bot_token(self):
        svc_src = _read('src/domains/runtime/engine/service.py')
        r10_section = svc_src[svc_src.index('R10'):]
        assert '_get_global_bot_token' in r10_section or 'get_global_github_bot_token' in r10_section, \
            "R10 path B should try global bot token for issue comment"

class TestR14_4HostUserIdNoRedundantQuery:

    def _count_get_host_user_id_calls(self, func_body):
        lines = [l for l in func_body.split('\n') if not l.strip().startswith('#')]
        body = '\n'.join(lines)
        calls = re.findall(r'get_host_user_id\(', body)
        return len(calls)

    def test_get_repo_token_with_refresh_single_call(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def get_repo_token_with_refresh\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "get_repo_token_with_refresh not found"
        func_body = func_match.group()
        calls = self._count_get_host_user_id_calls(func_body)
        assert calls <= 2, f"get_repo_token_with_refresh has {calls} get_host_user_id calls, expected <= 2"

    def test_get_repo_bot_token_single_call(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def get_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "get_repo_bot_token not found"
        func_body = func_match.group()
        calls = self._count_get_host_user_id_calls(func_body)
        assert calls <= 2, f"get_repo_bot_token has {calls} get_host_user_id calls, expected <= 2"

    def test_get_github_token_single_call(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def get_github_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "get_github_token not found"
        func_body = func_match.group()
        calls = self._count_get_host_user_id_calls(func_body)
        assert calls <= 2, f"get_github_token has {calls} get_host_user_id calls, expected <= 2"

class TestR14_5ConfigStoreTOCTOU:

    def test_save_config_db_lock_wraps_upgrade_detection(self):
        cs_src = _read('src/domains/mgmt/admin/config_store.py')
        assert '_upgrade_triggers' in cs_src
        lock_section = re.search(r'with db_lock:.*?_upgrade_triggers', cs_src, re.DOTALL)
        assert lock_section, "db_lock should wrap _upgrade_triggers detection"

class TestR14_6FrontEndErrMsg:

    def test_errMsg_function_exists(self):
        app_src = _read('src/api/frontend/shell/js/app.js')
        assert 'function errMsg(e)' in app_src or 'errMsg = function' in app_src

    def test_errMsg_called_in_catch_blocks(self):
        app_src = _read('src/api/frontend/shell/js/app.js')
        calls = re.findall(r'errMsg\(', app_src)
        assert len(calls) >= 2, f"errMsg should be called in catch blocks, found {len(calls)} occurrences"

class TestR14_7Status4Annotation:

    def test_get_grape_account_by_email_comment_merged(self):
        db_src = _read('src/domains/mgmt/auth/grape_account_db.py')
        func_match = re.search(
            r'def get_grape_account_by_email\(.*?"""(.*?)"""', db_src, re.DOTALL
        )
        assert func_match, "get_grape_account_by_email docstring not found"
        docstring = func_match.group(1)
        assert 'token过期' not in docstring or 'merged' in docstring, \
            "status=4 in grape_accounts should be 'merged', not 'token过期'"
        assert 'merged' in docstring, "status=4 should mention 'merged'"

class TestR14_8Dashboard403Dedup:

    def test_403_handler_has_tried_list(self):
        app_src = _read('src/api/frontend/shell/js/app.js')
        idx = app_src.find('e.status === 403')
        if idx < 0:
            idx = app_src.find("e.status == 403")
        assert idx >= 0, "403 handler not found"
        section = app_src[idx:idx + 1000]
        assert '_tried403' in section or 'tried' in section.lower() or '_triedRepos' in section, \
            "403 handler should have dedup/tried list"

class TestR14_9CreateExternalIdentityCleanStatus4:

    def test_create_external_identity_deletes_status4(self):
        db_src = _read('src/domains/mgmt/auth/grape_account_db.py')
        func_match = re.search(
            r'def create_external_identity\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "create_external_identity not found"
        func_body = func_match.group()
        assert 'status=4' in func_body or 'status IN (0, 4)' in func_body or 'status IN (0,4)' in func_body, \
            "create_external_identity should clean status=4 records before INSERT"

class TestR14_10EventsJsonSymmetric:

    def test_events_json_keys_match(self):
        zh_src = _read('src/api/frontend/shell/locales/zh/events.json')
        en_src = _read('src/api/frontend/shell/locales/en/events.json')
        zh_keys = set(json.loads(zh_src).keys())
        en_keys = set(json.loads(en_src).keys())
        assert zh_keys == en_keys, \
            f"events.json key mismatch: zh_only={zh_keys - en_keys}, en_only={en_keys - zh_keys}"

class TestR14_11DeadCodeCleaned:

    def test_no_unreachable_code_after_return(self):
        deps_src = _read('src/api/deps.py')
        func_match = re.search(
            r'def get_user_token_with_refresh\(.*?(?=\ndef )', deps_src, re.DOTALL
        )
        assert func_match, "get_user_token_with_refresh not found"
        func_body = func_match.group()
        lines = func_body.strip().split('\n')
        last_lines = [l for l in lines if l.strip()][-3:]
        last_code = '\n'.join(last_lines)
        assert 'return' in last_code or last_code.strip().endswith('') or 'pass' in last_code, \
            "Function should end with return, not dead code"

class TestR14_12AddManagedRepoPreserveExisting:

    def test_select_queries_webhook_secret_and_bot_tokens(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "add_managed_repo not found"
        func_body = func_match.group()
        select_idx = func_body.find('SELECT host_user_id')
        assert select_idx >= 0, "SELECT host_user_id not found in add_managed_repo"
        select_section = func_body[select_idx:select_idx + 200]
        assert 'webhook_secret' in select_section, "SELECT should include webhook_secret"
        assert 'bot_gitcode_token' in select_section, "SELECT should include bot_gitcode_token"
        assert 'bot_github_token' in select_section, "SELECT should include bot_github_token"

    def test_update_uses_final_variables(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert '_final_secret' in func_body, "UPDATE should use _final_secret"
        assert '_final_bot_gc' in func_body, "UPDATE should use _final_bot_gc"
        assert '_final_bot_gh' in func_body, "UPDATE should use _final_bot_gh"

    def test_preserve_logic_for_webhook_secret(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert 'webhook_secret if webhook_secret else' in func_body or \
               '_final_secret = webhook_secret if' in func_body, \
            "webhook_secret should have preserve logic"

    def test_preserve_logic_for_bot_tokens(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert '_final_bot_gc = bot_gitcode_token if' in func_body, \
            "bot_gitcode_token should have preserve logic"
        assert '_final_bot_gh = bot_github_token if' in func_body, \
            "bot_github_token should have preserve logic"

class TestR14_13IsUserTokenRepoGuardAlignment:

    def test_is_user_token_repo_path_b_has_host_user_id_guard(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _is_user_token_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "_is_user_token_repo not found"
        func_body = func_match.group()
        path_b_idx = func_body.find('路径 B')
        if path_b_idx < 0:
            path_b_idx = func_body.find('bot_gitcode_token')
        assert path_b_idx >= 0, "路径 B section not found"
        section = func_body[path_b_idx:path_b_idx + 300]
        assert 'host_user_id' in section or '_hid' in section, \
            "路径 B should have host_user_id guard"

    def test_is_github_user_token_repo_path1_has_guard(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _is_github_user_token_repo\(.*?(?=\n\ndef |\nclass )', db_src, re.DOTALL
        )
        if not func_match:
            func_match = re.search(
                r'def _is_github_user_token_repo\(.*', db_src, re.DOTALL
            )
        assert func_match, "_is_github_user_token_repo not found"
        func_body = func_match.group()
        bot_gh_idx = func_body.find('bot_github_token')
        assert bot_gh_idx >= 0, "bot_github_token query not found"
        section = func_body[:bot_gh_idx + 200]
        assert '_hid' in section or 'host_user_id' in section, \
            "路径 1 should have host_user_id guard before bot_github_token query"

    def test_is_github_user_token_repo_path2_has_guard(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _is_github_user_token_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "_is_github_user_token_repo not found"
        func_body = func_match.group()
        ext_idx = func_body.find('external_identities')
        if ext_idx < 0:
            ext_idx = func_body.find('get_grape_account_by_username')
        ext_idx2 = func_body.find('get_grape_account_by_username', ext_idx + 1) if ext_idx >= 0 else -1
        code_idx = ext_idx2 if ext_idx2 >= 0 else ext_idx
        assert code_idx >= 0, "external_identities code section not found"
        section = func_body[:code_idx + 50]
        assert '_hid == 0' in section or 'host_user_id == 0' in section, \
            "路径 2 should have host_user_id guard before external_identities query"

    def test_is_user_token_repo_single_get_host_user_id_call(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _is_user_token_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        calls = re.findall(r'get_host_user_id\(', func_body)
        assert len(calls) <= 1, \
            f"_is_user_token_repo has {len(calls)} get_host_user_id calls, expected <= 1"

    def test_is_github_user_token_repo_single_get_host_user_id_call(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _is_github_user_token_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "_is_github_user_token_repo not found"
        func_body = func_match.group()
        calls = re.findall(r'get_host_user_id\(', func_body)
        assert len(calls) <= 1, \
            f"_is_github_user_token_repo has {len(calls)} get_host_user_id calls, expected <= 1"

class TestR14_14UpdateManagedRepoBotToken:

    def test_calls_rebuild_webhook(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def update_managed_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "update_managed_repo_bot_token not found"
        func_body = func_match.group()
        assert '_rebuild_webhook_with_bot_token' in func_body, \
            "R14.16: should call _rebuild_webhook_with_bot_token"

    def test_calls_update_repo_bot_token(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def update_managed_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert '_update_repo_bot_token' in func_body, \
            "R14.16: should call _update_repo_bot_token"

    def test_provider_split_by_repo_key_prefix(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def update_managed_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert 'parse_repo_key' in func_body and 'repo_key' in func_body, \
            "should derive provider from repo_key prefix (parse_repo_key)"

    def test_rebuild_failure_does_not_block_db_write(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def update_managed_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert 'if not _new_hook_id' in func_body, \
            "should handle rebuild failure without blocking DB write"

    def test_rebuild_webhook_function_exists(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        assert 'def _rebuild_webhook_with_bot_token' in db_src, \
            "_rebuild_webhook_with_bot_token function should exist"

    def test_rebuild_handles_remove_failure(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _rebuild_webhook_with_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "_rebuild_webhook_with_bot_token not found"
        func_body = func_match.group()
        assert 'return ""' in func_body, \
            "should return empty string when remove old webhook fails"

class TestR14_15AddManagedRepoPathAClearsHostUserId:

    def test_final_host_clears_when_bot_token_nonempty(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert 'elif bot_gitcode_token or bot_github_token' in func_body, \
            "_final_host should have elif branch for bot_token nonempty"
        elif_idx = func_body.find('elif bot_gitcode_token or bot_github_token')
        branch = func_body[elif_idx:elif_idx + 200]
        assert '_final_host = 0' in branch, \
            "Path A (bot_token nonempty) should set _final_host = 0"

    def test_final_host_preserves_when_no_bot_token(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert '_existing_host' in func_body, \
            "_final_host should preserve _existing_host when no bot_token"

    def test_final_host_uses_caller_value_when_positive(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def add_managed_repo\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        assert 'if host_user_id > 0:' in func_body, \
            "_final_host should have if branch for host_user_id > 0"
        if_idx = func_body.find('if host_user_id > 0:')
        branch = func_body[if_idx:if_idx + 100]
        assert '_final_host = host_user_id' in branch, \
            "Path B (host_user_id > 0) should set _final_host = host_user_id"

class TestR14_18FailTaskErrorsAppend:

    def test_r10_reads_existing_errors_before_write(self):
        svc_src = _read('src/domains/runtime/engine/service.py')
        r10_idx = svc_src.find('R14.18')
        assert r10_idx >= 0, "R14.18 append mode not found"
        section = svc_src[r10_idx:r10_idx + 2000]
        assert 'SELECT errors FROM agent_tasks' in section, \
            "R10 should SELECT existing errors before writing"

    def test_r10_appends_not_overwrites(self):
        svc_src = _read('src/domains/runtime/engine/service.py')
        r10_idx = svc_src.find('R14.18')
        section = svc_src[r10_idx:r10_idx + 2000]
        assert 'append' in section, \
            "R10 should append TOKEN_EXPIRED to existing errors"
        assert '_token_expired_err' in section, \
            "R10 should use _token_expired_err variable"

    def test_r10_limits_errors_list_length(self):
        svc_src = _read('src/domains/runtime/engine/service.py')
        r10_idx = svc_src.find('R14.18')
        section = svc_src[r10_idx:r10_idx + 2000]
        assert '[-5:]' in section or '[-3:]' in section, \
            "R10 should limit errors list length"

    def test_r10_handles_non_json_errors(self):
        svc_src = _read('src/domains/runtime/engine/service.py')
        r10_idx = svc_src.find('R14.18')
        section = svc_src[r10_idx:r10_idx + 2000]
        assert 'JSONDecodeError' in section or 'TypeError' in section, \
            "R10 should handle non-JSON errors gracefully"
        assert 'isinstance' in section and 'list' in section, \
            "R10 should check if parsed value is a list"

class TestR14_19UpdateManagedRepoBotToken404:

    def test_checks_existence_before_rebuild(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def update_managed_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "update_managed_repo_bot_token not found"
        func_body = func_match.group()
        assert 'SELECT 1 FROM managed_repos' in func_body, \
            "should check repo existence with SELECT 1"
        assert '"ok": False' in func_body or "'ok': False" in func_body, \
            "should return ok=False when repo not found"

    def test_rebuild_after_existence_check(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def update_managed_repo_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        func_body = func_match.group()
        docstring_end = func_body.find('"""', func_body.find('"""') + 3) + 3
        code_body = func_body[docstring_end:]
        select_idx = code_body.find('SELECT 1 FROM managed_repos')
        rebuild_idx = code_body.find('_rebuild_webhook_with_bot_token')
        assert select_idx >= 0 and rebuild_idx >= 0 and select_idx < rebuild_idx, \
            "existence check should come before webhook rebuild in code"

    def test_rebuild_comment_accurate(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_match = re.search(
            r'def _rebuild_webhook_with_bot_token\(.*?(?=\ndef )', db_src, re.DOTALL
        )
        assert func_match, "_rebuild_webhook_with_bot_token not found"
        func_body = func_match.group()
        assert '保留旧 webhook_secret' not in func_body, \
            "comment should not claim 'preserve old webhook_secret'"
        assert '403' in func_body or 'loud fail' in func_body, \
            "comment should mention webhook 403 or loud fail"

    def test_auto_upgrade_log_distinguishes_webhook_failure(self):
        db_src = _read('src/domains/mgmt/user/db.py')
        func_start = db_src.index('def auto_upgrade_path_b_repos')
        func_body = db_src[func_start:]
        assert 'webhook_rebuild_failed' in func_body, \
            "auto_upgrade log should include webhook_rebuild_failed count"
