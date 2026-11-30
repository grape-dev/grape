"""Issue #5129：a2a handoff 锚点放宽为 issue_number / pr_number 至少其一。

验收：
- PR 无关联 Issue、仅带有效 pr_number → 放行，事件按 PR 维度（#pr_<n>）落库，
  payload.issue_number 为空（不伪造）；
- issue_number / pr_number 均缺失 → 可读 4xx + 降级指引；
- PR 锚点路径复用活跃事件防回声（同锚点+agent+context 不重复建事件）；
- issue_number 既有路径行为不变。
"""
import json
from unittest import mock

import pytest

from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY


class TestA2APrAnchor5129(A2AGuardTestBase):

    def _pr_body(self, pr, context="PR 锚点测试", agent="coding"):
        return {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "pr_number": str(pr),
                "context": context,
            },
        }

    def _event_row(self, seq):
        with db_lock:
            return db.cursor().execute(
                "SELECT issue_id, entity_type, payload FROM events WHERE seq=?",
                (seq,)).fetchone()

    def test_pr_number_alone_creates_pr_dimension_event(self):
        client = self._setup()
        with mock.patch(
                "src.domains.runtime.engine.repogit.resolve_pr_head_from_api",
                return_value={"sha": "", "ref": "", "reason": "test"}):
            resp = client.post("/api/a2a", json=self._pr_body(901))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data

        row = self._event_row(data["seq"])
        assert row is not None
        issue_id, entity_type, raw_payload = row
        assert issue_id == "#pr_901"
        assert entity_type == "pull_request"
        payload = json.loads(raw_payload or "{}")
        assert not payload.get("issue_number")
        assert payload.get("pr_number") == "901"

    def test_missing_both_anchors_returns_readable_4xx(self):
        client = self._setup()
        resp = client.post("/api/a2a", json={
            "agent": "coding",
            "payload": {"repository": "owner/repo", "account": "owner/repo"},
        })
        assert resp.status_code == 400, resp.text
        detail = resp.json().get("detail") or {}
        message = str(detail.get("message") or "")
        assert "issue_number" in message and "pr_number" in message, message
        assert "missing issue_number in payload" not in message
        assert detail.get("error_code") == "A2A_MISSING_ANCHOR", detail
        assert detail.get("details", {}).get("hint"), detail
        with db_lock:
            cnt = db.cursor().execute(
                "SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type='a2a_event'",
                (REPO_KEY,)).fetchone()[0]
        assert cnt == 0

    def test_pr_anchor_reuses_active_event_dedupe(self):
        client = self._setup()
        context = "PR 锚点去重"
        seq = self._seed_event(agent="coding", status="running",
                               issue_id="#pr_902")
        # 对齐 context 键，命中同锚点活跃事件
        with db_lock:
            db.cursor().execute(
                "UPDATE events SET payload=? WHERE seq=?",
                (json.dumps({"issue_number": "", "pr_number": "902",
                             "context": context}), seq))
            db.commit()
        resp = client.post("/api/a2a", json=self._pr_body(902, context=context))
        # A14 兼容口径（平台 2026-11-30 裁决）：duplicate_a2a 保持历史 HTTP 200，
        # 幂等重复按「已交办」处理，机器归因读 reason_code。
        assert resp.status_code == 200, resp.text
        assert resp.json().get("skipped") == "duplicate_a2a", resp.text
        with db_lock:
            cnt = db.cursor().execute(
                "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=? "
                "AND event_type='a2a_event'", (REPO_KEY, "#pr_902")).fetchone()[0]
        assert cnt == 1, "PR 锚点重复交办不得新增事件"

    def test_issue_number_path_unchanged(self):
        client = self._setup()
        resp = client.post("/api/a2a", json={
            "agent": "coding",
            "payload": {"repository": "owner/repo", "account": "owner/repo",
                        "issue_number": "5", "pr_number": "903",
                        "context": "既有 Issue 路径回归"},
        })
        assert resp.status_code == 200, resp.text
        data = resp.json()
        row = self._event_row(data["seq"])
        assert row[0] == "#5"
        assert row[1] in ("", "issue")
        payload = json.loads(row[2] or "{}")
        assert payload.get("issue_number") == "5"
        assert payload.get("pr_number") == "903"


def _load_a2a_handoff_schema():
    import os
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    with open(os.path.join(root, "contracts", "a2a_handoff.schema.json"),
              encoding="utf-8") as f:
        return json.load(f)


def test_contract_accepts_pr_only_anchor():
    """Issue #5129 发布契约：payload.required 放宽为 repository + 至少一个锚点。"""
    jsonschema = pytest.importorskip("jsonschema")
    schema = _load_a2a_handoff_schema()
    # 仅 pr_number（PR 无关联 Issue 的合法请求）必须过契约校验
    jsonschema.validate({"agent": "coding",
                         "payload": {"repository": "o/r", "pr_number": "123"}},
                        schema)
    jsonschema.validate({"agent": "coding",
                         "payload": {"repository": "o/r", "pr_number": 123}},
                        schema)
    # issue_number / pr_number 同在仍合法
    jsonschema.validate({"agent": "coding",
                         "payload": {"repository": "o/r", "issue_number": "5",
                                     "pr_number": "5"}},
                        schema)


def test_contract_rejects_missing_anchor_and_repository():
    """Issue #5129 发布契约：无任何锚点仍需拒绝。"""
    jsonschema = pytest.importorskip("jsonschema")
    schema = _load_a2a_handoff_schema()
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"agent": "coding",
                             "payload": {"repository": "o/r"}}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"agent": "coding",
                             "payload": {"pr_number": "123"}}, schema)
