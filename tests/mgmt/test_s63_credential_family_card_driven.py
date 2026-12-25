import ast
import json
from unittest.mock import patch, MagicMock

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()



_GUARD_FILES = [
    "src/domains/mgmt/admin/config_store.py",
    "src/domains/mgmt/admin/db.py",
    "src/domains/mgmt/routes/settings.py",
    "src/domains/runtime/engine/bot_token_health.py",
]
_GUARD_USER_DB_FUNCS = ["_path_b_prefix_clause", "_query_path_b_repos", "_rebuild_webhook_url_for_provider"]


def _cmp_platform_operands(node, banned):
    out = []
    for op in [node.left] + list(node.comparators):
        if isinstance(op, ast.Constant) and isinstance(op.value, str) and op.value in banned:
            out.append(op)
    return out


def test_s63_guard_no_platform_compare_in_credential_family():
    import inspect
    banned = {"github", "gitcode", "gitee"}
    offenders = []
    for path in _GUARD_FILES:
        tree = ast.parse(open(path, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                for sub in _cmp_platform_operands(node, banned):
                    offenders.append(f"{path}:L{sub.lineno}:{sub.value}")
    from src.domains.mgmt.user import db as _udb
    for fn_name in _GUARD_USER_DB_FUNCS:
        fn = getattr(_udb, fn_name)
        tree = ast.parse(inspect.getsource(fn))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                for sub in _cmp_platform_operands(node, banned):
                    offenders.append(f"domains/mgmt/user/db.py:{fn_name}:L{sub.lineno}:{sub.value}")
    assert not offenders, f"凭据族文件仍有平台名比较 {len(offenders)} 处: {offenders[:12]}"



def test_s63_swap_columns_card_driven(gitee_card):
    from src.domains.mgmt.admin import config_store as cs
    _prov = MagicMock()
    _prov.verify_token.return_value = {"login": "new_bot"}
    _cursor = MagicMock()
    _cursor.fetchall.return_value = [("gitee:acme/web", "ENCOLD")]
    _cursor.execute.return_value.rowcount = 1
    with patch("src.domains.mgmt.vcs.create_provider", return_value=_prov) as m_cp, \
            patch("src.domains.mgmt.user.db.get_webhook_url", return_value="http://wh/webhook/gitee"), \
            patch("src.domains.mgmt.user.db._get_managed_webhook_id", return_value=0), \
            patch("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                  side_effect=lambda u, p: u), \
            patch("src.domains.mgmt.user.db._decrypt_repo_secret", return_value="old_tok"), \
            patch("src.domains.mgmt.user.db._encrypt_repo_secret", return_value="ENCNEW"), \
            patch("src.kernel.session_manager.db") as _mdb, \
            patch("src.kernel.session_manager.db_lock"):
        _mdb.cursor.return_value = _cursor
        cs.global_bot_token_swap("gitee", "old_tok", "new_tok")
    m_cp.assert_called_with("gitee")
    sql = " ".join(str(c.args[0]) for c in _cursor.execute.call_args_list)
    _all_args = [a for c in _cursor.execute.call_args_list for a in (c.args[1:] or ())]
    assert "grape_t_repo_credentials" in sql and "cred_type" in sql, \
        "swap 步骤 3/6 未走 grape_t_repo_credentials 口径（S82/D58 破坏）"
    assert any("gitee:acme/web" in str(a) for a in _all_args) or \
        any("gitee:acme/web" == str(a) for a in _all_args), \
        "swap 未命中 gitee 凭据域（平台隔离破坏）"
    assert any("ENCNEW" in str(a) for a in _all_args), "swap 未把新 token 加密写回 rc"
    assert {"bot", "webhook"} <= {a for t in _all_args if isinstance(t, tuple)
                                  for a in map(str, t)}, \
        "swap 步骤 6 应对 bot/webhook 两 cred_type 各写一行"
    assert "bot_gitee_token" not in sql and "bot_gitcode_token" not in sql
    _prov.add_collaborator.assert_called()
    _prov.setup_webhook.assert_called()


def test_s63_query_path_b_repos_gitee(gitee_card):
    from src.domains.mgmt.user import db as udb
    from src.domains.mgmt.vcs import create_provider
    create_provider("gitee").token_storage_field()
    _cursor = MagicMock()
    _cursor.fetchall.return_value = []
    with patch.object(udb, "_mg_db") as _mdb, patch.object(udb, "db_lock"), \
            patch.object(udb._insight_public, "repo_keys_with_nonempty_credential",
                         return_value=[]) as has_bot:
        _mdb.cursor.return_value = _cursor
        udb._query_path_b_repos("gitee")
    sql = str(_cursor.execute.call_args.args[0])
    assert "LIKE 'gitee:%'" in sql
    assert has_bot.call_args.args[0] == "bot"
    assert "bot_gitee_token" not in sql, "gitee 无物理列（旧列口径已退役）"


def test_s63_query_path_b_repos_gitcode_parity():
    from src.domains.mgmt.user import db as udb
    _cursor = MagicMock()
    _cursor.fetchall.return_value = []
    with patch.object(udb, "_mg_db") as _mdb, patch.object(udb, "db_lock"):
        _mdb.cursor.return_value = _cursor
        udb._query_path_b_repos("gitcode")
    sql = str(_cursor.execute.call_args.args[0])
    assert "bot_gitcode_token" in sql and "NOT LIKE '%:%'" in sql and "LIKE 'gitcode:%'" in sql


def test_s63_bot_token_health_columns(gitee_card):
    from src.domains.runtime.engine import bot_token_health as bth

    _prov = MagicMock()
    _prov.token_storage_field.return_value = "bot_gitee_token"

    _legacy_a = MagicMock(return_value="tok-legacy")
    with patch("src.domains.mgmt.vcs.create_provider", return_value=_prov), \
            patch("src.domains.mgmt.public.get_repo_credential_value",
                  return_value="tok-rc"), \
            patch("src.domains.mgmt.public.repo_bot_token_from_legacy_column_any",
                  _legacy_a), \
            patch.object(bth, "_set_repo_bot_token_status", MagicMock()):
        bth._verify_single_repo_token("gitee:acme/web", "gitee")
    _legacy_a.assert_not_called()
    assert _prov.verify_token.call_args.args[0] == "tok-rc"

    _legacy_b = MagicMock(return_value="tok-legacy")
    with patch("src.domains.mgmt.vcs.create_provider", return_value=_prov), \
            patch("src.domains.mgmt.public.get_repo_credential_value",
                  return_value=""), \
            patch("src.domains.mgmt.public.repo_bot_token_from_legacy_column_any",
                  _legacy_b), \
            patch("src.domains.mgmt.public._decrypt_repo_secret",
                  lambda raw: raw), \
            patch.object(bth, "_set_repo_bot_token_status", MagicMock()):
        bth._verify_single_repo_token("gitee:acme/web", "gitee")
    _legacy_b.assert_called_once_with("gitee:acme/web", "bot_gitee_token")
    assert _prov.verify_token.call_args.args[0] == "tok-legacy"


def test_s63_settings_repo_config_columns(gitee_card):
    import inspect
    from src.domains.mgmt.routes import settings as st
    src = inspect.getsource(st._repo_credential_snapshot)
    assert "token_storage_field" in src
    get_src = inspect.getsource(st.get_gitcode_repo_config)
    assert "_repo_credential_snapshot" in get_src, "GET 必须走同源读口"


def test_s63_whitelist_row_insert_no_column_lookup():
    from src.domains.mgmt.admin.db import add_login_whitelist
    _cursor = MagicMock()
    _cursor.rowcount = 1
    with patch("src.domains.mgmt.admin.db.db") as _mdb, patch("src.domains.mgmt.admin.db.db_lock"):
        _mdb.cursor.return_value = _cursor
        _mdb.commit.return_value = None
        ok = add_login_whitelist("gitee", "someone", "r")
    assert ok is True
    sql = str(_cursor.execute.call_args.args[0])
    assert "INSERT OR IGNORE INTO login_whitelist (provider, username, remark)" in sql
    assert "username" in sql and "gitee_username" not in sql, "列名映射回潮"
