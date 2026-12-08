# -*- coding: utf-8 -*-
"""Issue #6003：A2A dispatch 阶段失败自动补偿 + handoff 入口必填字段校验。

覆盖验收：
1. payload 缺必填字段（account/context）→ 400 字段级可读错误，不创建事件；
2. dispatch 失败 → 按 idempotency_key 自动补偿恰好一次，补偿成功事件继续
   running 并由下游正常收敛 completed；
3. 补偿用尽仍失败 → result/failure_info 落 phase=dispatch、异常摘要、
   「需人工重派」标记与建议命令。
"""
import asyncio
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:issue6003-owner/repo"
_REPO_FULL = "issue6003-owner/repo"
_BOT_TOKEN = "issue6003_bot_token"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "managed_repos",
                  "issue", "event_active_guard"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
            except Exception:
                pass
        db.commit()


def _seed_repo():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, bot_gitcode_token) "
            "VALUES (?, 'issue6003-owner', 'repo', ?, ?)",
            (_REPO, _REPO_FULL, _BOT_TOKEN))
        db.commit()


def _mk_event(status="running", payload=None) -> int:
    from src.api.event_store import append_event
    return append_event(
        repo_key=_REPO, event_type="a2a_event", title="issue6003-test",
        issue_id="#7", source="a2a", agent_type="coding", actor="tester",
        summary="issue6003 fixture", payload=payload or {}, status=status,
        scene_id="", entity_type="",
    )


def _row(seq):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, exit_code, result, payload, failure_info "
            "FROM events WHERE seq=?", (seq,)).fetchone()


