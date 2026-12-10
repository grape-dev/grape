# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Generator

from src.domains.runtime.agents.acp_client import _ACPSimpleClient

_REPO_ROOT = Path(__file__).resolve().parents[4]
_DEFAULT_SCRIPT = _REPO_ROOT / "scripts" / "mock_acp_engine.py"


class MockACPBackend:

    name = "mock-acp"
    binary = "mock-acp"
    prompt_via_stdin = False

    # [P0a A3] ACP 能力钩子：executor.stream_agent 按 callable(acp_backend) 分派
    # 统一 _stream_acp。本 backend 自身就是 ACP 后端 → 返回 self。
    def acp_backend(self):
        return self

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        # ACP 模式不用 CLI 参数传 prompt；保留接口以兼容 AgentRuntime 契约
        return ["--version"]

    def prepare_env(self, env: dict, cwd: str = "") -> str | None:
        # mock 引擎无凭据穿透需求（CI 验收基线即无凭据可跑）
        return None

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        # mock 引擎不消费任何凭据/模型 key
        return {}

    def stream_execute(
        self, prompt: str, cwd: str, session_id: str = "", env: dict | None = None,
        max_exec_seconds: int = 300, agent_label: str = "",
    ) -> Generator:
        label = f"{agent_label} " if agent_label else ""
        script = os.environ.get("MOCK_ACP_SCRIPT") or str(_DEFAULT_SCRIPT)
        proc_env = {k: v for k, v in (env or {}).items() if k not in ("stdin",)}

        proc = subprocess.Popen(
            [sys.executable, script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=cwd or None,
            env=proc_env or None, bufsize=0,
        )
        client = _ACPSimpleClient(stdin=proc.stdin, stdout=proc.stdout, label="mock-acp")
        texts: list[str] = []
        done: dict = {}
        prompt_done = threading.Event()

        client.on_message = lambda t, c: texts.append(c) if t == "text" else None
        client.on_prompt_done = lambda r: (done.update(r), prompt_done.set())

        def _reader():
            out = proc.stdout
            assert out is not None
            for raw in out:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    client.handle_line(line)
                except Exception:
                    pass

        reader = threading.Thread(target=_reader, daemon=True, name="mock-acp-reader")
        reader.start()

        try:
            init, err = client.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                "clientCapabilities": {},
            }, timeout=30)
            if err:
                yield ("done", {"rc": -1, "session_id": session_id,
                                "text": "", "stderr": f"initialize failed: {err}",
                                "errors": [err]})
                return

            sess, err = client.request("session/new",
                                       {"cwd": cwd or os.getcwd(), "mcpServers": []},
                                       timeout=30)
            if err or not (sess or {}).get("sessionId"):
                yield ("done", {"rc": -1, "session_id": session_id,
                                "text": "", "stderr": f"session/new failed: {err}",
                                "errors": [err or "no sessionId"]})
                return
            new_session = (sess or {}).get("sessionId") or ""

            client.set_prompt_req_id(client.next_id())
            prompt_evt = threading.Event()
            client.register_prompt_pending(client.prompt_req_id, prompt_evt)
            client.write_line((json.dumps({
                "jsonrpc": "2.0", "id": client.prompt_req_id,
                "method": "session/prompt",
                "params": {"sessionId": new_session,
                           "prompt": [{"type": "text", "text": prompt}]},
            }) + "\n").encode("utf-8"))

            if not prompt_done.wait(timeout=max_exec_seconds):
                yield ("done", {"rc": -1, "session_id": new_session,
                                "text": "\n".join(texts), "stderr": "prompt timeout",
                                "errors": ["prompt timeout"]})
                return

            for chunk in texts:
                yield ("text", chunk)
            stop_reason = done.get("stopReason", "")
            rc = 0 if stop_reason in ("end_turn", "") else 1
            yield ("done", {"rc": rc, "session_id": new_session,
                            "text": "\n".join(texts), "stderr": "",
                            "stop_reason": stop_reason, "errors": []})
        finally:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
