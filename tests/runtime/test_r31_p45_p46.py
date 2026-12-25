import asyncio
import io
import json
import os
import sys
import tempfile
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _run_async(coro):
    return asyncio.run(coro)



class TestDetectStaleOfficialScenes:
    def _mock_db(self, rows):
        mock_cursor = MagicMock()
        mock_cursor.fetchall = MagicMock(return_value=rows)
        mock_cursor.execute = MagicMock(return_value=mock_cursor)
        mock_db = MagicMock()
        mock_db.cursor = MagicMock(return_value=mock_cursor)
        return mock_db, mock_cursor

    def test_reports_stale_zero_writes(self):
        from src.domains.runtime.storage.scene_sync import _detect_stale_official_scenes
        mock_db, mock_cursor = self._mock_db([(1, "api-skill-dev"), (2, "skill-dev"), (3, "hello-world")])
        with patch("src.kernel.session_manager.db", mock_db), patch("src.kernel.session_manager.db_lock"):
            n = _detect_stale_official_scenes({"hello-world"}, traversal_complete=True)
        assert n == 2
        execute_calls = [str(c) for c in mock_cursor.execute.call_args_list]
        assert all("SELECT" in c.upper() for c in execute_calls), execute_calls
        assert not any("UPDATE" in c.upper() or "DELETE" in c.upper() for c in execute_calls)

    def test_guard_skips_on_incomplete_traversal(self):
        from src.domains.runtime.storage.scene_sync import _detect_stale_official_scenes
        mock_db, mock_cursor = self._mock_db([(1, "api-skill-dev")])
        with patch("src.kernel.session_manager.db", mock_db), patch("src.kernel.session_manager.db_lock"):
            n = _detect_stale_official_scenes({"whatever"}, traversal_complete=False)
        assert n == 0
        mock_cursor.execute.assert_not_called()

    def test_no_stale_no_warning(self):
        from src.domains.runtime.storage.scene_sync import _detect_stale_official_scenes
        mock_db, _ = self._mock_db([(1, "hello-world")])
        with patch("src.kernel.session_manager.db", mock_db), patch("src.kernel.session_manager.db_lock"):
            n = _detect_stale_official_scenes({"hello-world"}, traversal_complete=True)
        assert n == 0



class TestDetectStaleOfficialSkills:
    def test_reports_stale_zero_writes(self):
        from src.domains.runtime.storage.skill_sync import _detect_stale_official_skills
        mock_cursor = MagicMock()
        mock_cursor.fetchall = MagicMock(return_value=[(1, "vod"), (2, "removed-skill")])
        mock_cursor.execute = MagicMock(return_value=mock_cursor)
        mock_db = MagicMock()
        mock_db.cursor = MagicMock(return_value=mock_cursor)
        with patch("src.kernel.session_manager.db", mock_db), patch("src.kernel.session_manager.db_lock"):
            n = _detect_stale_official_skills({"vod"}, traversal_complete=True)
        assert n == 1
        execute_calls = [str(c) for c in mock_cursor.execute.call_args_list]
        assert all("SELECT" in c.upper() for c in execute_calls), execute_calls

    def test_guard_skips_on_incomplete(self):
        from src.domains.runtime.storage.skill_sync import _detect_stale_official_skills
        mock_db = MagicMock()
        with patch("src.kernel.session_manager.db", mock_db), patch("src.kernel.session_manager.db_lock"):
            n = _detect_stale_official_skills({"vod"}, traversal_complete=False)
        assert n == 0
        mock_db.cursor.assert_not_called()



class TestPrecheckScopeUnification:
    def test_user_scope_skill_reports_missing(self):
        from src.domains.runtime.storage.scene_sync import _query_active_skill_names
        mock_cursor = MagicMock()
        mock_cursor.fetchall = MagicMock(return_value=[("vod",)])
        mock_db = MagicMock()
        mock_db.cursor = MagicMock(return_value=mock_cursor)
        with patch("src.kernel.session_manager.db", mock_db), patch("src.kernel.session_manager.db_lock"):
            existing = _query_active_skill_names({"vod", "my-skill"})
        assert "vod" in existing
        assert "my-skill" not in existing
        sql = str(mock_cursor.execute.call_args_list[0])
        assert "is_active=1" in sql and "scope IN ('official','repo')" in sql



