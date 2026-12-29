"""Issue #7542：runtime 读侧脱敏必须递归覆盖嵌套 JSON 字符串。

覆盖（走真实端点，不单测 helper）：
1. `/api/runtime/tasks/{id}/detail`：`env_extra.GRAPE_CUSTOM_ENV_ALLOW` 是 JSON
   字符串，其内层凭据值不再是明文（响应全文不含证据值），键名保留；
2. 多级嵌套（JSON 字符串再套 JSON 字符串）与 list 内含 JSON 字符串；
3. 普通文本值不被整段打码；已判为 JSON 形态（`{`/`[` 开头）但解析失败的串、
   超深嵌套的串按占位收口，不回退明文；
4. `/api/runtime/issues/takeover-context` 是同一 helper 的第二调用点，同口径；
5. `/api/events/detail/{seq}`：payload / agent_logs / result 的嵌套 JSON 字符串同口径脱敏，
   而不把顶层契约键（如 dispatch_receipt.idempotency_key）一并打码。
"""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.engine.env_extra_security import (  # noqa: E402
    ENV_REDACT_JSON_DEPTH_ENV,
)

_RK = "gitcode:7542/demo"
_TASK_PREFIX = "t7542-%"
_SEQ_PREFIX_REPO = "gitcode:7542/events"
_SECRET = "s3cr3t-7542"


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
            c.execute("DELETE FROM events WHERE repo_key=?", (_SEQ_PREFIX_REPO,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (_RK,))
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_RK,))
            db.commit()
    _run()
    yield
    _run()


def _insert_task(task_id, env_extra, issue_id=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "account, user_id, repo_key, agent_type, cwd, issue_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, 0, "p", "running", "alice", "u7542-alice",
             _RK, "coding", "/tmp", issue_id))
        c.execute("UPDATE agent_tasks SET env_extra=? WHERE id=?",
                  (json.dumps(env_extra, ensure_ascii=False), task_id))
        db.commit()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import require_no_session_token_or_admin, require_no_session_token

    user = {"id": "u7542-alice", "username": "alice"}
    app.dependency_overrides[require_no_session_token_or_admin] = lambda: user
    app.dependency_overrides[require_no_session_token] = lambda: user
    yield TestClient(app)
    app.dependency_overrides.pop(require_no_session_token_or_admin, None)
    app.dependency_overrides.pop(require_no_session_token, None)


def _env_extra(body):
    raw = body.get("env_extra")
    return json.loads(raw) if isinstance(raw, str) else (raw or {})


