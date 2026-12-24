"""Issue #6813：交付核实定向反查 + 超时降级（不 fail）回归测试。

缺陷：``list_prs(state="all")`` 全量翻页 + 15s 墙钟超时 fail-closed，把真实已
关联 PR 的 coding 任务误判 failed。修复后：

- 按 Issue/head 定向反查（命中即停）替代无差别全量翻页；
- head 探测报错降级为未命中，继续有界扫描；未命中回退覆盖不低于原全量路径；
- 超时按有界指数退避重试，仍超时降级为 ``pr_query_pending``（待复核，不计失败）+ ERROR/metrics；
  结构化待复核记录落库，``recheck_pending_delivery`` 复核钩子可重跑查询；
- 已关联 PR（open/merged）→ 判定 delivered。
"""
import os
import sys
import time

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from src.domains.runtime.engine import delivery_verify as dv
from src.domains.runtime.vcs.api_client import VcsApiClient

REPO = "gitcode:i6813/dev-repo"
VERIFY_SKILL = "atomcode-bug-fix"


def _pr(num, issue, state="open"):
    """结构化关联 fixture：``issues`` 是 PR↔Issue 的权威关联信号（正文不参与）。"""
    return {"number": num, "state": state, "title": f"pr #{num}",
            "issues": [{"number": issue}]}


@pytest.fixture(autouse=True)
def _env_default(monkeypatch):
    monkeypatch.delenv("GRAPE_DELIVERY_VERIFY_SKILLS", raising=False)
    monkeypatch.delenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, raising=False)


# ===== list_prs_for_issue：按 Issue 定向反查，命中即停 =====

class _PagedClient:
    """以 list_prs(page>0) 单页语义喂页；记录每次调用以便断言早停。"""

    def __init__(self, pages):
        self._pages = pages
        self.calls = []

    def list_prs(self, state="all", head="", max_pages=20, page=0, per_page=100):
        self.calls.append({"state": state, "head": head, "page": page,
                           "per_page": per_page})
        if page and int(page) > 0:
            idx = int(page) - 1
            return self._pages[idx] if 0 <= idx < len(self._pages) else []
        return [p for pg in self._pages for p in pg]


class _HeadErrorClient:
    """head 过滤报错（平台不支持/拒绝），但普通分页可用的客户端。"""

    def __init__(self, pages, scan_error=None):
        self._pages = pages
        self._scan_error = scan_error
        self.calls = []

    def list_prs(self, state="all", head="", max_pages=20, page=0, per_page=100):
        self.calls.append({"state": state, "head": head, "page": page})
        if head:
            return {"error": "head filter unsupported"}
        if self._scan_error is not None:
            return self._scan_error
        if page and int(page) > 0:
            idx = int(page) - 1
            return self._pages[idx] if 0 <= idx < len(self._pages) else []
        return [p for pg in self._pages for p in pg]