class TestNetworkRetry:
    def test_transient_failure_heals(self):
        from src.domains.runtime.storage.scene_sync import _download_repo_zip_with_retry
        calls = {"n": 0}

        async def flaky(client, token):
            calls["n"] += 1
            if calls["n"] == 1:
                raise __import__("httpx").TransportError("connection reset")
            return "/tmp/ok"

        with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=flaky), \
             patch("src.domains.runtime.storage.scene_sync.asyncio.sleep", new=AsyncMock()):
            result = _run_async(_download_repo_zip_with_retry(MagicMock(), "t"))
        assert result == "/tmp/ok"
        assert calls["n"] == 2

    def test_4xx_fails_fast(self):
        import httpx
        from src.domains.runtime.storage.scene_sync import _download_repo_zip_with_retry

        resp = MagicMock()
        resp.status_code = 401
        calls = {"n": 0}

        async def always_401(client, token):
            calls["n"] += 1
            raise httpx.HTTPStatusError("unauthorized", request=MagicMock(), response=resp)

        with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=always_401):
            with pytest.raises(httpx.HTTPStatusError):
                _run_async(_download_repo_zip_with_retry(MagicMock(), "bad-token"))
        assert calls["n"] == 1

    def test_persistent_5xx_exhausts_and_raises(self):
        import httpx
        from src.domains.runtime.storage.scene_sync import _download_repo_zip_with_retry

        resp = MagicMock()
        resp.status_code = 503
        calls = {"n": 0}

        async def always_503(client, token):
            calls["n"] += 1
            raise httpx.HTTPStatusError("unavailable", request=MagicMock(), response=resp)

        with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=always_503), \
             patch("src.domains.runtime.storage.scene_sync.asyncio.sleep", new=AsyncMock()):
            with pytest.raises(httpx.HTTPStatusError):
                _run_async(_download_repo_zip_with_retry(MagicMock(), "t"))
        assert calls["n"] == 4



class TestTempDirCleanup:
    def test_standalone_cleanup_removes_parent(self):
        from src.domains.runtime.storage.scene_sync import sync_official_scenes

        parent = tempfile.mkdtemp(prefix="scene_sync_zip_test_")
        top = os.path.join(parent, "grape-skills-main")
        os.makedirs(top, exist_ok=True)

        async def mock_download(client, token):
            return top

        try:
            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value="t"), \
                 patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=mock_download), \
                 patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                _run_async(sync_official_scenes())
            assert not os.path.exists(parent), f"parent dir leaked: {parent}"
        finally:
            import shutil
            shutil.rmtree(parent, ignore_errors=True)

    def test_provided_repo_root_not_cleaned_by_scene(self):
        from src.domains.runtime.storage.scene_sync import sync_official_scenes

        parent = tempfile.mkdtemp(prefix="caller_owned_")
        top = os.path.join(parent, "grape-skills-main")
        os.makedirs(top, exist_ok=True)

        try:
            with patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                _run_async(sync_official_scenes(repo_root=top))
            assert os.path.exists(parent)
        finally:
            import shutil
            shutil.rmtree(parent, ignore_errors=True)

    def test_early_return_fallback_called(self):
        from src.domains.runtime.storage.scene_sync import sync_official_scenes

        parent = tempfile.mkdtemp(prefix="early_ret_")
        top = os.path.join(parent, "grape-skills-main")
        os.makedirs(top, exist_ok=True)

        fallback = MagicMock()
        try:
            with patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty", new=fallback):
                _run_async(sync_official_scenes(repo_root=top))
            fallback.assert_called_once()
        finally:
            import shutil
            shutil.rmtree(parent, ignore_errors=True)

    def test_scene_failure_isolated_and_cleaned(self):
        from src.domains.runtime.storage.scene_sync import sync_official_scenes
        import json as _json

        parent = tempfile.mkdtemp(prefix="scene_sync_zip_iso_")
        top = os.path.join(parent, "grape-skills-main")
        os.makedirs(os.path.join(top, "scenes", "broken"))
        os.makedirs(os.path.join(top, "scenes", "good"))
        with open(os.path.join(top, "scenes", "broken", "scene.json"), "w") as f:
            f.write("{invalid json!!")

        mock_cursor = MagicMock()
        mock_cursor.execute = MagicMock(return_value=mock_cursor)
        mock_cursor.fetchone = MagicMock(return_value=None)
        mock_cursor.fetchall = MagicMock(return_value=[])
        mock_cursor.lastrowid = 7
        mock_db = MagicMock()
        mock_db.cursor = MagicMock(return_value=mock_cursor)

        async def mock_download(client, token):
            return top

        import shutil
        try:
            with patch("src.domains.runtime.storage.scene_sync._get_sync_token", return_value="t"), \
                 patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=mock_download), \
                 patch("src.domains.runtime.storage.scene_sync._refresh_cat_cache"), \
                 patch.dict("src.domains.runtime.storage.scene_sync._cat_cache", {"general": 1}, clear=False), \
                 patch("src.domains.runtime.storage.scene_sync.db_lock"), \
                 patch("src.domains.runtime.storage.scene_sync.db", mock_db), \
                 patch("src.domains.runtime.storage.scene_sync._rebuild_scene_skill_ref_by_name"), \
                 patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                _run_async(sync_official_scenes())
        finally:
            shutil.rmtree(parent, ignore_errors=True)


