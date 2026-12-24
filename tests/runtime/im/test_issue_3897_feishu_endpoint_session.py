import asyncio

import pytest

from src.domains.runtime.im.adapters.feishu import channel as feishu_channel
from src.domains.runtime.im import feishu_async


class FakeApi:
    instances = []
    raise_on_fetch = False

    def __init__(self, *a, **kw):
        self.closed = False
        FakeApi.instances.append(self)

    async def get_ws_endpoint(self, ctx):
        if FakeApi.raise_on_fetch:
            raise RuntimeError("endpoint boom")
        return "wss://example.invalid/ws", 0

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _patch_api(monkeypatch):
    FakeApi.instances = []
    FakeApi.raise_on_fetch = False
    monkeypatch.setattr(feishu_async, "FeishuAsync", FakeApi)
    yield


def test_endpoint_fetcher_closes_session_on_success():
    url, code = asyncio.run(feishu_channel._default_endpoint_fetcher("cli_x", "secret"))
    assert (url, code) == ("wss://example.invalid/ws", 0)
    assert FakeApi.instances and FakeApi.instances[0].closed


def test_endpoint_fetcher_closes_session_on_error():
    FakeApi.raise_on_fetch = True
    with pytest.raises(RuntimeError):
        asyncio.run(feishu_channel._default_endpoint_fetcher("cli_x", "secret"))
    assert FakeApi.instances and FakeApi.instances[0].closed
