"""Issue #7006：自动 requeue 后重签任务级 token，失败无废 token 起跑，runtime_blocked 可归因。

三条路径：
- 重签成功：terminate 吊销旧 tk_ 后换发新 tk_ 并回写快照；
- 重签失败：清空快照 token，token_reissued=False；执行侧上下文完整则自愈，缺失则不带
  废 token 起跑，首个平台调用失败即归因；
- runtime_blocked 归因：实际出现的平台错误码/CLI 子命令 + HTTP 状态（不合成）。
"""
import json
import os
import sys
from datetime import datetime, timezone

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.domains.runtime.engine import takeover as svc
from src.domains.runtime.engine import service
from src.domains.runtime.engine import stall_observe as so
from src.kernel.auth_sdk.auth_token import (
    issue_session_token, verify_session_token)
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:issue7006/requeue-token"
TASK = "t_i7006_requeue_token"
SEQ = 970061


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM agent_tasks WHERE id=?", (TASK,)),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM session_api_tokens WHERE session_key=?", (TASK,)),
            ("DELETE FROM takeover_sessions WHERE task_id=?", (TASK,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed_task():
    old = issue_session_token(session_key=TASK, repo_key=REPO, agent_type="qa")
    env = {"GRAPE_SESSION_TOKEN": old, "GRAPE_WORK_BRANCH": "weekly-mys"}
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, status, prompt, cwd, env_extra, issue_id, event_seq, "
            "started_at, errors, attempts, created_at) "
            "VALUES (?,?,?,?,?, 'running', 'x', '', ?, '#7006', ?, ?, NULL, 1, ?)",
            (TASK, "sess-" + TASK, 3, REPO, "qa", json.dumps(env), SEQ,
             datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        db.commit()
    return old


def _snapshot_env():
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    return decrypt_env_extra(row[0]) if row and row[0] else {}


class TestReissueSuccess:
    def test_terminate_reissues_valid_token_and_writes_snapshot(self):
        old = _seed_task()
        out = svc.terminate_for_requeue(TASK, reason="no_progress_requeue", actor="test")

        assert out["worker_token_revoked"] is True
        assert out["token_reissued"] is True
        assert verify_session_token(old) is None, "旧 token 必须即时失效"
        new = _snapshot_env().get("GRAPE_SESSION_TOKEN")
        assert new and new != old
        assert verify_session_token(new) is not None, "快照必须持有可用新 tk_"


class TestReissueFailureClearsAndReports:
    def test_reissue_failure_clears_snapshot_token(self, monkeypatch):
        _seed_task()
        monkeypatch.setattr(service, "sync_task_session_token", lambda *a, **k: "")

        out = svc.terminate_for_requeue(TASK, reason="no_progress_requeue", actor="test")

        assert out["token_reissued"] is False
        # 清空结果如实回报，不再固定按「已清空」记账
        assert out["token_snapshot"] == "cleared"
        env = _snapshot_env()
        assert not env.get("GRAPE_SESSION_TOKEN"), "重签失败必须清空快照 token"
        # 其它环境变量不得被抹平
        assert env.get("GRAPE_WORK_BRANCH") == "weekly-mys"
        with db_lock:
            row = db.cursor().execute(
                "SELECT errors FROM agent_tasks WHERE id=?", (TASK,)).fetchone()
        codes = [e.get("error_code") for e in json.loads(row[0] or "[]")
                 if isinstance(e, dict)]
        assert service.SESSION_TOKEN_REISSUE_FAILED in codes

    def test_reissue_exception_clears_revoked_snapshot_token(self, monkeypatch):
        _seed_task()

        def _boom(*a, **k):
            raise RuntimeError("sync exploded")

        monkeypatch.setattr(service, "sync_task_session_token", _boom)

        out = svc.terminate_for_requeue(TASK, reason="no_progress_requeue", actor="test")

        assert out["token_reissued"] is False
        assert out["token_snapshot"] == "cleared"
        assert not _snapshot_env().get("GRAPE_SESSION_TOKEN"), \
            "重签抛异常时也必须清空已吊销的快照 token"

    def test_failed_reissue_self_heals_on_next_sync(self, monkeypatch):
        _seed_task()
        real_sync = service.sync_task_session_token
        monkeypatch.setattr(service, "sync_task_session_token", lambda *a, **k: "")

        out = svc.terminate_for_requeue(TASK, reason="no_progress_requeue", actor="test")
        assert out["token_reissued"] is False
        assert not _snapshot_env().get("GRAPE_SESSION_TOKEN")

        # 执行前同步上下文完整 → 补签有效 token 并回写，任务自愈继续执行
        monkeypatch.setattr(service, "sync_task_session_token", real_sync)
        tk = service.sync_task_session_token(TASK)
        assert tk and verify_session_token(tk) is not None
        assert _snapshot_env().get("GRAPE_SESSION_TOKEN") == tk


class TestManualRedispatchKeepsSnapshot:
    def test_manual_redispatch_reissue_failure_keeps_snapshot(self, monkeypatch):
        old = _seed_task()
        monkeypatch.setattr(service, "sync_task_session_token", lambda *a, **k: "")

        from src.domains.runtime.engine.service import reissue_task_session_token
        out = reissue_task_session_token(TASK, clear_on_failure=False)

        assert out["ok"] is False
        assert out["snapshot"] == "skipped_clear"
        # 人工重派保持原有语义：失败不改动快照
        assert _snapshot_env().get("GRAPE_SESSION_TOKEN") == old


class TestNoTokenRunAndAttribution:
    def test_no_reissue_token_runs_without_injection_and_first_call_attributed(
            self, monkeypatch):
        _seed_task()
        monkeypatch.setattr(service, "sync_task_session_token", lambda *a, **k: "")

        out = svc.terminate_for_requeue(TASK, reason="no_progress_requeue", actor="test")
        assert out["token_reissued"] is False
        assert not _snapshot_env().get("GRAPE_SESSION_TOKEN")

        # 执行侧上下文缺失 / 同步持续失败 → 不注入 token（不带废 token 起跑）
        env = {}
        diag = service.reuse_or_issue_session_token(
            env, session_key=TASK, repo_key="", agent_type="", task_id=TASK,
            scope="direct")
        assert diag and diag["error_code"] == service.SESSION_TOKEN_CONTEXT_MISSING
        assert "GRAPE_SESSION_TOKEN" not in env

        # 首个平台调用失败即归因；错误码文本没有 HTTP 状态，不得合成 401
        reason = so.classify_blocking_error(
            "grape issues detail failed: error_code=SNAPSHOT_EXPIRED")
        assert reason["kind"] == so.BLOCK_KIND_CREDENTIAL
        assert reason["platform_error_code"] == "SNAPSHOT_EXPIRED"
        assert reason["http_status"] == 0
        assert "HTTP" not in reason["detail"]
        assert "grape issues detail" in reason["detail"]


class TestRuntimeBlockedAttribution:
    def test_blocked_reason_carries_status_code_and_cli_command(self):
        reason = so.classify_blocking_error(
            "grape issues detail failed: HTTP 401 Unauthorized "
            "error_code=SNAPSHOT_EXPIRED")

        assert reason["http_status"] == 401
        assert reason["platform_error_code"] == "SNAPSHOT_EXPIRED"
        assert reason["cli_command"] == "grape issues detail"
        assert "HTTP 401" in reason["detail"]
        assert "SNAPSHOT_EXPIRED" in reason["detail"]
        assert "grape issues detail" in reason["detail"]
        text = so.build_blocked_notification_text(reason, repo_key=REPO, issue_number=7006)
        assert "失败调用" in text and "SNAPSHOT_EXPIRED" in text

    @pytest.mark.parametrize("text", ["error_code=SNAPSHOT_EXPIRED", "SNAPSHOT_EXPIRED",
                                      "MISSING_TOKEN", "TOKEN_REVOKED_OR_TASK_FINISHED"])
    def test_bare_platform_code_classifies_as_credential(self, text):
        reason = so.classify_blocking_error(text)
        assert reason and reason["kind"] == so.BLOCK_KIND_CREDENTIAL
        assert reason["platform_error_code"] in text
        # 文本里没有 HTTP 状态，不得合成 401；detail 只写实际错误码
        assert reason["http_status"] == 0
        assert "HTTP" not in reason.get("detail", "")

    def test_maybe_handle_blocked_failure_persists_reason_and_detail(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_BLOCKED_OBSERVE_ENABLED", raising=False)
        _seed_task()
        so.maybe_handle_blocked_failure(
            TASK, {"id": TASK, "repo_key": REPO, "issue_id": "#7006",
                   "agent_type": "qa"},
            "grape events redispatch failed: HTTP 401 error_code=SNAPSHOT_EXPIRED", -1)
        with db_lock:
            rows = db.cursor().execute(
                "SELECT payload FROM events WHERE repo_key=? AND event_type=? "
                "ORDER BY seq DESC LIMIT 1", (REPO, so.EVENT_TYPE_BLOCKED)).fetchall()
        assert rows, "runtime_blocked 必须落库"
        payload = json.loads(rows[0][0] or "{}")
        assert payload.get("reason"), "reason 不得为空"
        assert "HTTP 401" in payload.get("detail", "")
        assert "SNAPSHOT_EXPIRED" in payload.get("detail", "")
        assert payload["blocked_reason"]["kind"] == so.BLOCK_KIND_CREDENTIAL