"""Issue #6871：A2A 状态门拒绝统一为 HTTP 200 + 结构化 skipped，且 skipped 白名单。

验收覆盖：
- ``issue_closed`` / ``task_cancelled`` / ``issue_closed_prematurely`` 同构：HTTP 200、
  ``ok=false``、``skipped=<reason>``、``handoff_result=rejected``、``retryable=false``；
- 派发前状态预检命中即不建事件（event_skipped 留痕）；
- ``skipped`` 为封闭枚举：直接构造 / 动态取值 / 排队回执都必须落在 schema enum，
  未登记取值按失败信封收口（HTTP 500 + failed），原始值只出现在 ``detail.skipped_raw``。
"""
import ast
import json
import pathlib

from starlette.responses import JSONResponse

from src.api.a2a_dispatch_idempotency import ISSUE_TASK_BLOCK_CODES
from src.domains.runtime.routes import webhook as wh
from src.kernel.a2a_skip_contract import (
    A2A_SKIP_REASONS,
    A2A_UNREGISTERED_SKIP_REASON,
    is_registered_skip_reason,
    normalize_skip_reason,
)
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

ISSUE_NUMBER = 5
STATE_GATE_CODES = ("issue_closed", "task_cancelled", "issue_closed_prematurely")

_SCHEMA_PATH = (pathlib.Path(__file__).resolve().parents[2]
                / "contracts" / "a2a_handoff_response.schema.json")
SCHEMA_SKIP_ENUM = frozenset(
    json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    ["properties"]["skipped"]["enum"])


def _clean_issue_rows():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO_KEY, ISSUE_NUMBER))
        db.commit()


def _seed_issue(status: str, completed_reason: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, completed_reason) VALUES (0, 'tester', ?, ?, 'state-gate', ?, ?)",
            (REPO_KEY, ISSUE_NUMBER, status, completed_reason))
        db.commit()


def _body(agent="coding"):
    return {
        "agent": agent,
        "payload": {"repository": "owner/repo", "account": "owner/repo",
                    "issue_number": str(ISSUE_NUMBER),
                    "context": "state gate contract"},
    }


def _watchdog_reasons():
    from src.api import watchdog_redispatch_guard as wg
    from src.api.pipeline_constants import QA_INFRA_ERROR_RETRY_REASON
    return {
        wg.PIPELINE_TERMINAL_REASON,
        wg.DELIVERY_TERMINAL_REASON,
        wg.REDISPATCH_LIMIT_REASON,
        wg.CONTEXT_EMPTY_REASON,
        QA_INFRA_ERROR_RETRY_REASON,
    }


def _bytes_body(resp):
    raw = resp.body
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw = bytes(raw).decode("utf-8")
    return json.loads(raw)


class TestSkipEnum:
    def test_schema_enum_matches_contract_module(self):
        assert SCHEMA_SKIP_ENUM == A2A_SKIP_REASONS, (
            SCHEMA_SKIP_ENUM ^ A2A_SKIP_REASONS)

    def test_reason_codes_table_is_inside_the_enum(self):
        assert set(wh._A2A_SKIP_REASON_CODES) <= A2A_SKIP_REASONS
        assert set(ISSUE_TASK_BLOCK_CODES) <= A2A_SKIP_REASONS

    def test_watchdog_redispatch_reasons_are_registered(self):
        for reason in _watchdog_reasons():
            assert reason in A2A_SKIP_REASONS, reason
            assert reason in SCHEMA_SKIP_ENUM, reason

    def test_state_gate_codes_are_registered(self):
        for code in STATE_GATE_CODES:
            assert is_registered_skip_reason(code)

    def test_literal_skip_codes_in_response_builders_are_registered(self):
        with open(wh.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        skip_response_args = set()
        dict_literals = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.args:
                func = node.func
                name = (func.attr if isinstance(func, ast.Attribute)
                        else getattr(func, "id", ""))
                if name == "_a2a_skip_response" and isinstance(node.args[0], ast.Constant):
                    value = node.args[0].value
                    if isinstance(value, str):
                        skip_response_args.add(value)
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant) and key.value == "skipped"
                            and isinstance(value, ast.Constant)
                            and isinstance(value.value, str)):
                        dict_literals.add(value.value)
        literals = skip_response_args | dict_literals
        assert skip_response_args, "扫描未取到任何字面量跳过码，AST 扫描可能失效"
        assert dict_literals, "扫描未取到任何直接构造的跳过码，AST 扫描可能失效"
        assert literals <= A2A_SKIP_REASONS, sorted(literals - A2A_SKIP_REASONS)

    def test_registered_code_with_whitespace_is_normalized(self):
        assert normalize_skip_reason(" issue_closed ") == "issue_closed"
        resp = wh._a2a_skip_response(" issue_closed ", agent="coding")
        data = json.loads(resp.body)
        assert resp.status_code == 200, data
        assert data["skipped"] == "issue_closed"
        assert data["skipped"] in SCHEMA_SKIP_ENUM

    def test_unregistered_code_fails_closed(self):
        resp = wh._a2a_skip_response("not_a_registered_skip", agent="coding")
        data = json.loads(resp.body)
        assert resp.status_code == 500, data
        assert data["ok"] is False
        assert data["status"] == "failed"
        assert data["handoff_result"] == "failed"
        assert data["retryable"] is True
        assert data["queue"] is False
        assert data["reason_code"] == A2A_UNREGISTERED_SKIP_REASON
        assert data["skipped"] == A2A_UNREGISTERED_SKIP_REASON
        assert data["detail"]["skipped_raw"] == "not_a_registered_skip"
        # 原始取值不得作为 skipped 透传（否则下游会当成「无需派发」永久丢单）。
        assert "not_a_registered_skip" not in json.dumps(data["skipped"])


