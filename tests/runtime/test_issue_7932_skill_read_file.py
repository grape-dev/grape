import asyncio
import io
import json
import logging
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: F401,E402
from src.domains.runtime.engine import skill_materialize as sm  # noqa: E402
from src.domains.runtime.agents import workspace_read as wr  # noqa: E402
from src.domains.runtime.agents.materializer.skill import SkillMaterializer  # noqa: E402
from src.domains.runtime.agents.hwcloud_acp import _HwcloudACPSimpleClient  # noqa: E402


BOM = b"\xef\xbb\xbf"

RAW_SKILL_MD = "\ufeff---\r\nname: demo\r\n---\r\n\r\n# Body\r\n"
NORM_SKILL_MD = b"---\r\nname: demo\r\n---\r\n\r\n# Body\r\n"

RAW_GUIDE_MD = "\ufeff# Guide\r\nstep one\r\n"
NORM_GUIDE_MD = b"# Guide\r\nstep one\r\n"


def _skill_files():
    return {
        "SKILL.md": RAW_SKILL_MD,
        "references/guide.md": RAW_GUIDE_MD,
    }


def _zip_bytes(files, extra=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for rel, body in files.items():
            data = body.encode("utf-8") if isinstance(body, str) else body
            zf.writestr(f"demo/{rel}", data)
        for rel, data in (extra or {}).items():
            zf.writestr(f"demo/{rel}", data)
    return buf.getvalue()


def test_materialize_files_strips_bom_and_preserves_line_endings(tmp_path):
    ok, reason = sm.materialize_skill_files_atomic(
        str(tmp_path), "demo", _skill_files())
    assert ok, reason
    skill_md = tmp_path / "demo" / "SKILL.md"
    raw = skill_md.read_bytes()
    assert raw == NORM_SKILL_MD
    assert not raw.startswith(BOM)
    assert skill_md.stat().st_size == len(raw)
    assert (tmp_path / "demo" / "references" / "guide.md").read_bytes() == NORM_GUIDE_MD


def test_materialize_zip_strips_bom_and_preserves_binary(tmp_path):
    png = b"\x89PNG\r\n\x1a\n\x00binary"
    payload = _zip_bytes(_skill_files(), extra={"logo.png": png})
    ok, installed, reason = sm.materialize_skill_zip_atomic(str(tmp_path), payload)
    assert ok, reason
    assert installed == ["demo"]
    skill_md = tmp_path / "demo" / "SKILL.md"
    assert skill_md.read_bytes() == NORM_SKILL_MD
    assert (tmp_path / "demo" / "references" / "guide.md").read_bytes() == NORM_GUIDE_MD
    assert (tmp_path / "demo" / "logo.png").read_bytes() == png


def test_materialize_local_dir_strips_bom_and_preserves_line_endings(tmp_path):
    src = tmp_path / "src" / "demo"
    (src / "references").mkdir(parents=True)
    (src / "SKILL.md").write_bytes(BOM + b"---\r\nname: demo\r\n---\r\n\r\n# Body\r\n")
    (src / "references" / "guide.md").write_bytes(BOM + b"# Guide\r\nstep one\r\n")
    root = tmp_path / "skills"
    ok, reason = sm.materialize_skill_dir_atomic(str(root), "demo", str(src))
    assert ok, reason
    assert (root / "demo" / "SKILL.md").read_bytes() == NORM_SKILL_MD
    assert (root / "demo" / "references" / "guide.md").read_bytes() == NORM_GUIDE_MD


def test_skill_materializer_sink_strips_bom_and_preserves_line_endings():
    class _Sink:
        repo_dir = "/workspace/repo"
        skill_dir = "/workspace/.skills"
        asset_dir = ""
        project_info_dir = ""
        knowledge_dir = ""

        def __init__(self):
            self.writes = []

        def write_file(self, dest_dir, rel, content):
            self.writes.append((dest_dir, rel, content))

        def read_file(self, path):
            for dest_dir, rel, content in self.writes:
                if f"{dest_dir}/{rel}" == path:
                    return content
            return None

        def upload_skill(self, obs_url):
            pass

    sink = _Sink()
    mat = SkillMaterializer(sink, env={})
    task = {"skill": "demo", "skill_files": json.dumps({"demo": _skill_files()})}
    out = asyncio.run(mat.materialize(task, "dir={{SKILL_DIR}}"))
    assert out == "dir=/workspace/.skills"
    written = {rel: content for _, rel, content in sink.writes}
    assert written["demo/SKILL.md"] == NORM_SKILL_MD.decode("utf-8")
    assert written["demo/references/guide.md"] == NORM_GUIDE_MD.decode("utf-8")
    for content in written.values():
        assert "\ufeff" not in content


def _make_workspace(tmp_path):
    ws = tmp_path / "ws"
    skill_file = ws / ".skills" / "issue-lite" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    raw = "# Skill\nline2\n"
    skill_file.write_bytes(raw.encode("utf-8"))
    crlf_file = ws / ".skills" / "issue-lite" / "references" / "crlf.md"
    crlf_file.parent.mkdir(parents=True)
    crlf_raw = BOM + b"# Title\r\nline2\r\n"
    crlf_file.write_bytes(crlf_raw)
    secret = ws / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    return ws, skill_file, raw, crlf_file, crlf_raw


def test_workspace_read_skills_relative_absolute_and_windows_separators(tmp_path):
    ws, skill_file, raw, crlf_file, crlf_raw = _make_workspace(tmp_path)

    rel = wr.read_workspace_file(".skills/issue-lite/SKILL.md", workspace_root=str(ws))
    assert rel["content"] == raw
    assert rel["file_size"] == len(raw.encode("utf-8"))
    assert rel["total_lines"] == 2
    assert rel["path"] == str(skill_file)

    abs_info = wr.read_workspace_file(str(skill_file), workspace_root=str(ws))
    assert abs_info == rel

    win_info = wr.read_workspace_file(
        ".skills\\issue-lite\\SKILL.md", workspace_root=str(ws))
    assert win_info == rel

    crlf = wr.read_workspace_file(
        ".skills/issue-lite/references/crlf.md", workspace_root=str(ws))
    assert crlf["content"] == "# Title\r\nline2\r\n"
    assert crlf["file_size"] == len(crlf_raw)
    assert crlf["total_lines"] == 2


def test_workspace_read_rejects_path_escape(tmp_path):
    ws, _, _, _, _ = _make_workspace(tmp_path)
    for bad in (
        "",
        ".skills/../secret.txt",
        ".skills/issue-lite/../../secret.txt",
        str(ws / ".skills" / ".." / "secret.txt"),
        "/etc/passwd",
    ):
        with pytest.raises(wr.WorkspacePathError):
            wr.read_workspace_file(bad, workspace_root=str(ws))


def test_workspace_read_rejects_symlinked_skills_root_escape(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET", encoding="utf-8")
    os.symlink(outside, ws / ".skills")
    with pytest.raises(wr.WorkspacePathError):
        wr.read_workspace_file(".skills/secret.txt", workspace_root=str(ws))


def test_workspace_read_rejects_inner_symlink_escape(tmp_path):
    ws, _, _, _, _ = _make_workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET", encoding="utf-8")
    os.symlink(outside, ws / ".skills" / "issue-lite" / "escape.txt")
    with pytest.raises(wr.WorkspacePathError):
        wr.read_workspace_file(
            ".skills/issue-lite/escape.txt", workspace_root=str(ws))


def test_workspace_read_recovers_empty_reader_and_warns(tmp_path, caplog):
    ws = tmp_path / "ws"
    target = ws / ".skills" / "demo" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"payload\n")
    caplog.set_level(logging.WARNING)
    info = wr.read_workspace_file(
        ".skills/demo/SKILL.md", workspace_root=str(ws),
        read_text=lambda _path: "")
    assert info["content"] == "payload\n"
    assert info["file_size"] == 8
    assert info["total_lines"] == 1
    assert "recovered from disk" in caplog.text

    empty = ws / ".skills" / "demo" / "EMPTY.md"
    empty.write_bytes(b"")
    info = wr.read_workspace_file(".skills/demo/EMPTY.md", workspace_root=str(ws))
    assert info["content"] == ""
    assert info["file_size"] == 0
    assert info["total_lines"] == 0


class _FakeStdin:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def flush(self):
        pass


def _fs_read(client, req_id, **params):
    client.handle_line(json.dumps({
        "jsonrpc": "2.0", "id": req_id, "method": "fs/read_text_file",
        "params": params,
    }))
    return json.loads(client.stdin.written[-1])


def test_fs_read_serves_relative_skills_and_metadata(tmp_path):
    ws, skill_file, raw, _, _ = _make_workspace(tmp_path)
    client = _HwcloudACPSimpleClient(
        stdin=_FakeStdin(), stdout=object(), label="[test] ",
        workspace_root=str(ws))
    resp = _fs_read(client, 1, path=".skills/issue-lite/SKILL.md")
    assert resp["result"]["content"] == raw
    assert resp["result"]["_meta"] == {
        "total_lines": 2, "file_size": len(raw.encode("utf-8"))}

    page = _fs_read(client, 2, path=".skills/issue-lite/SKILL.md", line=2, limit=1)
    assert page["result"]["content"] == "line2\n"

    missing = _fs_read(client, 3, path=".skills/issue-lite/absent.md")
    assert missing["error"]["code"] == -32000


def test_skill_sync_crlf_remote_is_idempotent(tmp_path, monkeypatch):
    import uuid
    from src.domains.runtime.storage import scene_sync
    from src.domains.runtime.storage import skill_sync as ss
    from src.kernel import lock as kernel_lock

    skills_dir = tmp_path / "skills"
    config_dir = tmp_path / "configs"
    skills_dir.mkdir()
    config_dir.mkdir()

    def _make_repo_root():
        base = tmp_path / "downloads"
        base.mkdir(exist_ok=True)
        root = base / uuid.uuid4().hex
        skill_dir = root / "skills" / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_bytes(
            BOM + b"---\r\nname: demo\r\n---\r\n\r\n# Body\r\n")
        (root / "skill-description.json").write_text(
            json.dumps({"demo": {"path": "demo", "name": "demo"}}),
            encoding="utf-8",
        )
        return str(root)

    monkeypatch.setattr(ss, "SKILLS_DIR", str(skills_dir))
    monkeypatch.setattr(ss, "CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(scene_sync, "_get_sync_token", lambda: "")

    async def _fake_download(client, token):
        return _make_repo_root()

    monkeypatch.setattr(scene_sync, "_download_repo_zip_with_retry", _fake_download)

    async def _noop(*args, **kwargs):
        return {}

    monkeypatch.setattr(ss, "sync_official_skills_to_obs", _noop)
    monkeypatch.setattr(ss, "_sync_skills_to_db", lambda data: 0)
    monkeypatch.setattr(ss, "reapply_official_seed_meta", lambda: None)
    monkeypatch.setattr(ss, "_sync_official_skill_versions", lambda data, names: 0)
    monkeypatch.setattr(ss, "_detect_stale_official_skills", lambda keys, complete: 0)
    monkeypatch.setattr(scene_sync, "sync_official_scenes", _noop)
    monkeypatch.setattr(kernel_lock, "acquire_lock", lambda *a, **k: True)
    monkeypatch.setattr(kernel_lock, "renew_lock", lambda *a, **k: True)
    monkeypatch.setattr(kernel_lock, "release_lock", lambda *a, **k: None)
    monkeypatch.setattr(kernel_lock, "cleanup_expired_locks", lambda: 0)

    first = asyncio.run(ss.sync_official_skills())
    assert first["dirs_synced"] == 1, first
    assert first["dirs_skipped"] == 0, first
    assert (skills_dir / "demo" / "SKILL.md").read_bytes() == b"---\r\nname: demo\r\n---\r\n\r\n# Body\r\n"

    second = asyncio.run(ss.sync_official_skills())
    assert second["dirs_synced"] == 0, second
    assert second["dirs_skipped"] == 1, second


def test_skill_sync_crlf_repo_shared_ref_backfill_is_idempotent(tmp_path, monkeypatch):
    import uuid
    from src.domains.runtime.storage import scene_sync
    from src.domains.runtime.storage import skill_sync as ss
    from src.kernel import lock as kernel_lock

    skills_dir = tmp_path / "skills"
    config_dir = tmp_path / "configs"
    skills_dir.mkdir()
    config_dir.mkdir()

    def _make_repo_root():
        base = tmp_path / "downloads"
        base.mkdir(exist_ok=True)
        root = base / uuid.uuid4().hex
        skill_dir = root / "skills" / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_bytes(
            BOM + b"---\r\nname: demo\r\n---\r\n\r\nSee `references/shared.md`.\r\n")
        shared = root / "references" / "shared.md"
        shared.parent.mkdir(parents=True)
        shared.write_bytes(BOM + b"# Shared\r\nstep\r\n")
        (root / "skill-description.json").write_text(
            json.dumps({"demo": {"path": "demo", "name": "demo"}}),
            encoding="utf-8",
        )
        return str(root)

    monkeypatch.setattr(ss, "SKILLS_DIR", str(skills_dir))
    monkeypatch.setattr(ss, "CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(scene_sync, "_get_sync_token", lambda: "")

    async def _fake_download(client, token):
        return _make_repo_root()

    monkeypatch.setattr(scene_sync, "_download_repo_zip_with_retry", _fake_download)

    async def _fake_obs(repo_root=""):
        local = skills_dir / "demo"
        filled = ss._backfill_refs_into(str(local), repo_root)
        ss._normalize_skill_dir_bom(str(local))
        return {"shared_refs_filled": filled}

    async def _noop(*args, **kwargs):
        return {}

    monkeypatch.setattr(ss, "sync_official_skills_to_obs", _fake_obs)
    monkeypatch.setattr(ss, "_sync_skills_to_db", lambda data: 0)
    monkeypatch.setattr(ss, "reapply_official_seed_meta", lambda: None)
    monkeypatch.setattr(ss, "_sync_official_skill_versions", lambda data, names: 0)
    monkeypatch.setattr(ss, "_detect_stale_official_skills", lambda keys, complete: 0)
    monkeypatch.setattr(scene_sync, "sync_official_scenes", _noop)
    monkeypatch.setattr(kernel_lock, "acquire_lock", lambda *a, **k: True)
    monkeypatch.setattr(kernel_lock, "renew_lock", lambda *a, **k: True)
    monkeypatch.setattr(kernel_lock, "release_lock", lambda *a, **k: None)
    monkeypatch.setattr(kernel_lock, "cleanup_expired_locks", lambda: 0)

    first = asyncio.run(ss.sync_official_skills())
    assert first["dirs_synced"] == 1, first
    assert first["dirs_skipped"] == 0, first
    assert first["shared_refs_filled"] == 1, first
    assert (skills_dir / "demo" / "references" / "shared.md").read_bytes() == b"# Shared\r\nstep\r\n"

    second = asyncio.run(ss.sync_official_skills())
    assert second["dirs_synced"] == 0, second
    assert second["dirs_skipped"] == 1, second

    third = asyncio.run(ss.sync_official_skills())
    assert third["dirs_synced"] == 0, third
    assert third["dirs_skipped"] == 1, third


def test_cross_path_bom_strip_preserves_line_endings_for_non_markdown_text(tmp_path):
    """Same skill bytes across zip, skill_files, local dir and sandbox sink."""
    py_text = "#!/usr/bin/env python\r\nprint('x')\r\n"
    sh_text = "#!/bin/sh\r\necho hi\r\n"
    toml_text = 'title = "demo"\r\n'
    expected = {
        "scripts/run.py": py_text.encode("utf-8"),
        "scripts/run.sh": sh_text.encode("utf-8"),
        "config.toml": toml_text.encode("utf-8"),
    }
    skill_md = "# Demo\r\n\r\nSee `references/guide.md`.\r\n"
    skill_md_bytes = skill_md.encode("utf-8")
    files = {
        "SKILL.md": "\ufeff" + skill_md,
        "references/guide.md": "\ufeff# Guide\r\n",
        "scripts/run.py": "\ufeff" + py_text,
        "scripts/run.sh": "\ufeff" + sh_text,
        "config.toml": "\ufeff" + toml_text,
    }

    zip_root = tmp_path / "zip-skills"
    ok, installed, reason = sm.materialize_skill_zip_atomic(
        str(zip_root), _zip_bytes(files, extra={"logo.bin": b"\x00\x01\xffbin"}))
    assert ok and installed == ["demo"], reason
    zip_dir = zip_root / "demo"
    assert (zip_dir / "SKILL.md").read_bytes() == skill_md_bytes
    assert (zip_dir / "scripts" / "run.py").read_bytes() == expected["scripts/run.py"]
    assert (zip_dir / "scripts" / "run.sh").read_bytes() == expected["scripts/run.sh"]
    assert (zip_dir / "config.toml").read_bytes() == expected["config.toml"]
    assert (zip_dir / "logo.bin").read_bytes() == b"\x00\x01\xffbin"

    files_root = tmp_path / "files-skills"
    ok, reason = sm.materialize_skill_files_atomic(str(files_root), "demo", files)
    assert ok, reason
    files_dir = files_root / "demo"

    src = tmp_path / "src" / "demo"
    (src / "scripts").mkdir(parents=True)
    (src / "references").mkdir(parents=True)
    (src / "SKILL.md").write_bytes(BOM + skill_md_bytes)
    (src / "references" / "guide.md").write_bytes(BOM + b"# Guide\r\n")
    (src / "scripts" / "run.py").write_bytes(BOM + expected["scripts/run.py"])
    (src / "scripts" / "run.sh").write_bytes(BOM + expected["scripts/run.sh"])
    (src / "config.toml").write_bytes(BOM + expected["config.toml"])
    dir_root = tmp_path / "dir-skills"
    ok, reason = sm.materialize_skill_dir_atomic(str(dir_root), "demo", str(src))
    assert ok, reason
    dir_dir = dir_root / "demo"

    for rel in ("scripts/run.py", "scripts/run.sh", "config.toml"):
        got = {
            "zip": (zip_dir / rel).read_bytes(),
            "files": (files_dir / rel).read_bytes(),
            "dir": (dir_dir / rel).read_bytes(),
        }
        assert got["zip"] == got["files"] == got["dir"] == expected[rel], (rel, got)

    class _Sink:
        repo_dir = "/workspace/repo"
        skill_dir = "/workspace/.skills"
        asset_dir = ""
        project_info_dir = ""
        knowledge_dir = ""

        def __init__(self):
            self.writes = []

        def write_file(self, dest_dir, rel, content):
            self.writes.append((dest_dir, rel, content))

        def read_file(self, path):
            for dest_dir, rel, content in self.writes:
                if f"{dest_dir}/{rel}" == path:
                    return content
            return None

        def upload_skill(self, obs_url):
            pass

    sink = _Sink()
    task = {"skill": "demo", "skill_files": json.dumps({"demo": {
        k: v for k, v in files.items() if not k.endswith(".bin")}})}
    asyncio.run(SkillMaterializer(sink, env={}).materialize(task, "{{SKILL_DIR}}"))
    written = {rel: content for _dest, rel, content in sink.writes}
    for rel, raw in expected.items():
        assert written[f"demo/{rel}"] == raw.decode("utf-8")
