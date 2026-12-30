import asyncio
import hashlib
import json
import logging
import os
import sys
import time

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import cloud_worker as cw_mod
from src.domains.runtime.engine.client import (
    CredentialRevokedError,
    is_credential_rejection_text,
)

TOKEN = "rta_test8051_secret_token"
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
GATEWAY_HTML = "<html><body><h1>403 Forbidden</h1>gateway</body></html>"
GATEWAY_JSON = '{"code":403,"message":"request blocked by waf"}'
PLATFORM_403 = (
    '{"detail":{"code":401,"error_code":"RUNTIME_CREDENTIAL_INVALID",'
    '"message":"runtime credential revoked or not found"}}'
)


@pytest.fixture(autouse=True)
def _knobs(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path / "grape-home"))
    # B2 pending values: retry/poll limits default to disabled (fail-closed);
    # tests exercising configured retry/poll behaviour set the env explicitly.
    monkeypatch.setenv("RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS", "5")
    agent_mod._credential_revoked.clear()
    yield
    agent_mod._credential_revoked.clear()


def _state_file():
    return agent_mod._credential_state_path()


def _mk_engine(name):
    return {"name": name, "installed": True, "version": "1.0", "cli_path": "/bin/x"}


class FakeClient:

    def __init__(self, token=TOKEN, last_http_error=None):
        self.token = token
        self.last_http_error = last_http_error


async def _cycle(client, reregister_fn, *, now=1000.0, force=True, installed=None):
    return await agent_mod._reregister_cycle(
        client, installed or [_mk_engine("opencode")], "dev-8051",
        now=now, last_reregister=now - 1000.0, last_fast_scan=now - 1000.0,
        force=force, reregister_fn=reregister_fn, probe_fn=lambda *_: None)


def _set_gateway(client, text=GATEWAY_HTML):
    client.last_http_error = {"status": 403, "text": text}


async def _fail_register(client, installed, device_name, cli_version=""):
    _set_gateway(client)
    return None


class TestClassification:

    @pytest.mark.parametrize("text", [
        GATEWAY_HTML, GATEWAY_JSON, "", "403 Forbidden",
        '{"detail":"invalid runtime credential"}',
        '{"detail":{"code":401,"message":"runtime credential revoked or not found"}}',
        '{"detail":{"code":403,"message":"runtime credential rejected"}}',
        '{"detail":{"code":403,"error_code":"GATEWAY_CREDENTIAL_INVALID",'
        '"message":"blocked"}}',
    ])
    def test_gateway_403_bodies_are_not_credential_rejections(self, text):
        assert not is_credential_rejection_text(text)

    @pytest.mark.parametrize("text", [
        PLATFORM_403,
        '{"detail":{"code":403,"error_code":"RUNTIME_CREDENTIAL_INVALID",'
        '"message":"runtime credential rejected"}}',
        '{"detail":{"error_code":"CREDENTIAL_REJECTED","message":"bad"}}',
    ])
    def test_platform_credential_403_bodies_are_credential_rejections(self, text):
        assert is_credential_rejection_text(text)


class TestGateway403Retry:

    def test_gateway_403_does_not_write_marker_and_schedules_backoff(self, caplog):
        client = FakeClient()
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            state = asyncio.run(_cycle(client, _fail_register, now=1000.0))
        assert state["ok"] is False
        assert state["did"] is True
        assert state["gateway_403_attempts"] == 1
        assert state["gateway_403_backoff"] == 60.0
        assert state["last_reregister"] == 1000.0 - 300.0 + 60.0
        assert not _state_file().exists(), "gateway 403 must not write terminal marker"
        assert not any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                       for r in caplog.records)
        assert any("gateway HTTP 403" in r.getMessage() for r in caplog.records)

    def test_force_trigger_respects_backoff_due_time(self):
        client = FakeClient()
        asyncio.run(_cycle(client, _fail_register, now=1000.0))
        client.last_http_error = {"status": 403, "text": GATEWAY_HTML}
        state = asyncio.run(_cycle(client, _fail_register, now=1001.0))
        assert state["did"] is False
        assert state["gateway_403_backoff_pending"] is True
        assert client._credential_gateway_403_attempts == 1

    def test_backoff_sequence_and_attempt_cap(self):
        client = FakeClient()
        times = [1000.0]
        delays = []
        for _ in range(6):
            state = asyncio.run(_cycle(client, _fail_register, now=times[-1]))
            delays.append(state["gateway_403_backoff"])
            times.append(times[-1] + state["gateway_403_backoff"])
        assert delays[:5] == [60.0, 300.0, 900.0, 1800.0, 1800.0]
        assert delays[5] == 300.0, "after retry cap, fall back to periodic interval"
        assert not _state_file().exists()

    def test_gateway_403_then_success_resets_attempts(self):
        client = FakeClient()
        asyncio.run(_cycle(client, _fail_register, now=1000.0))
        assert client._credential_gateway_403_attempts == 1

        async def ok(client, installed, device_name, cli_version=""):
            return [7], {7: "opencode"}, installed

        state = asyncio.run(_cycle(client, ok, now=1060.0))
        assert state["ok"] is True
        assert state["runtime_ids"] == [7]
        assert client._credential_gateway_403_attempts == 0
        assert client._credential_gateway_403_next_at is None
        assert not _state_file().exists()

    def test_platform_403_body_marks_terminal_and_raises(self, caplog):
        async def rejected(client, installed, device_name, cli_version=""):
            client.last_http_error = {"status": 403, "text": PLATFORM_403}
            return None

        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            with pytest.raises(CredentialRevokedError):
                asyncio.run(_cycle(FakeClient(), rejected))
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        assert state["reason"] == "403 credential rejected"
        assert state["state_version"] == agent_mod.CREDENTIAL_STATE_VERSION
        assert any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                   for r in caplog.records)


