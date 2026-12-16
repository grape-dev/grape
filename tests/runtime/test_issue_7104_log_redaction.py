"""Issue #7104：日志回显面收口。

验证：
- 写侧 report_messages 落库与 fanout 共用同一掩码副本（原始凭据不入库、不出实时通道）；
- 读侧 messages 端点对存量未脱敏行兜底，且与 stream 共用同一入口；
- 平台凭据精确值层与 configs 不可达时的降级；
- redact 键名/JSON 值形态扩展（长度保留掩码，既有 10 类语义不变）。
"""
from __future__ import annotations

import json
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401 先触发（绕开循环导入）
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.agents.sandbox.redact import RedactEngine, mask_secret_value  # noqa: E402
from src.domains.runtime.engine import log_redaction as lr  # noqa: E402
from src.domains.runtime.engine import service  # noqa: E402
from src.domains.runtime.routes import task_logs as tl  # noqa: E402


TASK_ID = "t_issue_7104"
SECRET = "CS7104SECRETabcdefghij"
TOKEN_URL = "https://auth.example.com/oauth/token/7104xyz"
API_KEY = "AK7104apiKeyValuezzzz"


def _clean_rows():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (TASK_ID,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (TASK_ID,))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _clean_rows()
    yield
    _clean_rows()


def _make_task(user_id="1"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, user_id) "
                  "VALUES (?, 's1', 1, 'p', 'running', ?)", (TASK_ID, user_id))
        db.commit()


def _credential_input():
    return {"client_secret": SECRET, "token_url": TOKEN_URL, "api_key": API_KEY}


def test_write_side_masks_task_messages_and_fanout(monkeypatch):
    captured = {}
    from src.domains.runtime.engine import task_log_stream
    monkeypatch.setattr(task_log_stream, "fanout",
                        lambda tid, msgs: captured.update({"tid": tid, "msgs": msgs}))
    _make_task()
    service.report_messages(TASK_ID, [{
        "type": "tool_use",
        "data": {"tool": "fetch", "input": _credential_input(), "tool_call_id": "t1"},
    }])

    with db_lock:
        row = db.cursor().execute(
            "SELECT type, content, input_json, output FROM task_messages WHERE task_id=?",
            (TASK_ID,)).fetchone()
    assert row is not None
    stored_blob = "".join(str(v or "") for v in row)
    for secret in (SECRET, TOKEN_URL, API_KEY):
        assert secret not in stored_blob

    stored = json.loads(row[2])
    assert stored["client_secret"] == mask_secret_value(SECRET)
    assert len(stored["client_secret"]) == len(SECRET)
    assert stored["client_secret"][:4] == SECRET[:4]
    assert stored["client_secret"][-4:] == SECRET[-4:]
    assert stored["token_url"] == mask_secret_value(TOKEN_URL)
    assert stored["api_key"] == mask_secret_value(API_KEY)

    assert captured["tid"] == TASK_ID
    fanned = captured["msgs"][0]["data"]["input"]
    assert fanned == stored


def _create_reader_token():
    from src.api.jwt_utils import create_access_token
    from src.domains.mgmt.auth import grape_account_db
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    u = grape_account_db.create_grape_account(f"issue7104_{uuid.uuid4().hex[:8]}",
                                              email=None, password="pw123456")
    return u, create_access_token(u["id"], u["username"], get_token_version(u["id"]))


def test_read_side_masks_legacy_rows_same_entry_as_stream():
    u, token = _create_reader_token()
    _make_task(user_id=str(u["id"]))
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, tool_call_id, created_at) "
            "VALUES (?, 1, 'tool_use', 'fetch', '', ?, '', 't1', '2026-01-01T00:00:00+00:00')",
            (TASK_ID, json.dumps(_credential_input())))

    from fastapi.testclient import TestClient
    api = TestClient(__import__("src.api.main", fromlist=["app"]).app)
    r = api.get(f"/api/task-logs/{TASK_ID}/messages",
                headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    msgs = r.json()
    assert len(msgs) == 1
    masked_input = msgs[0]["input"]
    assert masked_input["client_secret"] == mask_secret_value(SECRET)
    assert masked_input["token_url"] == mask_secret_value(TOKEN_URL)
    assert SECRET not in json.dumps(msgs, ensure_ascii=False)

    # SSE 的存量/尾随与 live 分支都走 tl._mask_messages / tl._READ_REDACTOR，与这里同源
    assert tl._mask_messages(service.list_task_messages(TASK_ID)) == msgs


def test_platform_secret_values_from_configs(tmp_path):
    (tmp_path / "oauth-providers.json").write_text(json.dumps({
        "gitcode": {"client_secret": "PLAT7104SECRETxyz", "client_id": "PLAT7104ID",
                    "token_url": "https://auth.example.com/token"},
    }), encoding="utf-8")
    values = lr.platform_secret_values(str(tmp_path))
    assert "PLAT7104SECRETxyz" in values
    assert "PLAT7104ID" in values
    assert "https://auth.example.com/token" not in values

    engine = RedactEngine(secret_values=values, mask=True)
    out = lr.redact_text("oauth client_secret=PLAT7104SECRETxyz", engine)
    assert "PLAT7104SECRETxyz" not in out
    assert mask_secret_value("PLAT7104SECRETxyz") in out


def test_platform_secrets_degrade_to_keyname_layer(tmp_path):
    assert lr.platform_secret_values(str(tmp_path)) == ()
    out = lr.redact_text("client_secret=abcdefghij", lr.log_redact_engine())
    assert "abcdefghij" not in out
    assert out.startswith("client_secret=")


@pytest.mark.parametrize("text,secret", [
    ("client_secret=" + SECRET, SECRET),
    (json.dumps({"client_secret": SECRET}), SECRET),
    ("token_url=" + TOKEN_URL, TOKEN_URL),
    ("api_key=" + API_KEY, API_KEY),
    ("private_key=abcdefghijk", "abcdefghijk"),
    ("access_key=abcdefghijk", "abcdefghijk"),
])
def test_keyname_rules_mask_value_keep_length(text, secret):
    out = RedactEngine(mask=True).redact(text).text
    assert secret not in out
    assert len(out) == len(text)


def test_keyname_rule_requires_eight_char_value():
    engine = RedactEngine(mask=True)
    assert engine.redact("secret=short").text == "secret=short"
    assert engine.redact("secret=abcdefgh").text == "secret=" + "*" * 8