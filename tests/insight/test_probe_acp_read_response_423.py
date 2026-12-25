import json
import os
import stat
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="fake CLI 依赖 posix shebang 可执行脚本")

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

_FAKE_CLI_TEMPLATE = '''#!/usr/bin/env python3
import sys, json, time

INIT_NOTES = {init_notes}
NEW_NOTES = {new_notes}
PROMPT_NOTES = {prompt_notes}
STOP = {stop!r}
EXIT_AFTER_INIT = {exit_after_init}
SILENT = {silent}
HALF_LINE = {half_line}
CHUNKED = {chunked}

def send(o):
    s = json.dumps(o)
    if CHUNKED:
        # 响应拆两块分批写（中间无换行）→ 校验探活侧行缓冲拼行不丢数据
        sys.stdout.write(s[:len(s) // 2])
        sys.stdout.flush()
        time.sleep(0.3)
        sys.stdout.write(s[len(s) // 2:])
    else:
        sys.stdout.write(s)
    sys.stdout.write("\\n")
    sys.stdout.flush()

if SILENT:
    for line in sys.stdin:
        pass
    sys.exit(0)

def notes(k):
    for i in range(k):
        send({{"jsonrpc": "2.0", "method": "session/update",
              "params": {{"update": {{"sessionUpdate": "agent_status_chunk"}}}}}})

for line in sys.stdin:
    try:
        msg = json.loads(line)
    except Exception:
        continue
    m = msg.get("method")
    if m == "initialize":
        notes(INIT_NOTES)
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"sessionId": "probe-s"}}}})
        if HALF_LINE:
            # QA 复核 Optional#1 复现形态：initialize 响应后写半行 JSON（无换行）永久停住
            sys.stdout.write('{{"jsonrpc": "2.0", "id": 2, "resu')
            sys.stdout.flush()
            time.sleep(3600)
        if EXIT_AFTER_INIT:
            sys.exit(0)
    elif m == "session/new":
        notes(NEW_NOTES)
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"sessionId": "s-1"}}}})
    elif m == "session/prompt":
        notes(PROMPT_NOTES)
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"stopReason": STOP}}}})
'''


def _make_fake_cli(tmp_path, *, init_notes=0, new_notes=0, prompt_notes=0,
                   stop="end_turn", exit_after_init=False, silent=False,
                   half_line=False, chunked=False):
    path = tmp_path / "fake-acp-cli"
    path.write_text(
        _FAKE_CLI_TEMPLATE.format(
            init_notes=init_notes, new_notes=new_notes, prompt_notes=prompt_notes,
            stop=stop, exit_after_init=exit_after_init, silent=silent,
            half_line=half_line, chunked=chunked,
        )
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


class TestHermesProbeReadResponse:

    def test_ok_with_34_notifications_before_prompt(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, prompt_notes=34, stop="end_turn")
        result = _probe_hermes_acp(cli)
        assert result["status"] == "ok"
        assert "stopReason=end_turn" in result["output"]

    def test_ok_with_exactly_10_notifications(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, prompt_notes=10, stop="end_turn")
        result = _probe_hermes_acp(cli)
        assert result["status"] == "ok"

    def test_refusal_marked_refused_not_fail(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, prompt_notes=5, stop="refusal")
        result = _probe_hermes_acp(cli)
        assert result["status"] == "refused"
        assert result["error"] == ""

    def test_eof_after_initialize_reports_fail(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, exit_after_init=True)
        result = _probe_hermes_acp(cli)
        assert result["status"] == "fail"
        assert "no response" in result["error"]

    def test_defensive_line_cap_returns_none(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, prompt_notes=600, stop="end_turn")
        result = _probe_hermes_acp(cli)
        assert result["status"] == "fail"
        assert "no response" in result["error"]

    def test_deadline_no_response_reports_fail(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import agent as _agent_mod
        monkeypatch.setattr(_agent_mod, "_ACP_PROBE_TIMEOUT", 1)
        monkeypatch.setattr(_agent_mod, "_ACP_PROMPT_TIMEOUT", 1)
        result = _agent_mod._probe_hermes_acp(_make_fake_cli(tmp_path, silent=True))
        assert result["status"] == "fail"
        assert "no response" in result["error"]

    def test_half_line_no_newline_returns_at_deadline(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import agent as _agent_mod
        monkeypatch.setattr(_agent_mod, "_ACP_PROBE_TIMEOUT", 1)
        monkeypatch.setattr(_agent_mod, "_ACP_PROMPT_TIMEOUT", 1)
        cli = _make_fake_cli(tmp_path, half_line=True)
        _t0 = time.monotonic()
        result = _agent_mod._probe_hermes_acp(cli)
        _elapsed = time.monotonic() - _t0
        assert result["status"] == "fail"
        assert "no response" in result["error"]
        assert _elapsed < 3.0, f"探活在半行数据上挂起/超时未按 deadline 返回: {_elapsed:.1f}s"

    def test_chunked_response_lines_assembled(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, chunked=True, stop="end_turn")
        result = _probe_hermes_acp(cli)
        assert result["status"] == "ok"
        assert "stopReason=end_turn" in result["output"]


class TestHwcloudProbeReadResponse:

    def test_three_step_ok_with_notifications(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hwcloud_acp
        cli = _make_fake_cli(tmp_path, init_notes=1, new_notes=34, prompt_notes=0,
                             stop="end_turn")
        result = _probe_hwcloud_acp(cli)
        assert result["status"] == "ok"
        assert "stopReason=end_turn" in result["output"]

    def test_refusal_marked_refused_not_fail(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hwcloud_acp
        cli = _make_fake_cli(tmp_path, new_notes=12, stop="refusal")
        result = _probe_hwcloud_acp(cli)
        assert result["status"] == "refused"
        assert result["error"] == ""

    def test_defensive_line_cap_returns_none(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hwcloud_acp
        cli = _make_fake_cli(tmp_path, new_notes=600, stop="end_turn")
        result = _probe_hwcloud_acp(cli)
        assert result["status"] == "fail"

    def test_half_line_no_newline_returns_at_deadline(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import agent as _agent_mod
        monkeypatch.setattr(_agent_mod, "_ACP_PROBE_TIMEOUT", 1)
        monkeypatch.setattr(_agent_mod, "_ACP_PROMPT_TIMEOUT", 1)
        cli = _make_fake_cli(tmp_path, half_line=True)
        _t0 = time.monotonic()
        result = _agent_mod._probe_hwcloud_acp(cli)
        _elapsed = time.monotonic() - _t0
        assert result["status"] == "fail"
        assert "no response" in result["error"]
        assert _elapsed < 3.0, f"hwcloud 探活半行挂起未按 deadline 返回: {_elapsed:.1f}s"

    def test_chunked_response_lines_assembled(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hwcloud_acp
        cli = _make_fake_cli(tmp_path, chunked=True, stop="end_turn")
        result = _probe_hwcloud_acp(cli)
        assert result["status"] == "ok"
        assert "stopReason=end_turn" in result["output"]


class TestRefusedNotCountedAsRemoval:

    def test_read_max_lines_constant(self):
        from src.domains.runtime.engine.agent import _ACP_READ_MAX_LINES
        assert _ACP_READ_MAX_LINES == 500

    def test_refused_is_neither_ok_nor_fail(self, tmp_path):
        from src.domains.runtime.engine.agent import _probe_hermes_acp
        cli = _make_fake_cli(tmp_path, stop="refusal")
        result = _probe_hermes_acp(cli)
        assert result["status"] not in ("ok", "fail")
        assert json.dumps(result)