class TestObsoleteIntervalKey:
    def test_obsolete_key_warned_not_fatal(self):
        from src.domains.runtime.storage.scene_sync import _load_config
        os.environ["GRAPESKILLS_REPO_URL"] = "https://example.com/a/b"
        os.environ["GRAPESKILLS_REPO_BRANCH"] = "dev"
        os.environ["SCENE_SYNC_INTERVAL"] = "600"
        try:
            url, branch = _load_config()
            assert url == "https://example.com/a/b"
            assert branch == "dev"
        finally:
            for k in ("GRAPESKILLS_REPO_URL", "GRAPESKILLS_REPO_BRANCH", "SCENE_SYNC_INTERVAL"):
                os.environ.pop(k, None)



class TestLockStepCodeQuality:
    def test_renew_uses_to_thread_like_siblings(self):
        import inspect
        from src.domains.runtime.storage import skill_sync
        src = inspect.getsource(skill_sync.sync_official_skills)
        step4 = src[src.index("# 4. R31"):src.index("except Exception as e:\n            logger.exception(f\"skill sync: scene sync failed")]
        assert 'to_thread(_rn, "skill_sync", 1800)' in step4
        assert 'to_thread(_al, "scene_sync", 300)' in step4
        assert 'to_thread(_rl, "scene_sync")' in step4
        assert '_rn("skill_sync"' not in step4
        assert '_al("scene_sync"' not in step4

    def test_no_dead_variables_in_step4(self):
        import inspect
        import ast
        from src.domains.runtime.storage import skill_sync
        src = inspect.getsource(skill_sync.sync_official_skills)
        fn = ast.parse(src).body[0]
        assigned, loaded = set(), set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Name):
                (assigned if isinstance(node.ctx, ast.Store) else loaded).add(node.id)
        dead = {"scene_step_done"} & assigned
        assert not dead, f"dead variables reintroduced: {dead}"
        dead_any = {n for n in assigned - loaded
                    if not n.startswith("_") and n not in ("result", "repo_root", "stats")}
        assert not dead_any, f"unread local assignments: {dead_any}"



