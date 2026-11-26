"""Issue #4351：路径 A 全局 bot token「来源显式化」用例。

背景（生产 2026-11-25）：`grape-dsh`（gitlab / gitee）路径 A 仓库拿不到全局 bot
凭据，`GlobalBotToken._fetch` 拿到空串就静默返回，运维只能看到同一句 WARNING，
无法区分「没配」「配错」「被删」。本用例锁定新增的 `global_bot_token_source`：

- 判定序与 `get_global_bot_token_for` **同序同判据**（平台行 → meta → 种子文件 → none）；
- `none` 只能是「三处皆空」：平台行有密文却解不开 = `platform_row_undecryptable`
  （复审 Required，见下 `test_source_platform_row_undecryptable_*`）；
- provider 泛型：gitlab / gitee 与存量平台走同一套键派生（不按平台名硬编码）；
- 域外只经 `src.domains.mgmt.public` 消费（不直连 mgmt.user.db）。
"""
from __future__ import annotations

from src.domains.mgmt import public as mgmt_public
from src.domains.mgmt.user import db as user_db


def _wire(monkeypatch, *, platform="", meta="", seed="", migrated="1",
          undecryptable=False):
    """打桩三处来源 + 迁移标记 + 密文损坏判据（不动真库）。"""
    monkeypatch.setattr(user_db, "_platform_bot_token", lambda provider: platform)

    def _meta(key):
        if key == "global_bot_token_migrated":
            return migrated
        if key.startswith("global_bot_") and key.endswith("_token"):
            return meta
        return ""

    monkeypatch.setattr(user_db, "get_meta_value", _meta)
    monkeypatch.setattr(user_db, "_bot_seed_value",
                        lambda provider, kind: seed if kind == "token" else "")
    if undecryptable is not None:  # None = 用真实判据（接线守卫用例）
        monkeypatch.setattr(user_db, "global_bot_token_decrypt_failed",
                            lambda provider: undecryptable)


def test_source_platform_row_wins_for_new_providers(monkeypatch):
    """D110 真源（平台行 bot_token_enc）命中 → platform_row（gitee / gitlab 同口径）。"""
    _wire(monkeypatch, platform="enc-token", meta="meta-token", seed="seed-token")
    assert user_db.global_bot_token_source("gitee") == "platform_row"
    assert user_db.global_bot_token_source("gitlab") == "platform_row"


def test_source_meta_is_provider_derived(monkeypatch):
    """平台行空 → meta `global_bot_<provider>_token`（新平台不落 gitcode/github 字面量）。"""
    _wire(monkeypatch, meta="meta-token")
    assert user_db.global_bot_token_source("gitlab") == "meta"
    assert user_db.global_bot_token_source("gitee") == "meta"
    assert user_db.global_bot_token_source("gitcode") == "meta"


def test_source_file_only_before_migration(monkeypatch):
    """种子文件 fallback 仅在迁移未完成窗口内算来源（同 _cached_get_meta 判据）。"""
    _wire(monkeypatch, seed="seed-token", migrated="0")
    assert user_db.global_bot_token_source("gitee") == "file"
    # 迁移完成后文件不再是权威：meta 空即「未配置」，不能被旧文件顶回来
    _wire(monkeypatch, seed="seed-token", migrated="1")
    assert user_db.global_bot_token_source("gitee") == "none"


def test_source_none_when_every_chain_empty(monkeypatch):
    """三处皆空（且无密文损坏）→ none（路径 A 必然无可用凭据，可归因结论而非猜测量）。"""
    _wire(monkeypatch)
    assert user_db.global_bot_token_source("gitlab") == "none"


