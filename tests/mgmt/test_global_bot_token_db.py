"""Issue #345 方向2：全局 bot token DB 迁移 + 统一入口测试。

F-C（Issue #5302）后语义：平台行（grape_t_repo_platforms）是唯一可写事实；
legacy meta / 种子文件只在平台行为空时做一次性「首次种子」回填。
本文件按新语义重写解析类用例（原「DB → 文件」两段回落链已删除）。
"""
import json
import pytest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock


@pytest.fixture
def fresh_db():
    """每个测试用独立内存 SQLite。"""
    import src.kernel.session_manager as sm
    sm.db = MagicMock()
    sm.db_lock = MagicMock()
    sm.db.cursor.return_value = sm.db.cursor.return_value or MagicMock()
    # 模拟 meta 表读写
    _meta = {}
    cursor = MagicMock()
    def _execute(sql, params=()):
        sql_upper = sql.strip().upper()
        if sql_upper.startswith("SELECT VALUE FROM META"):
            key = params[0] if params else ""
            cursor.fetchone.return_value = (_meta.get(key, ""),) if key in _meta else None
        elif sql_upper.startswith("INSERT OR REPLACE INTO META"):
            key, val = params[0], params[1]
            _meta[key] = val
    cursor.execute = _execute
    sm.db.cursor.return_value = cursor
    return _meta, cursor


def _platform_rows(*usernames):
    """构造 RepoPlatformRepo.list_all 的返回行（只带 bot_username）。"""
    return [SimpleNamespace(bot_username=u) for u in usernames]


class TestGlobalGitcodeBotToken:
    """统一入口：平台行 → legacy 首次种子（60s 缓存）。"""

    def setup_method(self):
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()

    def test_platform_row_wins(self, fresh_db):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_row", return_value={"token_enc": "enc"}), \
             patch.object(d, "_decrypt_repo_secret", return_value="db_token_123"), \
             patch.object(d, "_legacy_platform_bot_seed") as seed:
            result = d.get_global_gitcode_bot_token()
        assert result == "db_token_123"
        seed.assert_not_called()

    def test_legacy_seed_fills_empty_platform_row(self, fresh_db):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_row", return_value={}), \
             patch.object(d, "_legacy_platform_bot_seed", return_value="file_token_456"), \
             patch.object(d, "_backfill_platform_bot") as backfill:
            result = d.get_global_gitcode_bot_token()
        assert result == "file_token_456"
        backfill.assert_called_once_with("gitcode", token="file_token_456")

    def test_all_sources_empty_returns_empty(self, fresh_db):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_row", return_value={}), \
             patch.object(d, "_legacy_platform_bot_seed", return_value=""):
            result = d.get_global_gitcode_bot_token()
        assert result == ""

    def test_cache_hits_within_ttl(self):
        """60s 内只查一次 DB。"""
        from src.domains.mgmt.user.db import get_global_gitcode_bot_token
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="cached_tok") as mock_get:
            get_global_gitcode_bot_token()
            get_global_gitcode_bot_token()
            get_global_gitcode_bot_token()
            assert mock_get.call_count == 1  # 只查了一次 DB

    def test_cache_expires_after_ttl(self):
        """TTL 过期后重新查 DB。"""
        import time as _t
        from src.domains.mgmt.user.db import get_global_gitcode_bot_token, _global_bot_cache
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="first") as mock_get:
            get_global_gitcode_bot_token()
            # 模拟过期：把缓存时间戳改为过去
            for k in list(_global_bot_cache.keys()):
                _global_bot_cache[k] = (_global_bot_cache[k][0], _t.time() - 1)
            with patch("src.domains.mgmt.user.db.get_meta_value", return_value="second"):
                result = get_global_gitcode_bot_token()
            assert result == "second"
            assert mock_get.call_count == 1  # 第一次调用

    def test_cache_invalidation(self):
        """admin 改配置后清缓存，下次读走 DB。"""
        from src.domains.mgmt.user.db import get_global_gitcode_bot_token, _invalidate_global_bot_cache
        with patch("src.domains.mgmt.user.db.get_meta_value", return_value="old") as mock_get:
            get_global_gitcode_bot_token()
            _invalidate_global_bot_cache()
            with patch("src.domains.mgmt.user.db.get_meta_value", return_value="new"):
                result = get_global_gitcode_bot_token()
            assert result == "new"
            assert mock_get.call_count == 1  # 清缓存后又查了一次

    def test_no_seed_file_fallback_after_migration(self):
        """迁移完成后（migrated=1）：meta 空值不再回落到种子文件。"""
        import src.domains.mgmt.user.db as d
        _meta_values = {"global_bot_token_migrated": "1", "global_bot_gitcode_token": ""}
        with patch.object(d, "_platform_bot_row", return_value={}), \
             patch.object(d, "get_meta_value", side_effect=lambda k: _meta_values.get(k, "")), \
             patch.object(d, "_bot_seed_value", return_value="file_old_value") as seed:
            result = d.get_global_gitcode_bot_token()
        assert result == ""
        seed.assert_not_called()

    def test_seed_file_fallback_before_migration(self):
        """迁移未完成时（无 migrated 标记）：meta 空值回落到种子文件。"""
        import src.domains.mgmt.user.db as d
        _meta_values = {"global_bot_token_migrated": "", "global_bot_gitcode_token": ""}
        with patch.object(d, "_platform_bot_row", return_value={}), \
             patch.object(d, "get_meta_value", side_effect=lambda k: _meta_values.get(k, "")), \
             patch.object(d, "_bot_seed_value", return_value="file_old_value") as seed, \
             patch.object(d, "_backfill_platform_bot"):
            result = d.get_global_gitcode_bot_token()
        assert result == "file_old_value"
        seed.assert_called_once()


