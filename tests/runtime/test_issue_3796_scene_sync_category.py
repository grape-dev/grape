from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tempfile
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.domains.runtime.storage import scene_sync
from src.kernel.category import category_seed_dict_map

SS_LOGGER = "src.domains.runtime.storage.scene_sync"

_NODES = [
    {"id": "vod", "tag": "vod", "skill": "vod", "mode": "emit", "next": "issue", "handoff": "a2a"},
    {"id": "issue", "tag": "issue", "skill": "issue-advance", "mode": "emit", "next": "done",
     "handoff": "complete"},
]


def _run_async(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _seed_map() -> dict:
    return category_seed_dict_map()



def test_record_unresolved_counts_and_caps_samples():
    sink: dict = {}
    for i in range(5):
        scene_sync._record_unresolved(sink, "skill-dev", f"scene-{i}")
    assert sink["skill-dev"]["count"] == 5
    assert sink["skill-dev"]["scenes"] == ["scene-0", "scene-1", "scene-2"]


def test_record_unresolved_dedups_sample_names_and_skips_empty():
    sink: dict = {}
    scene_sync._record_unresolved(sink, "iac", "")
    scene_sync._record_unresolved(sink, "iac", "iac-scene")
    scene_sync._record_unresolved(sink, "iac", "iac-scene")
    assert sink["iac"]["count"] == 3
    assert sink["iac"]["scenes"] == ["iac-scene"]
    scene_sync._record_unresolved(sink, "other", "x")
    assert set(sink) == {"iac", "other"}



def test_resolve_scene_category_alias_lands_on_1xxx():
    with patch.dict(scene_sync._category_dict_cache, _seed_map(), clear=True):
        l1, l2 = scene_sync._resolve_scene_category({"category": "skill-dev"})
        assert l1 == 1001
        assert l2 == 100109
        l1, l2 = scene_sync._resolve_scene_category({"category": "general"})
        assert (l1, l2) == (1010, 101002)


def test_resolve_scene_category_miss_goes_to_sink_without_warning(caplog):
    with patch.dict(scene_sync._category_dict_cache, _seed_map(), clear=True):
        with caplog.at_level(logging.DEBUG, logger=SS_LOGGER):
            sink: dict = {}
            assert scene_sync._resolve_scene_category(
                {"category": "mystery-slug"}, sink, "mystery-scene") == (0, 0)
    assert sink == {"mystery-slug": {"count": 1, "scenes": ["mystery-scene"]}}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_resolve_scene_category_default_path_still_warns(caplog):
    with patch.dict(scene_sync._category_dict_cache, _seed_map(), clear=True):
        with caplog.at_level(logging.WARNING, logger=SS_LOGGER):
            assert scene_sync._resolve_scene_category(
                {"category": "mystery-slug"}) == (0, 0)
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    assert "not found in category_dict" in warns[0].getMessage()



def _make_zip_bytes(top_dir: str, scenes: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for scene_name, category in scenes.items():
            data = {"name": scene_name, "version": "1.0.0", "category": category,
                    "nodes": _NODES}
            zf.writestr(f"{top_dir}/scenes/{scene_name}/scene.json",
                        json.dumps(data, ensure_ascii=False))
    return buf.getvalue()


def _run_sync_round(zip_bytes: str, cat_cache: dict, captured: list) -> None:
    async def _mock_download_zip(client, token):
        tmp = tempfile.mkdtemp(prefix="test_sync_3796_")
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            zf.extractall(tmp)
        return os.path.join(tmp, "grape-skills-main")

    def _capture_persist(name, fields, stats):
        captured.append((name, dict(fields)))
        stats["updated"] += 1
        return len(captured), "updated"

    async def _run():
        with patch("src.domains.runtime.storage.scene_sync._get_sync_token",
                   return_value="fake_token"):
            with patch("src.domains.runtime.storage.scene_sync._download_repo_zip",
                       new=_mock_download_zip):
                with patch("src.domains.runtime.storage.scene_sync._refresh_cat_cache"):
                    with patch.dict(scene_sync._cat_cache, cat_cache, clear=True):
                        with patch.dict(scene_sync._category_dict_cache,
                                        _seed_map(), clear=True):
                            with patch("src.domains.runtime.storage.scene_sync._check_skills_exist",
                                       return_value=[]):
                                with patch("src.domains.runtime.storage.scene_sync._persist_scene_row",
                                           side_effect=_capture_persist):
                                    with patch("src.domains.runtime.storage.scene_sync._apply_scene_icon"):
                                        with patch("src.domains.runtime.storage.scene_sync._rebuild_scene_skill_ref_by_name"):
                                            with patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                                                with patch("src.domains.runtime.storage.scene_sync._detect_stale_official_scenes",
                                                           return_value=0):
                                                    await scene_sync.sync_official_scenes()
    _run_async(_run())


def test_sync_round_aggregates_misses_into_single_warning(caplog):
    zip_bytes = _make_zip_bytes("grape-skills-main", {
        "legacy-a": "skill-dev",
        "legacy-b": "skill-dev",
        "mystery-c": "mystery-slug",
    })
    captured: list = []
    with caplog.at_level(logging.DEBUG, logger=SS_LOGGER):
        _run_sync_round(zip_bytes, {"other-misc": 7}, captured)

    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1, f"expect exactly 1 aggregated WARNING, got {[w.getMessage() for w in warns]}"
    msg = warns[0].getMessage()
    assert "not found in category_dict" not in msg
    assert "unresolved category slugs this round" in msg
    assert "'skill-dev'×2 hits" in msg
    assert "'mystery-slug'×2 hits" in msg
    assert "legacy-a" in msg
    assert "not found in scene_category" not in msg


def test_sync_round_legacy_slug_lands_on_converged_ids_and_keeps_old_on_miss(caplog):
    zip_bytes = _make_zip_bytes("grape-skills-main", {
        "legacy-skill": "skill-dev",
        "general-scene": "general",
        "mystery-c": "mystery-slug",
    })
    captured: list = []
    with caplog.at_level(logging.DEBUG, logger=SS_LOGGER):
        _run_sync_round(zip_bytes, {"other-misc": 7}, captured)

    fields = {name: f for name, f in captured}
    assert fields["legacy-skill"]["cat_l1_id"] == 1001
    assert fields["legacy-skill"]["cat_l2_id"] == 100109
    assert fields["legacy-skill"]["category_id"] == 0
    assert fields["general-scene"]["category_id"] == 7
    assert fields["general-scene"]["cat_l1_id"] == 1010
    assert fields["general-scene"]["cat_l2_id"] == 101002
    assert "cat_l1_id" not in fields["mystery-c"]
    assert "cat_l2_id" not in fields["mystery-c"]
    assert fields["mystery-c"]["category_id"] == 0


def test_sync_round_all_resolved_emits_no_warning(caplog):
    zip_bytes = _make_zip_bytes("grape-skills-main", {"legacy-a": "skill-dev"})
    captured: list = []
    with caplog.at_level(logging.DEBUG, logger=SS_LOGGER):
        _run_sync_round(zip_bytes,
                        {"it-rd-grape-platform": 5},
                        captured)
    assert captured[0][1]["cat_l1_id"] == 1001
    assert captured[0][1]["category_id"] == 5
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_sync_round_direct_cat_cache_hit_wins_over_alias(caplog):
    zip_bytes = _make_zip_bytes("grape-skills-main", {"legacy-a": "general"})
    captured: list = []
    with caplog.at_level(logging.DEBUG, logger=SS_LOGGER):
        _run_sync_round(zip_bytes, {"general": 3, "other-misc": 7}, captured)
    assert captured[0][1]["category_id"] == 3
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]



def _write_scene_dir(root: str, name: str, category: str) -> str:
    d = os.path.join(root, "scenes", name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "scene.json"), "w", encoding="utf-8") as f:
        json.dump({"name": name, "version": "1.0.0", "category": category, "nodes": _NODES},
                  f, ensure_ascii=False)
    return d


