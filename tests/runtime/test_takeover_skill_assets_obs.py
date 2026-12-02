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