class TestStartupRegisterRetry:

    class _RegisterClient:
        def __init__(self, responses):
            self.token = TOKEN
            self.last_http_error = None
            self.responses = list(responses)
            self.calls = 0

        async def register(self, runtimes, device_name="", cli_version="", local_skills=None):
            self.calls += 1
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            ids, err = item
            self.last_http_error = err
            return ids, ""

    def test_retries_gateway_403_with_schedule_then_succeeds(self):
        sleeps = []

        async def _sleep(delay):
            sleeps.append(delay)

        err = {"status": 403, "text": GATEWAY_HTML}
        client = self._RegisterClient([([], err), ([], err), ([9], None)])
        ids, _probe = asyncio.run(agent_mod._register_with_credential_retry(
            client, [_mk_engine("opencode")], device_name="dev-8051",
            sleep=_sleep))
        assert ids == [9]
        assert sleeps[:2] == [60.0, 300.0]
        assert not _state_file().exists()

    def test_gateway_403_unconfigured_retry_limit_fails_closed(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS", raising=False)
        sleeps = []

        async def _sleep(delay):
            sleeps.append(delay)

        err = {"status": 403, "text": GATEWAY_HTML}
        client = self._RegisterClient([([], err)])
        ids, _probe = asyncio.run(agent_mod._register_with_credential_retry(
            client, [_mk_engine("opencode")], device_name="dev-8051",
            sleep=_sleep))
        assert ids == [] and sleeps == [] and client.calls == 1

    def test_gateway_403_stops_after_limit(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS", "2")
        sleeps = []

        async def _sleep(delay):
            sleeps.append(delay)

        err = {"status": 403, "text": GATEWAY_HTML}
        client = self._RegisterClient([([], err)] * 3)
        ids, _probe = asyncio.run(agent_mod._register_with_credential_retry(
            client, [_mk_engine("opencode")], device_name="dev-8051",
            sleep=_sleep))
        assert ids == []
        assert sleeps == [60.0, 300.0]
        assert client.calls == 3

    def test_401_raises_credential_revoked(self):
        async def _sleep(_delay):
            raise AssertionError("401 must not retry")

        client = self._RegisterClient([( [], {"status": 401, "text": "revoked"})])
        with pytest.raises(CredentialRevokedError):
            asyncio.run(agent_mod._register_with_credential_retry(
                client, [_mk_engine("opencode")], device_name="dev-8051",
                sleep=_sleep))

    def test_platform_403_raises_credential_revoked(self):
        async def _sleep(_delay):
            raise AssertionError("credential rejection must not retry")

        client = self._RegisterClient([( [], {"status": 403, "text": PLATFORM_403})])
        with pytest.raises(CredentialRevokedError):
            asyncio.run(agent_mod._register_with_credential_retry(
                client, [_mk_engine("opencode")], device_name="dev-8051",
                sleep=_sleep))


class TestLegacyMarkerAndReset:

    def test_legacy_marker_is_cleared_and_allows_probe(self, caplog):
        path = _state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "token_hash": TOKEN_HASH,
            "prefix": TOKEN[:10],
            "device_name": "dev-8051",
            "engines": ["opencode"],
            "reason": "403 credential rejected",
            "marked_at": "2026-12-19T13:54:18.201154+00:00Z",
        }), encoding="utf-8")
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            hit = agent_mod._startup_credential_guard(TOKEN)
        assert hit is None
        assert not path.exists(), "legacy marker must be cleared on upgrade"
        assert not any(agent_mod.RUNTIME_CREDENTIAL_INVALID in r.getMessage()
                       and r.levelno >= logging.ERROR for r in caplog.records)

    def test_new_marker_still_blocks_startup(self):
        agent_mod._note_credential_invalid(
            FakeClient(), "dev-8051", [_mk_engine("opencode")],
            reason="401 credential revoked")
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        assert state["state_version"] == agent_mod.CREDENTIAL_STATE_VERSION
        assert agent_mod._startup_credential_guard(TOKEN) is not None

    def test_reset_supersedes_rejection_uses_server_timestamps(self):
        assert agent_mod._credential_reset_supersedes({
            "credential_rejected_at": "2026-12-19T13:54:18+00:00",
            "credential_state_reset_at": "2026-12-25T10:00:00+00:00"})
        assert agent_mod._credential_reset_supersedes({
            "credential_rejected_at": "",
            "credential_state_reset_at": "2026-12-25T10:00:00+00:00"})
        assert not agent_mod._credential_reset_supersedes({
            "credential_rejected_at": "2026-12-25T10:00:00+00:00",
            "credential_state_reset_at": "2026-12-19T13:54:18+00:00"})
        assert agent_mod._credential_reset_supersedes({
            "credential_rejected_at": "2026-12-25T10:00:00.100000+00:00",
            "credential_state_reset_at": "2026-12-25T10:00:00.900000+00:00"})
        assert not agent_mod._credential_reset_supersedes({
            "credential_rejected_at": "2026-12-25T10:00:00.123456+00:00",
            "credential_state_reset_at": "2026-12-25T10:00:00+00:00"})
        assert not agent_mod._credential_reset_supersedes({
            "credential_rejected_at": "2026-12-19T13:54:18+00:00"})
        assert not agent_mod._credential_reset_supersedes({})
        assert not agent_mod._credential_reset_supersedes({
            "credential_state_reset_at": "not-a-time"})

    def test_wait_for_reset_polls_until_admin_reset(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_CREDENTIAL_RESET_POLL_SECONDS", "5")
        sleeps = []

        async def _sleep(delay):
            sleeps.append(delay)

        class ResetClient:
            def __init__(self):
                self.calls = 0

            async def whoami(self):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("temporary whoami failure")
                return {
                    "credential_rejected_at": "2026-12-19T13:54:18+00:00",
                    "credential_state_reset_at": "2026-12-25T10:00:00+00:00",
                }

        marker = {"marked_at": "2026-12-19T13:54:18.201154+00:00Z"}
        client = ResetClient()
        asyncio.run(agent_mod._wait_for_credential_reset(
            client, marker, sleep=_sleep))
        assert client.calls == 2
        assert sleeps == [5.0]

    def test_wait_for_reset_exits_when_whoami_reports_revoked(self):
        class RevokedClient:
            async def whoami(self):
                raise CredentialRevokedError("/api/runtime/whoami")

        async def _sleep(_delay):
            raise AssertionError("revoked credential must stop polling")

        with pytest.raises(CredentialRevokedError):
            asyncio.run(agent_mod._wait_for_credential_reset(
                RevokedClient(), {"marked_at": "2026-12-19T13:54:18+00:00"},
                sleep=_sleep))

    def test_wait_for_reset_unconfigured_poll_fails_closed_after_one_check(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_CREDENTIAL_RESET_POLL_SECONDS", raising=False)

        async def _sleep(_delay):
            raise AssertionError("unconfigured poll interval must not sleep/poll endlessly")

        class BlockedClient:
            def __init__(self):
                self.calls = 0

            async def whoami(self):
                self.calls += 1
                return {"credential_rejected_at": "2026-12-19T13:54:18+00:00",
                        "credential_state_reset_at": ""}

        blocked = BlockedClient()
        with pytest.raises(CredentialRevokedError):
            asyncio.run(agent_mod._wait_for_credential_reset(
                blocked, {"marked_at": "2026-12-19T13:54:18+00:00"}, sleep=_sleep))
        assert blocked.calls == 1

        class ResetClient:
            async def whoami(self):
                return {"credential_rejected_at": "2026-12-19T13:54:18+00:00",
                        "credential_state_reset_at": "2026-12-25T10:00:00+00:00"}

        asyncio.run(agent_mod._wait_for_credential_reset(
            ResetClient(), {"marked_at": "2026-12-19T13:54:18+00:00"}, sleep=_sleep))


class TestCloudWorker403Handling:

    def _reset_refresh_state(self):
        for attr in ("_last_hash", "_last_runtimes"):
            if hasattr(cw_mod._refresh_templates, attr):
                delattr(cw_mod._refresh_templates, attr)

    def test_template_refresh_gateway_403_schedules_backoff(self, caplog):
        self._reset_refresh_state()

        class RefreshClient:
            def __init__(self):
                self.last_http_error = None
                self.token = TOKEN

            async def get_templates(self):
                return [{"provider": "devbox", "platform": "devbox",
                         "provider_id": 0, "scope": "system",
                         "template_id": "tpl-1", "name": "base",
                         "engines": ["hermes"]}]

            async def get_cloud_runtimes(self):
                return []

            async def register(self, runtimes, **kw):
                self.last_http_error = {"status": 403, "text": GATEWAY_HTML}
                return [], ""

        client = RefreshClient()
        with caplog.at_level(logging.WARNING, logger="cloud_worker"):
            rid_map, deleted, runtimes = asyncio.run(
                cw_mod._refresh_templates(client, {"device_name": "dev-8051"}))
        assert rid_map is None and runtimes is None
        assert client._credential_gateway_403_attempts == 1
        assert not _state_file().exists(), "gateway 403 must not write terminal marker"
        assert any("gateway HTTP 403" in r.getMessage() for r in caplog.records)

    def test_template_refresh_platform_403_marks_terminal(self):
        self._reset_refresh_state()

        class RefreshClient:
            def __init__(self):
                self.last_http_error = None
                self.token = TOKEN

            async def get_templates(self):
                return [{"provider": "devbox", "platform": "devbox",
                         "provider_id": 0, "scope": "system",
                         "template_id": "tpl-2", "name": "base",
                         "engines": ["hermes"]}]

            async def get_cloud_runtimes(self):
                return []

            async def register(self, runtimes, **kw):
                self.last_http_error = {"status": 403, "text": PLATFORM_403}
                return [], ""

        with pytest.raises(CredentialRevokedError):
            asyncio.run(cw_mod._refresh_templates(
                RefreshClient(), {"device_name": "dev-8051"}))
        state = json.loads(_state_file().read_text(encoding="utf-8"))
        assert state["reason"] == "403 credential rejected (template refresh)"


class TestEmptyEngine403:

    def test_empty_engine_platform_403_still_raises(self):
        class Client:
            token = TOKEN

            async def register(self, runtimes, **kw):
                self.last_http_error = {"status": 403, "text": PLATFORM_403}
                return [], ""

        client = Client()
        with pytest.raises(CredentialRevokedError):
            asyncio.run(agent_mod._register_with_credential_retry(
                client, [], device_name="dev-8051", sleep=self._no_sleep))

    def test_empty_engine_gateway_403_retries(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_CREDENTIAL_RETRY_MAX_ATTEMPTS", "1")
        sleeps = []

        class Client:
            token = TOKEN

            def __init__(self):
                self.calls = 0

            async def register(self, runtimes, **kw):
                self.calls += 1
                self.last_http_error = {"status": 403, "text": GATEWAY_HTML}
                return [], ""

        async def _sleep(delay):
            sleeps.append(delay)

        client = Client()
        asyncio.run(agent_mod._register_with_credential_retry(
            client, [], device_name="dev-8051", sleep=_sleep))
        assert client.calls == 2
        assert sleeps == [60.0]
        assert not _state_file().exists()

    def test_empty_engine_reregister_gateway_403_is_not_success(self, monkeypatch):
        monkeypatch.setattr(agent_mod, "_discover_local_runtimes", lambda: [])

        class Client:
            token = TOKEN

            def __init__(self):
                self.calls = 0

            async def reset_session(self):
                return None

            async def register(self, runtimes, **kw):
                self.calls += 1
                self.last_http_error = {"status": 403, "text": GATEWAY_HTML}
                return [], ""

        client = Client()
        result = asyncio.run(agent_mod._reregister(client, [], "dev-8051"))
        assert result is None
        assert client.calls == 1

    async def _no_sleep(_delay):
        raise AssertionError("credential rejection must not retry")