def _scene_row(sid: int):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT version, description, cat_l1_id, cat_l2_id, category_id, content_hash "
                  "FROM scene_market WHERE id=?", (sid,))
        return c.fetchone()


def test_scene_sync_backfills_stale_category_without_content_change(tmp_path):
    import uuid

    from src.domains.mgmt import public as mgmt_public
    from src.kernel.session_manager import db, db_lock

    name = "issue3796-stale-" + uuid.uuid4().hex[:6]
    scene_dir = _write_scene_dir(str(tmp_path), name, "skill-dev")
    content_hash = scene_sync._compute_scene_hash(scene_dir)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO scene_market (name, display_name, version, description, source, scope, "
            "cat_l1_id, cat_l2_id, category_id, content_hash, is_active) "
            "VALUES (?,?, '0.8.0', 'old', 'official', 'official', 1002, 100201, 9, ?, 1)",
            (name, name, content_hash))
        db.commit()
        sid = c.lastrowid

    seen_actions: list[str] = []
    _orig_upsert = mgmt_public.upsert_scene_content_any

    def _spy_upsert(scene_name, fields, source="official"):
        res = _orig_upsert(scene_name, fields, source)
        seen_actions.append(str(res.get("action") or ""))
        return res

    async def _run_round():
        with patch("src.domains.mgmt.public.upsert_scene_content_any", side_effect=_spy_upsert):
            with patch("src.domains.runtime.storage.scene_sync._refresh_cat_cache"):
                with patch("src.domains.runtime.storage.scene_sync._refresh_category_dict_cache"):
                    with patch.dict(scene_sync._cat_cache, {}, clear=True):
                        with patch.dict(scene_sync._category_dict_cache, _seed_map(), clear=True):
                            with patch("src.domains.runtime.storage.scene_sync._check_skills_exist",
                                       return_value=[]):
                                with patch("src.domains.runtime.storage.scene_sync._apply_scene_icon"):
                                    with patch("src.domains.runtime.storage.scene_sync._rebuild_scene_skill_ref_by_name"):
                                        with patch("src.domains.runtime.storage.scene_sync._init_featured_scenes_if_empty"):
                                            with patch("src.domains.runtime.storage.scene_sync._detect_stale_official_scenes",
                                                       return_value=0):
                                                await scene_sync.sync_official_scenes(repo_root=str(tmp_path))

    try:
        _run_async(_run_round())
        row = _scene_row(sid)
        assert row[2:4] == (1001, 100109), f"category not backfilled: {row}"
        assert row[0:2] == ("0.8.0", "old"), f"content columns must stay untouched: {row}"
        assert row[5] == content_hash
        assert row[4] == 9
        assert seen_actions[-1] == "backfilled"

        _run_async(_run_round())
        assert seen_actions[-1] == "skipped", f"second round must be idempotent: {seen_actions}"
        assert _scene_row(sid)[2:5] == (1001, 100109, 9)
    finally:
        with db_lock:
            db.execute("DELETE FROM scene_market WHERE id=?", (sid,))
            db.commit()


