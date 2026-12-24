"""Issue #6749：issue 级（无 PR）coding 交办被 QA verdict 门禁误拦。

覆盖：
- ``_normalize_pr`` 把 ""/"0"/0/None 统一归一为无 PR（含 "#0"）；
- QA 事件查询在 PR 缺失时返回 {}，且可按 issue 维度过滤跨单历史结论；
- ``evaluate_coding_dispatch`` 对无 PR 三形态放行并置 ``skipped=no_pr``；
- A2A 端到端：同仓 3 天前其它 issue 的 infra 失败不再拦新的 issue 级交办；
- 带真实 PR 的 infra_error 仍拒绝，并保留 seq 与命中 verdict 的 issue/时间。
"""
from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
    _normalize_pr,
    evaluate_coding_dispatch,
)
from src.domains.runtime.event_store import (
    append_event,
    find_latest_qa_event_by_pr,
)
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import REPO_KEY, A2AGuardTestBase

PR = "6749"
HEAD = "6749abc0aa11bb22cc33dd44ee55ff6677889900"
OTHER_ISSUE_INFRA = "SIGHUP(cause=sandbox_evict) exit_code=-1 duration=2166s"
_MISSING = object()


def _seed_qa(result, *, pr="0", issue="9", status="failed", head="",
             issue_key="issue_number", failure_info=None, exit_code=None):
    import json as _json
    payload = {issue_key: issue, "pr_number": pr, "context": result}
    if head:
        payload["_review_head_sha"] = head

    def _on_insert(c, seq):
        if failure_info is not None:
            c.execute("UPDATE events SET failure_info=? WHERE seq=?",
                      (_json.dumps(failure_info, ensure_ascii=False), seq))
        if exit_code is not None:
            c.execute("UPDATE events SET exit_code=? WHERE seq=?", (exit_code, seq))

    return append_event(
        repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
        issue_id=f"#{issue}", source="a2a", agent_type="qa",
        summary="A2A: → qa", payload=payload, status=status, result=result,
        on_insert=_on_insert)


def _age_event(seq, created_at="2026-12-11T07:00:00+00:00"):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET created_at=? WHERE seq=?", (created_at, seq))
        db.commit()


class TestNormalizePr:
    def test_no_pr_forms_collapse(self):
        for value in ("", "0", 0, None, "#0", "  #0  ", "abc"):
            assert _normalize_pr(value) == "", (value, _normalize_pr(value))

    def test_real_pr_is_kept(self):
        assert _normalize_pr("#51") == "51"
        assert _normalize_pr(51) == "51"
        assert _normalize_pr("  #42 ") == "42"


class TestQaEventLookupByPr(A2AGuardTestBase):
    def test_missing_pr_returns_no_event(self):
        self._clean()
        _seed_qa(OTHER_ISSUE_INFRA, pr="0", issue="9")
        for value in ("0", "", 0, None):
            assert find_latest_qa_event_by_pr(REPO_KEY, value) == {}

    def test_issue_number_filters_other_issue(self):
        self._clean()
        seq = _seed_qa("有 1 条 Critical 未处理", pr="51", issue="9",
                       status="completed", head=HEAD)
        assert find_latest_qa_event_by_pr(
            REPO_KEY, "51", issue_number="5") == {}
        hit = find_latest_qa_event_by_pr(REPO_KEY, "51", issue_number="9")
        assert hit.get("seq") == seq, hit

    def test_issue_id_key_is_matched(self):
        self._clean()
        seq = _seed_qa("结论：通过", pr="51", issue="9", status="completed",
                       head=HEAD, issue_key="issue_id")
        hit = find_latest_qa_event_by_pr(REPO_KEY, "51", issue_number="#9")
        assert hit.get("seq") == seq, hit


class TestGuardNoPr(A2AGuardTestBase):
    def test_all_no_pr_forms_allow_and_mark_skipped(self):
        for value in ("0", "", None):
            out = evaluate_coding_dispatch(
                REPO_KEY, value, {"issue_number": "5"})
            assert out.get("action") == "allow", (value, out)
            assert out.get("skipped") == "no_pr", (value, out)

    def test_no_pr_dispatch_not_blocked_by_other_issue_infra(self):
        self._clean()
        _seed_qa(OTHER_ISSUE_INFRA, pr="0", issue="9")
        out = evaluate_coding_dispatch(REPO_KEY, "0", {"issue_number": "5"})
        assert out.get("action") == "allow", out
        assert out.get("skipped") == "no_pr", out

    def test_missing_repo_is_not_reported_as_no_pr(self):
        out = evaluate_coding_dispatch("", "51", {"issue_number": "5"})
        assert out.get("skipped") == "no_repo", out

    def test_issue_mismatch_ignores_real_pr_verdict(self):
        self._clean()
        _seed_qa("结论：通过", pr="51", issue="9", status="completed", head=HEAD)
        out = evaluate_coding_dispatch(REPO_KEY, "51", {"issue_number": "5"})
        assert out.get("action") == "allow", out
        assert out.get("verdict") == "", out


class TestA2ANoPrDispatch(A2AGuardTestBase):
    def _body(self, pr=_MISSING):
        payload = {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": "5",
            "context": "Issue #6749 issue 级交办",
        }
        if pr is not _MISSING:
            payload["pr_number"] = pr
        return {"agent": "coding", "payload": payload}

    def _seed_old_infra(self):
        seq = _seed_qa(OTHER_ISSUE_INFRA, pr="0", issue="9",
                       failure_info={"cause": "sandbox_evict", "exit_code": -1,
                                     "duration": 2166})
        _age_event(seq)
        return seq

    def test_pr_zero_dispatches_despite_old_infra(self):
        client = self._setup()
        self._seed_old_infra()
        resp = client.post("/api/a2a", json=self._body(pr="0"))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_infra_error_retry", data
        assert data.get("seq", 0) > 0, data
        assert len(self._events_for("coding")) == 1

    def test_pr_empty_dispatches_despite_old_infra(self):
        client = self._setup()
        self._seed_old_infra()
        resp = client.post("/api/a2a", json=self._body(pr=""))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_infra_error_retry", data
        assert data.get("seq", 0) > 0, data

    def test_pr_missing_dispatches_despite_old_infra(self):
        client = self._setup()
        self._seed_old_infra()
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") != "qa_verdict_infra_error_retry", data
        assert data.get("seq", 0) > 0, data

    def test_real_pr_infra_still_blocks_with_origin(self):
        client = self._setup()
        seq = _seed_qa(OTHER_ISSUE_INFRA, pr=PR, issue="5",
                       failure_info={"cause": "sandbox_evict", "exit_code": -1,
                                     "duration": 2166})
        _age_event(seq)
        resp = client.post("/api/a2a", json=self._body(pr=PR))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("skipped") == "qa_verdict_infra_error_retry", data
        assert data.get("reason") == f"qa_verdict_infra_error_retry:{seq}", data
        assert self._events_for("coding") == []
        assert data.get("verdict_issue_number") == "5", data
        assert data.get("verdict_created_at"), data
