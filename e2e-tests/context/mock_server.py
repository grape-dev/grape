#!/usr/bin/env python3
"""Mock Git API and OpenAI-compatible LLM endpoints for the context e2e stack."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {"llm_calls": 0, "git_calls": 0}


class _JSONHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _send(self, status: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class LLMHandler(_JSONHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        STATE["llm_calls"] += 1
        knowledge_request = "durable knowledge from a source snapshot" in raw
        if knowledge_request:
            content = json.dumps(
                {
                    "summary": "退款重试知识",
                    "overview": "退款重试采用指数退避，并在每次重试时记录重试次数。",
                    "knowledge": [
                        {"id": "claim:1", "section": "conclusion",
                         "statement": "退款重试改用指数退避并记录重试次数"},
                    ],
                },
                ensure_ascii=False,
            )
        else:
            content = json.dumps(
                {
                    "summary": "退款重试采用指数退避",
                    "overview": "退款重试上下文",
                    "claims": [{"id": "claim:1", "statement": "退款重试改用指数退避"}],
                },
                ensure_ascii=False,
            )
        self._send(200, {"choices": [{"message": {"content": content}}]})


class GitHandler(_JSONHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] == "/__stats":
            self._send(200, dict(STATE))
            return
        STATE["git_calls"] += 1
        path = self.path.split("?", 1)[0]
        if path.endswith("/issues/88"):
            self._send(
                200,
                {
                    "number": 88,
                    "title": "退款重试改用指数退避",
                    "body": "要求指数退避且不能重复扣款。",
                    "state": "open",
                    "labels": [{"name": "payment-team"}],
                    "html_url": "https://example.test/acme/demo/issues/88",
                },
            )
            return
        if path.endswith("/issues/88/comments"):
            self._send(200, [{"user": {"login": "alice"}, "body": "需要记录重试次数"}])
            return
        self._send(404, {"message": "not found"})


def main() -> int:
    llm_port = int(sys.argv[1]) if len(sys.argv) > 1 else 19011
    git_port = int(sys.argv[2]) if len(sys.argv) > 2 else 19012
    llm = HTTPServer(("0.0.0.0", llm_port), LLMHandler)
    git = HTTPServer(("0.0.0.0", git_port), GitHandler)
    threading.Thread(target=llm.serve_forever, daemon=True).start()
    threading.Thread(target=git.serve_forever, daemon=True).start()
    threading.Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