def test_source_platform_row_undecryptable_is_not_none(monkeypatch):
    """复审 Required：平台行有密文但解密失败 → 独立来源，不得折叠成 none。

    `none` 的唯一语义是「三处皆空」；把「密钥轮换/密文损坏」报成 none 会让运维
    按「没配」去配置（重复写同一份坏密文），查不到真正原因。判据复用既有
    `global_bot_token_decrypt_failed`（db.py，Issue #3427 起就有）。
    """
    _wire(monkeypatch, platform="", undecryptable=True)
    assert user_db.global_bot_token_source("gitlab") == "platform_row_undecryptable"
    assert user_db.global_bot_token_source("gitee") == "platform_row_undecryptable"
    # 契约面：新来源必须在声明集合里（消费方按集合渲染，不得出现游离值）
    assert "platform_row_undecryptable" in user_db.GLOBAL_BOT_TOKEN_SOURCES


def test_source_undecryptable_row_still_yields_to_meta(monkeypatch):
    """平台行密文坏了但 meta 有值 → 实际生效的是 meta，来源如实指向 meta（不误报损坏）。"""
    _wire(monkeypatch, platform="", meta="meta-token", undecryptable=True)
    assert user_db.global_bot_token_source("gitee") == "meta"


def test_source_matches_token_resolution(monkeypatch):
    """来源结论与实际解析一致：来源≠none ⇔ token 非空。"""
    _wire(monkeypatch, meta="meta-token")
    monkeypatch.setattr(user_db, "_cached_get_meta", lambda key, file_fallback_fn=None: "meta-token")
    assert user_db.global_bot_token_source("gitee") == "meta"
    assert user_db.get_global_bot_token_for("gitee") == "meta-token"

    _wire(monkeypatch)
    monkeypatch.setattr(user_db, "_cached_get_meta", lambda key, file_fallback_fn=None: "")
    assert user_db.global_bot_token_source("gitee") == "none"
    assert user_db.get_global_bot_token_for("gitee") == ""


def test_public_entry_delegates(monkeypatch):
    """域外唯一入口：`mgmt.public.global_bot_token_source` 与 db 层同结论。"""
    _wire(monkeypatch, platform="enc-token")
    assert mgmt_public.global_bot_token_source("gitlab") == "platform_row"
    _wire(monkeypatch)
    assert mgmt_public.global_bot_token_source("gitlab") == "none"

def test_source_uses_the_real_decrypt_failure_predicate(monkeypatch):
    """接线守卫：`platform_row_undecryptable` 走**真实** `global_bot_token_decrypt_failed`。

    上一条用例打桩了判据本身；本条只桩平台行，让真实解密路径生效：
    `credential_crypto.decrypt` 对 `{kid}:{nonce}:{ct}` 形式的密文在 kid 不存在/解密
    失败时抛异常（D46 P1-10），判据据此报「有密文但解不开」。若把判据换成「有
    token_enc 即报损坏」或将本档漏接，这条会红。

    注意口径边界：**无冒号**的值按迁移期兼容当明文返回（`decrypt` 文档语义），因此
    「无冒号的乱码」不算解密失败——那属于「平台行给了个不可用明文」，来源仍报
    platform_row。本用例同时锁住这条边界，防止把兼容明文误标成密文损坏。
    """
    _wire(monkeypatch, platform="", undecryptable=None)  # 判据走真实实现
    monkeypatch.setattr(user_db, "_platform_bot_row",
                        lambda provider: {"token_enc": "rotated-out:AAAA:BBBB",
                                          "username": "bot"})

    assert user_db.global_bot_token_source("gitee") == "platform_row_undecryptable"


def test_source_plaintext_platform_row_is_not_reported_as_undecryptable(monkeypatch):
    """兼容明文（无冒号）不算密文损坏：真实解析会把它当 token，来源仍是 platform_row。"""
    _wire(monkeypatch, platform="legacy-plaintext-token", undecryptable=None)
    monkeypatch.setattr(user_db, "_platform_bot_row",
                        lambda provider: {"token_enc": "legacy-plaintext-token",
                                          "username": "bot"})

    assert user_db.global_bot_token_source("gitee") == "platform_row"