def test_scene_sync_upsert_idempotency_key_tracks_category_target():
    base = {"content_hash": "h1", "category_id": 0}
    k1 = scene_sync._scene_upsert_key("scene-a", {**base, "cat_l1_id": 1002, "cat_l2_id": 100201})
    k2 = scene_sync._scene_upsert_key("scene-a", {**base, "cat_l1_id": 1001, "cat_l2_id": 100109})
    k3 = scene_sync._scene_upsert_key("scene-a", {**base, "cat_l1_id": 1001, "cat_l2_id": 100109,
                                                  "category_id": 5})
    assert k1 != k2, "分类目标变化必须换键，否则跨域写永久去重、回填不执行"
    assert k2 != k3
    assert k2 == scene_sync._scene_upsert_key(
        "scene-a", {"content_hash": "h1", "cat_l1_id": 1001, "cat_l2_id": 100109})
    assert "scene-a" in k1 and "h1" in k1



def test_resolve_scene_category_id_splits_path_form():
    with patch.dict(scene_sync._cat_cache, {"it-rd-ai-app": 12}, clear=True):
        assert scene_sync._resolve_scene_category_id({"category": "it-rd/it-rd-ai-app"}, {}, "s") == 12
    with patch.dict(scene_sync._cat_cache, {"it-rd-grape-platform": 15}, clear=True):
        assert scene_sync._resolve_scene_category_id({"category": "it-rd/skill-dev"}, {}, "s") == 15
    with patch.dict(scene_sync._cat_cache, {"general": 3, "other-misc": 7}, clear=True):
        assert scene_sync._resolve_scene_category_id({"category": "general"}, {}, "s") == 3


def test_resolve_scene_category_id_default_and_miss_sink():
    with patch.dict(scene_sync._cat_cache, {"other-misc": 7}, clear=True):
        assert scene_sync._resolve_scene_category_id({}, {}, "s") == 7
    sink: dict = {}
    with patch.dict(scene_sync._cat_cache, {"other-misc": 7}, clear=True):
        assert scene_sync._resolve_scene_category_id({"category": "x/y"}, sink, "s") == 0
    assert sink == {"x/y": {"count": 1, "scenes": ["s"]}}