class TestTaskDetailNestedRedaction:
    def test_env_bag_values_redacted_keys_kept(self, client):
        _insert_task("t7542-bag", {
            "ACCOUNT": "alice",
            "GRAPEKEY": "grape_" + "a" * 60,
            "GRAPE_CUSTOM_ENV_ALLOW": json.dumps(
                {"A": _SECRET, "OBS_SECRET_ACCESS_KEY": "obs" + "b" * 36,
                 "PRECHECK_BASE_URL": "https://precheck.example"},
                ensure_ascii=False),
        })
        r = client.get("/api/runtime/tasks/t7542-bag/detail")
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        assert "obs" + "b" * 36 not in r.text
        got = _env_extra(r.json())
        assert got["ACCOUNT"] == "alice"
        assert got["GRAPEKEY"] == "[REDACTED]"
        allow = json.loads(got["GRAPE_CUSTOM_ENV_ALLOW"])
        assert set(allow) == {"A", "OBS_SECRET_ACCESS_KEY", "PRECHECK_BASE_URL"}
        assert set(allow.values()) == {"[REDACTED]"}

    def test_multi_level_nested_json_string(self, client):
        _insert_task("t7542-multi", {
            "ACCOUNT": "alice",
            "NOTE": "ordinary text without structure",
            "WRAP": json.dumps(
                {"INNER": json.dumps({"GRAPEKEY": "leak-" + _SECRET})},
                ensure_ascii=False),
        })
        r = client.get("/api/runtime/tasks/t7542-multi/detail")
        assert r.status_code == 200, r.text
        assert "leak-" + _SECRET not in r.text
        got = _env_extra(r.json())
        assert got["NOTE"] == "ordinary text without structure"
        # Default (env unset): nested JSON containers fail closed to a whole-string placeholder
        assert json.loads(got["WRAP"])["INNER"] == "[REDACTED]"

    def test_multi_level_nested_json_string_with_configured_depth(self, client, monkeypatch):
        monkeypatch.setenv(ENV_REDACT_JSON_DEPTH_ENV, "3")
        _insert_task("t7542-multi-cfg", {
            "WRAP": json.dumps(
                {"INNER": json.dumps({"GRAPEKEY": "leak-" + _SECRET})},
                ensure_ascii=False),
        })
        r = client.get("/api/runtime/tasks/t7542-multi-cfg/detail")
        assert r.status_code == 200, r.text
        assert "leak-" + _SECRET not in r.text
        got = _env_extra(r.json())
        inner = json.loads(json.loads(got["WRAP"])["INNER"])
        assert inner["GRAPEKEY"] == "[REDACTED]"

    def test_list_of_json_strings(self, client):
        _insert_task("t7542-list", {
            "ITEMS": [json.dumps({"GRAFANAKEY": "leak-" + _SECRET}),
                      "plain-item"],
            "GRAFANAKEY": "glsa_" + "c" * 40,
        })
        r = client.get("/api/runtime/tasks/t7542-list/detail")
        assert r.status_code == 200, r.text
        assert "leak-" + _SECRET not in r.text
        got = _env_extra(r.json())
        assert got["ITEMS"][1] == "plain-item"
        assert json.loads(got["ITEMS"][0])["GRAFANAKEY"] == "[REDACTED]"

    def test_malformed_json_string_fails_closed(self, client):
        # 截断（无收尾括号）的 JSON 串仍是凭据载体：不能按普通文本原值回吐
        _insert_task("t7542-malformed", {
            "TRUNCATED": '{"GRAPEKEY":"leak-' + _SECRET + '"',
            "NOTE": "ordinary text without structure",
        })
        r = client.get("/api/runtime/tasks/t7542-malformed/detail")
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        got = _env_extra(r.json())
        assert got["TRUNCATED"] == "[REDACTED]"
        assert got["NOTE"] == "ordinary text without structure"

    def test_json_string_beyond_default_nesting_fails_closed(self, client, monkeypatch):
        # `A` 不是敏感键名：未配置深度上限时嵌套 JSON 容器整串占位，不回显内层值
        monkeypatch.delenv(ENV_REDACT_JSON_DEPTH_ENV, raising=False)
        deep = json.dumps({"A": "leak-" + _SECRET}, ensure_ascii=False)
        for _ in range(2):
            deep = json.dumps({"LEVEL": deep}, ensure_ascii=False)
        _insert_task("t7542-depth", {"DEEP": deep})
        r = client.get("/api/runtime/tasks/t7542-depth/detail")
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        got = _env_extra(r.json())
        assert "[REDACTED]" in got["DEEP"]

    def test_invalid_depth_env_falls_back_to_conservative_placeholder(self, client, monkeypatch):
        monkeypatch.setenv(ENV_REDACT_JSON_DEPTH_ENV, "not-a-number")
        _insert_task("t7542-depth-bad", {
            "WRAP": json.dumps({"INNER": json.dumps({"A": _SECRET})}),
        })
        r = client.get("/api/runtime/tasks/t7542-depth-bad/detail")
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        got = _env_extra(r.json())
        assert json.loads(got["WRAP"])["INNER"] == "[REDACTED]"

    def test_configured_depth_cap_fails_closed(self, client, monkeypatch):
        monkeypatch.setenv(ENV_REDACT_JSON_DEPTH_ENV, "1")
        deep = json.dumps({"A": "leak-" + _SECRET}, ensure_ascii=False)
        for _ in range(2):
            deep = json.dumps({"LEVEL": deep}, ensure_ascii=False)
        _insert_task("t7542-depth-cap", {"DEEP": deep})
        r = client.get("/api/runtime/tasks/t7542-depth-cap/detail")
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        assert "[REDACTED]" in _env_extra(r.json())["DEEP"]

    def test_takeover_context_same_scope(self, client):
        _insert_task("t7542-takeover", {
            "GRAPE_CUSTOM_ENV_ALLOW": json.dumps({"A": _SECRET}),
        }, issue_id="#7542")
        r = client.get("/api/runtime/issues/takeover-context",
                       params={"repo_key": _RK, "issue_number": "7542"})
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        allow = json.loads(_env_extra(r.json())["GRAPE_CUSTOM_ENV_ALLOW"])
        assert allow == {"A": "[REDACTED]"}


