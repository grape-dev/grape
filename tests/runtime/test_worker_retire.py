import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.domains.runtime.engine import pull_worker, worker_retire




def test_unit_from_cgroup(tmp_path):
    p = tmp_path / "cgroup"
    p.write_text("0::/system.slice/grape-pull-worker-35372428.service\n", encoding="utf-8")
    assert worker_retire._unit_from_cgroup(str(p)) == \
        "grape-pull-worker-35372428.service"


def test_unit_from_cgroup_missing(tmp_path):
    assert worker_retire._unit_from_cgroup(str(tmp_path / "nope")) == ""


def test_unit_falls_back_to_credential_uid(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_retire, "_unit_from_cgroup", lambda path="/proc/self/cgroup": "")
    monkeypatch.delenv("CLOUD_WORKER_CREDENTIAL_UID", raising=False)
    monkeypatch.setenv("PULL_WORKER_CREDENTIAL_UID", "35372428-53c0-452a-bd0a-358f81305a4d")
    assert worker_retire.resolve_unit_name() == "grape-pull-worker-35372428"




def test_retire_disables_and_stops_own_unit(monkeypatch):
    calls = []
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 0

    monkeypatch.setattr(worker_retire.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _Proc())
    assert worker_retire.retire_unit("test") is True
    assert calls == [["systemctl", "disable", "--now", "grape-pull-worker-35372428"]]


