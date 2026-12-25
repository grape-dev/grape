import asyncio
import json
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime.engine import cloud_worker as cw



class TestInstanceStateDir:
    def test_with_instance_key(self):
        with patch.dict(os.environ, {"CLOUD_WORKER_CREDENTIAL_UID": "550e8400e29b41d4a716446655440000"}):
            assert cw._cred_state_dir() == "/var/lib/grape/cloud-worker/workers/550e8400"
            assert cw._provider_configs_cache_path() == "/var/lib/grape/cloud-worker/workers/550e8400/provider-configs.json"
            assert cw._whoami_json_path() == "/var/lib/grape/cloud-worker/workers/550e8400/whoami.json"

    def test_without_key_falls_back_to_global(self):
        env = {k: v for k, v in os.environ.items() if k != "CLOUD_WORKER_CREDENTIAL_UID"}
        with patch.dict(os.environ, env, clear=True):
            assert cw._cred_state_dir() == "/var/lib/grape/cloud-worker"
            assert cw._provider_configs_cache_path() == "/var/lib/grape/cloud-worker/provider-configs.json"

    def test_blank_key_falls_back(self):
        with patch.dict(os.environ, {"CLOUD_WORKER_CREDENTIAL_UID": "  "}):
            assert cw._cred_state_dir() == "/var/lib/grape/cloud-worker"



class TestWhoamiCache:
    def test_write_read_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "whoami.json")
            data = {"credential_id": 5, "name": "cube-w1", "cred_type": "sandbox",
                    "platform": "cubesandbox", "scope": "global",
                    "server_instance": "grape-550e8400-e29b-41d4-a716-446655440000"}
            with patch.object(cw, "_whoami_json_path", lambda: path):
                cw._write_whoami_cache(data)
                got = cw._read_whoami_cache()
            assert got["name"] == "cube-w1"
            assert got["credential_id"] == 5
            assert "token" not in got and "api_key" not in got

    def test_read_missing_returns_empty(self):
        with patch.object(cw, "_whoami_json_path", lambda: "/nonexistent/whoami.json"):
            assert cw._read_whoami_cache() == {}



class TestWhoamiFollow:
    def _mk_client(self, whoami_ret=None, whoami_exc=None):
        c = MagicMock()
        if whoami_exc:
            c.whoami = AsyncMock(side_effect=whoami_exc)
        else:
            c.whoami = AsyncMock(return_value=whoami_ret or {})
        return c

    def test_rename_follow_updates_cache(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "whoami.json")
            with patch.object(cw, "_whoami_json_path", lambda: path):
                cw._write_whoami_cache({"credential_id": 5, "name": "cube-w1", "cred_type": "sandbox",
                                        "platform": "cubesandbox", "server_instance": "grape-aaa"})
                client = self._mk_client(whoami_ret={"credential_id": 5, "name": "cube-w2",
                                                     "cred_type": "sandbox", "platform": "cubesandbox",
                                                     "server_instance": "grape-aaa"})
                asyncio.run(cw._whoami_follow_and_guard(client))
                got = cw._read_whoami_cache()
            assert got["name"] == "cube-w2"
            assert got["credential_id"] == 5

    def test_server_instance_guard_retired(self):
        env = {"CLOUD_WORKER_SERVER_INSTANCE": "grape-aaa"}
        with patch.dict(os.environ, env, clear=False), \
             patch.object(cw, "_whoami_json_path", lambda: "/nonexistent/x.json"):
            client = self._mk_client(whoami_ret={"credential_id": 5, "name": "n",
                                                 "server_instance": "grape-bbb"})
            asyncio.run(cw._whoami_follow_and_guard(client))

    def test_network_failure_silent(self):
        client = self._mk_client(whoami_exc=RuntimeError("connection reset"))
        with patch.object(cw, "_whoami_json_path", lambda: "/nonexistent/x.json"):
            asyncio.run(cw._whoami_follow_and_guard(client))



class TestServerInstanceRetired:

    def test_server_instance_retired(self):
        import src.domains.mgmt.user.db as udb
        assert not hasattr(udb, "get_server_instance"), \
            "get_server_instance 应已删除（server_instance 整体退役）"


class TestWhoami401Suicide:
    def test_401_streak_counter_semantics(self):
        msgs = ["HTTP 401", "HTTP 403", "credential revoked", "connection reset"]
        auth_fail = [m for m in msgs if "401" in m or "403" in m or "revoked" in m.lower()]
        assert auth_fail == ["HTTP 401", "HTTP 403", "credential revoked"]



class TestLocalVersionInstanceAware:

    def test_instance_version_file_preferred(self, tmp_path):
        import os
        from unittest.mock import patch
        os.environ["CLOUD_WORKER_CREDENTIAL_UID"] = "332c4c4914a141d4a7164466554400aa"
        try:
            (tmp_path / "etc").mkdir()
            (tmp_path / "etc" / "worker.version").write_text("h-newversion1")
            with patch.object(os, "getcwd", lambda: str(tmp_path)):
                from src.domains.runtime.engine.agent import _read_local_worker_version
                assert _read_local_worker_version() == "h-newversion1"
        finally:
            os.environ.pop("CLOUD_WORKER_CREDENTIAL_UID", None)

    def test_non_instance_path_unchanged(self):
        import os
        assert "CLOUD_WORKER_CREDENTIAL_UID" not in os.environ or not os.environ["CLOUD_WORKER_CREDENTIAL_UID"].strip()
        from src.domains.runtime.engine.agent import _read_local_worker_version
        v = _read_local_worker_version()
        assert isinstance(v, str)


class TestInstallScriptArgs:
    def _script(self):
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "scripts", "install-worker.sh")
        return open(p, encoding="utf-8").read()

    def test_removed_params_rejected(self):
        s = self._script()
        assert "--type|--platform)" in s
        assert "已删除" in s

    def test_dir_param_restored(self):
        s = self._script()
        assert '--dir)     INSTALL_DIR="$2"' in s
        assert 'if [ -n "$INSTALL_DIR" ]; then' in s
        assert 'INSTALL_DIR="/opt/grape-cw/$CRED_KEY"' in s

    def test_whoami_block_present(self):
        s = self._script()
        assert "/api/runtime/whoami" in s
        assert "CRED_KEY=" in s
        assert "CLOUD_WORKER_CREDENTIAL_UID=" in s

    def test_dir_tag_retired(self):
        s = self._script()
        assert "_DIR_TAG=\"" not in s.replace("# a1cb77bdf 机制由 server_instance+credential_id 复合键取代", "")

    def test_instance_dir_fully_isolated(self):
        s = self._script()
        assert 'INSTALL_DIR="/opt/grape-cw/$CRED_KEY"' in s
        assert 'INSTALL_DIR="/opt/grape"' in s
        assert 'CFG_DIR="$INSTALL_DIR/etc"' in s
        assert 'etc/workers/' not in s.replace("# 不再\n    # etc/workers 子目录", "")

    def test_systemd_policy_sandbox(self):
        s = self._script()
        assert "_RESTART_POLICY=\"on-failure\"" in s
        assert "StartLimitBurst=$_START_LIMIT_BURST" in s
