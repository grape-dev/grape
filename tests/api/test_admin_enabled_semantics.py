import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIEWS = ROOT / "src/api/frontend/app/src/views"
LOCALES = ROOT / "src/api/frontend/shell/locales"


def _pack(lang: str) -> dict:
    return json.loads((LOCALES / f"{lang}/admin.json").read_text(encoding="utf-8"))


def test_channel_and_platform_have_their_own_enabled_doc():
    for lang in ("zh", "en"):
        field = _pack(lang).get("field") or {}
        assert "enabled_channel" in field and "enabled_platform" in field, lang
        ch, pf = field["enabled_channel"]["what"], field["enabled_platform"]["what"]
        assert ch != pf, f"{lang}: 两页共用一条说明（语义已分叉）"


def test_platform_page_uses_platform_wording():
    text = (VIEWS / "AdminPlatforms.vue").read_text(encoding="utf-8")
    assert "enabled_platform" in text, "平台页 docRow 没有映射到 platform 口径"
    ch = (VIEWS / "AdminChannels.vue").read_text(encoding="utf-8")
    assert "enabled_channel" in ch, "渠道页 docRow 没有映射到 channel 口径"


def test_platform_wording_mentions_user_side_and_internal_availability():
    zh = (_pack("zh").get("field") or {})
    what = zh["enabled_platform"]["what"]
    note = zh["enabled_platform"]["note"]
    assert "用户面" in what, what
    assert "内网" in note and "托管" in note, note