class TestGlobalGithubBotToken:
    def setup_method(self):
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()

    def test_platform_row_wins(self):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_row", return_value={"token_enc": "enc"}), \
             patch.object(d, "_decrypt_repo_secret", return_value="gh_db_token"):
            result = d.get_global_github_bot_token()
        assert result == "gh_db_token"

    def test_legacy_seed_fills_empty_platform_row(self):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_row", return_value={}), \
             patch.object(d, "_legacy_platform_bot_seed", return_value="gh_file_token"), \
             patch.object(d, "_backfill_platform_bot"):
            result = d.get_global_github_bot_token()
        assert result == "gh_file_token"

    def test_all_sources_empty_returns_empty(self):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_row", return_value={}), \
             patch.object(d, "_legacy_platform_bot_seed", return_value=""):
            result = d.get_global_github_bot_token()
        assert result == ""


class TestGlobalBotUsernames:
    """F-C：名单 = 平台行 ∪ 卡 bot_username；不再回落跨平台 pool。"""

    def setup_method(self):
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()

    def _patch_rows(self, *usernames):
        import src.kernel.persistence.repositories_platform_object as repo_mod
        return patch.object(repo_mod.RepoPlatformRepo, "list_all",
                            return_value=_platform_rows(*usernames))

    def test_platform_rows_are_named(self):
        import src.domains.mgmt.user.db as d
        with self._patch_rows("bot1", "bot2"), \
             patch("src.domains.runtime.public.list_vcs_platforms", return_value=[]):
            result = d.get_global_bot_usernames()
        assert result == ["bot1", "bot2"]

    def test_card_seed_when_platform_row_empty(self):
        import src.domains.mgmt.user.db as d
        fake_card = SimpleNamespace(bot_username="fallback_bot")
        with self._patch_rows(), \
             patch("src.domains.runtime.public.list_vcs_platforms", return_value=["github"]), \
             patch("src.domains.runtime.public.get_platform_card", return_value=fake_card):
            result = d.get_global_bot_usernames()
        assert result == ["fallback_bot"]

    def test_both_empty_returns_empty(self):
        import src.domains.mgmt.user.db as d
        with self._patch_rows(), \
             patch("src.domains.runtime.public.list_vcs_platforms", return_value=[]):
            result = d.get_global_bot_usernames()
        assert result == []

    def test_duplicate_usernames_deduplicated(self):
        import src.domains.mgmt.user.db as d
        fake_card = SimpleNamespace(bot_username="bot1")
        with self._patch_rows("bot1"), \
             patch("src.domains.runtime.public.list_vcs_platforms", return_value=["github"]), \
             patch("src.domains.runtime.public.get_platform_card", return_value=fake_card):
            result = d.get_global_bot_usernames()
        assert result == ["bot1"]

    def test_provider_specific_list_does_not_fall_back_to_pool(self):
        import src.domains.mgmt.user.db as d
        with patch.object(d, "_platform_bot_username", return_value=""), \
             patch.object(d, "_card_bot_username", return_value=""):
            assert d.get_global_bot_usernames_for("gitee") == []


class TestGetGlobalBotCredential:
    def setup_method(self):
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()

    def test_returns_token_and_username(self):
        from src.domains.mgmt.user.db import get_global_bot_credential
        with patch("src.domains.mgmt.user.db.get_global_gitcode_bot_token", return_value="tok"), \
             patch("src.domains.mgmt.user.db.get_global_bot_usernames", return_value=["bot_user"]):
            tok, user = get_global_bot_credential()
        assert tok == "tok"
        assert user == "bot_user"

    def test_empty_when_no_config(self):
        from src.domains.mgmt.user.db import get_global_bot_credential
        with patch("src.domains.mgmt.user.db.get_global_gitcode_bot_token", return_value=""), \
             patch("src.domains.mgmt.user.db.get_global_bot_usernames", return_value=[]):
            tok, user = get_global_bot_credential()
        assert tok == ""
        assert user == ""


