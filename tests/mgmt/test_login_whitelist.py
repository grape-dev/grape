import pytest, os, sys, json

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")


@pytest.fixture
def whitelist_path(tmp_path, monkeypatch):
    import src.kernel.config as cfg
    p = tmp_path / "login-whitelist.json"
    monkeypatch.setattr(cfg, "LOGIN_WHITELIST_PATH", str(p))
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM login_whitelist WHERE id > 0")
        db.commit()
    import src.kernel.config as _kcfg
    _kcfg._WL_ENABLED_CACHE = None
    _kcfg._WL_CACHE_TS = 0
    return p


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_no_config_allows_all(whitelist_path, monkeypatch):
    import src.kernel.config as cfg
    assert not os.path.exists(whitelist_path)
    assert cfg.is_user_allowed("gitcode", "anyone") is True
    assert cfg.is_user_allowed("gitcode", "Jason7602") is True


def test_empty_whitelist_allows_all(whitelist_path):
    import src.kernel.config as cfg
    _write(whitelist_path, {"whitelist": []})
    assert cfg.is_user_allowed("gitcode", "userA") is True
    assert cfg.is_user_allowed("gitcode", "userB") is True


def test_member_in_whitelist_allowed(whitelist_path):
    import src.kernel.config as cfg
    _write(whitelist_path, {"whitelist": ["userA", "Jason7602"]})
    assert cfg.is_user_allowed("gitcode", "userA") is True
    assert cfg.is_user_allowed("gitcode", "Jason7602") is True


def test_non_member_denied(whitelist_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "_is_login_whitelist_enabled", lambda: True)
    from src.kernel.session_manager import db_lock
    mock_db = type('MockDB', (), {'cursor': lambda self: (_ for _ in ()).throw(RuntimeError('DB unavailable'))})()
    monkeypatch.setattr('src.kernel.session_manager.db', mock_db)
    _write(whitelist_path, {"whitelist": ["userA"]})
    cfg._WL_ENABLED_CACHE = True
    cfg._WL_CACHE_TS = float('inf')
    assert cfg.is_user_allowed("gitcode", "userB") is False


def test_file_fallback_fail_closed_when_enabled(whitelist_path, monkeypatch):
    import src.kernel.config as cfg
    from src.kernel.session_manager import db_lock
    mock_db = type('MockDB', (), {'cursor': lambda self: (_ for _ in ()).throw(RuntimeError('DB unavailable'))})()
    monkeypatch.setattr('src.kernel.session_manager.db', mock_db)
    monkeypatch.setattr(cfg, "_is_login_whitelist_enabled", lambda: True)
    cfg._WL_ENABLED_CACHE = True
    cfg._WL_CACHE_TS = float('inf')
    assert not os.path.exists(whitelist_path)
    assert cfg.is_user_allowed("gitcode", "userA") is False
    _write(whitelist_path, {"whitelist": []})
    assert cfg.is_user_allowed("gitcode", "userA") is False
    whitelist_path.write_text("{not-valid-json", encoding="utf-8")
    assert cfg.is_user_allowed("gitcode", "userA") is False
    _write(whitelist_path, {"whitelist": ["userA"]})
    assert cfg.is_user_allowed("gitcode", "userA") is True
    assert cfg.is_user_allowed("gitcode", "userB") is False


def test_broken_config_allows_all(whitelist_path):
    import src.kernel.config as cfg
    whitelist_path.write_text("{not-valid-json", encoding="utf-8")
    assert cfg.is_user_allowed("gitcode", "userA") is True


def test_empty_login_denied(whitelist_path):
    import src.kernel.config as cfg
    _write(whitelist_path, {"whitelist": ["userA"]})
    assert cfg.is_user_allowed("gitcode", "") is False
    assert cfg.is_user_allowed("gitcode", None) is False


def test_non_dict_config_allows_all(whitelist_path):
    import src.kernel.config as cfg
    whitelist_path.write_text('["userA"]', encoding="utf-8")
    assert cfg.is_user_allowed("gitcode", "userB") is True