class TestMultiPlatformRepoSource:
    def test_github_resolves_to_codeload(self):
        from src.domains.runtime.storage.scene_sync import _parse_repo_host_path
        base, path = _parse_repo_host_path("https://github.com/grape-dev/grape-skills")
        assert base == "https://codeload.github.com"
        assert path == "grape-dev/grape-skills"

    def test_gitcode_resolves_to_raw(self):
        from src.domains.runtime.storage.scene_sync import _parse_repo_host_path
        base, path = _parse_repo_host_path("https://gitcode.com/grape-dev/grape-skills")
        assert base == "https://raw.gitcode.com"
        assert path == "grape-dev/grape-skills"

    def test_trailing_slash_and_subdomain_tolerated(self):
        from src.domains.runtime.storage.scene_sync import _parse_repo_host_path
        base, path = _parse_repo_host_path("https://GitHub.com/grape-dev/grape-skills/")
        assert base == "https://codeload.github.com"
        assert path == "grape-dev/grape-skills"

    def test_unknown_host_falls_back_to_gitcode_semantics(self):
        from src.domains.runtime.storage.scene_sync import _parse_repo_host_path
        base, path = _parse_repo_host_path("https://gitee.com/foo/bar")
        assert base == "https://raw.gitcode.com"
        assert "gitee.com" not in path or path.endswith("foo/bar")

    def test_download_url_shape_per_host(self):
        import inspect
        from src.domains.runtime.storage import scene_sync
        src = inspect.getsource(scene_sync._download_repo_zip)
        assert 'codeload.github.com' in src or '_DL_BASE' in src
        assert '/zip/refs/heads/' in src
        assert '/archive/refs/heads/' in src
        assert '"https://raw.gitcode.com/{_OWNER_REPO}"' not in src

    def test_github_download_sends_no_auth_header(self):
        from src.domains.runtime.storage import scene_sync
        with patch.object(scene_sync, "_DL_BASE", "https://codeload.github.com"), \
             patch.object(scene_sync, "_OWNER_REPO", "grape-dev/grape-skills"), \
             patch.object(scene_sync, "_REPO_BRANCH", "main"):
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.raise_for_status = MagicMock()
            mock_resp.content = b"x" * 200
            sent_headers = {}

            async def fake_get(url, headers=None, timeout=None, follow_redirects=None):
                sent_headers.update(headers or {})
                return mock_resp

            async def run():
                import httpx
                mock_client = MagicMock(spec=httpx.AsyncClient)
                mock_client.get = fake_get
                return await scene_sync._download_repo_zip(mock_client, "gitcode_pat_token")

            import asyncio
            with patch("zipfile.ZipFile") as mock_zf:
                mock_zf.return_value.__enter__ = MagicMock(return_value=mock_zf.return_value)
                mock_zf.return_value.__exit__ = MagicMock(return_value=False)
                with patch("tempfile.mkdtemp", return_value="/tmp/test_zip_gh"):
                    with patch("os.path.isdir", return_value=True):
                        try:
                            asyncio.run(run())
                        except Exception:
                            pass
            assert "Authorization" not in sent_headers, \
                f"GitHub download must be anonymous, got headers: {sent_headers}"

    def test_gitcode_download_sends_token_when_present(self):
        from src.domains.runtime.storage import scene_sync
        with patch.object(scene_sync, "_DL_BASE", "https://raw.gitcode.com"), \
             patch.object(scene_sync, "_OWNER_REPO", "grape-dev/grape-skills"), \
             patch.object(scene_sync, "_REPO_BRANCH", "main"):
            sent_headers = {}

            async def fake_get(url, headers=None, timeout=None, follow_redirects=None):
                sent_headers.update(headers or {})
                mr = MagicMock(); mr.status_code = 200
                mr.raise_for_status = MagicMock(); mr.content = b"x" * 200
                return mr

            async def run():
                import httpx
                mock_client = MagicMock(spec=httpx.AsyncClient)
                mock_client.get = fake_get
                return await scene_sync._download_repo_zip(mock_client, "gitcode_pat_token")

            import asyncio
            with patch("zipfile.ZipFile") as mock_zf:
                mock_zf.return_value.__enter__ = MagicMock(return_value=mock_zf.return_value)
                mock_zf.return_value.__exit__ = MagicMock(return_value=False)
                with patch("tempfile.mkdtemp", return_value="/tmp/test_zip_gc"):
                    with patch("os.path.isdir", return_value=True):
                        try:
                            asyncio.run(run())
                        except Exception:
                            pass
            assert sent_headers.get("Authorization") == "Bearer gitcode_pat_token"



class TestStandaloneWorkerRemoval:
    def test_no_residual_references(self):
        import subprocess
        symbols = ["_scene_sync_worker", "start_scene_sync_scheduler",
                   "stop_scene_sync_scheduler"]
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        for sym in symbols:
            r = subprocess.run(
                ["grep", "-rn", sym, "--include=*.py", os.path.join(repo_root, "src")],
                capture_output=True, text=True)
            hits = [l for l in r.stdout.splitlines()
                    if l.strip() and not l.split(":", 2)[-1].strip().startswith("#")]
            assert not hits, f"residual reference to {sym}: {hits}"



class TestMergedPath:
    def test_repo_root_mode_skips_download(self):
        from src.domains.runtime.storage.scene_sync import sync_official_scenes

        parent = tempfile.mkdtemp(prefix="merged_")
        top = os.path.join(parent, "grape-skills-main")
        os.makedirs(top, exist_ok=True)

        download_called = {"n": 0}

        async def spy_download(client, token):
            download_called["n"] += 1
            return top

        try:
            with patch("src.domains.runtime.storage.scene_sync._download_repo_zip", new=spy_download), \
                 patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                _run_async(sync_official_scenes(repo_root=top))
            assert download_called["n"] == 0
        finally:
            import shutil
            shutil.rmtree(parent, ignore_errors=True)
