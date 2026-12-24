import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.engine.skill_materialize import write_skill_fallback


def test_fallback_writes_without_name_error(tmp_path):
    assert write_skill_fallback(str(tmp_path), "vod-cli", reason="obs unreachable", stage="fetch") is True
    f = tmp_path / "vod-cli" / "FALLBACK.md"
    assert f.exists()
    assert "vod-cli" in f.read_text(encoding="utf-8")


def test_fallback_noop_when_skill_missing(tmp_path):
    assert write_skill_fallback(str(tmp_path), "", reason="x") is False


def test_fallback_idempotent_second_call(tmp_path):
    assert write_skill_fallback(str(tmp_path), "vod-cli") is True
    assert write_skill_fallback(str(tmp_path), "vod-cli") is True
