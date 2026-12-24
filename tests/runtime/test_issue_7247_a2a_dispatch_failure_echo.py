# -*- coding: utf-8 -*-
"""Issue #7247：a2a handoff 派发异常分支回显已创建事件的 seq 与 failure_info。

验收点：
- 派发阶段抛异常时响应保留 event_seq（不再退化为 seq=0）；
- 回显 events.failure_info 六字段：error_type / error_code / retryable /
  manual_redispatch_required / failed_node / suggested_command；
- dispatch_outcome 区分 dispatched_failed 与 not_dispatched；
- suggested_command 是可直接执行的重派入口。
"""
import json
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:issue7247-owner/repo"
_REPO_FULL = "issue7247-owner/repo"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("agent_tasks", "events", "event_skipped", "event_active_guard",
                      "managed_repos", "agent_runtimes"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (_REPO,))
            except Exception:
                pass
        try:
            c.execute("DELETE FROM meta WHERE key IN ('pipeline_mode', 'execution_mode')")
        except Exception:
            pass
        db.commit()


def _seed_managed_repo():
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?, 'issue7247-owner', 'repo', ?)",
                (_REPO, _REPO_FULL))
            db.commit()
        except Exception:
            pass


def _a2a_body():
    return {
        "agent": "coding",
        "payload": {
            "repository": _REPO_FULL,
            "account": _REPO_FULL,
            "issue_number": "7247",
            "context": "issue7247 dispatch exception echo",
            "queue": False,
        },
    }


def _force_engines_offline():
    with db_lock:
        c = db.cursor()
        rows = c.execute("SELECT id, status, healthy FROM agent_runtimes").fetchall()
        c.execute("UPDATE agent_runtimes SET status='offline' WHERE status<>'offline'")
        db.commit()
    return rows


def _restore_engines(rows):
    with db_lock:
        c = db.cursor()
        for rid, status, healthy in rows or []:
            c.execute("UPDATE agent_runtimes SET status=?, healthy=? WHERE id=?",
                      (status, healthy, rid))
        db.commit()


def _event(seq):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT seq, status, failed_node, failure_info FROM events WHERE seq=?",
            (int(seq),)).fetchone()


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    _clean()
    _seed_managed_repo()
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    monkeypatch.delenv("DEVOPS_EXECUTION_MODE", raising=False)
    _prev = _force_engines_offline()
    yield
    _restore_engines(_prev)
    _clean()


def test_dispatch_exception_echoes_event_seq_and_failure_info():
    """派发启动异常：响应带 event_seq + failure_info 六字段 + 可执行重派命令。"""
    from fastapi.testclient import TestClient
    from src.api.main import app

    with patch("src.domains.runtime.engine.engine_select.pick_engine",
               side_effect=RuntimeError("模拟派发启动异常")):
        r = TestClient(app).post("/api/a2a", json=_a2a_body())

    assert r.status_code == 200, r.text
    body = r.json()
    seq = int(body.get("event_seq") or 0)
    assert seq > 0, body
    assert body.get("seq") == seq, body
    assert body.get("status") == "failed", body
    assert body.get("dispatch_outcome") == "dispatched_failed", body
    assert body.get("event", {}).get("seq") == seq, body
    assert body.get("event", {}).get("status") == "failed", body

    fi = body.get("failure_info") or {}
    assert fi.get("error_type") == "a2a_dispatch_exception", fi
    assert fi.get("error_code") == "a2a_dispatch_exception", fi
    assert isinstance(fi.get("retryable"), bool), fi
    assert fi.get("manual_redispatch_required") is True, fi
    assert fi.get("failed_node") == "coding", fi

    expected_cmd = f"POST /api/events/{seq}/redispatch (operation_id=events_redispatch)"
    assert fi.get("suggested_command") == expected_cmd, fi
    assert body.get("suggested_command") == expected_cmd, body
    assert body.get("failed_node") == "coding", body

    row = _event(seq)
    assert row is not None and row[1] == "failed", row
    stored_fi = json.loads(row[3] or "{}")
    assert stored_fi.get("error_code") == "a2a_dispatch_exception", stored_fi
    assert stored_fi.get("suggested_command") == expected_cmd, stored_fi


def test_no_created_event_reports_not_dispatched():
    """未创建事件（派发结果 seq=0）→ dispatch_outcome=not_dispatched，无 event_seq。"""
    from src.domains.runtime.routes.webhook import _augment_a2a_dispatch_response

    out = _augment_a2a_dispatch_response(
        {"status": "failed", "seq": 0, "agent": "coding"}, "coding", "7247",
        repo_key=_REPO)
    assert out["dispatch_outcome"] == "not_dispatched", out
    assert "event_seq" not in out and "event" not in out, out
    assert out["handoff_result"] == "failed", out


def test_startup_exception_before_event_returns_failed_not_dispatched():
    """事件创建前抛启动异常（seq=0）仍回 failed + not_dispatched，不得退化为 ok。"""
    from fastapi.testclient import TestClient
    from src.api.main import app

    with patch("src.domains.runtime.event_store.append_event",
               side_effect=RuntimeError("模拟事件创建前启动异常")):
        r = TestClient(app).post("/api/a2a", json=_a2a_body())

    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("status") == "failed", body
    assert body.get("dispatch_outcome") == "not_dispatched", body
    assert body.get("handoff_result") == "failed", body
    assert body.get("error_code") == "a2a_dispatch_exception", body
    assert "event_seq" not in body and "event" not in body, body

def test_no_engine_failure_echoes_failure_info_with_redispatch_command():
    """非启动异常路径（no-engine，走 _dispatch_fail_diag）：failure_info 六字段齐全。"""
    from fastapi.testclient import TestClient
    from src.api.main import app

    with patch("src.domains.runtime.engine.engine_select.pick_engine",
               return_value=None):
        r = TestClient(app).post("/api/a2a", json=_a2a_body())

    assert r.status_code == 200, r.text
    body = r.json()
    seq = int(body.get("event_seq") or 0)
    assert seq > 0, body
    assert body.get("status") == "failed", body
    assert body.get("dispatch_outcome") == "dispatched_failed", body

    expected_cmd = f"POST /api/events/{seq}/redispatch (operation_id=events_redispatch)"
    fi = body.get("failure_info") or {}
    assert fi.get("error_code") == "a2a_no_available_engine", fi
    assert isinstance(fi.get("retryable"), bool), fi
    assert fi.get("manual_redispatch_required") is True, fi
    assert fi.get("failed_node") == "coding", fi
    assert fi.get("suggested_command") == expected_cmd, fi
    assert body.get("suggested_command") == expected_cmd, body

    row = _event(seq)
    assert row is not None and row[1] == "failed", row
    stored_fi = json.loads(row[3] or "{}")
    assert stored_fi.get("manual_redispatch_required") is True, stored_fi
    assert stored_fi.get("suggested_command") == expected_cmd, stored_fi
