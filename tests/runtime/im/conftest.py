from __future__ import annotations

import pytest

from src.domains.runtime.im.channel.capability import Capability
from src.domains.runtime.im.channel.message import SendResult


class FakeChannel:

    def __init__(self, caps=Capability.TEXT, results=None):
        self.caps = caps
        self.sent = []
        self.calls = 0
        self._results = list(results or [])

    def capabilities(self):
        return self.caps

    async def send(self, out):
        self.calls += 1
        self.sent.append(out)
        if self._results:
            return self._results.pop(0)
        return SendResult(ok=True, message_id=f"m{self.calls}")


class FakeSup:
    def __init__(self, mapping):
        self._channels = {k: (v, None) for k, v in mapping.items()}


class FakeEngine:
    def __init__(self, mapping, instance_id=""):
        self.supervisor = FakeSup(mapping)
        self.instance_id = instance_id


@pytest.fixture()
def fake_channel_factory():
    return FakeChannel
