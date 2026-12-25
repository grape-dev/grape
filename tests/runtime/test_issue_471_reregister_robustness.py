import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime.engine import agent as ra


def _mk_engine(name, cli="/bin/x"):
    return {"name": name, "display_name": name, "version": "1.0",
            "healthy": True, "cli_path": cli, "installed": True}


class FakeRegClient:

    def __init__(self, ids, names=None):
        self.ids = ids
        self.names = names
        self.recovered = []

    async def reset_session(self):
        pass

    async def register(self, runtimes, device_name="", cli_version="", local_skills=None):
        if self.names is None:
            return self.ids, "probe-url"
        detail = [{"id": i, "name": n} for i, n in zip(self.ids, self.names)]
        self.last_register_detail = detail
        return [d["id"] for d in detail], "probe-url"

    async def recover_orphans(self, runtime_id):
        self.recovered.append(runtime_id)


class TestEngineByRidNamePairing:
    def test_name_pairing_no_misalignment(self):
        c = FakeRegClient([54, 55], names=["opencode", "hermes"])
        installed = [_mk_engine("opencode"), _mk_engine("codearts"), _mk_engine("hermes")]
        with patch.object(ra, "_discover_local_runtimes", return_value=installed):
            result = asyncio.run(ra._reregister(c, [], "dev"))
        assert result is not None
        ids, engine_by_rid, _ = result
        assert ids == [54, 55]
        assert "opencode" in engine_by_rid[54]
        assert "hermes" in engine_by_rid[55]
        assert "codearts" not in engine_by_rid[54]

    def test_name_pairing_same_order_still_works(self):
        c = FakeRegClient([7], names=["hermes"])
        installed = [_mk_engine("hermes")]
        with patch.object(ra, "_discover_local_runtimes", return_value=installed):
            result = asyncio.run(ra._reregister(c, [], "dev"))
        assert result is not None
        _, engine_by_rid, _ = result
        assert "hermes" in engine_by_rid[7]


class TestRescanEmptyKeepsSnapshot:
    def test_rescan_transient_empty_keeps_previous(self):
        c = FakeRegClient([54, 55])
        installed = [_mk_engine("opencode"), _mk_engine("hermes")]
        with patch.object(ra, "_discover_local_runtimes", return_value=[]):
            result = asyncio.run(ra._reregister(c, installed, "dev"))
        assert result is None

    def test_rescan_transient_empty_skips_register_call(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([], ""))
        c.reset_session = AsyncMock()
        installed = [_mk_engine("opencode")]
        with patch.object(ra, "_discover_local_runtimes", return_value=[]):
            result = asyncio.run(ra._reregister(c, installed, "dev"))
        assert result is None
        c.register.assert_not_awaited()

    def test_real_empty_still_registers_empty(self):
        c = MagicMock()
        c.register = AsyncMock(return_value=([], ""))
        c.reset_session = AsyncMock()
        with patch.object(ra, "_discover_local_runtimes", return_value=[]):
            result = asyncio.run(ra._reregister(c, [], "dev"))
        assert result == ([], {}, [])
        c.register.assert_awaited_once()
