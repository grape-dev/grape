import io
import json
import os
import sys
import tempfile
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from src.domains.runtime.storage.scene_sync import (
    _load_config,
    _get_sync_token,
    _compute_scene_hash,
    _validate_scene_nodes,
    _check_skills_exist,
    _parse_version,
    _refresh_cat_cache,
    _download_repo_zip,
    sync_official_scenes,
    _cat_cache,
    _VALID_TAGS,
    _VALID_MODES,
)


_cat_cache_snapshot = {}


def setup_module():
    _cat_cache_snapshot.clear()
    _cat_cache_snapshot.update(_cat_cache)


def teardown_module():
    _cat_cache.clear()
    _cat_cache.update(_cat_cache_snapshot)



class TestLoadConfig:
    def test_defaults(self):
        for k in ("GRAPESKILLS_REPO_URL", "GRAPESKILLS_REPO_BRANCH", "SCENE_SYNC_INTERVAL"):
            os.environ.pop(k, None)
        url, branch = _load_config()
        assert "gitcode.com" in url
        assert branch == "main"

    def test_env_overrides(self):
        os.environ["GRAPESKILLS_REPO_URL"] = "https://example.com/foo/bar"
        os.environ["GRAPESKILLS_REPO_BRANCH"] = "main"
        os.environ["SCENE_SYNC_INTERVAL"] = "600"
        try:
            url, branch = _load_config()
            assert url == "https://example.com/foo/bar"
            assert branch == "main"
        finally:
            for k in ("GRAPESKILLS_REPO_URL", "GRAPESKILLS_REPO_BRANCH", "SCENE_SYNC_INTERVAL"):
                os.environ.pop(k, None)



class TestGetSyncToken:
    def test_env_token_priority(self):
        os.environ["GRAPE_DEV_TOKEN"] = "env_token_123"
        try:
            assert _get_sync_token() == "env_token_123"
        finally:
            os.environ.pop("GRAPE_DEV_TOKEN", None)

    def test_no_token_returns_empty(self):
        os.environ.pop("GRAPE_DEV_TOKEN", None)
        token = _get_sync_token()
        assert isinstance(token, str)



class TestComputeSceneHash:
    def test_empty_dir(self):
        assert _compute_scene_hash("/nonexistent/path") == ""

    def test_consistent_hash(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "scene.json"), "w") as f:
                f.write('{"name":"test"}')
            h1 = _compute_scene_hash(d)
            h2 = _compute_scene_hash(d)
            assert h1 == h2
            assert len(h1) == 64

    def test_different_content_different_hash(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "scene.json"), "w") as f:
                f.write('{"name":"v1"}')
            h1 = _compute_scene_hash(d)
            with open(os.path.join(d, "scene.json"), "w") as f:
                f.write('{"name":"v2"}')
            h2 = _compute_scene_hash(d)
            assert h1 != h2



