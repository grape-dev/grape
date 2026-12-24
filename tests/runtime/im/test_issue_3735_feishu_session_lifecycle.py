import asyncio
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from src.domains.runtime.im import engine_wiring, feishu_async
from src.domains.runtime.im.adapters.feishu import channel as feishu_channel
from src.domains.runtime.im.adapters.feishu.outbound import FeishuSender
from src.domains.runtime.im.channel.channel import ChannelConfig
from src.domains.runtime.im.channel.types import Scope, Type
from src.domains.runtime.im.engine_wiring import ImEngine
from src.domains.runtime.im.feishu_async import FeishuAsync


def _engine(tmp_path) -> ImEngine:
    return ImEngine(str(tmp_path / "im.db"), instance_id="inst-3735")


class FakeApi:

    def __init__(self, *, raise_on_close: bool = False) -> None:
        self.closed = False
        self.close_calls = 0
        self._raise = raise_on_close

    async def close(self) -> None:
        self.close_calls += 1
        if self._raise:
            raise RuntimeError("close boom")
        self.closed = True


async def _settle_api_close() -> None:
    await asyncio.gather(*list(engine_wiring._api_close_tasks), return_exceptions=True)



async def test_engine_stop_closes_cached_feishu_sessions(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    api = FeishuAsync()
    session = await api._get_session()
    engine._ctx_cache["cli_a"] = (SimpleNamespace(app_id="cli_a"), api)

    shared = FeishuAsync()
    shared_session = await shared._get_session()
    monkeypatch.setitem(engine_wiring._feishu_api_cache, "cli_b", shared)

    await engine.stop()

    assert session.closed is True
    assert shared_session.closed is True
    assert engine._ctx_cache == {}
    assert "cli_b" not in engine_wiring._feishu_api_cache


async def test_engine_stop_is_idempotent_for_api_close(tmp_path):
    engine = _engine(tmp_path)
    api = FakeApi()
    engine._ctx_cache["cli_a"] = (SimpleNamespace(app_id="cli_a"), api)

    await engine.stop()
    await engine.stop()

    assert api.closed is True
    assert api.close_calls == 1


async def test_feishu_api_rebuilds_after_engine_stop(tmp_path, monkeypatch):
    engine = _engine(tmp_path)
    shared = FeishuAsync()
    session = await shared._get_session()
    monkeypatch.setitem(engine_wiring._feishu_api_cache, "cli_rebuild", shared)

    await engine.stop()
    assert session.closed is True

    fresh = engine_wiring.feishu_api("cli_rebuild")
    assert fresh is not shared
    assert engine_wiring._feishu_api_cache["cli_rebuild"] is fresh
    engine_wiring._feishu_api_cache.pop("cli_rebuild", None)


async def test_engine_stop_survives_api_close_failure(tmp_path, caplog):
    engine = _engine(tmp_path)
    engine._ctx_cache["cli_boom"] = (
        SimpleNamespace(app_id="cli_boom"), FakeApi(raise_on_close=True))

    with caplog.at_level("WARNING"):
        await engine.stop()

    assert engine._ctx_cache == {}
    assert "cli_boom" in caplog.text



async def test_prune_built_apps_closes_api_of_departed_channel(tmp_path):
    engine = _engine(tmp_path)
    engine.supervisor = cast(Any, SimpleNamespace(_channels={}))
    engine._built_apps["cli_gone"] = "inst-1"
    api = FakeApi()
    engine._ctx_cache["cli_gone"] = (SimpleNamespace(app_id="cli_gone"), api)

    engine._prune_built_apps()
    await _settle_api_close()

    assert "cli_gone" not in engine._built_apps
    assert "cli_gone" not in engine._ctx_cache
    assert api.closed is True


async def test_prune_built_apps_keeps_live_channel_api(tmp_path):
    engine = _engine(tmp_path)
    engine.supervisor = cast(Any, SimpleNamespace(_channels={"inst-1": (object(), object())}))
    engine._built_apps["cli_live"] = "inst-1"
    api = FakeApi()
    engine._ctx_cache["cli_live"] = (SimpleNamespace(app_id="cli_live"), api)

    engine._prune_built_apps()
    await _settle_api_close()

    assert engine._ctx_cache["cli_live"][1] is api
    assert api.close_calls == 0


async def test_drop_cached_ctx_closes_previous_api(tmp_path):
    engine = _engine(tmp_path)
    api = FakeApi()
    engine._ctx_cache["cli_x"] = (SimpleNamespace(app_id="cli_x"), api)

    engine._drop_cached_ctx("cli_x")
    await _settle_api_close()

    assert "cli_x" not in engine._ctx_cache
    assert api.closed is True

    engine._drop_cached_ctx("cli_x")
    assert api.close_calls == 1


async def test_drop_without_running_loop_defers_close_to_stop(tmp_path):
    engine = _engine(tmp_path)
    api = FakeApi()
    engine._ctx_cache["cli_noloop"] = (SimpleNamespace(app_id="cli_noloop"), api)

    await asyncio.to_thread(engine._drop_cached_ctx, "cli_noloop")

    assert "cli_noloop" not in engine._ctx_cache
    assert api.close_calls == 0
    assert any(pair[0] is api for pair in engine_wiring._pending_api_closes)

    await engine.stop()

    assert api.closed is True
    assert api.close_calls == 1
    assert not any(pair[0] is api for pair in engine_wiring._pending_api_closes)



def test_endpoint_close_failure_keeps_result(monkeypatch):

    class BoomApi:
        def __init__(self, *a, **kw):
            pass

        async def get_ws_endpoint(self, ctx):
            return "wss://example.invalid/ws", 0

        async def close(self):
            raise RuntimeError("close boom")

    monkeypatch.setattr(feishu_async, "FeishuAsync", BoomApi)

    assert asyncio.run(
        feishu_channel._default_endpoint_fetcher("cli_x", "secret")
    ) == ("wss://example.invalid/ws", 0)


def test_endpoint_close_failure_keeps_original_error(monkeypatch):

    class BoomApi:
        def __init__(self, *a, **kw):
            pass

        async def get_ws_endpoint(self, ctx):
            raise RuntimeError("endpoint boom")

        async def close(self):
            raise RuntimeError("close boom")

    monkeypatch.setattr(feishu_async, "FeishuAsync", BoomApi)

    with pytest.raises(RuntimeError, match="endpoint boom"):
        asyncio.run(feishu_channel._default_endpoint_fetcher("cli_x", "secret"))



def test_channel_holds_no_feishu_async_instance():
    cfg = ChannelConfig(type=Type.FEISHU, raw={"app_id": "cli_x"},
                        installation_id=UUID(int=1), scope=Scope.USER)
    sender = FeishuSender(lambda *a, **kw: "ok", lambda *a, **kw: "ok")
    channel = feishu_channel.FeishuChannel(cfg, sender)

    assert not any(isinstance(v, FeishuAsync) for v in vars(channel).values())
