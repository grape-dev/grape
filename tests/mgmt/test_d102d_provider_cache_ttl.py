import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import inspect
import time
from unittest.mock import patch


def test_d102d_get_provider_unconditional_load():
    import src.domains.mgmt.auth.providers as prov
    src = inspect.getsource(prov)
    for fn in ("get_provider", "list_providers"):
        fsrc = inspect.getsource(getattr(prov, fn))
        assert "if not _loaded" not in fsrc, \
            f"{fn} 仍保留 if not _loaded 旧形态（P1-5 回潮）"
        assert "_load_providers()" in fsrc, f"{fn} 未调 _load_providers"


def test_d102d_ttl_expiry_triggers_reload():
    import src.domains.mgmt.auth.providers as prov
    from src.kernel.session_manager import db, db_lock
    key = "d102d_probe"
    try:
        with patch.object(prov, "_CACHE_TTL", 0.05):
            prov.invalidate_provider_cache()
            with db_lock:
                db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                           ("oauth_providers_config",
                            '__import__'.replace('__import__', '') or ""))
                db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                           ("oauth_providers_config",
                            '{"d102d_probe": {"name": "OldName", "user_url": "https://old.example/u", "id_field": "id", "login_field": "login", "name_field": "name"}}'))
                db.commit()
            old_cfg = prov.get_provider(key)
            assert old_cfg and old_cfg["name"] == "OldName"

            time.sleep(0.06)
            with db_lock:
                db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                           ("oauth_providers_config",
                            '{"d102d_probe": {"name": "NewName", "user_url": "https://new.example/u", "id_field": "id", "login_field": "login", "name_field": "name"}}'))
                db.commit()
            new_cfg = prov.get_provider(key)
            assert new_cfg and new_cfg["name"] == "NewName", \
                "TTL 过期后 get_provider 未重载（P1-5 缺陷回潮）"
    finally:
        with db_lock:
            db.execute("DELETE FROM meta WHERE key='oauth_providers_config'")
            db.commit()
        prov.invalidate_provider_cache()


def test_d102d_invalidate_still_works():
    import src.domains.mgmt.auth.providers as prov
    prov.invalidate_provider_cache()
    cfg = prov.get_provider("gitcode")
    assert isinstance(cfg, dict), "invalidate 后 get_provider 应正常返回（内置默认或 DB 配置）"
