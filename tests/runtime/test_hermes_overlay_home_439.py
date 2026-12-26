import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.agent import _backend_for_engine
from src.domains.runtime.agents import hermes_acp


def _mk_src_home(tmp_path, entries):
    src = tmp_path / "src_home"
    src.mkdir()
    (src / "config.yaml").write_text("tool_progress: old\n")
    (src / ".env").write_text("TOKEN=x\n")
    for name, kind in entries.items():
        p = src / name
        if kind == "dir":
            p.mkdir()
            (p / "keep.txt").write_text("x")
        else:
            p.write_text("asset")
    return str(src)


class TestOverlayEntryKind:
    def test_writable_dirs_classified_real(self):
        assert hermes_acp._overlay_entry_kind("cron", None) == "dir"
        assert hermes_acp._overlay_entry_kind("memories", None) == "dir"
        assert hermes_acp._overlay_entry_kind("sessions", None) == "dir"

    def test_lock_files_classified_real_file(self):
        assert hermes_acp._overlay_entry_kind("processes.json", None) == "file"
        assert hermes_acp._overlay_entry_kind("gateway.pid", None) == "file"
        assert hermes_acp._overlay_entry_kind("state.lock", None) == "file"

    def test_readonly_dirs_classified_symlink(self):
        assert hermes_acp._overlay_entry_kind("skills", None) == "symlink"
        assert hermes_acp._overlay_entry_kind("plugins", None) == "symlink"
        assert hermes_acp._overlay_entry_kind("venv", None) == "symlink"

    def test_readonly_files_classified_symlink(self):
        assert hermes_acp._overlay_entry_kind("auth.json", None) == "symlink"


class TestBuildOverlayHome:
    def test_classification_build(self, tmp_path):
        src = _mk_src_home(tmp_path, {
            "cron": "dir", "memories": "dir", "skills": "dir",
            "processes.json": "file", "auth.json": "file",
        })
        iso = str(tmp_path / "iso")
        os.makedirs(iso)
        hermes_acp._build_overlay_home(iso, src)

        assert os.path.isdir(os.path.join(iso, "cron"))
        assert not os.path.islink(os.path.join(iso, "cron"))
        assert os.path.isdir(os.path.join(iso, "memories"))
        assert not os.path.islink(os.path.join(iso, "memories"))
        assert os.path.islink(os.path.join(iso, "skills"))
        assert os.path.isfile(os.path.join(iso, "processes.json"))
        assert not os.path.islink(os.path.join(iso, "processes.json"))
        assert os.path.islink(os.path.join(iso, "auth.json"))
        assert os.path.isfile(os.path.join(iso, "config.yaml"))
        assert os.path.isfile(os.path.join(iso, ".env"))

    def test_writable_dir_missing_in_src_still_created(self, tmp_path):
        src = _mk_src_home(tmp_path, {"skills": "dir"})
        iso = str(tmp_path / "iso")
        os.makedirs(iso)
        hermes_acp._build_overlay_home(iso, src)
        for name in ("cron", "sessions", "logs", "cache", "tmp", "memories"):
            p = os.path.join(iso, name)
            assert os.path.isdir(p), f"{name} should be a real dir"
            assert not os.path.islink(p), f"{name} should not be a link"

    def test_legacy_symlinks_cleaned_and_rebuilt(self, tmp_path):
        src = _mk_src_home(tmp_path, {
            "cron": "dir", "memories": "dir", "skills": "dir", "processes.json": "file",
        })
        iso = str(tmp_path / "iso")
        os.makedirs(iso)
        for entry in ("cron", "memories", "skills", "processes.json"):
            os.symlink(os.path.join(src, entry), os.path.join(iso, entry))

        hermes_acp._build_overlay_home(iso, src)

        assert not os.path.islink(os.path.join(iso, "cron"))
        assert os.path.isdir(os.path.join(iso, "cron"))
        assert not os.path.islink(os.path.join(iso, "memories"))
        assert not os.path.islink(os.path.join(iso, "processes.json"))
        assert os.path.isfile(os.path.join(iso, "processes.json"))
        assert os.path.islink(os.path.join(iso, "skills"))

    def test_idempotent_second_build(self, tmp_path):
        src = _mk_src_home(tmp_path, {"cron": "dir", "skills": "dir"})
        iso = str(tmp_path / "iso")
        os.makedirs(iso)
        hermes_acp._build_overlay_home(iso, src)
        marker = os.path.join(iso, "cron", "written.txt")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("task-state")
        hermes_acp._build_overlay_home(iso, src)
        assert os.path.isfile(marker)
        assert os.path.isdir(os.path.join(iso, "cron"))
        assert os.path.islink(os.path.join(iso, "skills"))

    def test_symlink_fallback_still_works(self, tmp_path):
        src = _mk_src_home(tmp_path, {"skills": "dir", "auth.json": "file"})
        iso = str(tmp_path / "iso")
        os.makedirs(iso)
        _real_symlink = os.symlink

        def _fail_symlink(src_p, dst_p, *a, **k):
            raise OSError(1314, "A required privilege is not held by the client")

        import unittest.mock as mock
        with mock.patch.object(os, "symlink", side_effect=_fail_symlink):
            hermes_acp._build_overlay_home(iso, src)
        assert os.path.isdir(os.path.join(iso, "skills"))
        assert not os.path.islink(os.path.join(iso, "skills"))
        assert os.path.isfile(os.path.join(iso, "auth.json"))
        assert not os.path.islink(os.path.join(iso, "auth.json"))


