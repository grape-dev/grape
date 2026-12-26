import json
import logging
import os

import pytest

from src.api.main import _startup_category_slug_check

LOGGER_NAME = "devops-bot"


def _write_scene(scenes_dir: str, name: str, category: str) -> None:
    d = os.path.join(scenes_dir, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "scene.json"), "w", encoding="utf-8") as f:
        json.dump({"name": name, "category": category}, f, ensure_ascii=False)


def _records(caplog, level: int) -> list:
    return [r for r in caplog.records if r.levelno == level and "[CONFIG]" in r.getMessage()]


def test_missing_scenes_dir_degrades_with_info(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _startup_category_slug_check(str(tmp_path / "nope"))
    infos = _records(caplog, logging.INFO)
    assert any("skipped" in r.getMessage() for r in infos)
    assert not _records(caplog, logging.WARNING)


def test_unknown_slug_warns_aggregated_by_default(tmp_path, caplog, monkeypatch):
    monkeypatch.delenv("CATEGORY_SLUG_STRICT", raising=False)
    scenes = str(tmp_path / "scenes")
    os.makedirs(scenes)
    _write_scene(scenes, "bad-scene", "no-such-slug")
    _write_scene(scenes, "legacy-ok", "skill-dev")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _startup_category_slug_check(scenes)
    warns = _records(caplog, logging.WARNING)
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "bad-scene" in msg and "no-such-slug" in msg
    assert "legacy-ok" not in msg


def test_unknown_slug_strict_mode_fails_fast(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("CATEGORY_SLUG_STRICT", "1")
    scenes = str(tmp_path / "scenes")
    os.makedirs(scenes)
    _write_scene(scenes, "bad-scene", "no-such-slug")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(SystemExit) as exc:
            _startup_category_slug_check(scenes)
    assert exc.value.code == 2
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_alias_resolved_slugs_pass(tmp_path, caplog):
    scenes = str(tmp_path / "scenes")
    os.makedirs(scenes)
    for name, slug in (("a", "skill-dev"), ("b", "general"), ("c", "swarm-dev")):
        _write_scene(scenes, name, slug)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _startup_category_slug_check(scenes)
    assert any("validated OK" in r.getMessage() for r in _records(caplog, logging.INFO))
    assert not _records(caplog, logging.WARNING)


def test_startup_uses_runtime_dict_snapshot(tmp_path, caplog, monkeypatch):
    from unittest.mock import patch

    from src.kernel.category import category_seed_dict_map

    monkeypatch.delenv("CATEGORY_SLUG_STRICT", raising=False)
    scenes = str(tmp_path / "scenes")
    os.makedirs(scenes)
    _write_scene(scenes, "ok-scene", "it-rd")
    _write_scene(scenes, "alias-scene", "general")
    snapshot = {k: v for k, v in category_seed_dict_map().items() if k != "other-misc"}
    with patch("src.domains.mgmt.public.category_dict_active_map", return_value=snapshot):
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            _startup_category_slug_check(scenes)
    warns = _records(caplog, logging.WARNING)
    assert len(warns) == 1
    assert "alias-scene" in warns[0].getMessage()
    assert "general" in warns[0].getMessage()


def test_startup_falls_back_to_seed_when_dict_unavailable(tmp_path, caplog, monkeypatch):
    from unittest.mock import patch

    monkeypatch.delenv("CATEGORY_SLUG_STRICT", raising=False)
    scenes = str(tmp_path / "scenes")
    os.makedirs(scenes)
    _write_scene(scenes, "alias-scene", "general")
    with patch("src.domains.mgmt.public.category_dict_active_map",
               side_effect=RuntimeError("no db")):
        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            _startup_category_slug_check(scenes)
    assert any("validated OK" in r.getMessage() for r in _records(caplog, logging.INFO))
    assert not _records(caplog, logging.WARNING)
