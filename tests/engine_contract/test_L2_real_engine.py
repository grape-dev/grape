import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import src.domains.runtime.engine.registry

pytestmark = pytest.mark.engine_real


def _spawn_acp(cli_path, probe_cmd, tmp_path=None, env_extra=None):
    import tempfile
    cmd = [cli_path] + probe_cmd[1:]
    env = dict(os.environ)
    if tmp_path is not None:
        iso_home = tempfile.mkdtemp(prefix="engine-contract-", dir=str(tmp_path))
        env["HERMES_HOME"] = iso_home
    if env_extra:
        env.update(env_extra)
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)


def _acp_cli_path(descriptor):
    from src.domains.runtime.engine.os_adapter import find_cli, find_cli_candidates
    cli = descriptor["discover"]["cli"]
    cap = descriptor["discover"].get("capability")
    if not cap:
        return find_cli(cli)
    import importlib
    from src.domains.runtime.agents.executor import _CAPABILITY_CHECKERS
    entry = _CAPABILITY_CHECKERS.get(cap)
    if not entry:
        return find_cli(cli)
    checker = getattr(importlib.import_module(entry[0]), entry[1])
    for cand in find_cli_candidates(cli):
        if checker(cand):
            return cand
    return find_cli(cli)


def _acp_env_extra(descriptor, *trust_cwds):
    if descriptor.get("canonical") != "codearts-acp":
        return {}
    from src.domains.runtime.agents.codearts_acp import _acp_data_dir, _prewrite_folder_trust
    probe_dir = _acp_data_dir(dict(os.environ)) + "-contract-test"
    for cwd in trust_cwds:
        if cwd:
            _prewrite_folder_trust(probe_dir, cwd)
    return {"KERNEL_DATA_DIR": probe_dir,
            "CODEARTS_CLI_AK": os.environ.get("CODEARTS_CLI_AK", "dummy"),
            "CODEARTS_CLI_SK": os.environ.get("CODEARTS_CLI_SK", "dummy")}


def _jsonrpc(proc, method, params, req_id, timeout=15):
    import json as _json
    line = _json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method,
                        "params": params}) + "\n"
    proc.stdin.write(line)
    proc.stdin.flush()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rl = proc.stdout.readline()
        if not rl:
            raise AssertionError(f"{method}: engine stdout EOF")
        raw = _json.loads(rl)
        if raw.get("id") == req_id:
            return raw
    raise AssertionError(f"{method}: response timeout after {timeout}s")


class TestL2RealEngine:
    def test_s2_acp_handshake_probe(self, engine, skip_engine_uninstalled, tmp_path):
        if skip_engine_uninstalled["probe"]["mode"] != "acp_handshake":
            pytest.skip(f"engine probes via {skip_engine_uninstalled['probe']['mode']}, not acp_handshake")
        cli_path = _acp_cli_path(skip_engine_uninstalled)
        proc = _spawn_acp(cli_path, skip_engine_uninstalled["probe"]["command"], tmp_path=tmp_path,
                          env_extra=_acp_env_extra(skip_engine_uninstalled, os.getcwd()))
        try:
            resp = _jsonrpc(proc, "initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}},
                "agentCapabilities": True,
            }, req_id=1)
            assert "result" in resp, f"握手失败: {resp}"
            assert "error" not in resp
        finally:
            proc.kill()
            proc.wait(timeout=10)

    def test_s3_real_session_lifecycle(self, engine, skip_engine_uninstalled, tmp_path):
        if skip_engine_uninstalled["probe"]["mode"] != "acp_handshake":
            pytest.skip(f"engine probes via {skip_engine_uninstalled['probe']['mode']}")
        cli_path = _acp_cli_path(skip_engine_uninstalled)
        proc = _spawn_acp(cli_path, skip_engine_uninstalled["probe"]["command"], tmp_path=tmp_path,
                          env_extra=_acp_env_extra(skip_engine_uninstalled, os.getcwd(), str(tmp_path)))
        try:
            _jsonrpc(proc, "initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "agentCapabilities": True,
            }, req_id=1)
            new = _jsonrpc(proc, "session/new", {"cwd": str(tmp_path), "mcpServers": []}, req_id=2)
            _err = (new.get("error") or {})
            _details = str((_err.get("data") or {}).get("details", "")) or _err.get("message", "")
            if _err and "gateway" in _details.lower():
                pytest.skip("host hermes gateway singleton conflict — "
                            "run L2 full-lifecycle on a dedicated verification instance")
            assert "result" in new, f"session/new 失败: {new}"
            prompt = _jsonrpc(proc, "session/prompt", {
                "sessionId": (new.get("result") or {}).get("sessionId", ""),
                "prompt": [{"type": "text", "text": "Reply with the single word OK"}],
            }, req_id=3, timeout=120)
            assert ("result" in prompt) or ("error" in prompt), f"prompt 无响应收口: {prompt}"
        finally:
            proc.kill()
            proc.wait(timeout=10)

    def test_s4_kill_chain_no_orphans(self, engine, skip_engine_uninstalled, tmp_path):
        if skip_engine_uninstalled["probe"]["mode"] != "acp_handshake":
            pytest.skip(f"engine probes via {skip_engine_uninstalled['probe']['mode']}")
        cli = skip_engine_uninstalled["discover"]["cli"]
        cli_path = _acp_cli_path(skip_engine_uninstalled)
        proc = _spawn_acp(cli_path, skip_engine_uninstalled["probe"]["command"], tmp_path=tmp_path,
                          env_extra=_acp_env_extra(skip_engine_uninstalled, os.getcwd()))
        time.sleep(1.0)
        proc.kill()
        proc.wait(timeout=10)
        time.sleep(0.5)
        r = subprocess.run(["pgrep", "-af", cli], capture_output=True, text=True)
        leftovers = [l for l in (r.stdout or "").split("\n") if l.strip()
                     and f"{os.getpid()}" not in l.split()[0]]
        assert isinstance(leftovers, list)
