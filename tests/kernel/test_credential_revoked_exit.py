import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime.engine.client import CredentialRevokedError, RuntimeClient


class TestCredentialRevokedError(unittest.TestCase):

    def test_exception_class_exists(self):
        self.assertTrue(issubclass(CredentialRevokedError, Exception))

    def test_request_401_raises_credential_revoked(self):
        client = RuntimeClient("http://srv", "rta_dead")

        resp = MagicMock()
        resp.status = 401
        resp.text = AsyncMock(return_value='{"detail":"invalid runtime credential"}')

        session = MagicMock()
        session.closed = False
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        session.request = MagicMock(return_value=ctx)
        client._session = session

        with self.assertRaises(CredentialRevokedError):
            asyncio.run(client._request("POST", "/api/runtime/heartbeat", {}))

    def test_request_401_no_retry(self):
        client = RuntimeClient("http://srv", "rta_dead")
        call_count = {"n": 0}

        resp = MagicMock()
        resp.status = 401
        resp.text = AsyncMock(return_value="unauthorized")

        def make_ctx():
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=resp)
            ctx.__aexit__ = AsyncMock(return_value=False)
            return ctx

        session = MagicMock()
        session.closed = False

        def counted_request(*a, **kw):
            call_count["n"] += 1
            return make_ctx()

        session.request = counted_request
        client._session = session

        with self.assertRaises(CredentialRevokedError):
            asyncio.run(client._request("POST", "/api/runtime/heartbeat", {}, retries=4))
        self.assertEqual(call_count["n"], 1)

    def test_report_messages_401_raises(self):
        client = RuntimeClient("http://srv", "rta_dead")

        with patch.object(client, "_request", side_effect=CredentialRevokedError("/messages")):
            with self.assertRaises(CredentialRevokedError):
                asyncio.run(client.report_messages("t_1", [{"role": "user", "content": "x"}]))

    def test_report_messages_410_returns_none(self):
        client = RuntimeClient("http://srv", "rta_ok")
        with patch.object(client, "_request", side_effect=RuntimeGoneStub()):
            result = asyncio.run(client.report_messages("t_1", [{"role": "user", "content": "x"}]))
            self.assertEqual(result, {})


class RuntimeGoneStub(Exception):
    pass


class TestWorkerExitOnRevoke(unittest.TestCase):

    def test_credential_revoked_event_exists(self):
        from src.domains.runtime.engine import agent as ra
        self.assertIsInstance(ra._credential_revoked, asyncio.Event)
        ra._credential_revoked.set()
        self.assertTrue(ra._credential_revoked.is_set())
        ra._credential_revoked.clear()

    def test_reregister_revoked_raises(self):
        from src.domains.runtime.engine import agent as ra
        client = MagicMock()
        client.reset_session = AsyncMock()
        client.register = AsyncMock(side_effect=CredentialRevokedError("/register"))
        installed = [{"name": "hermes", "installed": True}]
        with self.assertRaises(CredentialRevokedError):
            asyncio.run(ra._reregister(client, installed, "dev"))

    def test_reregister_network_error_returns_none(self):
        from src.domains.runtime.engine import agent as ra
        client = MagicMock()
        client.reset_session = AsyncMock()
        client.register = AsyncMock(side_effect=OSError("network down"))
        installed = [{"name": "hermes", "installed": True}]
        result = asyncio.run(ra._reregister(client, installed, "dev"))
        self.assertIsNone(result)

    def test_daemon_sh_exit_42_stops(self):
        sh = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                          "scripts", "start-worker.sh")
        with open(sh, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('-eq 42', content, "start-worker.sh must handle exit code 42 (credential revoked)")
        self.assertIn('credential revoked', content)

    def test_daemon_ps1_exit_42_stops(self):
        ps1 = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                           "scripts", "start-worker.ps1")
        with open(ps1, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('-eq 42', content, "start-worker.ps1 must handle exit code 42 (credential revoked)")
        self.assertIn('credential revoked', content)

    def test_agent_main_handles_credential_revoked(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                               "src", "domains", "runtime", "engine", "agent.py"), encoding="utf-8") as f:
            content = f.read()
        self.assertIn("except CredentialRevokedError", content)
        self.assertIn("SystemExit(42)", content)


if __name__ == "__main__":
    unittest.main()
