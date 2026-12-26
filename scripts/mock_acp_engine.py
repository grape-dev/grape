#!/usr/bin/env python3
import json
import sys
import uuid

VERSION = "mock-acp 0.1.0"
_CHUNKS = ("mock-acp chunk 1/3", "mock-acp chunk 2/3", "mock-acp chunk 3/3")
_cancelled: set[str] = set()


def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _reply(req_id, result) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id, code, message) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _handle(line: str, chaos: bool, chaos_sent: list) -> None:
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(msg, dict):
        return
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        _reply(req_id, {
            "protocolVersion": 1,
            "agentInfo": {"name": "mock-acp", "version": "0.1.0"},
        })
    elif method == "session/new":
        _reply(req_id, {"sessionId": f"mock-{uuid.uuid4().hex[:16]}"})
    elif method == "session/prompt":
        session_id = params.get("sessionId", "")
        if session_id in _cancelled:
            _reply(req_id, {"stopReason": "cancelled"})
            return
        for i, text in enumerate(_CHUNKS):
            if chaos and not chaos_sent:
                sys.stdout.write("{{{ NOT-JSON chaos line for I2\n")
                sys.stdout.flush()
                chaos_sent.append(True)
            _send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": session_id,
                "update": {"sessionUpdate": "agent_message_chunk",
                           "content": {"type": "text", "text": text}},
            }})
        _reply(req_id, {"stopReason": "end_turn"})
    elif method == "session/cancel":
        sid = params.get("sessionId", "")
        if sid:
            _cancelled.add(sid)
        _reply(req_id, {})
    elif method:
        pass
        if req_id is not None:
            _error(req_id, -32601, f"method not found: {method}")


def main() -> int:
    args = sys.argv[1:]
    if "--version" in args:
        print(VERSION)
        return 0
    chaos = "--chaos" in args
    chaos_sent: list = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        _handle(line, chaos, chaos_sent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
