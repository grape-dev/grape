import asyncio
import importlib

import pytest


def _load_middleware(monkeypatch, ttl="60"):
    monkeypatch.setenv("GRAPE_META_URL_CACHE_TTL_S", ttl)
    import src.api.middleware as mw

    mw = importlib.reload(mw)
    mw._reset_meta_url_cache()
    return mw


def test_cached_meta_urls_hit_db_once_within_ttl(monkeypatch):
    mw = _load_middleware(monkeypatch)
    calls = []

    def _fake_read():
        calls.append(1)
        return ("https://grape.example/webhook/gitcode", "https://grape.example")

    monkeypatch.setattr(mw, "_read_meta_urls_sync", _fake_read)

    async def _run():
        a = await mw._meta_urls_cached()
        b = await mw._meta_urls_cached()
        c = await mw._meta_urls_cached()
        return a, b, c

    a, b, c = asyncio.run(_run())
    assert a == b == c == ("https://grape.example/webhook/gitcode", "https://grape.example")
    assert len(calls) == 1, f"TTL 内应只查一次库，实际 {len(calls)} 次"


def test_cache_expires_after_ttl(monkeypatch):
    mw = _load_middleware(monkeypatch, ttl="0.01")
    calls = []

    def _fake_read():
        calls.append(1)
        return ("", "")

    monkeypatch.setattr(mw, "_read_meta_urls_sync", _fake_read)

    async def _run():
        await mw._meta_urls_cached()
        await asyncio.sleep(0.05)
        await mw._meta_urls_cached()

    asyncio.run(_run())
    assert len(calls) == 2, f"TTL 过期后应重查，实际 {len(calls)} 次"


def test_reset_forces_reread(monkeypatch):
    mw = _load_middleware(monkeypatch)
    calls = []

    def _fake_read():
        calls.append(1)
        return ("x", "y")

    monkeypatch.setattr(mw, "_read_meta_urls_sync", _fake_read)

    async def _run():
        await mw._meta_urls_cached()
        mw._reset_meta_url_cache()
        await mw._meta_urls_cached()

    asyncio.run(_run())
    assert len(calls) == 2


def test_middleware_has_no_sync_meta_lookup_in_hot_path():
    import inspect

    import src.api.middleware as mw

    src = inspect.getsource(mw.install_request_middleware)
    assert "get_meta_value(" not in src, "中间件热路径仍有同步 get_meta_value 调用"
    assert "_meta_urls_cached" in src, "中间件未走缓存读"
    assert "to_thread(validate_token" in src or "asyncio.to_thread(validate_token" in src
