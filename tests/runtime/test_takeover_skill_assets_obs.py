import io
import json
import zipfile

from src.domains.runtime.engine import takeover


def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("qa-cli/SKILL.md", "# qa-cli\n")
        zf.writestr("qa-cli/references/cli.md", "# cli\n")
    return buf.getvalue()


class _Storage:
    def temporary_url(self, key, expires=300):
        assert key == "skills/qa-cli/qa-cli.zip"
        return "https://obs.example/qa-cli.zip?sig=x"

    def read_bytes(self, key):
        assert key == "skills/qa-cli/qa-cli.zip"
        return _zip_bytes()


def test_skill_assets_resolves_obs_reference(monkeypatch):
    """#5348: 入队降级 OBS 引用必须换 zip_url，不能误当 inline。"""
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _Storage())
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "inline"
    assert assets["zip_url"] == "https://obs.example/qa-cli.zip?sig=x"
    assert assets["files"]["qa-cli/references/cli.md"] == "# cli\n"
    assert assets["has_references"] is True
    assert "skill_no_references" not in warnings


def test_skill_assets_obs_unavailable_is_explicit(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: None)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "none"
    assert assets["has_references"] is False
    assert "skill_obs_unavailable" in warnings
    assert "skill_no_references" not in warnings


def test_skill_assets_unwraps_worker_skill_map(monkeypatch):
    warnings = []
    task = {"skill": "vod-cli", "skill_files": json.dumps({
        "vod-cli": {"SKILL.md": "# vod", "references/vod-runbook.md": "# run"}
    })}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "inline"
    assert assets["files"]["SKILL.md"] == "# vod"
    assert assets["has_references"] is True
    assert "skill_no_references" not in warnings


def test_skill_assets_storage_constructor_error_is_warning(monkeypatch):
    """CS3-08: storage 构造异常必须显式告警，不能触发未绑定 NameError。"""
    import src.domains.runtime.storage as storage_mod

    def boom():
        raise RuntimeError("obs down")

    monkeypatch.setattr(storage_mod, "get_skill_storage", boom)
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert assets["mode"] == "none"
    assert "skill_obs_unavailable" in warnings


def test_skill_assets_rejects_zip_path_escape(monkeypatch):
    """B2/CS3: zip 条目路径逃逸必须拒绝，且不能静默丢弃。"""
    import src.domains.runtime.storage as storage_mod

    class _EscapeStorage:
        def temporary_url(self, key, expires=300):
            return "https://obs.example/qa-cli.zip?sig=x"

        def read_bytes(self, key):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("../evil.md", "evil")
                zf.writestr("qa-cli/..", "evil2")
                zf.writestr("qa-cli/SKILL.md", "# ok")
            return buf.getvalue()

    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _EscapeStorage())
    warnings = []
    task = {"skill": "qa-cli",
            "skill_files": json.dumps({"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}})}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "../evil.md" not in assets["files"]
    assert "qa-cli/.." not in assets["files"]
    assert "skill_files_rejected" in warnings
    assert all(":" not in w for w in warnings), warnings
