import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.agent import _backend_for_engine
from src.domains.runtime.im.adapters.feishu.outbound import FeishuSender
from src.domains.runtime.im.channel.message import OutboundMessage


def _out(text="待审核：请确认验收点", metadata=None):
    return OutboundMessage(chat_id="oc_test", text=text, metadata=metadata or {})


@pytest.mark.asyncio
async def test_empty_result_means_not_sent():
    async def _fail(*a, **k):
        return ""

    sender = FeishuSender(_fail, _fail)
    res = await sender.send(_out(metadata={"kind": "text"}))
    assert res.ok is False
    assert res.error


@pytest.mark.asyncio
async def test_nonempty_result_means_sent():
    async def _ok(*a, **k):
        return "om_x_sent"

    sender = FeishuSender(_ok, _ok)
    res = await sender.send(_out())
    assert res.ok is True
    assert res.message_id == "om_x_sent"


@pytest.mark.asyncio
async def test_exception_still_not_ok():
    async def _boom(*a, **k):
        raise RuntimeError("network down")

    sender = FeishuSender(_boom, _boom)
    res = await sender.send(_out())
    assert res.ok is False
    assert "network down" in (res.error or "")
