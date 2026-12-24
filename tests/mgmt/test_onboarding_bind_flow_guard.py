from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

APP = ROOT / "src/api/frontend/app/src"
SHELL = ROOT / "src/api/frontend/shell"
KEY_RE = re.compile(r"\bt\(\s*'([a-zA-Z0-9_]+)'")


def _packs(lang: str) -> dict:
    return json.loads((SHELL / f"locales/{lang}/app.json").read_text(encoding="utf-8"))


def _component_keys(path: Path) -> set[str]:
    return set(KEY_RE.findall(path.read_text(encoding="utf-8")))


def test_bind_dialog_keys_resolve_in_both_languages():
    keys = _component_keys(APP / "components/BindDialog.vue")
    assert keys, "未解析到 BindDialog 的 i18n key"
    for lang in ("zh", "en"):
        pack = _packs(lang)
        account = pack.get("account", {})
        login = pack.get("login", {})
        missing = [k for k in keys if k not in account and k not in login]
        assert not missing, f"{lang} 语言包缺 BindDialog 的键（会显示原始 key）：{missing}"


def test_onboarding_keys_resolve_in_both_languages():
    src = (APP / "views/OnboardingView.vue").read_text(encoding="utf-8")
    keys = set(re.findall(r"t(?:Global)?\(\s*'(app\.[a-zA-Z0-9_.]+)'", src))
    assert keys, "未解析到 OnboardingView 的 i18n key"

    def dig(pack: dict, path: str):
        cur = pack
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    for lang in ("zh", "en"):
        pack = _packs(lang)
        missing = [k for k in keys if dig(pack, k.split(".", 1)[1]) is None]
        assert not missing, f"{lang} 语言包缺引导页的键：{missing}"


def test_bind_views_react_to_language_switch():
    for rel in ("components/BindDialog.vue", "views/OnboardingView.vue"):
        src = (APP / rel).read_text(encoding="utf-8")
        assert "grape:langchange" in src, f"{rel} 未监听 grape:langchange，切语言后文案不会重渲染"


def test_onboarding_leaves_to_repo_page_after_bind():
    src = (APP / "views/OnboardingView.vue").read_text(encoding="utf-8")
    assert "goToRepos" in src, "绑定成功必须走 goToRepos（摘 ob-mode + 路由到项目页）"
    assert "setTimeout(function () {\n        if (G.app && typeof G.app.loadRepos === 'function') G.app.loadRepos()" not in src