class TestValidateSceneNodes:
    _VALID_NODES = [
        {"id": "vod", "tag": "vod", "skill": "vod", "mode": "emit", "next": "issue", "handoff": "a2a"},
        {"id": "issue", "tag": "issue", "skill": "issue-advance", "mode": "emit", "next": "coding", "handoff": "a2a"},
        {"id": "coding", "tag": "coding", "skill": "implementation", "mode": "emit", "next": "done", "handoff": "complete"},
    ]

    def test_valid_nodes(self):
        errors = _validate_scene_nodes(self._VALID_NODES)
        assert errors == []

    def test_too_few_nodes(self):
        errors = _validate_scene_nodes([{"id": "vod", "tag": "vod", "skill": "vod", "mode": "emit", "next": "done", "handoff": "complete"}])
        assert len(errors) == 1
        assert "至少 2" in errors[0]

    def test_empty_nodes(self):
        errors = _validate_scene_nodes([])
        assert len(errors) == 1

    def test_invalid_tag(self):
        nodes = [n.copy() for n in self._VALID_NODES]
        nodes[0]["tag"] = "invalid_tag"
        errors = _validate_scene_nodes(nodes)
        assert any("tag" in e for e in errors)

    def test_invalid_mode(self):
        nodes = [n.copy() for n in self._VALID_NODES]
        nodes[0]["mode"] = "invalid_mode"
        errors = _validate_scene_nodes(nodes)
        assert any("mode" in e for e in errors)

    def test_handoff_complete_next_not_done(self):
        nodes = [n.copy() for n in self._VALID_NODES]
        nodes[2]["next"] = "issue"
        errors = _validate_scene_nodes(nodes)
        assert any("complete" in e and "done" in e for e in errors)

    def test_handoff_a2a_next_done(self):
        nodes = [n.copy() for n in self._VALID_NODES]
        nodes[0]["next"] = "done"
        errors = _validate_scene_nodes(nodes)
        assert any("a2a" in e and "done" in e for e in errors)

    def test_broken_chain(self):
        nodes = [n.copy() for n in self._VALID_NODES]
        nodes[0]["next"] = "nonexistent"
        errors = _validate_scene_nodes(nodes)
        assert any("断链" in e or "找不到" in e for e in errors)

    def test_circular_chain(self):
        nodes = [
            {"id": "a", "tag": "vod", "skill": "vod", "mode": "emit", "next": "b", "handoff": "a2a"},
            {"id": "b", "tag": "issue", "skill": "issue-advance", "mode": "emit", "next": "a", "handoff": "a2a"},
        ]
        errors = _validate_scene_nodes(nodes)
        assert any("循环" in e for e in errors)

    def test_duplicate_id(self):
        nodes = [n.copy() for n in self._VALID_NODES]
        nodes[1]["id"] = "vod"
        errors = _validate_scene_nodes(nodes)
        assert any("重复" in e for e in errors)



class TestCheckSkillsExist:
    def test_empty_skill_names(self):
        nodes = [{"id": "vod", "tag": "vod", "skill": "", "mode": "emit", "next": "done", "handoff": "complete"}]
        missing = _check_skills_exist(nodes, "test_scene")
        assert missing == []

    def test_existing_skills(self):
        nodes = [{"id": "vod", "tag": "vod", "skill": "vod", "mode": "emit", "next": "done", "handoff": "complete"}]
        missing = _check_skills_exist(nodes, "test_scene")
        assert isinstance(missing, list)

    def test_nonexistent_skill(self):
        nodes = [{"id": "vod", "tag": "vod", "skill": "nonexistent_skill_xyz", "mode": "emit", "next": "done", "handoff": "complete"}]
        missing = _check_skills_exist(nodes, "test_scene")
        assert "nonexistent_skill_xyz" in missing



class TestParseVersion:
    def test_standard_3part(self):
        assert _parse_version("1.0.0") == (1, 0, 0)
        assert _parse_version("2.5.3") == (2, 5, 3)

    def test_2part_padded(self):
        assert _parse_version("1.0") == (1, 0, 0)
        assert _parse_version("2.5") == (2, 5, 0)

    def test_1part_padded(self):
        assert _parse_version("1") == (1, 0, 0)

    def test_invalid_returns_zero(self):
        assert _parse_version("invalid") == (0, 0, 0)
        assert _parse_version("") == (0, 0, 0)

    def test_comparison(self):
        assert _parse_version("1.0.0") < _parse_version("1.0.1")
        assert _parse_version("1.0.0") < _parse_version("1.1.0")
        assert _parse_version("1.0.0") < _parse_version("2.0.0")
        assert _parse_version("1.0") == _parse_version("1.0.0")
        assert _parse_version("1.0.1") > _parse_version("1.0")



class TestConstants:
    def test_valid_tags(self):
        assert _VALID_TAGS == {"vod", "issue", "coding", "qa", "sre", "chat"}

    def test_valid_modes(self):
        assert _VALID_MODES == {"emit"}



class TestRefreshCatCache:
    def test_refresh_populates_cache(self):
        old = dict(_cat_cache)
        try:
            _refresh_cat_cache()
            assert isinstance(_cat_cache, dict)
        finally:
            _cat_cache.clear()
            _cat_cache.update(old)

    def test_refresh_clears_old(self):
        old = dict(_cat_cache)
        try:
            _cat_cache["stale_key"] = 999
            _refresh_cat_cache()
            assert "stale_key" not in _cat_cache
        finally:
            _cat_cache.clear()
            _cat_cache.update(old)



import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