class TestListPrsForIssue:
    def test_stops_at_first_match(self):
        linked = _pr(2302, 13722)
        client = _PagedClient([[_pr(9, 100)], [linked], [_pr(8, 200)]])
        out = VcsApiClient.list_prs_for_issue(
            client, 13722, head="feat/issue-13722", max_pages=5, per_page=1)
        assert out == [linked]
        # head 尝试一页 + 扫描到第 2 页即命中 → 不应翻到第 3 页。
        assert max(c["page"] for c in client.calls) == 2, client.calls

    def test_no_match_returns_empty_after_bounded_pages(self):
        client = _PagedClient([[_pr(1, 100)], [_pr(2, 200)]])
        out = VcsApiClient.list_prs_for_issue(client, 13722, max_pages=5, per_page=1)
        assert out == []
        # 页耗尽即停，不空翻到 max_pages。
        assert max(c["page"] for c in client.calls) < 5, client.calls

    def test_head_probe_error_degrades_to_paged_scan(self):
        """head 过滤报错不得终止整条反查：降级为未命中后扫描继续命中。"""
        linked = _pr(4100, 13722)
        client = _HeadErrorClient([[_pr(9, 100)], [linked], [_pr(8, 200)]])
        out = VcsApiClient.list_prs_for_issue(
            client, 13722, head="feat/issue-13722", max_pages=5, per_page=1)
        assert out == [linked], out
        assert any(c["head"] for c in client.calls), client.calls
        assert max(c["page"] for c in client.calls) >= 2, client.calls

    def test_head_probe_error_and_scan_error_reports_error(self):
        """head 与分页扫描两条路径都失败才报查询失败。"""
        client = _HeadErrorClient([], scan_error={"error": "scan broken"})
        out = VcsApiClient.list_prs_for_issue(
            client, 13722, head="feat/issue-13722", max_pages=5, per_page=1)
        assert isinstance(out, dict) and out.get("error") == "scan broken"

    def test_fallback_covers_original_full_scan_pages(self):
        """未命中回退覆盖不得低于改造前全量路径（默认 20 页）。"""
        import inspect
        default_pages = inspect.signature(
            VcsApiClient.list_prs_for_issue).parameters["max_pages"].default
        assert default_pages >= 20, default_pages
        linked = _pr(9900, 13722)
        pages = [[_pr(i, 100)] for i in range(1, 13)] + [[linked]]
        client = _PagedClient(pages)
        out = VcsApiClient.list_prs_for_issue(client, 13722, per_page=1)
        assert out == [linked]
        assert max(c["page"] for c in client.calls) == 13, client.calls

    def test_invalid_issue_number_is_error(self):
        out = VcsApiClient.list_prs_for_issue(_PagedClient([]), "abc")
        assert isinstance(out, dict) and "error" in out


# ===== 交付核实：定向反查 head 提示 + 已关联 PR =====

class TestDeliveryVerifyReverseLookup:
    def test_head_hint_reaches_client(self, monkeypatch):
        from src.domains.runtime import issues_center
        seen = {}

        class _Client:
            def list_prs_for_issue(self, issue_number, head="", max_pages=20):
                seen["issue"] = issue_number
                seen["head"] = head
                return [_pr(2302, 13722)]

        monkeypatch.setattr(issues_center, "_pr_vcs_client", lambda rk: _Client())
        r = dv.verify_coding_delivery(REPO, "#13722", "coding", VERIFY_SKILL)
        assert seen["head"] == f"feat/issue-{seen['issue']}", seen
        assert r["delivered"] is True and r["prs"] == [2302]

    def test_open_pr_is_delivered_via_reverse_lookup(self, monkeypatch):
        from src.domains.runtime import issues_center

        class _Client:
            def list_prs_for_issue(self, issue_number, head="", max_pages=20):
                return [_pr(2302, 13722, state="open")]

        monkeypatch.setattr(issues_center, "_pr_vcs_client", lambda rk: _Client())
        r = dv.verify_coding_delivery(REPO, "#13722", "coding", VERIFY_SKILL)
        assert r["delivered"] is True and r["prs"] == [2302]

    def test_merged_pr_is_delivered_via_reverse_lookup(self, monkeypatch):
        from src.domains.runtime import issues_center

        class _Client:
            def list_prs_for_issue(self, issue_number, head="", max_pages=20):
                return [_pr(2298, 13721, state="merged")]

        monkeypatch.setattr(issues_center, "_pr_vcs_client", lambda rk: _Client())
        r = dv.verify_coding_delivery(REPO, "#13721", "coding", VERIFY_SKILL)
        assert r["delivered"] is True and r["prs"] == [2298]
        assert dv.is_delivery_unverified(r) is False


