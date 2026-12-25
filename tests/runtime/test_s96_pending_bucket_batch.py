import re
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent.parent / "src"


def _read(rel: str) -> str:
    return (_SRC / rel).read_text(encoding="utf-8")


def test_s96_guard_no_pending_literals():
    assert '"gitcode": "GitCode"' not in _read("domains/runtime/engine/bot_token_health.py"), \
        "_PLATFORM_LABELS 字面映射必须已由平台卡 name 派生替代"
    bth = _read("domains/runtime/engine/bot_token_health.py")
    assert not re.search(r'results\s*=\s*\{\s*"gitcode"', bth), \
        "探活基集必须由 provider 注册表派生"
    ga = _read("domains/mgmt/routes/grape_auth.py")
    assert not re.search(r'for _p in \("gitcode", "github"\)', ga), \
        "过期检查必须遍历用户绑定平台"
    iss = _read("domains/runtime/routes/issues.py")
    assert not re.search(r'for _p in \("gitcode", "github"\)', iss), \
        "镜像查找循环必须遍历 provider 注册表"


def test_s96_label_from_card():
    from src.domains.runtime.vcs.platform_card import get_platform_card
    card = get_platform_card("gitcode")
    assert card is not None and card.name == "GitCode"
    class _NoCard:
        pass
    from src.domains.runtime.engine.bot_token_health import _verify_bot_token
    r = _verify_bot_token("gitcode")
    assert r["error_type"] in ("config", "")
    assert "Gitcode token not configured" not in r["error"]


def test_s96_health_base_from_registry():
    from src.domains.runtime.vcs.providers import _MODULES
    from src.domains.runtime.engine.bot_token_health import _verify_global_bot_token
    results = _verify_global_bot_token()
    for p in _MODULES:
        assert p in results["platforms"], f"注册平台 {p} 必须在探活基集"
