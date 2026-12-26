import pathlib

import pytest

from src.kernel.org_scope import (
    engine_visible_for_org,
    filter_engines_by_org,
    normalize_org_id,
)

REPO = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("raw", [None, "", 0, 0.0, False, "0", "0 ", " 0 ", "None", " None "])
def test_unassigned_sentinels_normalize_to_empty(raw):
    assert normalize_org_id(raw) == ""


@pytest.mark.parametrize("raw,expect", [(5, "5"), ("5", "5"), (" 5 ", "5"), ("93", "93")])
def test_real_org_ids_normalize_to_compacted_string(raw, expect):
    assert normalize_org_id(raw) == expect


def test_row_dict_is_accepted():
    assert normalize_org_id({"org_id": "0"}) == ""
    assert normalize_org_id({"org_id": 93}) == "93"


def test_public_engines_shared_for_team_org():
    public = [None, "", 0, "0", "0 ", "None"]
    for v in public:
        assert engine_visible_for_org({"org_id": v}, "93") is True, v
    assert engine_visible_for_org({"org_id": "93"}, "93") is True
    assert engine_visible_for_org({"org_id": 93}, " 93 ") is True


def test_other_org_engines_stay_isolated():
    assert engine_visible_for_org({"org_id": "12"}, "93") is False
    assert engine_visible_for_org({"org_id": 12}, "93") is False


def test_no_org_filter_keeps_everything():
    engines = [{"org_id": "12"}, {"org_id": "0"}, {"org_id": None}]
    for f in (None, "", 0, "0"):
        assert filter_engines_by_org(engines, f) == engines


def test_filter_preserves_shared_and_own_only():
    engines = [{"org_id": None}, {"org_id": "0"}, {"org_id": "93"}, {"org_id": "12"}]
    kept = filter_engines_by_org(engines, "93")
    assert kept == engines[:3]


def test_call_sites_use_shared_single_source():
    dash = (REPO / "src/domains/insight/routes/dashboard.py").read_text(encoding="utf-8")
    scenes = (REPO / "src/domains/mgmt/routes/scenes.py").read_text(encoding="utf-8")
    eng = (REPO / "src/domains/runtime/engine/engine_select.py").read_text(encoding="utf-8")
    settings = (REPO / "src/domains/mgmt/routes/settings.py").read_text(encoding="utf-8")
    assert "filter_engines_by_org(_deduped, _filter_org_id, viewer=" in dash
    assert "if not engine_visible_for_org(e, _filter_org, viewer=" in scenes
    assert '"org_id": normalize_org_id(r[13])' in eng
    assert "COALESCE(org_id,0)" not in eng and "COALESCE(r.org_id,0)" not in eng
    assert "return normalize_org_id(v)" in settings
    assert "str(e.get(\"org_id\") or \"\") and" not in dash
    assert "str(e.get(\"org_id\") or \"\") and" not in scenes