class TestTimeoutDegradesNotFails:
    def test_timeout_is_pending_not_failed(self, monkeypatch):
        monkeypatch.setattr(
            dv, "find_delivery_prs",
            lambda repo_key, n: ([], f"{dv.DELIVERY_QUERY_TIMEOUT_MARKER}（>15s，第 2 次）"))
        r = dv.verify_coding_delivery(REPO, "#13722", "coding", VERIFY_SKILL)
        assert r["code"] == dv.DELIVERY_CODE_PR_QUERY_PENDING, r
        assert r["pending_recheck"] is True
        assert dv.is_delivery_unverified(r) is False, "超时不得把任务判失败"

    def test_timeout_retries_once_then_returns_pending(self, monkeypatch):
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, "0.05")
        calls = {"n": 0}

        def _slow(repo_key, issue_number):
            calls["n"] += 1
            time.sleep(0.2)
            return [], ""

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _slow)
        prs, err = dv.find_delivery_prs(REPO, 13722)
        assert prs == []
        assert err.startswith(dv.DELIVERY_QUERY_TIMEOUT_MARKER), err
        assert calls["n"] == dv.DEFAULT_DELIVERY_VERIFY_ATTEMPTS, calls

    def test_attempts_env_override_and_invalid_fallback(self, monkeypatch):
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_ATTEMPTS, "3")
        assert dv._verify_attempts() == 3
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_ATTEMPTS, "0")
        assert dv._verify_attempts() == 1
        for raw in ("not-a-number", "inf", "1e999"):
            monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_ATTEMPTS, raw)
            assert dv._verify_attempts() == dv.DEFAULT_DELIVERY_VERIFY_ATTEMPTS, raw

    def test_attempts_inf_falls_back_end_to_end(self, monkeypatch):
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_TIMEOUT, "0.05")
        monkeypatch.setenv(dv.ENV_DELIVERY_VERIFY_ATTEMPTS, "inf")
        calls = {"n": 0}

        def _slow(repo_key, issue_number):
            calls["n"] += 1
            time.sleep(0.2)
            return [], ""

        monkeypatch.setattr(dv, "_find_delivery_prs_now", _slow)
        prs, err = dv.find_delivery_prs(REPO, 13722)
        assert prs == []
        assert err.startswith(dv.DELIVERY_QUERY_TIMEOUT_MARKER), err
        assert calls["n"] == dv.DEFAULT_DELIVERY_VERIFY_ATTEMPTS, calls

    def test_genuine_query_error_still_fail_closed(self, monkeypatch):
        monkeypatch.setattr(
            dv, "find_delivery_prs",
            lambda repo_key, n: ([], "PR 查询异常：network unreachable"))
        r = dv.verify_coding_delivery(REPO, "#13722", "coding", VERIFY_SKILL)
        assert r["code"] == dv.DELIVERY_CODE_PR_QUERY_FAILED
        assert dv.is_delivery_unverified(r) is True


# ===== 待复核：结构化记录 + 复核钩子 =====

class TestPendingRecheck:
    def _pending_result(self, monkeypatch):
        monkeypatch.setattr(
            dv, "find_delivery_prs",
            lambda repo_key, n: ([], f"{dv.DELIVERY_QUERY_TIMEOUT_MARKER}（>15s，第 2 次）"))
        return dv.verify_coding_delivery(REPO, "#13722", "coding", VERIFY_SKILL)

    def test_pending_entry_is_structured(self, monkeypatch):
        r = self._pending_result(monkeypatch)
        assert r["issue_number"] == 13722 and r["repo_key"] == REPO
        entry = dv.pending_recheck_entry(r, VERIFY_SKILL)
        assert entry["error_code"] == dv.DELIVERY_PENDING_RECHECK_CODE
        assert entry["code"] == dv.DELIVERY_CODE_PR_QUERY_PENDING
        assert entry["issue"] == 13722
        assert entry["repo_key"] == REPO
        assert entry["next_step"], "待复核记录必须携带可执行的 next_step"

    def test_recheck_hook_resolves_once_pr_visible(self, monkeypatch):
        monkeypatch.setattr(dv, "find_delivery_prs",
                            lambda rk, n: ([_pr(2302, 13722)], ""))
        out = dv.recheck_pending_delivery({"repo_key": REPO, "issue": 13722})
        assert out["delivered"] is True and out["prs"] == [2302]

    def test_recheck_hook_keeps_pending_on_timeout(self, monkeypatch):
        monkeypatch.setattr(
            dv, "find_delivery_prs",
            lambda rk, n: ([], f"{dv.DELIVERY_QUERY_TIMEOUT_MARKER}（>15s）"))
        out = dv.recheck_pending_delivery({"repo_key": REPO, "issue": 13722})
        assert out["delivered"] is False
        assert out["code"] == dv.DELIVERY_CODE_PR_QUERY_PENDING


