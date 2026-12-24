"""Issue #7405：403 可判别 reason、不可达仓负缓存/停用、任务超阈值终态收敛。

验收口径：
1. reason 三分支（event_scope_denied / repo_unavailable / repo_unbound）由单一原语派生，
   终态分支 ``retryable=False``；
2. 四个读入口对同一 (token, target) 得到同一 decision 与 reason；
3. 平台仓储凭据的 403 + /repos 探测确认仓库不存在 → 仓级台账按 300/900/3600 退避，
   5 次后停用并只发一条汇总告警；探测不确定不写仓级台账；
4. 任务超阈值按 warn/enforce 双档行为正确且幂等。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api import event_scope_reason as esr  # noqa: E402
from src.domains.runtime.vcs import issue_poll_breaker as br  # noqa: E402
from src.domains.runtime.vcs import unreachable_task_convergence as conv  # noqa: E402

RK = "gitcode:hd-vector/pmloop"
T0 = datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_cache():
    br.clear_cache()
    esr.clear_cache()
    yield
    br.clear_cache()
    esr.clear_cache()


@pytest.fixture
def store(monkeypatch):
    rows: dict[str, dict] = {}

    monkeypatch.setattr(br, "_read_state_db", lambda rk: dict(rows.get(rk, {})))

    def _write(repo_key, fields):
        rows[repo_key] = {**rows.get(repo_key, {}), **fields}
        return True

    monkeypatch.setattr(br, "_write_state_db", _write)
    return rows


def _probe(monkeypatch, result):
    monkeypatch.setattr(br, "probe_repo", lambda rk, **kw: result)


# ─────────────────────────── reason 派生 ───────────────────────────

class TestReasonDerivation:
    def test_scope_denied_is_retryable(self, store, monkeypatch):
        monkeypatch.setattr(esr, "_hosted", lambda rk: True)
        assert esr.derive_deny_reason(RK) == esr.REASON_EVENT_SCOPE_DENIED
        fields = esr.deny_fields(RK)
        assert fields["reason"] == esr.REASON_EVENT_SCOPE_DENIED
        assert fields["retryable"] is True
        assert fields["error_code"] == esr.ERROR_CODE_EVENT_SCOPE_DENIED
        assert fields["failure_layer"] == "repo_scope"

    def test_unbound_repo_is_terminal(self, store, monkeypatch):
        monkeypatch.setattr(esr, "_hosted", lambda rk: False)
        assert esr.derive_deny_reason(RK) == esr.REASON_REPO_UNBOUND
        fields = esr.deny_fields(RK)
        assert fields["retryable"] is False
        assert fields["error_code"] == esr.ERROR_CODE_REPO_UNBOUND
        # 终态 reason 的恢复指引必须是「托管/关联」而不是「换会话仓」
        assert "托管" in fields["recovery"]

    def test_ledger_unreachable_wins_over_hosted(self, store, monkeypatch):
        store[RK] = {"vcs_status": br.VCS_STATUS_UNREACHABLE}
        monkeypatch.setattr(esr, "_hosted", lambda rk: False)
        assert esr.derive_deny_reason(RK) == esr.REASON_REPO_UNAVAILABLE
        fields = esr.deny_fields(RK)
        assert fields["retryable"] is False
        assert fields["error_code"] == esr.ERROR_CODE_REPO_UNAVAILABLE
        assert fields["repo"] == "hd-vector/pmloop"

    def test_missing_ledger_also_reads_as_unavailable(self, store, monkeypatch):
        store[RK] = {"vcs_status": br.VCS_STATUS_MISSING}
        monkeypatch.setattr(esr, "_hosted", lambda rk: True)
        assert esr.derive_deny_reason(RK) == esr.REASON_REPO_UNAVAILABLE

    def test_hosted_probe_failure_does_not_flip_reason(self, store, monkeypatch):
        # 判定不出 ≠ 未托管：异常按「未判定」处理，reason 保持 event_scope_denied
        monkeypatch.setattr(esr, "_hosted", lambda rk: None)
        assert esr.derive_deny_reason(RK) == esr.REASON_EVENT_SCOPE_DENIED


# ───────────────── 四个读入口 decision/reason 一致 ─────────────────

class TestReadEntrypointConsistency:
    """detail / events / pipeline / status 必须对同一 (token, target) 同口径拒绝。"""

    def _user(self):
        return {"auth_type": "session_token", "repo_key": "gitcode:other/repo",
                "agent_type": "vod", "session_key": "s-7405", "id": 0}

    def _client(self):
        from fastapi.testclient import TestClient
        from src.api.deps import get_current_user_or_api_key
        from src.api.main import app
        app.dependency_overrides[get_current_user_or_api_key] = lambda: self._user()
        return TestClient(app), app

    def _reasons(self, monkeypatch, expected):
        from src.kernel.session_manager import db, db_lock

        issue_id = 7405
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE id=?", (issue_id,))
            c.execute(
                "INSERT INTO issue (id, user_id, assignee, repo_key, issue_number, title, status) "
                "VALUES (?,?,?,?,?,?,?)",
                (issue_id, 0, "someone", RK, 2, "unreachable", "processing"))
            db.commit()
        client, app = self._client()
        try:
            got = {}
            for name, path in (
                    ("detail", "/api/issues/hd-vector/pmloop/2"),
                    ("events", "/api/issues/hd-vector/pmloop/2/events"),
                    ("pipeline", "/api/issues/hd-vector/pmloop/2/pipeline"),
                    ("status", f"/api/issues/{issue_id}/status")):
                r = client.get(path)
                assert r.status_code == 403, (name, r.status_code, r.text)
                got[name] = (r.json()["detail"]["reason"],
                             r.json()["detail"]["retryable"])
        finally:
            app.dependency_overrides.clear()
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM issue WHERE id=?", (issue_id,))
                db.commit()
        assert set(got.values()) == {expected}, got
        return got

    def test_all_entries_return_repo_unbound(self, monkeypatch):
        monkeypatch.setattr(esr, "_hosted", lambda rk: False)
        self._reasons(monkeypatch, (esr.REASON_REPO_UNBOUND, False))

    def test_all_entries_return_repo_unavailable(self, monkeypatch):
        monkeypatch.setattr(esr, "_hosted", lambda rk: True)
        monkeypatch.setattr(br, "_read_state_db",
                            lambda rk: {"vcs_status": br.VCS_STATUS_UNREACHABLE})
        self._reasons(monkeypatch, (esr.REASON_REPO_UNAVAILABLE, False))

    def test_session_repo_still_allowed(self, monkeypatch):
        from fastapi.testclient import TestClient
        from src.api.deps import get_current_user_or_api_key
        from src.api.main import app

        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "auth_type": "session_token", "repo_key": RK,
            "agent_type": "vod", "session_key": "s-7405-ok", "id": 0}
        try:
            r = TestClient(app).get("/api/issues/hd-vector/pmloop/2/pipeline")
            assert r.status_code != 403, r.text
        finally:
            app.dependency_overrides.clear()


# ───────────────── 403 分支入仓级负缓存 / 停用 ─────────────────

class TestUnreachableLedger:
    def test_backoff_ladder_follows_300_900_3600(self, store, monkeypatch):
        _probe(monkeypatch, "missing")
        now = T0
        seen = []
        for _ in range(3):
            st = br.note_permanent_failure(RK, 403, now=now,
                                           archive_reason="project_not_found")
            assert st["vcs_status"] == br.VCS_STATUS_UNREACHABLE
            seen.append(st["vcs_fail_count"])
            nxt = datetime.fromisoformat(st["vcs_next_probe_at"])
            assert (nxt - now).total_seconds() == br.backoff_seconds(st["vcs_fail_count"])
            now = nxt
        assert seen == [1, 2, 3]
        assert br.repo_unreachable(RK) is True
        assert br.allow_read(RK, now=T0 + timedelta(seconds=10))[0] is False

    def test_probe_unknown_keeps_caller_backoff_only(self, store, monkeypatch):
        _probe(monkeypatch, "unknown")
        br.note_permanent_failure(RK, 403, operation="issue_read", now=T0)
        # 仓级台账未被写入：403 只证明这一方凭据没权限
        assert br.repo_unreachable(RK) is False
        assert br.allow_caller_read(RK, operation="issue_read", now=T0) is False
        assert br.repo_unreachable("gitcode:hd-vector/pmloop", fresh=True) is False

    def test_fifth_failure_disables_with_single_summary_alert(self, store, monkeypatch, caplog):
        _probe(monkeypatch, "missing")
        now = T0
        with caplog.at_level("ERROR"):
            for _ in range(br.unreachable_disable_threshold()):
                st = br.note_permanent_failure(RK, 403, now=now)
                nxt = st.get("vcs_next_probe_at") or ""
                now = (datetime.fromisoformat(nxt) + timedelta(seconds=1)
                       if nxt else now + timedelta(hours=1))
        # 停用态由 fail_count 派生：计数到阈值 + 探测时点清空 = 不再放行
        assert st["vcs_fail_count"] >= br.unreachable_disable_threshold()
        assert st["vcs_next_probe_at"] == ""
        alerts = [r for r in caplog.records if "DISABLED" in r.getMessage()]
        assert len(alerts) == 1
        # 停用后不再放行任何上游读，也不再重复告警
        br.note_permanent_failure(RK, 403, now=now + timedelta(hours=2))
        assert br.allow_read(RK, now=now + timedelta(days=30))[0] is False
        alerts = [r for r in caplog.records if "DISABLED" in r.getMessage()]
        assert len(alerts) == 1

    def test_recovery_clears_disable_and_rearms_alert(self, store, monkeypatch):
        store[RK] = {"vcs_status": br.VCS_STATUS_UNREACHABLE,
                     "vcs_fail_count": br.unreachable_disable_threshold()}
        assert br.repo_unreachable(RK, fresh=True) is True
        assert br.allow_read(RK, now=T0)[0] is False      # 停用态不放行
        assert br.note_recovery(RK, operation="issue_read") is True
        assert br.repo_unreachable(RK, fresh=True) is False
        assert br.allow_read(RK, now=T0)[0] is True

    def test_probe_exists_clears_unreachable_ledger(self, store, monkeypatch):
        # 仓库恢复但凭据仍 403：探测 exists 必须清账，reason 不能停在终态 repo_unavailable
        store[RK] = {"vcs_status": br.VCS_STATUS_UNREACHABLE,
                     "vcs_probe_result": "missing",
                     "vcs_last_error_code": "403",
                     "vcs_fail_count": 2,
                     "vcs_next_probe_at": (T0 - timedelta(hours=1)).isoformat()}
        br._UNREACHABLE_ALERTED.add(RK)                   # 已告警过的仓
        _probe(monkeypatch, "exists")
        br.note_permanent_failure(RK, 403, now=T0)
        assert store[RK]["vcs_status"] == br.VCS_STATUS_OK
        assert int(store[RK]["vcs_fail_count"]) == 0
        assert store[RK]["vcs_next_probe_at"] == ""
        assert store[RK]["vcs_probe_result"] == "exists"
        assert br.repo_unreachable(RK, fresh=True) is False
        assert br.allow_read(RK, now=T0)[0] is True
        assert RK not in br._UNREACHABLE_ALERTED          # 重新武装停用告警

    def test_404_behaviour_unchanged(self, store, monkeypatch):
        # 既有 404 死仓链路（#6608/#6632）语义不变：仍落 vcs_missing
        _probe(monkeypatch, "missing")
        st = br.note_permanent_failure(RK, 404)
        assert st["vcs_status"] == br.VCS_STATUS_MISSING
        assert st["vcs_fail_count"] == 1

    def test_ledger_writes_only_existing_vcs_columns(self, store, monkeypatch):
        """仓级台账只写 managed_repos 已有的 VCS 列：未知列会让整次更新被丢弃。"""
        from src.domains.mgmt.public import _VCS_HEALTH_COLUMNS

        seen: list[dict] = []

        def _write(repo_key, fields):
            seen.append(dict(fields))
            store[repo_key] = {**store.get(repo_key, {}), **fields}
            return True

        monkeypatch.setattr(br, "_write_state_db", _write)
        _probe(monkeypatch, "missing")
        now = T0
        for _ in range(br.unreachable_disable_threshold()):
            st = br.note_permanent_failure(RK, 403, now=now)
            nxt = st.get("vcs_next_probe_at") or ""
            now = (datetime.fromisoformat(nxt) + timedelta(seconds=1)
                   if nxt else now + timedelta(hours=1))
        br.note_recovery(RK)
        br.reset(RK)
        br.note_permanent_failure(RK, 404)
        written = {k for fields in seen for k in fields}
        assert written, "未捕获台账写入"
        assert not written - set(_VCS_HEALTH_COLUMNS), sorted(written - set(_VCS_HEALTH_COLUMNS))


# ───────────────── 任务超阈值收敛 ─────────────────

class TestTaskConvergence:
    TASK_ID = "t_7405_unreachable"

    @pytest.fixture
    def task_row(self, store):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (self.TASK_ID,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
                "agent_type, event_seq, status, prompt, started_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (self.TASK_ID, "as-7405", 0, RK, "2", "vod", 0, "running", "p",
                 (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()))
            db.commit()
        yield
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (self.TASK_ID,))
            db.commit()

    def _ledger_unreachable(self, store):
        store[RK] = {"vcs_status": br.VCS_STATUS_UNREACHABLE,
                     "vcs_probe_result": "missing"}

    def test_warn_mode_only_alerts(self, task_row, store, monkeypatch, caplog):
        self._ledger_unreachable(store)
        import src.domains.runtime.engine.service as svc
        called = []
        monkeypatch.setattr(svc, "fail_task", lambda *a, **kw: called.append(a))
        with caplog.at_level("WARNING"):
            out = conv.sweep_unreachable_repo_tasks_once(enforce=False)
        assert out["candidates"] >= 1 and out["failed"] == 0
        assert called == []
        assert any("would be failed" in r.getMessage() for r in caplog.records)

    def test_enforce_mode_fails_and_notifies(self, task_row, store, monkeypatch):
        self._ledger_unreachable(store)
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline_failure_notify as notify
        from src.kernel.session_manager import db, db_lock
        calls = {"fail": [], "notify": [], "receipt": []}

        def _fail(tid, err, **kw):
            # 与真实 fail_task 同口径：只落终态，不做别的
            calls["fail"].append((tid, kw))
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE agent_tasks SET status='failed' WHERE id=?", (tid,))
                db.commit()

        monkeypatch.setattr(svc, "fail_task", _fail)
        monkeypatch.setattr(notify, "notify_node_failure",
                            lambda *a, **kw: calls["notify"].append(a) or {"notified": True})
        monkeypatch.setattr(notify, "record_terminal_receipt",
                            lambda *a, **kw: calls["receipt"].append(a) or 1)
        out = conv.sweep_unreachable_repo_tasks_once(enforce=True)
        assert out["failed"] >= 1
        assert calls["fail"] and calls["fail"][0][0] == self.TASK_ID
        assert calls["fail"][0][1]["error_code"] == "REPO_UNREACHABLE"
        assert calls["notify"] and calls["receipt"]

    def test_unterminated_task_is_not_counted_or_notified(self, task_row, store, monkeypatch):
        """fail_task 未落终态（回队/取消/接管早退）时不得计数，也不得发失败通知。"""
        self._ledger_unreachable(store)
        import src.domains.runtime.engine.service as svc
        import src.domains.runtime.pipeline_failure_notify as notify
        calls = {"fail": [], "notify": [], "receipt": []}
        monkeypatch.setattr(svc, "fail_task",
                            lambda *a, **kw: calls["fail"].append(a))
        monkeypatch.setattr(notify, "notify_node_failure",
                            lambda *a, **kw: calls["notify"].append(a) or {})
        monkeypatch.setattr(notify, "record_terminal_receipt",
                            lambda *a, **kw: calls["receipt"].append(a) or 1)
        out = conv.sweep_unreachable_repo_tasks_once(enforce=True)
        assert out["candidates"] >= 1
        assert out["failed"] == 0
        assert calls["notify"] == [] and calls["receipt"] == []

    def test_queued_task_is_not_converged(self, task_row, store, monkeypatch):
        """queued 是待执行状态：fail_task 对其早退，选中它只会得到假终态。"""
        self._ledger_unreachable(store)
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET status='queued' WHERE id=?", (self.TASK_ID,))
            db.commit()
        import src.domains.runtime.engine.service as svc
        called = []
        monkeypatch.setattr(svc, "fail_task", lambda *a, **kw: called.append(a))
        out = conv.sweep_unreachable_repo_tasks_once(enforce=True)
        assert out["candidates"] == 0 and called == []

    def test_terminal_task_is_not_selected(self, task_row, store, monkeypatch):
        # 幂等：已终态任务不再匹配（重复执行不会二次改状态/二次通知）
        self._ledger_unreachable(store)
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET status='failed' WHERE id=?", (self.TASK_ID,))
            db.commit()
        import src.domains.runtime.engine.service as svc
        called = []
        monkeypatch.setattr(svc, "fail_task", lambda *a, **kw: called.append(a))
        out = conv.sweep_unreachable_repo_tasks_once(enforce=True)
        assert out["candidates"] == 0 and called == []

    def test_healthy_repo_task_is_not_selected(self, task_row, store, monkeypatch):
        store[RK] = {"vcs_status": br.VCS_STATUS_OK}
        out = conv.sweep_unreachable_repo_tasks_once(enforce=True)
        assert out["candidates"] == 0

    def test_threshold_is_env_tunable(self, task_row, store, monkeypatch):
        self._ledger_unreachable(store)
        monkeypatch.setenv(conv.ENV_FAIL_HOURS, "72")
        out = conv.sweep_unreachable_repo_tasks_once(enforce=True)
        assert out["candidates"] == 0
        monkeypatch.setenv(conv.ENV_FAIL_HOURS, "1")
        assert conv.sweep_unreachable_repo_tasks_once(enforce=True)["candidates"] >= 1
