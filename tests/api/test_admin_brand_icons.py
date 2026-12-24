import re
import xml.dom.minidom
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHELL = ROOT / "src/api/frontend/shell"
VIEWS = ROOT / "src/api/frontend/app/src/views"
SVG_DIR = SHELL / "img"

CHANNEL_VIEW = VIEWS / "AdminChannels.vue"
PLATFORM_VIEW = VIEWS / "AdminPlatforms.vue"

_SVG_NS = "http://www.w3.org/2000/svg"


def _logo_known(view: Path) -> set[str]:
    text = view.read_text(encoding="utf-8")
    m = re.search(r"const LOGO_KNOWN = new Set\(\[(.*?)\]\)", text, re.S)
    assert m, f"{view.name} 找不到 LOGO_KNOWN 集合（图标契约被改形？）"
    return {p.strip().strip("'\"") for p in m.group(1).split(",") if p.strip()}


@pytest.mark.parametrize("view", [CHANNEL_VIEW, PLATFORM_VIEW], ids=["channels", "platforms"])
def test_every_logo_provider_has_renderable_svg(view):
    providers = _logo_known(view)
    assert providers, "LOGO_KNOWN 为空"
    for provider in sorted(providers):
        path = SVG_DIR / f"{provider}.svg"
        assert path.exists(), f"{provider} 在 LOGO_KNOWN 里但没有 {path.name}（会渲染成破图）"
        root = xml.dom.minidom.parse(str(path)).documentElement
        assert root is not None, f"{path.name} 解析后无根节点"
        assert root.tagName == "svg", f"{path.name} 根节点不是 svg"
        assert root.getAttribute("xmlns") == _SVG_NS, (
            f"{path.name} 缺 xmlns（内联 SVG 拷成文件必踩）")
        assert root.getAttribute("viewBox"), f"{path.name} 缺 viewBox"


def test_icon_urls_carry_cache_version():
    for view in (CHANNEL_VIEW, PLATFORM_VIEW):
        text = view.read_text(encoding="utf-8")
        assert re.search(r"/static/img/\$\{provider\}\.svg\?v=\d+", text), (
            f"{view.name} 的图标 URL 没带版本查询串")


def test_channel_detail_header_uses_localized_name():
    text = CHANNEL_VIEW.read_text(encoding="utf-8")
    header = re.search(r'<div class="ap-detail-hd">(.*?)</div>', text, re.S)
    assert header, "找不到详情页头结构"
    block = header.group(1)
    assert "channelName(current)" in block, "详情页头未走语言包"
    assert "current.name" not in block, "详情页头仍在用配置原名（绕过 i18n）"


def test_channel_page_offers_no_pairing_settings():
    for view in (CHANNEL_VIEW, PLATFORM_VIEW):
        text = view.read_text(encoding="utf-8")
        assert "channel-repo-links" not in text, (
            f"{view.name} 又出现了 channel-repo-links 写入调用（配对设置已裁定移除）")
    channel_text = CHANNEL_VIEW.read_text(encoding="utf-8")
    for gone in ("page.can_drive", "page.save_link", "page.pick_platform"):
        assert gone not in channel_text, f"配对分节的文案键 {gone} 仍在模板里"


def test_provider_names_i18n_covers_every_configured_channel():
    import json

    cfg = json.loads((ROOT / "configs/oauth-providers.json").read_text(encoding="utf-8"))
    providers = [k for k in cfg if not k.startswith("_")]
    for lang in ("zh", "en"):
        pack = json.loads((SHELL / f"locales/{lang}/admin.json").read_text(encoding="utf-8"))
        names = pack.get("provider_name") or {}
        missing = [p for p in providers if not names.get(p)]
        assert not missing, f"{lang} 语言包缺 provider_name：{missing}"
    zh = json.loads((SHELL / "locales/zh/admin.json").read_text(encoding="utf-8"))["provider_name"]
    en = json.loads((SHELL / "locales/en/admin.json").read_text(encoding="utf-8"))["provider_name"]
    assert zh["huawei"] == "华为", zh["huawei"]
    assert en["huawei"] == "Huawei", en["huawei"]
