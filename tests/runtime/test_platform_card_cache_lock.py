import threading

import pytest

import src.domains.runtime.vcs.platform_card as pc


@pytest.fixture(autouse=True)
def _restore_cache_state():
    snap = dict(pc._CACHE)
    loaded, ts = pc._loaded, pc._cache_ts
    yield
    pc._CACHE.clear()
    pc._CACHE.update(snap)
    pc._loaded = loaded
    pc._cache_ts = ts


def test_build_runs_without_holding_the_cache_lock(monkeypatch):
    seen = {}

    def fake_build():
        got = pc._cache_lock.acquire(blocking=False)
        seen["cache_lock_held_during_build"] = not got
        if got:
            pc._cache_lock.release()
        return {}

    monkeypatch.setattr(pc, "_build_cards", fake_build)
    monkeypatch.setattr(pc, "_loaded", False)
    pc._load_cards()

    assert seen["cache_lock_held_during_build"] is False


def test_cache_still_swapped_and_ttl_honoured(monkeypatch):
    calls = {"n": 0}

    def fake_build():
        calls["n"] += 1
        return {"demo": "card"}

    monkeypatch.setattr(pc, "_build_cards", fake_build)
    monkeypatch.setattr(pc, "_loaded", False)
    pc._CACHE.clear()

    pc._load_cards()
    assert pc._CACHE.get("demo") == "card"
    assert pc._loaded is True

    pc._load_cards()
    assert calls["n"] == 1


def test_build_and_db_lock_holder_do_not_deadlock(monkeypatch):
    from src.kernel.session_manager import db_lock

    monkeypatch.setattr(pc, "_build_cards", lambda: {})
    monkeypatch.setattr(pc, "_loaded", False)
    pc._CACHE.clear()

    def holder():
        with db_lock:
            pc.list_vcs_platforms()

    t1 = threading.Thread(target=holder, daemon=True)
    t2 = threading.Thread(target=pc.list_vcs_platforms, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not t1.is_alive() and not t2.is_alive(), "平台卡加载与 db_lock 持有者并发时死锁"