class TestPlatformCredsStripped:

    def test_detector_matches_known_platform_keys(self):
        assert hermes_acp._is_platform_enable_cred("FEISHU_APP_ID=cli_x")
        assert hermes_acp._is_platform_enable_cred("export FEISHU_APP_SECRET=sec")
        assert hermes_acp._is_platform_enable_cred("DINGTALK_CLIENT_ID=cid")
        assert hermes_acp._is_platform_enable_cred("TELEGRAM_BOT_TOKEN=1:x")
        assert not hermes_acp._is_platform_enable_cred("FEISHU_DOMAIN=feishu.cn")
        assert not hermes_acp._is_platform_enable_cred("FEISHU_GROUP_POLICY=open")
        assert not hermes_acp._is_platform_enable_cred("TOKEN=x")
        assert not hermes_acp._is_platform_enable_cred("# FEISHU_APP_ID=cli_x")

    def test_overlay_env_drops_platform_creds_keeps_rest(self, tmp_path):
        src = tmp_path / "src_home"
        src.mkdir()
        (src / "config.yaml").write_text("tool_progress: old\n")
        (src / ".env").write_text(
            "OPENAI_API_KEY=sk-x\n"
            "FEISHU_APP_ID=cli_a\n"
            "FEISHU_APP_SECRET=sec\n"
            "export DINGTALK_CLIENT_SECRET=dd\n"
            "FEISHU_DOMAIN=feishu.cn\n"
            "HERMES_HOME=/other/home\n")
        iso = str(tmp_path / "iso")
        os.makedirs(iso)

        hermes_acp._build_overlay_home(iso, str(src))

        body = (tmp_path / "iso" / ".env").read_text()
        assert "OPENAI_API_KEY=sk-x" in body
        assert "FEISHU_DOMAIN=feishu.cn" in body
        assert "FEISHU_APP_ID" not in body
        assert "FEISHU_APP_SECRET" not in body
        assert "DINGTALK_CLIENT_SECRET" not in body
        assert "/other/home" not in body
        assert f"HERMES_HOME='{iso}'" in body


class TestRemovePathReparsePoint:
    def test_junction_removed_with_rmdir_not_rmtree(self, tmp_path, monkeypatch):
        import shutil
        base = tmp_path / "base"
        base.mkdir()
        target = base / "target"
        target.mkdir()
        (target / "asset.txt").write_text("shared-asset")
        link = base / "link"
        link.mkdir()
        abs_link = os.path.abspath(str(link))

        monkeypatch.setattr(os.path, "islink", lambda p: False)
        monkeypatch.setattr(
            hermes_acp, "_is_reparse_point_or_link",
            lambda p: os.path.abspath(str(p)) == abs_link)

        rmtree_called = []
        monkeypatch.setattr(shutil, "rmtree",
                            lambda *a, **k: rmtree_called.append(a))

        hermes_acp._remove_path(str(link))

        assert not rmtree_called, "rmtree must not be used on reparse point dir"
        assert not os.path.exists(str(link))
        assert os.path.isfile(str(target / "asset.txt"))

    def test_real_dir_still_rmtree(self, tmp_path, monkeypatch):
        import shutil
        real = tmp_path / "real"
        real.mkdir()
        (real / "f.txt").write_text("x")
        monkeypatch.setattr(os.path, "islink", lambda p: False)
        monkeypatch.setattr(hermes_acp, "_is_reparse_point_or_link",
                            lambda p: False)
        rmtree_called = []
        real_rmtree = shutil.rmtree
        monkeypatch.setattr(
            shutil, "rmtree",
            lambda *a, **k: (rmtree_called.append(a), real_rmtree(*a, **k)))
        hermes_acp._remove_path(str(real))
        assert rmtree_called and not os.path.exists(str(real))


class TestEnsureOverlayWritableDirs:
    def test_replaces_links_with_real_dirs(self, tmp_path):
        src = _mk_src_home(tmp_path, {"cron": "dir"})
        iso = str(tmp_path / "iso")
        os.makedirs(iso)
        os.symlink(os.path.join(src, "cron"), os.path.join(iso, "cron"))
        hermes_acp.ensure_overlay_writable_dirs(iso)
        assert not os.path.islink(os.path.join(iso, "cron"))
        assert os.path.isdir(os.path.join(iso, "cron"))
        assert os.path.isdir(os.path.join(iso, "memories"))
        assert not os.path.exists(os.path.join(iso, "skills"))

    def test_keeps_existing_real_dirs(self, tmp_path):
        iso = str(tmp_path / "iso")
        os.makedirs(os.path.join(iso, "cron"))
        marker = os.path.join(iso, "cron", "m.txt")
        open(marker, "w").close()
        hermes_acp.ensure_overlay_writable_dirs(iso)
        assert os.path.isfile(marker)