# ===== worker 收尾路径：待复核记录落库，任务仍为成功 =====

WSEQ = 96813
WTASK = "t_i6813_worker"


def _seed_worker_task():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (WTASK,))
        c.execute("DELETE FROM events WHERE seq=?", (WSEQ,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, event_seq, started_at) "
            "VALUES (?, 'sess-6813', 0, ?, '#13722', 'coding', 'a2a_event', 'running', "
            "'p', '/tmp', ?, ?, '2026-12-15T00:00:00+00:00')",
            (WTASK, REPO, VERIFY_SKILL, WSEQ))
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "summary, result) VALUES (?,?,?,?,?, 'running', 'A2A: → coding', '')",
            (WSEQ, REPO, "#13722", "a2a_event", "coding"))
        db.commit()


def test_pending_recheck_record_persisted_on_completed(monkeypatch):
    import json

    import src.api.event_archive as event_archive
    import src.domains.runtime.issues_center as api_issues_center
    import src.domains.mgmt.vcs as mgmt_vcs
    import src.domains.runtime.engine.backend_health as backend_health
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as ep
    from src.kernel.session_manager import db, db_lock

    monkeypatch.setattr(svc, "_schedule_auto_advance_after_complete", lambda *a, **k: None)
    monkeypatch.setattr(backend_health, "note_task_success", lambda *a, **k: None)
    monkeypatch.setattr(event_archive, "finalize_event_archive", lambda *a, **k: None)
    monkeypatch.setattr(api_issues_center, "finalize_issue_to_pending_review",
                        lambda *a, **k: "noop:not_last_node")
    monkeypatch.setattr(ep, "_post_result_to_issue", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_sync_issue_comments_to_conversation", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_subtask_completion_to_parent", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_post_all_subtasks_done", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda *a, **k: None)
    monkeypatch.setattr(
        dv, "find_delivery_prs",
        lambda rk, n: ([], f"{dv.DELIVERY_QUERY_TIMEOUT_MARKER}（>15s，第 2 次）"))

    _seed_worker_task()
    svc.complete_task(WTASK, json.dumps({"actions": ["x"], "conclusion": "done"}),
                      exit_code=0)

    with db_lock:
        row = db.cursor().execute(
            "SELECT status, errors FROM agent_tasks WHERE id=?", (WTASK,)).fetchone()
    assert row[0] == "completed", "超时待复核不得把任务判失败"
    errs = json.loads(row[1] or "[]")
    rec = [e for e in errs if isinstance(e, dict)
           and e.get("error_code") == dv.DELIVERY_PENDING_RECHECK_CODE]
    assert rec, f"待复核记录未落库: {errs}"
    assert rec[0]["code"] == dv.DELIVERY_CODE_PR_QUERY_PENDING
    assert rec[0]["issue"] == 13722
    assert rec[0]["next_step"]

# ===== 生产触发点：清扫调度重跑待复核记录并结案 =====

def test_sweeper_rechecks_pending_record_and_clears_it(monkeypatch):
    import json
    from datetime import datetime, timezone

    from src.domains.runtime.engine import cleanup as cleanup_mod
    from src.kernel.session_manager import db, db_lock

    tid = "t_i6813_sweep"
    entry = {"error_code": dv.DELIVERY_PENDING_RECHECK_CODE,
             "code": dv.DELIVERY_CODE_PR_QUERY_PENDING, "issue": 13722,
             "repo_key": REPO, "message": "timeout", "next_step": "recheck"}
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, issue_id, "
            "agent_type, event_type, status, prompt, cwd, skill, errors, completed_at) "
            "VALUES (?, 'sess-6813s', 0, ?, '#13722', 'coding', 'a2a_event', 'completed', "
            "'p', '/tmp', ?, ?, ?)",
            (tid, REPO, VERIFY_SKILL, json.dumps([entry]),
             datetime.now(timezone.utc).isoformat()))
        db.commit()
    monkeypatch.setattr(dv, "find_delivery_prs", lambda rk, n: ([_pr(2302, 13722)], ""))

    from src.domains.runtime.engine.delivery_verify import recheck_pending_deliveries_once
    assert recheck_pending_deliveries_once(
        cursor_factory=cleanup_mod._sweep_cursor, commit=cleanup_mod._commit,
        limit=5, window_hours=72) >= 1
    with db_lock:
        row = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    kept = [e for e in json.loads(row[0] or "[]")
            if isinstance(e, dict) and e.get("error_code") == dv.DELIVERY_PENDING_RECHECK_CODE]
    assert kept == [], f"复核结案后待复核记录应清除: {row[0]}"