def _insert_event(seq, payload, agent_logs, result=""):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, "
            "summary, actor, payload, agent_type, runtime, skill, status, exit_code, "
            "duration, agent_logs, result, created_at, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),"
            "datetime('now'))",
            (seq, _SEQ_PREFIX_REPO, "task_event", "engine", "#7542", "t", "s", "",
             json.dumps(payload, ensure_ascii=False), "coding", "opencode", "coding",
             "completed", 0, 0, json.dumps(agent_logs, ensure_ascii=False), result))
        db.commit()


def _event_detail(seq):
    from fastapi.testclient import TestClient
    from unittest.mock import patch
    from src.api.main import app
    from src.domains.mgmt.auth import grape_account_db
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version

    uid = grape_account_db.create_grape_account("issue7542_user", email=None,
                                                password="***")
    if not isinstance(uid, dict):
        uid = grape_account_db.get_grape_account_by_username("issue7542_user")
    token = create_access_token(uid["id"], uid["username"],
                                get_token_version(uid["id"]))
    with patch("src.api.deps.check_repo_access", return_value=None), \
            patch("src.api.deps.guard_repo_read", return_value=None):
        return TestClient(app).get(f"/api/events/detail/{seq}",
                                   headers={"Authorization": "Bearer " + token})


class TestEventDetailNestedRedaction:
    def test_payload_agent_logs_and_result_nested_json_redacted(self):
        _insert_event(75421, {
            "context": json.dumps({"GRAPEKEY": "leak-" + _SECRET}),
            "dispatch_receipt": {"idempotency_key": "dispatch:dedupe-7542",
                                 "state": "started"},
        }, [{"type": "tool", "ts": "2026-12-19T00:00:00Z",
             "content": json.dumps({"OBS_SECRET_ACCESS_KEY": "leak-" + _SECRET})}],
            result=json.dumps({"GRAPEKEY": "leak-" + _SECRET}))
        r = _event_detail(75421)
        assert r.status_code == 200, r.text
        assert "leak-" + _SECRET not in r.text
        body = r.json()
        assert json.loads(body["payload"]["context"])["GRAPEKEY"] == "[REDACTED]"
        # 顶层契约键不是 env 键：不得被按键名脱敏打码
        assert body["payload"]["dispatch_receipt"]["idempotency_key"] == \
            "dispatch:dedupe-7542"
        assert json.loads(body["agent_logs"][0]["content"])[
            "OBS_SECRET_ACCESS_KEY"] == "[REDACTED]"
        assert json.loads(body["result"])["GRAPEKEY"] == "[REDACTED]"

    def test_bracket_code_result_preserved_and_truncated_json_redacted(self):
        code_result = "[a2a_dispatch_failed] 引擎离线，请重新派发"
        _insert_event(75422, {}, [], result=code_result)
        _insert_event(75423, {}, [],
                      result='{"GRAPEKEY":"leak-' + _SECRET + '"')
        r = _event_detail(75422)
        assert r.status_code == 200, r.text
        assert r.json()["result"] == code_result
        r = _event_detail(75423)
        assert r.status_code == 200, r.text
        assert _SECRET not in r.text
        assert r.json()["result"] == "[REDACTED]"