def _payload_of(row):
    try:
        data = json.loads(row[3] or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _failure_of(row):
    try:
        data = json.loads(row[4] or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _event_count(repo_key=_REPO):
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?",
                         (repo_key,)).fetchone()[0]


class TestEntryValidation:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        _seed_repo()
        yield
        _clean()

    def test_missing_account_and_context_returns_field_level_error(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.post("/api/a2a", headers={"Authorization": f"Bearer {_BOT_TOKEN}"},
                        json={"agent": "coding", "payload": {
                            "repository": _REPO_FULL,
                            "issue_number": "7",
                        }})
        assert r.status_code == 400, r.text
        body = r.json()
        missing = (body.get("missing_fields")
                   or (body.get("detail") or {}).get("missing_fields") or [])
        fields = {m.get("field") for m in missing}
        assert {"account", "context"} <= fields, body
        for m in missing:
            assert m.get("reason"), m
        assert _event_count() == 0, "缺字段不得创建半成品事件"

    def test_complete_payload_passes_validation(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.post("/api/a2a", headers={"Authorization": f"Bearer {_BOT_TOKEN}"},
                        json={"agent": "coding", "payload": {
                            "repository": _REPO_FULL,
                            "account": "tester",
                            "issue_number": "7",
                            "context": "issue6003 入口校验",
                        }})
        assert r.status_code == 200, r.text


def _handoff_event(seq, idem="issue6003-idem"):
    from src.api.event_bus import GrapeEvent, EventDomain
    return GrapeEvent(
        domain=EventDomain.AGENT, type="agent/handoff",
        repo_key=_REPO, issue_id="#7", agent_type="coding", seq=seq,
        payload={
            "target_agent": "coding", "node_id": "coding", "scene_id": "default",
            "evt": {"type": "a2a_event", "ref_seq": 0,
                    "payload": {"idempotency_key": idem, "context": "c"}},
        },
    )


class TestDispatchCompensation:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_failure_then_compensation_success_keeps_event_alive(self):
        from unittest.mock import patch
        from src.api.a2a_dispatch import _on_handoff_dispatch
        from src.api.event_store import update_event_complete
        seq = _mk_event(payload={"idempotency_key": "issue6003-idem-success"})
        ev = _handoff_event(seq, idem="issue6003-idem-success")
        calls = {"n": 0}

        async def _fake_dispatch(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"status": "failed", "node": "coding", "error": "transient boom"}
            return {"status": "dispatched", "node": "coding", "mode": "emit"}

        with patch("src.api.pipeline_executor.dispatch_node", side_effect=_fake_dispatch):
            asyncio.run(_on_handoff_dispatch(ev))

        row = _row(seq)
        assert calls["n"] == 2, "失败后必须自动补偿恰好一次"
        assert row[0] == "running", f"补偿成功不得判 failed，实际 {row[0]}"
        marker = _payload_of(row).get("_a2a_dispatch_compensation") or {}
        assert marker.get("attempts") == 1, marker
        assert marker.get("idempotency_key") == "issue6003-idem-success", marker
        assert marker.get("outcome") == "dispatched", marker

        # 下游领取并正常收敛 completed。
        update_event_complete(seq, "completed", exit_code=0, result="downstream done")
        assert _row(seq)[0] == "completed"

    def test_exception_then_compensation_success_keeps_event_alive(self):
        from unittest.mock import patch
        from src.api.a2a_dispatch import _on_handoff_dispatch
        seq = _mk_event(payload={"idempotency_key": "issue6003-idem-exc"})
        ev = _handoff_event(seq, idem="issue6003-idem-exc")
        calls = {"n": 0}

        async def _fake_dispatch(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("dispatch exploded")
            return {"status": "dispatched", "node": "coding", "mode": "emit"}

        with patch("src.api.pipeline_executor.dispatch_node", side_effect=_fake_dispatch):
            asyncio.run(_on_handoff_dispatch(ev))

        row = _row(seq)
        assert calls["n"] == 2, "异常路径同样自动补偿恰好一次"
        assert row[0] == "running", row
        marker = _payload_of(row).get("_a2a_dispatch_compensation") or {}
        assert marker.get("outcome") == "dispatched", marker

    def test_compensation_exhausted_writes_manual_redispatch_diagnostics(self):
        from unittest.mock import patch
        from src.api.a2a_dispatch import _on_handoff_dispatch
        seq = _mk_event(payload={"idempotency_key": "issue6003-idem-fail"})
        ev = _handoff_event(seq, idem="issue6003-idem-fail")
        calls = {"n": 0}

        async def _fake_dispatch(**kwargs):
            calls["n"] += 1
            return {"status": "failed", "node": "coding",
                    "error": f"persistent boom #{calls['n']}"}

        with patch("src.api.pipeline_executor.dispatch_node", side_effect=_fake_dispatch):
            asyncio.run(_on_handoff_dispatch(ev))

        row = _row(seq)
        assert calls["n"] == 2, "两次均失败：首派 + 一次补偿"
        assert row[0] == "failed", row
        result = row[2] or ""
        assert "persistent boom" in result, result
        assert "需人工重派" in result, result
        assert "自动补偿已用尽" in result, result
        assert "补偿失败" in result, result
        assert "persistent boom #2" in result, result
        assert f"/api/events/{seq}/redispatch" in result, result
        fi = _failure_of(row)
        assert fi.get("phase") == "dispatch", fi
        assert "persistent boom" in (fi.get("message") or ""), fi
        assert fi.get("manual_redispatch_required") is True, fi
        assert fi.get("compensation_attempted") is True, fi
        assert fi.get("compensation_exhausted") is True, fi
        assert f"/api/events/{seq}/redispatch" in (fi.get("suggested_command") or ""), fi
        marker = _payload_of(row).get("_a2a_dispatch_compensation") or {}
        assert marker.get("attempts") == 1, marker
        assert marker.get("outcome") == "failed", marker

    def test_blocked_path_does_not_claim_compensation_exhausted(self):
        """blocked/unknown 未尝试补偿：保留人工重派，但不得声称「自动补偿已用尽」。"""
        from unittest.mock import patch
        from src.api.a2a_dispatch import _on_handoff_dispatch
        seq = _mk_event(payload={"idempotency_key": "issue6003-idem-blocked"})
        ev = _handoff_event(seq, idem="issue6003-idem-blocked")
        calls = {"n": 0}

        async def _fake_dispatch(**kwargs):
            calls["n"] += 1
            return {"status": "blocked", "node": "coding", "reason": "node gate closed"}

        with patch("src.api.pipeline_executor.dispatch_node", side_effect=_fake_dispatch):
            asyncio.run(_on_handoff_dispatch(ev))

        row = _row(seq)
        assert calls["n"] == 1, "blocked 路径不得尝试自动补偿"
        assert row[0] == "failed", row
        result = row[2] or ""
        assert "需人工重派" in result, result
        assert "未尝试自动补偿" in result, result
        assert "自动补偿已用尽" not in result, result
        fi = _failure_of(row)
        assert fi.get("manual_redispatch_required") is True, fi
        assert not fi.get("compensation_attempted"), fi
        assert not fi.get("compensation_exhausted"), fi
        assert not _payload_of(row).get("_a2a_dispatch_compensation"), row

    def test_compensation_claim_is_atomic_on_reentry(self):
        """同一事件重复进入只有第一次 claim 成功，保证恰好一次补偿。"""
        from src.domains.runtime.engine.a2a_dispatch_compensate import (
            claim_dispatch_compensation)
        seq = _mk_event(payload={"idempotency_key": "issue6003-idem-reentry"})
        first = claim_dispatch_compensation(seq, "issue6003-idem-reentry")
        second = claim_dispatch_compensation(seq, "issue6003-idem-reentry")
        assert first and first.get("attempts") == 1, first
        assert second is None, second
        marker = _payload_of(_row(seq)).get("_a2a_dispatch_compensation") or {}
        assert marker.get("attempts") == 1, marker
