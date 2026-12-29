"""Issue #7892：技能物化与工作区读取的 UTF-8 BOM 归一化回归。

覆盖：
- 技能物化 zip / skill_files / 本地目录落盘后文本无 BOM，二进制不受影响；
- 云沙箱 materializer 经 sink 写入的 SKILL.md 与 references 无 BOM；
- 工作区读取通道对含/不含 BOM 文件首次读取首行非空且内容一致。
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import zipfile

from src.domains.runtime.agents import file_bytes
from src.domains.runtime.agents.materializer.skill import SkillMaterializer
from src.domains.runtime.engine.skill_materialize import (
    classify_skill_entry,
    materialize_skill_dir_atomic,
    materialize_skill_files_atomic,
    materialize_skill_zip_atomic,
    skill_entry_text_readable,
    skill_md_readable,
    validate_skill_files,
)

BOM = b"\xef\xbb\xbf"
BOM_TEXT = "\ufeff"
SKILL_MD = "# Demo Skill\n\nUse references/guide.md first.\n"
GUIDE_MD = "# Guide\n\nSteps.\n"


class _Sink:
    def __init__(self, asset_dir):
        self.asset_dir = asset_dir
        self.repo_dir = ""
        self.skill_dir = ""
        self.writes = []
        self._files = {}

    def write_file(self, dest_dir, rel, content):
        self.writes.append((dest_dir, rel, content))
        self._files[f"{dest_dir}/{rel}"] = content

    def read_file(self, path):
        return self._files.get(path)

    def upload_skill(self, obs_url):  # pragma: no cover - 本组走 skill_files
        raise AssertionError("upload_skill should not be called")


def _zip_with_bom() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo-skill/SKILL.md", (BOM_TEXT + SKILL_MD).encode("utf-8"))
        zf.writestr("demo-skill/references/guide.md", (BOM_TEXT + GUIDE_MD).encode("utf-8"))
        zf.writestr("demo-skill/logo.png", BOM + b"\x89PNG\r\n")
    return buf.getvalue()


def test_zip_materialize_writes_text_without_bom(tmp_path):
    ok, installed, reason = materialize_skill_zip_atomic(str(tmp_path), _zip_with_bom())

    assert ok and installed == ["demo-skill"], reason
    skill_dir = tmp_path / "demo-skill"
    assert (skill_dir / "SKILL.md").read_bytes() == SKILL_MD.encode("utf-8")
    assert (skill_dir / "references" / "guide.md").read_bytes() == GUIDE_MD.encode("utf-8")
    assert (skill_dir / "logo.png").read_bytes() == BOM + b"\x89PNG\r\n"


def test_skill_files_materialize_strips_bom(tmp_path):
    files = {
        "SKILL.md": BOM_TEXT + SKILL_MD,
        "references/guide.md": BOM_TEXT + GUIDE_MD,
    }
    ok, reason = materialize_skill_files_atomic(str(tmp_path), "demo-skill", files)

    assert ok, reason
    skill_dir = tmp_path / "demo-skill"
    assert (skill_dir / "SKILL.md").read_bytes() == SKILL_MD.encode("utf-8")
    assert (skill_dir / "references" / "guide.md").read_bytes() == GUIDE_MD.encode("utf-8")


def test_skill_dir_materialize_strips_bom(tmp_path):
    src = tmp_path / "src" / "demo-skill"
    (src / "references").mkdir(parents=True)
    (src / "SKILL.md").write_bytes((BOM_TEXT + SKILL_MD).encode("utf-8"))
    (src / "references" / "guide.md").write_bytes((BOM_TEXT + GUIDE_MD).encode("utf-8"))

    ok, reason = materialize_skill_dir_atomic(str(tmp_path / "skills"), "demo-skill", str(src))

    assert ok, reason
    skill_dir = tmp_path / "skills" / "demo-skill"
    assert (skill_dir / "SKILL.md").read_bytes() == SKILL_MD.encode("utf-8")
    assert (skill_dir / "references" / "guide.md").read_bytes() == GUIDE_MD.encode("utf-8")


def test_materializer_sink_writes_skill_without_bom(tmp_path):
    sink = _Sink(str(tmp_path))
    mat = SkillMaterializer(sink, env={})
    task = {
        "skill": "demo-skill",
        "skill_files": json.dumps({"demo-skill": {
            "SKILL.md": BOM_TEXT + SKILL_MD,
            "references/guide.md": BOM_TEXT + GUIDE_MD,
        }}),
    }

    out = asyncio.run(mat.materialize(task, "dir={{SKILL_DIR}}"))

    written = {rel: content for _dest, rel, content in sink.writes}
    assert written["demo-skill/SKILL.md"] == SKILL_MD
    assert written["demo-skill/references/guide.md"] == GUIDE_MD
    assert "FALLBACK.md" not in " ".join(written)
    assert task.get("_skill_materialize") is None
    assert "degraded" not in out


def test_read_channel_normalizes_bom_to_same_content(tmp_path):
    plain = tmp_path / "plain.md"
    marked = tmp_path / "marked.md"
    plain.write_bytes(SKILL_MD.encode("utf-8"))
    marked.write_bytes(BOM + SKILL_MD.encode("utf-8"))

    plain_text = file_bytes.read_text_exact(str(plain))
    marked_text = file_bytes.read_text_exact(str(marked))

    assert plain_text.splitlines()[0]
    assert marked_text.splitlines()[0]
    assert marked_text == plain_text == SKILL_MD


def test_bom_only_skill_md_is_unreadable_across_shared_predicates(tmp_path):
    bom_only = BOM_TEXT
    assert not skill_entry_text_readable(bom_only)
    assert classify_skill_entry({"SKILL.md": bom_only}) == "empty"
    ok, missing = validate_skill_files({"SKILL.md": bom_only})
    assert not ok and missing == ["SKILL.md"]

    skill_md = tmp_path / "SKILL.md"
    skill_md.write_bytes(BOM)
    assert not skill_md_readable(str(skill_md))


def test_repull_recovery_preserves_binary_and_crlf_text(tmp_path, monkeypatch):
    from src.domains.runtime.agents.materializer import skill as skill_mod

    class _Sink:
        def __init__(self, root):
            self.asset_dir = str(root)
            self.repo_dir = ""
            self.skill_dir = ""
            self.files = {}

        def write_file(self, dest_dir, rel, content):
            self.files[rel] = content

        def read_file(self, path):
            for rel, content in self.files.items():
                if path.endswith(f"/{rel}"):
                    return content
            return None

        def upload_skill(self, obs_url):
            pass

    binary = b"\x89PNG\r\n\x1a\n\x00binary"
    crlf_text = "#!/bin/sh\r\necho hi\r\n"

    def _fake_repull(root, name, **kwargs):
        d = os.path.join(root, name)
        os.makedirs(os.path.join(d, "scripts"), exist_ok=True)
        with open(os.path.join(d, "SKILL.md"), "wb") as f:
            f.write((BOM_TEXT + "# Demo\r\n").encode("utf-8"))
        with open(os.path.join(d, "scripts", "run.sh"), "wb") as f:
            f.write((BOM_TEXT + crlf_text).encode("utf-8"))
        with open(os.path.join(d, "logo.png"), "wb") as f:
            f.write(binary)
        return {"status": "ok", "source": "registry_dir"}

    monkeypatch.setattr(skill_mod, "repull_registered_skill", _fake_repull)
    sink = _Sink(tmp_path)
    mat = skill_mod.SkillMaterializer(sink, env={})
    mat._skill_dir = str(tmp_path / "skills")
    task = {"skill": "demo", "skill_id": 7}
    ok = asyncio.run(mat._repull_registered_skill(task))

    assert ok
    assert sink.files["demo/SKILL.md"] == "# Demo\r\n"
    assert sink.files["demo/scripts/run.sh"] == crlf_text
    assert sink.files["demo/logo.png"] == binary