def test_retire_nonzero_exit_reports_not_retired(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 1

    monkeypatch.setattr(worker_retire.subprocess, "run", lambda cmd, **kw: _Proc())
    assert worker_retire.retire_unit("test") is False


def test_retire_zero_exit_still_succeeds(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 0

    monkeypatch.setattr(worker_retire.subprocess, "run", lambda cmd, **kw: _Proc())
    assert worker_retire.retire_unit("test") is True


def test_retire_without_systemctl_is_reported_not_crashing(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-x")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: None)
    assert worker_retire.retire_unit("test") is False


def test_retire_without_unit_name_is_reported(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name", lambda: "")
    assert worker_retire.retire_unit("test") is False


def test_pull_worker_retire_helper_disables_unit_and_reports_manual(monkeypatch):
    from src.domains.runtime.engine import agent

    calls = []
    monkeypatch.setattr(worker_retire, "resolve_unit_name",
                        lambda: "grape-pull-worker-35372428")
    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: "/usr/bin/systemctl")

    class _Proc:
        returncode = 0

    monkeypatch.setattr(worker_retire.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _Proc())
    assert agent._retire_revoked_credential("401") is True
    assert calls == [["systemctl", "disable", "--now", "grape-pull-worker-35372428"]]

    monkeypatch.setattr(worker_retire.shutil, "which", lambda _n: None)
    assert agent._retire_revoked_credential("401") is False




def test_both_suicide_paths_call_retire():
    src = open(pull_worker.__file__, encoding="utf-8").read()
    assert "worker_retire import retire_unit" in src, "retire_unit not wired in"
    assert src.count("retire_unit(") == 1, "shared retire helper must call retire_unit once"
    assert "retire_unit(reason)" in src
    assert src.count("_retire_and_stop(") >= 4, (
        "expected heartbeat and claim revoked paths to go through _retire_and_stop "
        f"got {src.count('_retire_and_stop(')}")


def test_claim_loop_retires_on_revoked_streak(monkeypatch):
    retired = []

    class _Revoked(Exception):
        pass

    _Revoked.__name__ = "CredentialRevokedError"

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def install_pending(self, resources=None):
            raise _Revoked("401")

    async def _run():
        task = asyncio.ensure_future(pull_worker._claim_loop(_C()))
        return await asyncio.wait_for(task, timeout=10)

    monkeypatch.setattr(pull_worker, "retire_unit", lambda reason: retired.append(reason) or True)
    monkeypatch.setattr(pull_worker, "POLL_INTERVAL", 0.01, raising=False)
    rc = asyncio.run(_run())
    assert rc == 1
    assert retired and "revoked" in retired[0]

def test_claim_loop_resets_revoked_streak_after_success(monkeypatch):
    retired = []
    calls = {"n": 0}

    class _Revoked(Exception):
        pass

    _Revoked.__name__ = "CredentialRevokedError"

    class _C:
        base = "https://ctrl.test"
        token = "rta_machine_x"

        async def install_pending(self, resources=None):
            calls["n"] += 1
            n = calls["n"]
            if n == 5:
                return {"task": None}
            if n <= 4 or 6 <= n <= 9:
                raise _Revoked("401")
            raise RuntimeError("transient")

    async def _run():
        task = asyncio.ensure_future(pull_worker._claim_loop(_C()))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(task, timeout=1.0)
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(pull_worker, "retire_unit",
                        lambda reason: retired.append(reason) or True)
    monkeypatch.setattr(pull_worker, "POLL_INTERVAL", 0.01, raising=False)
    asyncio.run(_run())
    assert calls["n"] >= 9, "loop should keep polling past the non-consecutive revokes"
    assert retired == [], (
        "revoked_streak not reset after a successful round: 4+1+4 non-consecutive "
        "revokes wrongly retired the worker")




def test_unit_prefix_follows_cloud_env(monkeypatch):
    monkeypatch.setattr(worker_retire, "_unit_from_cgroup",
                        lambda path="/proc/self/cgroup": "")
    monkeypatch.delenv("PULL_WORKER_CREDENTIAL_UID", raising=False)
    monkeypatch.setenv("CLOUD_WORKER_CREDENTIAL_UID", "3562a8c1-4bd5-4f60-9b4f-1cd1e2f3a4b5")
    assert worker_retire.resolve_unit_name() == "sandbox-worker-3562a8c1"


def test_cloud_worker_suicide_paths_retire():
    from src.domains.runtime.engine import cloud_worker
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_retire_revoked_credential(" in src, "cloud worker does not import the retire path"
    assert src.count("credential revoked") >= 2
    helper_start = src.find("def _retire_and_exit(")
    assert helper_start > 0
    helper = src[helper_start:helper_start + 800]
    assert "_note_credential_invalid(" in helper, (
        "whoami/refresh retirement helper must persist the terminal state before exit")
    assert "_retire_revoked_credential(" in helper, (
        "whoami/refresh retirement helper must disable+stop the worker unit")
    for marker in ("whoami 401/403 x5", "refresh 401 x5"):
        i = src.find(marker)
        assert i > 0, f"suicide marker {marker!r} disappeared"
        call_window = src[max(0, i - 300):i + 120]
        assert "_retire_and_exit(" in call_window, (
            f"{marker}: exits without going through the retire helper")


def test_cloud_run_loop_retires_when_revocation_escapes(monkeypatch, tmp_path):
    from src.domains.runtime.engine import agent, cloud_worker
    from src.domains.runtime.engine.client import CredentialRevokedError

    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path / "grape-home"))

    retired = []

    async def _escaped(*_a, **_kw):
        raise CredentialRevokedError("/runtimes/x/tasks/claim")

    monkeypatch.setattr(agent, "_run_loop", _escaped)
    monkeypatch.setattr(worker_retire, "retire_unit",
                        lambda reason: retired.append(reason) or True)

    with pytest.raises(CredentialRevokedError):
        asyncio.run(cloud_worker._cloud_run_loop(
            object(), ["rid-1"],
            {"poll_interval": 1, "heartbeat_interval": 1, "max_concurrent": 1},
            {"rid-1": "s-engine"}, [], "dev-host"))
    assert retired and "revoked" in retired[0]


def test_cloud_worker_startup_revocation_retires():
    from src.domains.runtime.engine import cloud_worker

    src = open(cloud_worker.__file__, encoding="utf-8").read()
    for marker in ("templates = await client.get_templates()",
                   "ids, probe_url = await _register_with_credential_retry("):
        i = src.rfind(marker)
        assert i > 0, f"startup call {marker!r} disappeared"
        window = src[i:i + 800]
        assert "except CredentialRevokedError" in window, (
            f"{marker}: a revoked credential is swallowed as a generic failure, "
            "so the unit is never retired")
        assert "_retire_revoked_credential(" in window, (
            f"{marker}: branch does not retire before exiting")