def test_pending_recheck_limits_env_overridable(monkeypatch):
    import importlib
    from src.domains.runtime.engine import cleanup as cleanup_mod
    monkeypatch.delenv("GRAPE_PENDING_RECHECK_SWEEP_LIMIT", raising=False)
    monkeypatch.delenv("GRAPE_PENDING_RECHECK_WINDOW_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_PENDING_RECHECK_SCAN_LIMIT", raising=False)
    _m = importlib.reload(cleanup_mod)
    assert _m._PENDING_RECHECK_SWEEP_LIMIT == 5
    assert _m._PENDING_RECHECK_WINDOW_HOURS == 72
    assert _m._PENDING_RECHECK_SCAN_LIMIT == 200
    monkeypatch.setenv("GRAPE_PENDING_RECHECK_SWEEP_LIMIT", "8")
    monkeypatch.setenv("GRAPE_PENDING_RECHECK_WINDOW_HOURS", "24")
    monkeypatch.setenv("GRAPE_PENDING_RECHECK_SCAN_LIMIT", "50")
    _m2 = importlib.reload(cleanup_mod)
    assert _m2._PENDING_RECHECK_SWEEP_LIMIT == 8
    assert _m2._PENDING_RECHECK_WINDOW_HOURS == 24
    assert _m2._PENDING_RECHECK_SCAN_LIMIT == 50
    monkeypatch.setenv("GRAPE_PENDING_RECHECK_SWEEP_LIMIT", "bad")
    monkeypatch.setenv("GRAPE_PENDING_RECHECK_SCAN_LIMIT", "bad")
    _m3 = importlib.reload(cleanup_mod)
    assert _m3._PENDING_RECHECK_SWEEP_LIMIT == 5
    assert _m3._PENDING_RECHECK_SCAN_LIMIT == 200
    # restore module to defaults before monkeypatch teardown
    monkeypatch.delenv("GRAPE_PENDING_RECHECK_SWEEP_LIMIT", raising=False)
    monkeypatch.delenv("GRAPE_PENDING_RECHECK_WINDOW_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_PENDING_RECHECK_SCAN_LIMIT", raising=False)
    _m4 = importlib.reload(cleanup_mod)
    assert _m4._PENDING_RECHECK_SWEEP_LIMIT == 5
    assert _m4._PENDING_RECHECK_WINDOW_HOURS == 72
    assert _m4._PENDING_RECHECK_SCAN_LIMIT == 200