def _run_async(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _make_zip_bytes(top_dir="grape-skills-dev", scenes=None):
    if scenes is None:
        scenes = {
            "default": {"scene.json": '{"name":"default","nodes":[]}', "README.md": "# Default"},
        }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for scene_name, files in scenes.items():
            for fname, content in files.items():
                zf.writestr(f"{top_dir}/scenes/{scene_name}/{fname}", content)
    return buf.getvalue()


class TestDownloadRepoZip:
    def test_download_and_extract(self):
        async def _run():
            zip_data = _make_zip_bytes()
            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.content = zip_data
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_resp)
            result = await _download_repo_zip(mock_client, "fake_token")
            assert os.path.isdir(result)
            scenes_dir = os.path.join(result, "scenes")
            assert os.path.isdir(scenes_dir)
            assert os.path.isdir(os.path.join(scenes_dir, "default"))
            assert os.path.exists(os.path.join(scenes_dir, "default", "scene.json"))
            import shutil
            shutil.rmtree(os.path.dirname(result), ignore_errors=True)
        _run_async(_run())

    def test_auth_header(self):
        async def _run():
            import src.domains.runtime.storage.scene_sync as _ss
            zip_data = _make_zip_bytes()
            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.content = zip_data
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_resp)
            with patch.object(_ss, "_DL_BASE", "https://raw.gitcode.com"), \
                 patch.object(_ss, "_OWNER_REPO", "grape-dev/grape-skills"), \
                 patch.object(_ss, "_REPO_BRANCH", "main"):
                await _download_repo_zip(mock_client, "fake_token")
            call_args = mock_client.get.call_args
            headers = call_args.kwargs.get("headers", {})
            assert headers.get("Authorization") == "Bearer fake_token"
            import shutil
        _run_async(_run())

    def test_empty_response_raises(self):
        async def _run():
            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.content = b""
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_resp)
            with pytest.raises((ValueError, Exception)):
                await _download_repo_zip(mock_client, "fake_token")
        _run_async(_run())

    def test_no_token_no_auth_header(self):
        async def _run():
            zip_data = _make_zip_bytes()
            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.content = zip_data
            mock_client = AsyncMock()
            mock_client.get = AsyncMock(return_value=mock_resp)
            await _download_repo_zip(mock_client, "")
            call_args = mock_client.get.call_args
            headers = call_args.kwargs.get("headers", {})
            assert "Authorization" not in headers
        _run_async(_run())



