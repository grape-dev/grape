import json
import os

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import (PlatformCard, PlatformCardError,
                                   _DEFAULT_CARDS_RAW, builtin_cards_from_dir,
                                   invalidate_platform_card_cache)
import src.domains.runtime.vcs.platform_card as pc


@pytest.fixture(autouse=True)
def _restore_platform_card_cache():
    yield
    pc.invalidate_platform_card_cache()


def test_s83_builtin_files_load_parity():
    cards = builtin_cards_from_dir(pc._CONFIGS_DIR)
    assert {"gitcode", "github", "gitlab", "gitee"} <= set(cards)
    for provider, legacy_raw in _DEFAULT_CARDS_RAW.items():
        m = cards[provider]
        for k, v in legacy_raw.items():
            assert getattr(m, k) == v, f"{provider}.{k}: {getattr(m, k)!r} != {v!r}"
    assert cards["gitee"].issue_write_form == "owner_param"
    assert cards["gitee"].branch_create_form == "form"


def test_s83_precedence_meta_over_file(monkeypatch):
    from src.domains.platform import importer

    monkeypatch.setattr(importer, "is_table_backed", lambda: False, raising=False)
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": {"name": "GiteeX", "dialect": "github",
                                   "host": "gitee.com",
                                   "webhook_path": "/webhook/gitee",
                                   "event_header": "X-Gitee-Event",
                                   "api_base": "https://gitee.com/api/v5",
                                   "api_auth": "query_token",
                                   "webhook_verify": "token_compare",
                                   "clone_auth": "basic_password",
                                   "issue_write_form": "owner_param",
                                   "branch_create_form": "form"}}),))
        db.commit()
    invalidate_platform_card_cache()
    try:
        pc._load_cards()
        assert pc._CACHE["gitee"].name == "GiteeX"
        assert pc._CACHE["gitee"].issue_write_form == "owner_param"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
            db.commit()
        invalidate_platform_card_cache()


def test_s83_unknown_key_rejects_card_loudly(tmp_path):
    bad = dict(json.load(open(os.path.join(pc._CONFIGS_DIR, "gitee.json"))))
    bad["issue_write_form_typo"] = "owner_param"
    (tmp_path / "gitee.json").write_text(json.dumps(bad), encoding="utf-8")
    cards = builtin_cards_from_dir(str(tmp_path))
    assert "gitee" not in cards, "未知键应整卡拒绝"


def test_s83_file_keys_subset_of_dataclass():
    import dataclasses as _dc
    valid = {f.name for f in __import__("dataclasses").fields(PlatformCard)}
    configs_dir = pc._CONFIGS_DIR
    for fn in os.listdir(configs_dir):
        if not fn.endswith(".json"):
            continue
        raw = json.load(open(os.path.join(configs_dir, fn), encoding="utf-8"))
        unknown = {k for k in raw if not str(k).startswith("_")} - valid
        assert not unknown, f"{fn} 未知键: {unknown}"


def test_s83_fallback_when_dir_missing(tmp_path, monkeypatch):
    from src.domains.platform import importer

    monkeypatch.setattr(importer, "is_table_backed", lambda: False, raising=False)
    monkeypatch.setattr(pc, "_CONFIGS_DIR", str(tmp_path / "nonexistent"))
    pc._load_cards()
    assert {"gitcode", "github", "gitlab"} <= set(pc._CACHE)
