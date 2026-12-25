import os
import sys
from pathlib import Path

import pytest

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"

ADMIN_SHELL = SRC_ROOT / "api" / "frontend" / "shell" / "admin.html"
ADMIN_VIEW = SRC_ROOT / "api" / "frontend" / "app" / "src" / "views" / "AdminView.vue"
ADMIN_LOCALE = SRC_ROOT / "api" / "frontend" / "shell" / "locales" / "zh" / "admin.json"

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user.db import set_meta_value



def test_platform_credentials_consolidation():
    view = ADMIN_VIEW.read_text(encoding="utf-8")

    assert 'v-model="cfg.webhook_url"' in view
    assert "body.webhook_url = cfg.webhook_url" in view

    from src.domains.mgmt.admin.routes import VcsPlatformCardBody
    assert "webhook_tokens" in VcsPlatformCardBody.model_fields

    offenders = []
    for p in SRC_ROOT.rglob("*.py"):
        source = p.read_text(encoding="utf-8")
        for pat in ('get_meta_value("github_bot_username"',
                    "get_meta_value('github_bot_username'"):
            if pat in source:
                offenders.append(f"{p.relative_to(REPO_ROOT)}: {pat}")
    assert not offenders, f"直读旧全局键残留: {offenders}"


@pytest.mark.xfail(strict=True, reason=(
    "已知缺口（2026-11-16 实测）：Vue 版 AdminView.vue 是 S18-S20 收口**之前**的 "
    "admin 页移植——gitcode_api_token / github_bot_token / github_bot_username / "
    "gitcode_webhook_token 及两平台 oauth client id+secret 仍在 cfg 且随 body 提交，"
    "仓库平台详情又缺 vp_webhook_token / body.webhook_tokens。页面按 S18/S20 收敛后"
    "本用例会自然 XPASS，届时删掉 xfail 标记即可。"
))
def test_s18_s20_admin_field_retirement():
    view = ADMIN_VIEW.read_text(encoding="utf-8")
    for fid in ("f_gitcode_api_token", "f_gitcode_oauth_client_id",
                "f_gitcode_oauth_client_secret", "f_github_bot_token",
                "f_github_bot_username", "f_github_oauth_client_id",
                "f_github_oauth_client_secret", "f_gitcode_webhook_token"):
        assert fid not in view, f"旧字段 id 残留: {fid}"
        assert f"cfg.{fid[2:]}" not in view, f"旧字段仍在配置态: {fid[2:]}"
    assert ("cfg.webhook_tokens" in view or 'id="vp_webhook_token"' in view), \
        "webhook token 输入未迁到仓库平台详情"



def _set_card_bot_username(provider: str, value: str):
    import json
    import dataclasses
    from src.domains.runtime.vcs.platform_card import (get_platform_card,
                                                       invalidate_platform_card_cache)
    card = get_platform_card(provider)
    raw = dataclasses.asdict(card) if card else {"dialect": "github",
                                                 "host": f"{provider}.example.com"}
    raw.pop("provider", None)
    raw["bot_username"] = value
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT value FROM meta WHERE key='vcs_providers_config'").fetchone()
        cards = json.loads(row[0]) if row and row[0] else {}
        cards[provider] = raw
        c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
                  (json.dumps(cards, ensure_ascii=False),))
        db.commit()
    invalidate_platform_card_cache()


def _cleanup():
    set_meta_value("global_bot_github_username", "")
    set_meta_value("global_bot_usernames", "[]")
    _set_card_bot_username("github", "")


def test_bot_username_card_derivation():
    from src.domains.mgmt.user.db import (get_global_github_bot_username,
                                          get_global_bot_usernames)
    _cleanup()
    try:
        _set_card_bot_username("github", "gh_card_bot")
        assert get_global_github_bot_username() == "gh_card_bot"
        _set_card_bot_username("github", "")
        set_meta_value("global_bot_github_username", "gh_legacy_bot")
        assert get_global_github_bot_username() == "gh_legacy_bot"

        set_meta_value("global_bot_usernames", '["meta_bot"]')
        _set_card_bot_username("github", "gh_card_bot")
        names = get_global_bot_usernames()
        assert "gh_card_bot" in names, f"卡 bot_username 未进名单: {names}"
        assert "meta_bot" not in names, "meta 兜底读链未退役（D22 回潮）"
        assert len(names) == len(set(names)), "名单未去重"

        from src.api.db_setup import _fn_github_bot_username_to_card
        set_meta_value("global_bot_github_username", "migrated_bot")
        _set_card_bot_username("github", "")
        _fn_github_bot_username_to_card()
        from src.domains.runtime.vcs.platform_card import get_platform_card
        assert (get_platform_card("github") or _CardNull()).bot_username == "migrated_bot"
        set_meta_value("global_bot_github_username", "newer_bot")
        _fn_github_bot_username_to_card()
        assert (get_platform_card("github") or _CardNull()).bot_username == "migrated_bot", "卡已有值被覆盖"
    finally:
        _cleanup()


class _CardNull:
    bot_username = ""



def test_global_bot_readers_unchanged():
    import inspect
    from src.domains.runtime.pipeline import event_pipeline as ep
    src = inspect.getsource(ep)
    assert "get_global_github_bot_username" in src
    assert "get_global_bot_usernames" in src

    from src.domains.mgmt.routes import repos as rp
    rsrc = inspect.getsource(rp)
    assert "_remove_old_bot_collaborator" in rsrc
    assert "remove_collaborator" in rsrc
    assert "SELECT bot_username FROM managed_repos" in rsrc

    from src.domains.mgmt.user import db as _udb
    assert "get_global_github_bot_username()" in inspect.getsource(_udb)


@pytest.mark.xfail(strict=True, reason=(
    "已知缺口（2026-11-16 实测）：D21/D22 的卡片退役与 S25 菜单改名没有随 Vue 迁移"
    "带过来——AdminView.vue 仍有 bot_usernames 输入与 token_health 汇总卡，"
    "语言包 credentials 仍叫「平台凭据」。页面收敛后本用例会自然 XPASS。"
))
def test_bot_cards_moved_to_platform_page():
    view = ADMIN_VIEW.read_text(encoding="utf-8")
    assert "bot_usernames" not in view
    assert "saveBotFallback" not in view
    assert "token_health" not in view
    zh = ADMIN_LOCALE.read_text(encoding="utf-8")
    assert '"credentials": "运行参数"' in zh
