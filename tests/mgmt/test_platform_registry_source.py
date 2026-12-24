import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REG = ROOT / "src/domains/platform/registry.py"
SETTINGS = ROOT / "src/domains/mgmt/routes/settings.py"
AUTH = ROOT / "src/domains/mgmt/routes/auth.py"


def test_table_first_then_cards_then_empty(monkeypatch):
    from src.domains.platform import registry

    table_row = [{"provider": "gitcode", "name": "GitCode", "host": "gitcode.com",
                  "dialect": "gitcode", "brand_color": "#2a6ae0",
                  "pat_create_url": "https://from-table/x"}]
    card_row = [{"provider": "card_only", "name": "Card", "host": "card.example",
                 "dialect": "github", "brand_color": "",
                 "pat_create_url": "https://from-card/x"}]

    monkeypatch.setattr(registry, "_descriptors_from_tables", lambda: table_row)
    monkeypatch.setattr(registry, "_descriptors_from_cards", lambda: card_row)
    assert registry.platform_descriptors() == table_row, "表有行时必须用表"
    assert registry.supported_platforms() == ["gitcode"]

    monkeypatch.setattr(registry, "_descriptors_from_tables", lambda: None)
    assert registry.platform_descriptors() == card_row, "表未就绪必须回落卡"

    monkeypatch.setattr(registry, "_descriptors_from_tables", lambda: [])
    assert registry.platform_descriptors() == [], "表有结果（哪怕是空）即权威，不回落卡"

    def boom():
        raise RuntimeError("table down")

    monkeypatch.setattr(registry, "_descriptors_from_tables", boom)
    assert registry.platform_descriptors() == card_row, "表读失败 fail-open 到卡"

    monkeypatch.setattr(registry, "_descriptors_from_cards", boom)
    assert registry.platform_descriptors() == [], "两边都挂 → 空列表，不抛"


def test_settings_catalog_uses_registry_not_cards():
    src = SETTINGS.read_text(encoding="utf-8")
    i = src.index("def list_vcs_platforms_public(")
    seg = src[i:src.index("_pr_web_path_of(provider)", i)]
    assert "from src.domains.platform.registry import platform_descriptors" in seg
    assert "for row in platform_descriptors():" in seg
    assert "list_vcs_platforms()" not in seg, "平台目录不得再遍历平台卡"
    for key in ("provider", "name", "host", "dialect", "pat_create_url", "brand_color", "pr_web_path"):
        assert f'"{key}"' in seg, f"响应缺字段 {key}"


def test_relation_derivation_uses_same_registry():
    src = AUTH.read_text(encoding="utf-8")
    i = src.index("def _pat_platforms(")
    seg = src[i:src.index("def _merge_pat_platforms(")]
    assert "from src.domains.platform.registry import supported_platforms" in seg
    assert "for p in supported_platforms():" in seg
    assert "list_vcs_platforms" not in seg, "关系推导不得绕过对象模型"


def test_registry_falls_back_on_unmigrated(monkeypatch):
    from src.domains.platform import importer, registry

    monkeypatch.setattr(importer, "is_table_backed", lambda: False)
    assert registry._descriptors_from_tables() is None
    src = REG.read_text(encoding="utf-8")
    assert re.search(r"if not is_table_backed\(\):\s*\n\s*return None", src)
