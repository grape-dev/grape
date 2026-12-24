# -*- coding: utf-8 -*-
"""Issue #6129：普通 Issue 末节点收口不再恒打 org aggregate skipped WARNING。

覆盖三条路径：
- 普通单本（非组织聚合）收口：返回 not_org_aggregate，不产生聚合 WARNING；
- 组织聚合节点但无聚合批次：按普通单本收口，静默；
- 确属聚合重排（payload aggregate_recheck/round）却丢失 dispatch_id：
  返回独立 reason 并打 ERROR，可与普通路径区分；
- 聚合重排正常路径：dispatch_id 可取到、批次终态时正常 finalized。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import src.domains.runtime.issues_center as issues_center
import src.domains.mgmt.pipeline_config as pipeline_config
import src.api.session_store as session_store
import src.domains.mgmt.public as mgmt_public
import src.domains.runtime.engine.service as engine_service
from src.domains.runtime.engine.service import (
    _auto_advance_after_complete,
    _finalize_org_aggregate_on_complete,
)


REPO = "gitcode:issue6129/repo"
ISSUE_ID = "#6129"


class _FakeLog:
    def __init__(self):
        self.calls = []

    def _record(self, level, msg):
        self.calls.append((level, str(msg)))

    def debug(self, msg, *a, **kw):
        self._record("debug", msg)

    def info(self, msg, *a, **kw):
        self._record("info", msg)

    def warning(self, msg, *a, **kw):
        self._record("warning", msg)

    def error(self, msg, *a, **kw):
        self._record("error", msg)

    def levels(self):
        return [level for level, _ in self.calls]


def _task(agent="sre"):
    return {"id": "t_6129", "repo_key": REPO, "issue_id": ISSUE_ID,
            "agent_type": agent, "event_seq": 1, "account": "issue6129-owner"}


def _plain_transition(agent="sre"):
    return {"node": {"id": "sre", "tag": "sre", "skill": "sre-cli",
                     "next": "done", "handoff": "complete"},
            "next_node": None, "next_id": "done", "next_role": "done",
            "terminal": True, "handoff": "complete"}


def _aggregate_transition():
    return {"node": {"id": "org_aggregate", "tag": "qa",
                     "skill": "org-aggregate-cli", "next": "done",
                     "handoff": "complete"},
            "next_node": None, "next_id": "done", "next_role": "done",
            "terminal": True, "handoff": "complete"}


def test_ordinary_single_not_org_aggregate_no_warning(monkeypatch):
    fake_log = _FakeLog()
    monkeypatch.setattr(engine_service, "log", fake_log)
    monkeypatch.setattr(engine_service, "_aggregate_event_payload",
                        lambda task: {})

    out = _finalize_org_aggregate_on_complete(_task(), _plain_transition())

    assert out["action"] == "not_org_aggregate"
    assert "warning" not in fake_log.levels()
    assert "error" not in fake_log.levels()


def test_aggregate_node_without_batch_is_not_org_aggregate(monkeypatch):
    fake_log = _FakeLog()
    monkeypatch.setattr(engine_service, "log", fake_log)
    monkeypatch.setattr(engine_service, "_aggregate_event_payload",
                        lambda task: {})

    out = _finalize_org_aggregate_on_complete(_task("qa"), _aggregate_transition())

    assert out["action"] == "not_org_aggregate"
    assert "warning" not in fake_log.levels()
    assert "error" not in fake_log.levels()


def test_aggregate_recheck_missing_dispatch_logs_error(monkeypatch):
    fake_log = _FakeLog()
    monkeypatch.setattr(engine_service, "log", fake_log)
    monkeypatch.setattr(engine_service, "_aggregate_event_payload",
                        lambda task: {"aggregate_recheck": True})
    monkeypatch.setattr(engine_service, "_aggregate_dispatch_ref",
                        lambda task: "")

    out = _finalize_org_aggregate_on_complete(_task("qa"), _aggregate_transition())

    assert out["action"] == "skipped"
    assert out["reason"] == "aggregate_dispatch_ref_missing"
    assert "error" in fake_log.levels()
    assert "warning" not in fake_log.levels()


def test_aggregate_recheck_with_dispatch_finalizes(monkeypatch):
    fake_log = _FakeLog()
    monkeypatch.setattr(engine_service, "log", fake_log)
    monkeypatch.setattr(engine_service, "_aggregate_event_payload",
                        lambda task: {"aggregate_recheck": True,
                                      "dispatch_id": "uuid-6129"})
    monkeypatch.setattr(engine_service, "_aggregate_dispatch_ref",
                        lambda task: "uuid-6129")
    monkeypatch.setattr(mgmt_public, "get_org_dispatch_snapshot",
                        lambda dispatch_id: {"status": "completed",
                                             "targets": []})
    monkeypatch.setattr(mgmt_public, "org_dispatch_terminal_statuses",
                        lambda: ("completed",))
    monkeypatch.setattr(
        issues_center, "finalize_org_issue_aggregation",
        lambda snap, targets, status: {"action": "finalized",
                                       "issue_status": "pending_review"})

    out = _finalize_org_aggregate_on_complete(_task("qa"), _aggregate_transition())

    assert out["action"] == "finalized"
    assert out["issue_status"] == "pending_review"
    assert "error" not in fake_log.levels()
    assert "warning" not in fake_log.levels()


def test_ordinary_terminal_auto_advance_pending_review_no_warning(monkeypatch):
    fake_log = _FakeLog()
    monkeypatch.setattr(engine_service, "log", fake_log)
    monkeypatch.setattr(engine_service, "_aggregate_event_payload",
                        lambda task: {})
    monkeypatch.setattr(pipeline_config, "get_pipeline_transition",
                        lambda *a, **kw: _plain_transition())
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda *a, **kw: None)
    monkeypatch.setattr(session_store, "get_issue_stage",
                        lambda *a, **kw: {"stage": "sre"})
    stage_sets = []
    monkeypatch.setattr(
        session_store, "set_issue_stage",
        lambda repo_key, issue_id, st, owner, **kw: stage_sets.append((st, owner)))

    out = _auto_advance_after_complete(_task("sre"))

    assert out["action"] == "pending_review"
    assert stage_sets == [("pending_review", "sre")]
    assert "warning" not in fake_log.levels(), \
        "普通单本末节点收口不得再打组织聚合 skipped WARNING"