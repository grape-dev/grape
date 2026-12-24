
from pathlib import Path

from src.domains.authz.service import SEED_CAPABILITIES

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "src" / "api" / "frontend" / "shell" / "index.html"

MENU_CAPABILITY = {
    "nav-tasks": "repo.issue",
    "nav-dash": "repo.scene",
    "nav-pipe": "repo.pipeline",
    "nav-autopilot": "repo.autopilot",
    "nav-scene-market": "platform.scene_market",
    "nav-knowledge": "repo.knowledge",
    "nav-im-channel": "self.im",
    "nav-runtimes": "self.runtime",
    "nav-obs-cockpit": "org.observability",
    "nav-observability": "org.observability",
    "nav-settings-gitcode": "repo.settings",
}

UNMODELED = {
    "nav-vod", "nav-issue", "nav-coding", "nav-qa", "nav-sre",
    "nav-chat",
    "nav-my-feedback",
}


def _nav_ids() -> set[str]:
    import re

    text = INDEX.read_text(encoding="utf-8")
    return set(re.findall(r'id="(nav-[a-z-]+)"', text))


def test_every_menu_is_modeled_or_explicitly_excluded():
    nav = _nav_ids()
    assert nav, "未解析到菜单"
    missing = nav - set(MENU_CAPABILITY) - UNMODELED
    assert not missing, f"新增菜单未决定能力归属: {sorted(missing)}"


def test_modeled_menu_has_capability_prefix():
    codes = {c[0] for c in SEED_CAPABILITIES}
    for nav, prefix in MENU_CAPABILITY.items():
        assert any(c == prefix or c.startswith(prefix + ".") for c in codes), \
            f"{nav} 映射的 {prefix} 不在能力目录"