class TestSyncOfficialScenes:
    def test_no_token_skips(self):
        async def _run():
            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value=""):
                result = await sync_official_scenes()
                assert result is None
        _run_async(_run())

    def test_zip_download_failure_skips(self):
        async def _run():
            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value="fake_token"):
                with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=AsyncMock(side_effect=Exception("download error"))):
                    result = await sync_official_scenes()
                    assert result is None
        _run_async(_run())

    def test_no_scenes_dir_skips(self):
        async def _run():
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("grape-skills-dev/README.md", "# README")
            zip_data = buf.getvalue()
            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.content = zip_data
            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value="fake_token"):
                with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=AsyncMock(return_value="/tmp/fake_nonexistent")):
                    result = await sync_official_scenes()
                    assert result is None
        _run_async(_run())

    def test_full_sync_new_scene(self):
        async def _run():
            import json as _json
            scene_data = {
                "name": "test_scene",
                "version": "1.0.0",
                "display_name": "测试场景",
                "description": "测试用",
                "category": "general",
                "recommended_template": "",
                "onboarding": "repo-onboarding",
                "tags": ["test"],
                "author": "tester",
                "nodes": [
                    {"id": "vod", "tag": "vod", "skill": "vod", "mode": "emit", "next": "issue", "handoff": "a2a"},
                    {"id": "issue", "tag": "issue", "skill": "issue-advance", "mode": "emit", "next": "done", "handoff": "complete"},
                ],
            }

            zip_data = _make_zip_bytes(scenes={
                "test_scene": {
                    "scene.json": _json.dumps(scene_data),
                    "README.md": "# Test Scene",
                },
            })

            async def mock_download_zip(client, token):
                tmp = tempfile.mkdtemp(prefix="test_sync_")
                with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                    zf.extractall(tmp)
                return os.path.join(tmp, "grape-skills-dev")

            mock_cursor = MagicMock()
            mock_cursor.fetchone = MagicMock(side_effect=[None, (0,)])
            mock_cursor.fetchall = MagicMock(return_value=[])
            mock_cursor.lastrowid = 42
            mock_db = MagicMock()
            mock_db.cursor = MagicMock(return_value=mock_cursor)
            mock_db.commit = MagicMock()

            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value="fake_token"):
                with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=mock_download_zip):
                    with patch("src.domains.runtime.storage.scene_sync._refresh_cat_cache"):
                        with patch.dict("src.domains.runtime.storage.scene_sync._cat_cache", {"general": 1}, clear=False):
                            with patch("src.domains.runtime.storage.scene_sync._check_skills_exist", return_value=[]):
                                with patch("src.kernel.session_manager.db_lock"), \
                                        patch("src.kernel.session_manager.db", mock_db):
                                    with patch("src.domains.runtime.storage.scene_sync._rebuild_scene_skill_ref_by_name"):
                                        with patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                                            result = await sync_official_scenes()

            execute_calls = [str(call) for call in mock_cursor.execute.call_args_list]
            assert any("INSERT" in c for c in execute_calls), \
                f"INSERT not found in execute calls: {execute_calls}"
            assert not any("UPDATE scene_market SET" in c for c in execute_calls), \
                f"UPDATE should not be called for new scene: {execute_calls}"
        _run_async(_run())

    def test_sync_existing_scene_preserves_is_active(self):
        async def _run():
            import json as _json
            scene_data = {
                "name": "test_scene",
                "version": "1.0.0",
                "display_name": "测试场景",
                "description": "测试用",
                "category": "general",
                "recommended_template": "",
                "onboarding": "repo-onboarding",
                "tags": ["test"],
                "author": "tester",
                "nodes": [
                    {"id": "vod", "tag": "vod", "skill": "vod", "mode": "emit", "next": "issue", "handoff": "a2a"},
                    {"id": "issue", "tag": "issue", "skill": "issue-advance", "mode": "emit", "next": "done", "handoff": "complete"},
                ],
            }

            zip_data = _make_zip_bytes(scenes={
                "test_scene": {
                    "scene.json": _json.dumps(scene_data),
                    "README.md": "# Test Scene",
                },
            })

            async def mock_download_zip(client, token):
                tmp = tempfile.mkdtemp(prefix="test_sync_")
                with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                    zf.extractall(tmp)
                return os.path.join(tmp, "grape-skills-dev")

            mock_cursor = MagicMock()
            mock_cursor.fetchone = MagicMock(side_effect=[(1, "0.9.0", "old_different_hash", 0, ""), (0,)])
            mock_cursor.fetchall = MagicMock(return_value=[])
            mock_cursor.lastrowid = 1
            mock_db = MagicMock()
            mock_db.cursor = MagicMock(return_value=mock_cursor)
            mock_db.commit = MagicMock()

            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value="fake_token"):
                with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=mock_download_zip):
                    with patch("src.domains.runtime.storage.scene_sync._refresh_cat_cache"):
                        with patch.dict("src.domains.runtime.storage.scene_sync._cat_cache", {"general": 1}, clear=False):
                            with patch("src.domains.runtime.storage.scene_sync._check_skills_exist", return_value=[]):
                                with patch("src.kernel.session_manager.db_lock"), \
                                        patch("src.kernel.session_manager.db", mock_db):
                                    with patch("src.domains.runtime.storage.scene_sync._rebuild_scene_skill_ref_by_name"):
                                        with patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                                            await sync_official_scenes()

            update_call = None
            for call in mock_cursor.execute.call_args_list:
                sql = str(call)
                if "UPDATE scene_market SET" in sql:
                    update_call = call
                    break
            assert update_call is not None, "UPDATE scene_market SET not found in execute calls"

            update_sql = update_call.args[0] if update_call.args else update_call[0][0]
            assert "is_featured" not in update_sql, \
                f"is_featured should not be in UPDATE SET clause: {update_sql}"

            update_params = update_call.args[1] if len(update_call.args) > 1 else update_call[0][1]
            is_active_value = update_params[-2]
            assert is_active_value == 0, \
                f"is_active should be 0 (preserved admin value), got {is_active_value}"
        _run_async(_run())
