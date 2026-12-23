"""Issue #7104：日志回显面收口。

验证：
- 写侧 report_messages 落库与 fanout 共用同一掩码副本（原始凭据不入库、不出实时通道）；
- 读侧 messages/stream/info 对存量未脱敏行同一规则兜底；
- 平台凭据精确值层与 configs 不可达时的降级；
- redact 键名/JSON 值形态扩展（长度保留掩码，既有敏感模式语义不变）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid

import httpx
import pytest
from httpx import ASGITransport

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
API_KEY = "apikey7104Valuezzzz"
WEBHOOK_TOKEN = "webhook7104Valuezzz"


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


def _make_task(user_id="1", prompt="p"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_tasks "
                  "(id, agent_session_id, runtime_id, prompt, status, user_id) "
                  "VALUES (?, 's1', 1, ?, 'running', ?)", (TASK_ID, prompt, user_id))
        db.commit()


def _insert_legacy_message(input_json, content=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, tool_call_id, created_at) "
            "VALUES (?, 1, 'tool_use', 'fetch', ?, ?, '', 't1', '2026-01-01T00:00:00+00:00')",
            (TASK_ID, content, input_json))
        db.commit()


def _credential_input():
    return {"client_secret": SECRET, "token_url": TOKEN_URL, "api_key": API_KEY}


def _create_reader_token():
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth import grape_account_db
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    u = grape_account_db.create_grape_account(f"issue7104_{uuid.uuid4().hex[:8]}",
                                              email=None, password="pw123456")
    return u, create_access_token(u["id"], u["username"], get_token_version(u["id"]))


def _client():
    from fastapi.testclient import TestClient
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


def _auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


async def _stream_first_frame(token, task_id=TASK_ID, since=0):
    """读端点级 SSE 的首个 data 帧后立即断开。

    端点的初始存量帧发送完就进入无限 live 循环；读到首帧即关闭响应，
    生成器在 finally 中退订，不会等待 app 结束。
    """
    app = __import__("src.api.main", fromlist=["app"]).app
    transport = _StreamingASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with ac.stream("GET", f"/api/task-logs/{task_id}/stream",
                             params={"since": since},
                             headers=_auth_headers(token)) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    return json.loads(line[6:])
    pytest.fail("stream closed before emitting the buffered frame")


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, aclose):
        self._chunks = chunks
        self._aclose = aclose

    async def __aiter__(self):
        while True:
            item = await self._chunks.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def aclose(self):
        await self._aclose()


class _StreamingASGITransport(httpx.AsyncBaseTransport):
    """httpx 内置 ASGITransport 会等 app 协程结束后才返回且缓冲整段响应，
    无限 SSE 生成器因此拿不到帧；这里按 ASGI 协议边发边读。
    """

    def __init__(self, app):
        self.app = app

    async def handle_async_request(self, request):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "server": (request.url.host, request.url.port),
            "client": ("testclient", 50000),
            "root_path": "",
        }
        body = await request.aread()
        request_sent = False
        start = asyncio.get_running_loop().create_future()
        chunks: asyncio.Queue = asyncio.Queue()
        disconnect = asyncio.Event()

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                if not start.done():
                    start.set_result((message["status"], message.get("headers", [])))
            elif message["type"] == "http.response.body":
                await chunks.put(message.get("body", b""))
                if not message.get("more_body", False):
                    await chunks.put(None)

        async def run():
            try:
                await self.app(scope, receive, send)
            except BaseException as exc:
                if not start.done():
                    start.set_exception(exc)
                else:
                    await chunks.put(exc)
            finally:
                await chunks.put(None)

        task = asyncio.create_task(run())
        try:
            status, headers = await start
        except BaseException:
            task.cancel()
            raise

        async def aclose():
            disconnect.set()
            task.cancel()
            try:
                await task
            except BaseException:
                pass

        return httpx.Response(status, headers=headers,
                              stream=_ChunkStream(chunks, aclose))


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


def test_read_side_masks_legacy_rows_same_entry_as_stream():
    u, token = _create_reader_token()
    _make_task(user_id=str(u["id"]))
    _insert_legacy_message(json.dumps(_credential_input()))

    api = _client()
    r = api.get(f"/api/task-logs/{TASK_ID}/messages", headers=_auth_headers(token))
    assert r.status_code == 200
    msgs = r.json()
    assert len(msgs) == 1
    masked_input = msgs[0]["input"]
    assert masked_input["client_secret"] == mask_secret_value(SECRET)
    assert masked_input["token_url"] == mask_secret_value(TOKEN_URL)
    assert SECRET not in json.dumps(msgs, ensure_ascii=False)

    # SSE 的存量/尾随与 live 分支都走 tl._mask_messages / tl._read_engine，与这里同源
    assert tl._mask_messages(service.list_task_messages(TASK_ID),
                             tl._read_engine(service.get_task(TASK_ID))) == msgs


async def test_stream_endpoint_masks_legacy_rows():
    u, token = _create_reader_token()
    _make_task(user_id=str(u["id"]))
    _insert_legacy_message(json.dumps(_credential_input()))

    frame = await _stream_first_frame(token)
    body = json.dumps(frame, ensure_ascii=False)
    assert SECRET not in body
    assert TOKEN_URL not in body
    assert frame["input"]["client_secret"] == mask_secret_value(SECRET)


def test_info_endpoint_masks_legacy_coverage_keys():
    u, token = _create_reader_token()
    prompt = (f"token={SECRET} pass=SuperSecret123 pw=AnotherSecret1 "
              f"passphrase=PassPhraseValue webhook_token={WEBHOOK_TOKEN} "
              f"env AK=ak1234567890abcdef SK=sk1234567890abcdef")
    _make_task(user_id=str(u["id"]), prompt=prompt)

    r = _client().get(f"/api/task-logs/{TASK_ID}/info", headers=_auth_headers(token))
    assert r.status_code == 200
    masked = r.json()["prompt"]
    for secret in (SECRET, "SuperSecret123", "AnotherSecret1",
                   "PassPhraseValue", WEBHOOK_TOKEN,
                   "ak1234567890abcdef", "sk1234567890abcdef"):
        assert secret not in masked
    assert masked.count("[REDACTED]") == 7
    assert r.json()["prompt_full_length"] == len(prompt)


async def test_messages_stream_info_share_rule_set():
    u, token = _create_reader_token()
    shared = "shared7104SecretValue"
    _make_task(user_id=str(u["id"]), prompt=f"deploy token={shared}")
    _insert_legacy_message("", f"curl -H 'token={shared}' https://example.com")

    app = __import__("src.api.main", fromlist=["app"]).app
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        messages = (await ac.get(f"/api/task-logs/{TASK_ID}/messages",
                                 headers=_auth_headers(token))).json()
        info = (await ac.get(f"/api/task-logs/{TASK_ID}/info",
                             headers=_auth_headers(token))).json()
    frame = await _stream_first_frame(token)

    for payload in (messages, [frame], info["prompt"]):
        assert shared not in json.dumps(payload, ensure_ascii=False)


def test_token_and_repo_cr_keys_mask_value_keep_length():
    engine = RedactEngine(mask=True)
    for text in ("token=" + SECRET, json.dumps({"token": SECRET}),
                 "repo-cr=" + SECRET, json.dumps({"repo-cr": SECRET}),
                 "repo_cr=" + SECRET):
        out = engine.redact(text).text
        assert SECRET not in out
        assert len(out) == len(text)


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


def test_platform_secret_values_collects_star_token(tmp_path):
    (tmp_path / "global-bot-token.json").write_text(json.dumps({
        "gitcode_webhook_token": WEBHOOK_TOKEN,
        "gitcode_oauth_client_secret": "CLIENTSECRET7104value",
    }), encoding="utf-8")
    values = lr.platform_secret_values(str(tmp_path))
    assert WEBHOOK_TOKEN in values
    assert "CLIENTSECRET7104value" in values


def test_platform_secrets_degrade_to_keyname_layer(tmp_path):
    assert lr.platform_secret_values(str(tmp_path)) == ()
    out = lr.redact_text("client_secret=abcdefghij", lr.log_redact_engine())
    assert "abcdefghij" not in out
    assert out.startswith("client_secret=")


def test_structured_prefixed_token_key_masks_value():
    out = lr.redact_structure({"gitcode_webhook_token": WEBHOOK_TOKEN},
                              RedactEngine(mask=True))
    assert out["gitcode_webhook_token"] == mask_secret_value(WEBHOOK_TOKEN)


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


def test_keyname_rule_floor_matches_legacy_payload_guard():
    """键值规则值下限与旧 payload_guard 一致：裸值 ≥3 位起掩，2 位不误伤。"""
    engine = RedactEngine(mask=True)
    assert engine.redact("secret=ab").text == "secret=ab"
    assert engine.redact("secret=abc").text == "secret=" + "*" * 3


def test_info_endpoint_masks_short_values_and_lowercase_private_key():
    """H1：/info 提示词回显不得漏掉 3–7 位值、任意长度引号值与小写私钥块。"""
    u, token = _create_reader_token()
    prompt = ("token=abc123 pw=abc123 client_secret=\"ab\"\n"
              "-----begin rsa private key-----\n"
              "MIIEsecretbody7104\n"
              "-----end rsa private key-----")
    _make_task(user_id=str(u["id"]), prompt=prompt)

    r = _client().get(f"/api/task-logs/{TASK_ID}/info", headers=_auth_headers(token))
    assert r.status_code == 200
    masked = r.json()["prompt"]
    assert "abc123" not in masked
    assert 'client_secret="ab"' not in masked
    assert "MIIEsecretbody7104" not in masked
    assert "[REDACTED]" in masked


def test_unmatched_json_text_keeps_original_format():
    """M1：无凭据命中的 JSON 文本不重排，缩进/长度不变。"""
    text = json.dumps({"steps": ["a", "b"], "note": "中文说明"},
                      indent=2, ensure_ascii=False)
    out = lr.redact_message({"type": "text", "data": text}, RedactEngine(mask=True))
    assert out["data"] == text


def test_deeply_nested_json_message_is_not_dropped():
    """CS3-08：1200 层嵌套 JSON 触顶 RecursionError 时回退整串正则，消息保留。"""
    deep = "[" * 1200 + "]" * 1200
    out = lr.redact_message({"type": "text", "data": deep}, RedactEngine(mask=True))
    assert out["data"] == deep


def test_write_side_keeps_batch_when_json_is_deeply_nested():
    """CS3-08：单条深嵌套消息不得让写侧整批丢失。"""
    _make_task()
    deep = "[" * 1200 + "]" * 1200
    service.report_messages(TASK_ID, [
        {"type": "text", "data": deep},
        {"type": "text", "data": "after-deep"},
    ])
    with db_lock:
        rows = db.cursor().execute(
            "SELECT content FROM task_messages WHERE task_id=? ORDER BY seq",
            (TASK_ID,)).fetchall()
    assert len(rows) == 2
    assert rows[1][0] == "after-deep"

def test_platform_secret_values_skip_schema_and_doc_keys(tmp_path):
    (tmp_path / "platforms").mkdir()
    (tmp_path / "platforms" / "gitcode.json").write_text(json.dumps({
        "_readme": ["token 说明：历史遗留"],
        "_fields": {"legacy_token_symbol": "历史 token 取用函数名"},
        "legacy_token_symbol": "get_user_token_with_refresh",
        "client_secret": "REAL7104SECRETvalue",
    }), encoding="utf-8")
    values = lr.platform_secret_values(str(tmp_path))
    assert "REAL7104SECRETvalue" in values
    for noise in ("get_user_token_with_refresh", "历史 token 取用函数名", "token 说明：历史遗留"):
        assert noise not in values


def test_real_configs_collect_no_schema_values():
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    values = lr.platform_secret_values(os.path.join(repo_root, "configs"))
    assert "get_user_token_with_refresh" not in values
    assert "get_user_github_token_with_refresh" not in values
    assert all(not any(ch.isspace() for ch in v) for v in values)


@pytest.mark.parametrize("blob,secret_key,keeper", [
    ({"password": "abcd1234", "x": 1}, "password", "x"),
    ({"token": "abcd1234"}, "token", None),
    ({"client_secret": "abcd1234", "k": 2}, "client_secret", "k"),
])
def test_mask_keeps_json_parseable(blob, secret_key, keeper):
    out = RedactEngine(mask=True).redact(json.dumps(blob)).text
    parsed = json.loads(out)
    assert parsed[secret_key] != blob[secret_key]
    if keeper is not None:
        assert parsed[keeper] == blob[keeper]


def test_write_side_tool_use_json_string_input_stays_parseable():
    _make_task()
    payload = {"tool": "fetch", "tool_call_id": "t1",
               "input": json.dumps(_credential_input())}
    service.report_messages(TASK_ID, [{"type": "tool_use", "data": payload}])

    with db_lock:
        row = db.cursor().execute(
            "SELECT input_json FROM task_messages WHERE task_id=?",
            (TASK_ID,)).fetchone()
    assert row is not None
    stored_input = row[0]
    parsed = json.loads(stored_input)
    assert "raw" not in parsed
    assert parsed["client_secret"] == mask_secret_value(SECRET)
    for secret in (SECRET, TOKEN_URL, API_KEY):
        assert secret not in stored_input
