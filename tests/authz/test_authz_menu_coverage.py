"""菜单覆盖回归：新增菜单必须显式决定能力归属，不能静默漏掉。"""

from pathlib import Path

from src.domains.authz.service import SEED_CAPABILITIES

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "src" / "api" / "frontend" / "shell" / "index.html"

# 菜单 → 能力模块前缀；新增菜单必须在这里表态，或进 UNMODELED。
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

# 明确暂不建模的菜单：只允许这些；新增菜单不在两边出现即失败。
UNMODELED = {
    "nav-vod", "nav-issue", "nav-coding", "nav-qa", "nav-sre",  # Agent 页面，动作经 Issue 流程
    "nav-chat",                                               # Chat Agent，待对话域建模
    "nav-my-feedback",                                        # 反馈，待产品确认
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