class TestMigrateGlobalBotTokenToDb:
    """启动迁移逻辑测试。"""

    def test_skip_if_already_migrated(self):
        """DB 已有迁移标记时跳过迁移。"""
        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value="1"), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set:
            from src.api.db_setup import _migrate_global_bot_token_to_db
            _migrate_global_bot_token_to_db()
            mock_set.assert_not_called()

    def test_skip_if_lock_not_acquired(self):
        """其他实例持锁时跳过。"""
        with patch("src.kernel.lock.acquire_lock", return_value=False), \
             patch("src.domains.mgmt.user.db.get_meta_value") as mock_get:
            from src.api.db_setup import _migrate_global_bot_token_to_db
            _migrate_global_bot_token_to_db()
            mock_get.assert_not_called()

    def test_migrate_from_file(self, tmp_path):
        """文件有值、DB 无值时迁移。"""
        config_file = tmp_path / "global-bot-token.json"
        config_data = {
            "gitcode_api_token": "gc_tok_valid_token_1234567890",
            "github_bot_token": "gh_tok_valid_token_9876543210",
            "github_bot_username": "grapedev-bot",
            "bot_usernames": ["bot1"],
            "gitcode_webhook_token": "wh_tok",
            "webhook_url": "https://example.com/webhook",
        }
        config_file.write_text(json.dumps(config_data))

        set_calls = {}
        def mock_set(key, val):
            set_calls[key] = val

        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch("src.domains.mgmt.user.db.set_meta_value", side_effect=mock_set), \
             patch("src.api.db_setup._CONFIG_DIR", str(tmp_path)):
            from src.api.db_setup import _migrate_global_bot_token_to_db
            _migrate_global_bot_token_to_db()

        assert set_calls.get("global_bot_gitcode_token") == "gc_tok_valid_token_1234567890"
        assert set_calls.get("global_bot_github_token") == "gh_tok_valid_token_9876543210"
        assert json.loads(set_calls.get("global_bot_usernames", "[]")) == ["bot1"]
        assert set_calls.get("gitcode_webhook_token") == "wh_tok"
        assert set_calls.get("webhook_url") == "https://example.com/webhook"
        assert set_calls.get("global_bot_token_migrated") == "1"

    def test_skip_placeholder_token(self, tmp_path):
        """占位符 token（含省略号/过短）不迁移。"""
        config_file = tmp_path / "global-bot-token.json"
        config_data = {
            "gitcode_api_token": "ghp_zG...uUef",  # 占位符
            "github_bot_token": "short",  # 过短
        }
        config_file.write_text(json.dumps(config_data))

        set_calls = {}
        def mock_set(key, val):
            set_calls[key] = val

        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch("src.domains.mgmt.user.db.set_meta_value", side_effect=mock_set), \
             patch("src.api.db_setup._CONFIG_DIR", str(tmp_path)):
            from src.api.db_setup import _migrate_global_bot_token_to_db
            _migrate_global_bot_token_to_db()

        assert "global_bot_gitcode_token" not in set_calls  # 占位符没迁
        assert "global_bot_github_token" not in set_calls  # 过短没迁
        assert set_calls.get("global_bot_token_migrated") == "1"  # 迁移标记照写

    def test_db_has_value_skip_overwrite(self, tmp_path):
        """DB 已有值时不覆盖（admin 已配置的值不被文件旧值覆盖）。"""
        config_file = tmp_path / "global-bot-token.json"
        config_data = {
            "gitcode_api_token": "file_old_token_1234567890",
            "github_bot_token": "file_gh_old_token_9876543",
        }
        config_file.write_text(json.dumps(config_data))

        set_calls = {}
        def mock_set(key, val):
            set_calls[key] = val

        # DB 已有 gitcode token，没有 github token
        def mock_get(key):
            if key == "global_bot_gitcode_token":
                return "db_admin_set_token"
            if key == "global_bot_token_migrated":
                return ""  # 未迁移
            return ""

        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock"), \
             patch("src.domains.mgmt.user.db.get_meta_value", side_effect=mock_get), \
             patch("src.domains.mgmt.user.db.set_meta_value", side_effect=mock_set), \
             patch("src.api.db_setup._CONFIG_DIR", str(tmp_path)):
            from src.api.db_setup import _migrate_global_bot_token_to_db
            _migrate_global_bot_token_to_db()

        # gitcode token: DB 有值 → 不覆盖
        assert "global_bot_gitcode_token" not in set_calls
        # github token: DB 无值 → 从文件迁移
        assert set_calls.get("global_bot_github_token") == "file_gh_old_token_9876543"

    def test_skip_if_no_file(self, tmp_path):
        """文件不存在时跳过。"""
        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock"), \
             patch("src.domains.mgmt.user.db.get_meta_value", return_value=""), \
             patch("src.domains.mgmt.user.db.set_meta_value") as mock_set, \
             patch("src.api.db_setup._CONFIG_DIR", str(tmp_path)):
            from src.api.db_setup import _migrate_global_bot_token_to_db
            _migrate_global_bot_token_to_db()
            mock_set.assert_not_called()

    def test_lock_always_released(self):
        """异常时锁也要释放。"""
        with patch("src.kernel.lock.acquire_lock", return_value=True), \
             patch("src.kernel.lock.release_lock") as mock_release, \
             patch("src.domains.mgmt.user.db.get_meta_value", side_effect=Exception("DB error")):
            from src.api.db_setup import _migrate_global_bot_token_to_db
            try:
                _migrate_global_bot_token_to_db()
            except Exception:
                pass
            mock_release.assert_called_once_with("migrate_global_bot_token")