class TestDirectConstructionEnum:
    """直接构造 / 动态取值的响应出口同样收敛进封闭枚举。"""

    def test_dispatch_result_unknown_skip_fails_closed(self):
        resp = wh._augment_a2a_dispatch_response(
            {"status": "skipped", "seq": 0, "skipped": "dynamic_unknown_reason"},
            "coding", ISSUE_NUMBER)
        assert isinstance(resp, JSONResponse)
        data = _bytes_body(resp)
        assert resp.status_code == 500, data
        assert data["skipped"] == A2A_UNREGISTERED_SKIP_REASON
        assert data["handoff_result"] == "failed"
        assert data["retryable"] is True
        assert data["detail"]["skipped_raw"] == "dynamic_unknown_reason"

    def test_dispatch_result_watchdog_skip_passes_through(self):
        for reason in _watchdog_reasons():
            out = wh._augment_a2a_dispatch_response(
                {"status": "skipped", "seq": 0, "skipped": reason},
                "coding", ISSUE_NUMBER)
            assert isinstance(out, dict), reason
            assert out["skipped"] == reason
            assert out["skipped"] in SCHEMA_SKIP_ENUM

    def test_dict_literal_unknown_skip_fails_closed(self):
        content = {"status": "ok", "skipped": "dynamic_unknown_reason"}
        failed = wh._a2a_close_skip_enum(content, path="test")
        assert failed is True
        assert content["skipped"] == A2A_UNREGISTERED_SKIP_REASON
        assert content["detail"]["skipped_raw"] == "dynamic_unknown_reason"

    def test_queued_receipt_is_in_enum(self):
        resp = wh._queued_a2a_response("coding", ISSUE_NUMBER, reason="downstream_running")
        data = _bytes_body(resp)
        assert data["skipped"] == "queued"
        assert data["skipped"] in SCHEMA_SKIP_ENUM


class TestStateGateEnvelope(A2AGuardTestBase):
    def setup_method(self, method):
        _clean_issue_rows()

    def teardown_method(self):
        _clean_issue_rows()
        super().teardown_method()

    def _post(self, status: str, completed_reason: str = ""):
        _clean_issue_rows()
        _seed_issue(status, completed_reason)
        return self._setup().post("/api/a2a", json=_body())

    def test_issue_closed_returns_structured_skipped(self):
        resp = self._post("completed", "issue_closed")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "issue_closed"
        assert data["ok"] is False
        assert data["handoff_result"] == "rejected"
        assert data["retryable"] is False and data["queue"] is False
        assert data["reason"] and data["hint"]
        assert self._events_for("coding") == [], "关闭 Issue 不得创建新任务"
        assert any(r[0] == "issue_closed" for r in self._skips_for())

    def test_task_cancelled_is_isomorphic_to_issue_closed(self):
        cancelled = self._post("cancelled", "user_cancelled")
        assert cancelled.status_code == 200, cancelled.text
        closed = self._post("completed", "issue_closed")
        assert closed.status_code == 200, closed.text
        cancelled_data = cancelled.json()
        closed_data = closed.json()
        assert cancelled_data["skipped"] == "task_cancelled"
        for key in ("ok", "handoff_result", "retryable", "queue", "status"):
            assert cancelled_data[key] == closed_data[key], (key, cancelled_data, closed_data)
        assert cancelled_data["reason"] and closed_data["reason"]

    def test_status_gate_precheck_leaves_no_event(self):
        for status, reason, skip in (("completed", "issue_closed", "issue_closed"),
                                     ("cancelled", "user_cancelled", "task_cancelled")):
            resp = self._post(status, reason)
            assert resp.status_code == 200, (status, resp.text)
            assert resp.json()["skipped"] == skip
            assert self._events_for("coding") == [], status
            assert any(r[0] == skip for r in self._skips_for()), status