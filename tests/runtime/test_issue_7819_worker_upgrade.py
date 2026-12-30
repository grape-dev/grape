"""Issue #7819: Windows offline grape_cli wheel, online pip timeout, upgrading state."""
import asyncio
import hashlib
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")


def _ps1_content():
    with open(SCRIPT, encoding="utf-8-sig") as fh:
        return fh.read()


def _make_credential():
    token = "rta_" + secrets.token_urlsafe(24)
    name = f"upg7819-{uuid.uuid4().hex[:8]}"
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), name, "global"))
        cid = c.execute("SELECT id FROM runtime_credentials WHERE name=?", (name,)).fetchone()[0]
        db.commit()
    return cid, token, name


def _insert_runtime(cid, name, status="online"):
    from src.kernel.session_manager import db, db_lock
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
            "last_seen_at, scope, owner_id, installed, healthy, probe_status, "
            "worker_version, max_concurrent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"test-{name}", f"test-{name}", cid, status, now, "global", "",
             1, 1, "ok", "test-version", 4))
        rid = c.lastrowid
        db.commit()
    return rid


def _cleanup(cid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _status(rid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
    return row[0] if row else None


class TestPs1OfflineWheelAndTimeout:
    def test_offline_grape_wheel_uses_distribution_name(self):
        content = _ps1_content()
        assert 'Get-ChildItem "$wheelsDir\\grape-*.whl"' not in content
        assert "Select-GrapeWheel" in content
        assert 'Select-GrapeWheel $wheelsDir $pyTag' in content
        assert '"--find-links", $wheelsDir, "grape_cli"' in content
        assert re.search(r'--find-links[^\n]*,\s*"grape"\)', content) is None

    def test_select_grape_wheel_prefers_local_python_tag(self):
        content = _ps1_content()
        fn = content[content.index("function Select-GrapeWheel"):]
        fn = fn[:fn.index("\n}\n") + 3]
        assert "grape*.whl" in fn
        assert "Sort-Object Name" in fn
        assert "$PythonTag" in fn
        assert "py3-none-any" in fn

    def test_online_install_calls_have_timeout(self):
        content = _ps1_content()
        online_lines = [ln for ln in content.splitlines()
                        if "Invoke-PipQuiet" in ln and ('"-i"' in ln or "git+https://" in ln)]
        assert online_lines
        for line in online_lines:
            assert "-TimeoutSec (Get-OnlinePipTimeout)" in line, line
        assert "PipOnlineDeadline" in content
        assert "Get-OnlinePipTimeout" in content

    def test_invoke_pip_quiet_reclaims_process_tree_on_timeout(self):
        content = _ps1_content()
        m = re.search(r"function\s+Invoke-PipQuiet\s*\{.*?\n\}", content, re.DOTALL)
        assert m
        body = m.group(0)
        assert "[int]$TimeoutSec = 0" in body
        # CS3-08: bounded reclaim wait with a measured default.
        m_default = re.search(r"\$DefaultProcReclaimWaitMs\s*=\s*(\d+)", content)
        assert m_default, "missing measured default constant"
        assert m_default.group(1) == "5000"
        assert "$ProcReclaimWaitMs = $DefaultProcReclaimWaitMs" in content
        assert "$env:GRAPE_PROC_RECLAIM_WAIT_MS" in content
        assert "[int]::TryParse($env:GRAPE_PROC_RECLAIM_WAIT_MS" in content
        assert "and $parsedReclaim -gt 0" in content
        assert "WaitForExit($TimeoutSec * 1000)" in body
        assert "Stop-ProcessTree $proc.Id" in body
        assert "$reclaimed = Stop-ProcessTree $proc.Id" in body
        assert "$exitCode = 124" in body
        assert "$proc.WaitForExit($ProcReclaimWaitMs)" in body
        assert "$task.Wait($ProcReclaimWaitMs)" in body
        assert "$proc.WaitForExit()" not in body
        assert "$task.Wait()" not in body
        assert "$proc.Dispose()" in body
        tree = content[content.index("function Stop-ProcessTree"):]
        tree = tree[:tree.index("\n}\n") + 3]
        assert "taskkill.exe" in tree
        assert "/PID $ProcessId /T /F" in tree
        assert "return $false" in tree and "return $true" in tree
        assert "$LASTEXITCODE" in tree
        assert "catch {" in tree and "$_.Exception.Message" in tree

    def test_online_pip_external_budget_is_opt_in_only(self):
        content = _ps1_content()
        assert "$PipOnlineTimeoutSec = 300" not in content
        assert "$PipOnlineTimeoutSec = 0" in content
        assert "if ($PipOnlineTimeoutSec -le 0) { return 0 }" in content
        assert "TryParse($env:GRAPE_PIP_TIMEOUT_SEC" in content
        assert "and $parsedTimeout -gt 0" in content

    def test_selfcheck_resolves_windows_venv_python(self):
        sh = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.sh")
        content = open(sh, encoding="utf-8").read()
        assert "Scripts/python.exe" in content
        assert '[ -x "$VENV/bin/python" ]' in content
        assert '[ -x "$VENV/Scripts/python.exe" ]' in content
        assert '[ -x "$VENV/bin/python" ] || return 0' not in content


class TestUpgradingHeartbeat:
    def test_heartbeat_upgrading_sets_status_and_restores_online(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        cid, token, name = _make_credential()
        try:
            rid = _insert_runtime(cid, name)
            client = TestClient(app)
            headers = {"Authorization": f"Bearer {token}"}
            r = client.post("/api/runtime/heartbeat",
                            headers=headers,
                            json={"runtime_ids": [rid], "upgrading": True})
            assert r.status_code == 200, r.text
            assert _status(rid) == "upgrading"

            from src.domains.runtime.engine.health_scorer import _heartbeat_state
            _fresh = _heartbeat_state(rid)
            assert _fresh["alive"] is True
            assert _fresh["state"] == "upgrading"
            from src.domains.runtime.engine.service import chat_target_claimable_reason
            assert chat_target_claimable_reason(rid) == "upgrading"

            r = client.post("/api/runtime/heartbeat",
                            headers=headers,
                            json={"runtime_ids": [rid], "upgrading": False})
            assert r.status_code == 200, r.text
            assert _status(rid) == "online"
            assert _heartbeat_state(rid)["state"] == "online"
            assert chat_target_claimable_reason(rid) == ""
        finally:
            _cleanup(cid)

    def test_client_heartbeat_payload_carries_upgrading(self):
        from src.domains.runtime.engine.client import RuntimeClient
        c = RuntimeClient("https://srv", "tok", timeout=1)
        c._request = AsyncMock(return_value={"status": "ok"})
        asyncio.run(c.heartbeat([1], upgrading=True))
        payload = c._request.await_args.kwargs.get("payload")
        if payload is None:
            payload = c._request.await_args.args[2]
        assert payload["upgrading"] is True
        asyncio.run(c.heartbeat([1], upgrading=False))
        payload = c._request.await_args.kwargs.get("payload")
        if payload is None:
            payload = c._request.await_args.args[2]
        assert payload["upgrading"] is False

    def test_stale_upgrading_degrades_to_offline_across_surfaces(self):
        from src.kernel.session_manager import db, db_lock
        cid, _token, name = _make_credential()
        try:
            rid = _insert_runtime(cid, name, status="upgrading")
            stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
            with db_lock:
                db.cursor().execute(
                    "UPDATE agent_runtimes SET last_seen_at=? WHERE id=?",
                    (stale, rid))
                db.commit()

            from src.domains.runtime.engine.health import (
                engine_health_ok, heartbeat_failure_reason)
            assert heartbeat_failure_reason("upgrading", stale) == "heartbeat_expired"
            assert heartbeat_failure_reason("online", stale) == "heartbeat_expired"
            assert engine_health_ok(cid, "upgrading", 1, 1, stale) is False

            from src.domains.runtime.engine.health_scorer import _heartbeat_state
            state = _heartbeat_state(rid)
            assert state["alive"] is False
            assert state["state"] == "offline"
            assert state["reason"] == "heartbeat_expired"

            from src.domains.runtime.engine.service import chat_target_claimable_reason
            assert chat_target_claimable_reason(rid) == "heartbeat_expired"
        finally:
            _cleanup(cid)

    def test_fresh_upgrading_not_claimable_across_surfaces(self, monkeypatch):
        from src.kernel.session_manager import db, db_lock
        cid, _token, name = _make_credential()
        try:
            rid = _insert_runtime(cid, name, status="upgrading")
            tag = f"u7819-upgrading-{rid}"
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
                    (rid, "all"))
                db.cursor().execute(
                    "INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
                    (rid, tag))
                db.commit()

            from src.domains.runtime.engine.health import (
                engine_claimable_ok, upgrading_claim_block_reason)
            now = datetime.now(timezone.utc).isoformat()
            assert upgrading_claim_block_reason("upgrading", now) == "upgrading"
            assert engine_claimable_ok(cid, "upgrading", 1, 1, now) is False

            from src.domains.runtime.engine.service import (
                chat_target_claimable_reason, _engine_claimable_now, claim)
            assert chat_target_claimable_reason(rid) == "upgrading"
            assert claim(rid) is None
            from src.domains.runtime.engine.claim_gate import engine_claim_block
            from src.kernel.session_manager import db as _cg_db, db_lock as _cg_lock
            with _cg_lock:
                _block = engine_claim_block(_cg_db.cursor(), rid, check_capacity=False)
            assert _block.allowed is False and _block.reason == "upgrading", _block

            from src.domains.runtime.engine.engine_select import (
                selector_candidate_engines, selector_enqueue_failure_reason)
            matched, dropped = selector_candidate_engines({"tags": [tag]}, "coding")
            assert rid not in [m["runtime_id"] for m in matched]
            assert any(d["runtime_id"] == rid and d["reason"] == "upgrading"
                       for d in dropped)
            assert "redispatch" in selector_enqueue_failure_reason(
                {"tags": [tag]}, "coding")

            from src.domains.runtime.engine import service as svc
            with db_lock:
                _c = db.cursor()
                _facts = svc._engine_facts_uncached(
                    _c, rid, tag, "", 0, require_broadcast=False)
                assert _facts is not None
                assert _facts["health_ok"] is False
                assert _facts["physical"] is False
                assert _facts["usable"] is False
                assert svc._classify_unclaimed_reason(
                    _c, [rid], tag, "", 0,
                    require_broadcast=False) == "physically_unreachable"
            assert svc._check_pool_engines_reachable(
                [rid], tag, require_broadcast=False) is False
            monkeypatch.setattr(svc, "_check_pool_engines_reachable",
                                lambda *a, **k: True)
            monkeypatch.setattr(svc, "_engine_has_free_slot", lambda *a, **k: True)
            monkeypatch.setattr(svc, "_engine_claim_capacity_state",
                                lambda *a, **k: (False, "", ""))
            from src.domains.runtime.engine import health_scorer as hs
            monkeypatch.setattr(hs, "is_healthy", lambda *a, **k: True)
            with db_lock:
                c = db.cursor()
                assert _engine_claimable_now(c, rid, "coding", "", 0) is False

            from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch
            dec = evaluate_engine_dispatch(rid)
            assert dec["eligible"] is False
            assert dec["dispatch_blocked"] is True
            assert dec["dispatch_block_reason"] == "upgrading"

            from src.domains.mgmt.routes.scenes import (
                _engine_health_entry, _scene_engine_status)
            entry = _engine_health_entry(rid, "coding")
            assert entry["dispatch_blocked"] is True
            assert entry["dispatch_block_reason"] == "upgrading"

            status_view = _scene_engine_status(
                f"u7819-{rid}",
                [
                    {"id": "coding", "tag": "coding", "enabled": True,
                     "engine_runtime_ids": [rid]},
                    {"id": "qa", "tag": "qa", "enabled": True,
                     "engine_selector": {"tags": [tag]}},
                ],
                repo_key="gitcode:o/r")
            assert "qa" in status_view["selector_offline_nodes"]
            assert "qa" not in status_view["selector_dead_nodes"]
            assert "coding" in status_view["offline_nodes"]
            assert "coding" not in status_view["low_score_nodes"]
            assert status_view["all_offline"] is True
            _entry = [e for e in status_view["engines"] if e["id"] == rid]
            assert _entry and _entry[0]["dispatch_blocked"] is True
            assert _entry[0]["dispatch_block_reason"] == "upgrading"
            assert _entry[0]["reachability"] == "unreachable"
            assert _entry[0]["health_reason"] == "upgrading"
        finally:
            _cleanup(cid)

    def test_runtime_upgrading_db_error_conservatively_rejects(self):
        import sqlite3
        from src.domains.runtime.engine.service import _runtime_upgrading

        class _BoomCursor:
            def execute(self, *a, **k):
                raise sqlite3.OperationalError("database is locked")

        assert _runtime_upgrading(_BoomCursor(), 1) is True

    def test_old_worker_without_upgrading_field_stays_online(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        cid, token, name = _make_credential()
        try:
            rid = _insert_runtime(cid, name, status="upgrading")
            client = TestClient(app)
            r = client.post("/api/runtime/heartbeat",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"runtime_ids": [rid]})
            assert r.status_code == 200, r.text
            assert _status(rid) == "online"
        finally:
            _cleanup(cid)

    def test_upgrading_heartbeat_skips_directed_wake(self, monkeypatch):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.runtime.engine import local_claimer
        calls = []
        monkeypatch.setattr(local_claimer, "take_directed_wake",
                            lambda rids: calls.append(list(rids)) or [])
        cid, token, name = _make_credential()
        try:
            rid = _insert_runtime(cid, name)
            client = TestClient(app)
            headers = {"Authorization": f"Bearer {token}"}
            r = client.post("/api/runtime/heartbeat", headers=headers,
                            json={"runtime_ids": [rid], "upgrading": True})
            assert r.status_code == 200, r.text
            assert calls == []
            r = client.post("/api/runtime/heartbeat", headers=headers,
                            json={"runtime_ids": [rid], "upgrading": False})
            assert r.status_code == 200, r.text
            assert calls == [[rid]]
        finally:
            _cleanup(cid)

    def test_local_upgrading_runtime_not_claimable(self):
        from src.kernel.session_manager import db, db_lock
        now = datetime.now(timezone.utc).isoformat()
        name = f"upg-local-{uuid.uuid4().hex[:8]}"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
                "last_seen_at, scope, owner_id, installed, healthy, probe_status, "
                "worker_version, max_concurrent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, name, 0, "upgrading", now, "global", "", 1, 1, "ok", "v", 4))
            rid = c.lastrowid
            db.commit()
        try:
            from src.domains.runtime.engine.service import chat_target_claimable_reason
            assert chat_target_claimable_reason(rid) == "upgrading"
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
                db.commit()

    def test_stale_upgrading_reaped_to_offline(self):
        cid, _token, name = _make_credential()
        try:
            rid = _insert_runtime(cid, name, status="upgrading")
            stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                db.cursor().execute(
                    "UPDATE agent_runtimes SET last_seen_at=? WHERE id=?", (stale, rid))
                db.commit()
            from src.domains.runtime.engine.service import reap_stale_runtimes
            reap_stale_runtimes()
            assert _status(rid) == "offline"
        finally:
            _cleanup(cid)

    def test_missing_last_seen_column_compat_blocks_only_upgrading(self):
        import sqlite3
        from src.domains.runtime.engine.service import _runtime_upgrading_block_reason
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE agent_runtimes "
                     "(id INTEGER PRIMARY KEY, status TEXT, credential_id INTEGER)")
        conn.execute("INSERT INTO agent_runtimes VALUES (1, 'online', 9)")
        assert _runtime_upgrading_block_reason(conn.cursor(), 1) == ""
        conn.execute("UPDATE agent_runtimes SET status='upgrading' WHERE id=1")
        assert _runtime_upgrading_block_reason(conn.cursor(), 1) == "upgrading"


class TestAgentUpgradeState:
    def test_default_upgrade_marker_scoped_to_process(self, monkeypatch):
        from src.domains.runtime.agents import termination_attribution as ta
        monkeypatch.delenv("GRAPE_UPGRADE_MARKER", raising=False)
        monkeypatch.setattr(ta.os, "getpid", lambda: 111)
        first = ta.upgrade_marker_path()
        monkeypatch.setattr(ta.os, "getpid", lambda: 222)
        second = ta.upgrade_marker_path()
        assert first != second
        assert first.endswith("upgrade_in_progress.111")
        assert second.endswith("upgrade_in_progress.222")

    def test_worker_upgrading_follows_marker_lifecycle(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import agent as ra
        from src.domains.runtime.agents import termination_attribution as ta
        marker = tmp_path / "upgrade_in_progress"
        monkeypatch.setenv("GRAPE_UPGRADE_MARKER", str(marker))
        for key in ("GRAPE_UPGRADE_WINDOW", "GRAPE_UPGRADE_IN_PROGRESS",
                    "GRAPE_WORKER_UPGRADING"):
            monkeypatch.delenv(key, raising=False)
        assert ra._worker_upgrading() is False
        ta.begin_upgrade_window()
        assert ra._worker_upgrading() is True
        ta.end_upgrade_window()
        assert ra._worker_upgrading() is False

    def test_perform_upgrade_clears_marker_on_failure(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import agent as ra
        marker = tmp_path / "upgrade_in_progress"
        monkeypatch.setenv("GRAPE_UPGRADE_MARKER", str(marker))
        for key in ("GRAPE_UPGRADE_WINDOW", "GRAPE_UPGRADE_IN_PROGRESS",
                    "GRAPE_WORKER_UPGRADING"):
            monkeypatch.delenv(key, raising=False)

        fake_script = tmp_path / "fake_7819.sh"
        fake_script.write_text("#!/bin/sh\n", encoding="utf-8")

        async def _run():
            with patch("asyncio.to_thread", new=AsyncMock(
                    return_value=MagicMock(returncode=1, stderr="download failed"))), \
                 patch("tempfile.mkstemp", return_value=(999, str(fake_script))), \
                 patch("os.close"), \
                 patch("os.path.exists", return_value=False):
                return await ra._perform_upgrade("http://server", "rta_test")

        assert asyncio.run(_run()) is False
        assert not marker.exists()

    def test_presence_heartbeat_reports_upgrading_flag(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import agent as ra
        from src.domains.runtime.agents import termination_attribution as ta
        marker = tmp_path / "upgrade_in_progress"
        monkeypatch.setenv("GRAPE_UPGRADE_MARKER", str(marker))
        for key in ("GRAPE_UPGRADE_WINDOW", "GRAPE_UPGRADE_IN_PROGRESS",
                    "GRAPE_WORKER_UPGRADING"):
            monkeypatch.delenv(key, raising=False)

        async def _drive(client):
            task = asyncio.ensure_future(
                ra._presence_heartbeat_loop(client, [1], 0.01))
            await asyncio.sleep(0.03)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        ta.begin_upgrade_window()
        client = SimpleNamespace(heartbeat=AsyncMock(return_value={}))
        asyncio.run(_drive(client))
        assert any(call.kwargs.get("upgrading") is True
                   for call in client.heartbeat.await_args_list)

        ta.end_upgrade_window()
        client2 = SimpleNamespace(heartbeat=AsyncMock(return_value={}))
        asyncio.run(_drive(client2))
        assert any(call.kwargs.get("upgrading") is False
                   for call in client2.heartbeat.await_args_list)
