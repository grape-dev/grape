"""Issue #7549：PR 详情/评论读路径资源级 404/410 退避、pr_missing 与恢复。

验收：
1. 404/410 按 (repo, PR, caller, operation) 退避（5min/15min/60min），200 清除；
2. 连续 3 次失败标 pr_missing 并停止该 PR 轮询/读取，重置（重绑）后恢复；
3. 多 PR、多 caller 隔离；不写仓库级 vcs_missing；
4. 401/403/422 保持既有 caller 口径与状态码透传；
5. get_pull 与 list_pull_comments（asc/desc）两路径一致；
6. 指标按实际 /pulls/ 404 请求计数，可按 repo/pr/operation/status 复算。
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.domains.runtime.vcs import issue_poll_breaker as br  # noqa: E402
from src.domains.runtime.vcs import pr_read_ledger as prl  # noqa: E402
from src.kernel import pr_read_metrics as prm  # noqa: E402

RK = "gitcode:test/i7549"
T0 = datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean():
    prl.clear_cache()
    br.clear_cache()
    yield
    prl.clear_cache()
    br.clear_cache()


@pytest.fixture
def store(monkeypatch):
    rows: dict[str, dict] = {}

    def _read_row(row_id):
        row = rows.get(row_id)
        return dict(row) if row else None

    def _write_row(row_id, fields):
        rows[row_id] = {**rows.get(row_id, {}), **dict(fields), "id": row_id}
        return True

    def _list_rows(repo_key, *, pr_number=None, status=None):
        out = []
        for row in rows.values():
            if str(row.get("repo_key") or "") != str(repo_key):
                continue
            if pr_number not in (None, "") and str(row.get("pr_number") or "") != str(pr_number):
                continue
            if status and str(row.get("status") or "") != status:
                continue
            out.append(dict(row))
        return out

    def _delete_rows(repo_key, *, pr_number=None, caller=None, operation=None):
        doomed = []
        for rid, row in rows.items():
            if str(row.get("repo_key") or "") != str(repo_key):
                continue
            if pr_number not in (None, "") and str(row.get("pr_number") or "") != str(pr_number):
                continue
            if caller not in (None, "") and str(row.get("caller_subject") or "") != str(caller):
                continue
            if operation not in (None, "") and str(row.get("operation") or "") != str(operation):
                continue
            doomed.append(rid)
        for rid in doomed:
            rows.pop(rid, None)
        return len(doomed)

    monkeypatch.setattr(prl, "_read_row", _read_row)
    monkeypatch.setattr(prl, "_write_row", _write_row)
    monkeypatch.setattr(prl, "_list_rows", _list_rows)
    monkeypatch.setattr(prl, "_delete_rows", _delete_rows)
    return rows


def _fail_three(pr=7, caller="caller-a", op="get_pull", rk=RK, status=404):
    prl.note_pr_failure(rk, pr, caller, op, status, now=T0)
    prl.note_pr_failure(rk, pr, caller, op, status, now=T0 + timedelta(minutes=6))
    prl.note_pr_failure(rk, pr, caller, op, status, now=T0 + timedelta(minutes=25))


class TestLedger:
    def test_404_backoff_tiers_and_200_recovery(self, store):
        prl.note_pr_failure(RK, 10, "c1", "get_pull", 404, now=T0)
        assert prl.allow_pr_read(RK, 10, "c1", "get_pull", now=T0) is False
        assert prl.allow_pr_read(RK, 10, "c1", "get_pull",
                                 now=T0 + timedelta(seconds=299)) is False
        # 5min 到点放行一次探测；再失败进入 15min 档
        assert prl.allow_pr_read(RK, 10, "c1", "get_pull",
                                 now=T0 + timedelta(seconds=300)) is True
        t1 = T0 + timedelta(seconds=300)
        prl.note_pr_failure(RK, 10, "c1", "get_pull", 410, now=t1)
        st = prl.state(RK, 10, "c1", "get_pull")
        assert st["fail_count"] == 2
        assert st["last_status_code"] == "410"
        assert prl.allow_pr_read(RK, 10, "c1", "get_pull",
                                 now=t1 + timedelta(seconds=899)) is False
        assert prl.allow_pr_read(RK, 10, "c1", "get_pull",
                                 now=t1 + timedelta(seconds=900)) is True
        # 200 立即清除
        assert prl.note_pr_recovery(RK, 10, "c1", "get_pull") is True
        assert prl.allow_pr_read(RK, 10, "c1", "get_pull", now=t1) is True
        assert prl.state(RK, 10, "c1", "get_pull") == {}

    def test_pr_missing_after_three_rounds_stops_and_reset_recovers(self, store):
        _fail_three(pr=11)
        st = prl.state(RK, 11, "caller-a", "get_pull")
        assert st["status"] == prl.PR_STATUS_MISSING
        assert st["fail_count"] == 3
        assert prl.pr_poll_should_skip(RK, 11) is True
        # pr_missing 后即便退避到期也不再打上游，必须重置/重绑
        assert prl.allow_pr_read(RK, 11, "caller-a", "get_pull",
                                 now=T0 + timedelta(hours=5)) is False
        res = prl.reset_pr_read_ledger(RK, pr_number=11, reason="rebind")
        assert res["removed"] == 1
        assert prl.pr_poll_should_skip(RK, 11) is False
        assert prl.allow_pr_read(RK, 11, "caller-a", "get_pull",
                                 now=T0 + timedelta(hours=5)) is True

    def test_multi_pr_and_caller_isolation(self, store):
        _fail_three(pr=21, caller="caller-a")
        assert prl.allow_pr_read(RK, 21, "caller-a", "get_pull",
                                 now=T0 + timedelta(hours=5)) is False
        # 同仓其它 PR、其它 caller、其它 operation 均不受影响
        assert prl.allow_pr_read(RK, 22, "caller-a", "get_pull") is True
        assert prl.allow_pr_read(RK, 21, "caller-b", "get_pull") is True
        assert prl.allow_pr_read(RK, 21, "caller-a", "list_pull_comments") is True
        assert prl.is_pr_missing(RK, 22) is False
        assert prl.is_pr_missing(RK, 21) is True

    def test_transient_statuses_do_not_enter_resource_ledger(self, store):
        for status in (401, 403, 422):
            prl.note_pr_failure(RK, 30, "c1", "get_pull", status, now=T0)
        assert store == {}
        assert prl.allow_pr_read(RK, 30, "c1", "get_pull", now=T0) is True

    def test_does_not_write_repo_vcs_missing(self, store, monkeypatch):
        touched = []
        monkeypatch.setattr(
            br, "note_permanent_failure",
            lambda *a, **k: touched.append(("permanent", a, k)))
        monkeypatch.setattr(
            br, "_write_state_db",
            lambda *a, **k: touched.append(("write_state", a, k)) or True)
        prl.note_pr_failure(RK, 40, "c1", "get_pull", 404, now=T0)
        assert touched == []
        assert br.state(RK) == {}

    def test_metrics_count_actual_404_requests(self, store):
        from prometheus_client import CollectorRegistry
        reg = CollectorRegistry()
        assert prm.install(reg) is True
        prl.note_pr_failure(RK, 51, "c1", "get_pull", 404, now=T0)
        prl.note_pr_failure(RK, 51, "c1", "get_pull", 404, now=T0 + timedelta(minutes=6))
        assert reg.get_sample_value(
            prm.PR_READ_FAIL_TOTAL_METRIC,
            {"repo_key": RK, "pr_number": "51", "operation": "get_pull",
             "status_code": "404"}) == 2.0
        # 不同 PR 独立计数
        prl.note_pr_failure(RK, 52, "c1", "get_pull", 410, now=T0)
        assert reg.get_sample_value(
            prm.PR_READ_FAIL_TOTAL_METRIC,
            {"repo_key": RK, "pr_number": "52", "operation": "get_pull",
             "status_code": "410"}) == 1.0


class TestReadPaths:
    @pytest.fixture(autouse=True)
    def _api(self, monkeypatch, store):
        from src.api import git_repo_api as api
        monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "tk_fake")
        monkeypatch.setattr(api, "_backfill_pull_stats", lambda d, *a, **k: d)
        monkeypatch.setattr(api, "_pull_head_context",
                            lambda *a, **k: {"unknown": True})
        return api

    def _raise(self, status):
        def _f(*a, **k):
            raise HTTPException(status_code=status, detail={"code": status})
        return _f

    def test_get_pull_404_short_circuits_next_call(self, _api, monkeypatch):
        calls = []

        def _raise(*a, **k):
            calls.append(1)
            raise HTTPException(status_code=404, detail={"code": 404})

        monkeypatch.setattr(_api, "_vcs_req", _raise)
        with pytest.raises(HTTPException) as ei:
            _api.get_pull("test", "i7549-pull-a", 70, user={"id": 1}, p="gitcode")
        assert ei.value.status_code == 404
        assert len(calls) == 1
        # 退避期内第二次调用 0 上游请求，仍回放 404
        with pytest.raises(HTTPException) as ei2:
            _api.get_pull("test", "i7549-pull-a", 70, user={"id": 1}, p="gitcode")
        assert ei2.value.status_code == 404
        assert isinstance(ei2.value.detail, dict)
        assert ei2.value.detail.get("error_code") == "PR_READ_BACKOFF"
        assert len(calls) == 1

    def test_list_pull_comments_desc_404_short_circuits(self, _api, monkeypatch):
        called = []

        def _raise(*a, **k):
            called.append(1)
            raise HTTPException(status_code=404, detail={"code": 404})

        monkeypatch.setattr(_api, "_vcs_req", _raise)
        req = SimpleNamespace(query_params={})
        with pytest.raises(HTTPException) as ei:
            _api.list_pull_comments("test", "i7549-comments-d", 71, req,
                                    page=1, per_page=20, order="desc",
                                    user={"id": 1}, p="gitcode")
        assert ei.value.status_code == 404
        assert len(called) == 1
        with pytest.raises(HTTPException) as ei2:
            _api.list_pull_comments("test", "i7549-comments-d", 71, req,
                                    page=1, per_page=20, order="desc",
                                    user={"id": 1}, p="gitcode")
        assert ei2.value.status_code == 404
        assert len(called) == 1  # 第二次短路，0 上游

    def test_list_pull_comments_asc_404_short_circuits(self, _api, monkeypatch):
        called = []

        def _raise(*a, **k):
            called.append(1)
            raise HTTPException(status_code=404, detail={"code": 404})

        monkeypatch.setattr(_api, "_vcs_req", _raise)
        req = SimpleNamespace(query_params={})
        with pytest.raises(HTTPException):
            _api.list_pull_comments("test", "i7549-comments-a", 72, req,
                                    page=1, per_page=20, order="asc",
                                    user={"id": 1}, p="gitcode")
        assert len(called) == 1
        with pytest.raises(HTTPException) as ei2:
            _api.list_pull_comments("test", "i7549-comments-a", 72, req,
                                    page=1, per_page=20, order="asc",
                                    user={"id": 1}, p="gitcode")
        assert ei2.value.status_code == 404
        assert len(called) == 1

    def test_get_pull_200_clears_expired_backoff(self, _api, monkeypatch, store):
        owner, repo, pr = "test", "i7549-pull-b", 73
        rk = f"gitcode:{owner}/{repo}"
        caller = prl.caller_subject({"id": 1}, provider="gitcode",
                                    owner=owner, repo=repo)
        prl.note_pr_failure(rk, pr, caller, "get_pull", 404,
                            now=datetime.now(timezone.utc) - timedelta(minutes=10))
        called = []

        def _ok(*a, **k):
            called.append(1)
            return {"number": pr, "head": {"sha": "a" * 40}, "changed_files": 1,
                    "additions": 1, "deletions": 0, "mergeable": True,
                    "can_merge_check": True}

        monkeypatch.setattr(_api, "_vcs_req", _ok)
        resp = _api.get_pull(owner, repo, pr, user={"id": 1}, p="gitcode")
        assert resp["number"] == pr
        assert len(called) >= 1
        assert prl.state(rk, pr, caller, "get_pull") == {}
        assert prl.allow_pr_read(rk, pr, caller, "get_pull") is True

    def test_401_403_422_passthrough_without_resource_ledger(
            self, _api, monkeypatch, store):
        for idx, status in enumerate((401, 403, 422)):
            prl.clear_cache()
            br.clear_cache()
            store.clear()
            monkeypatch.setattr(_api, "_vcs_req", self._raise(status))
            with pytest.raises(HTTPException) as ei:
                _api.get_pull("test", "i7549-cred", 80 + idx,
                              user={"id": 1}, p="gitcode")
            assert ei.value.status_code == status
            assert store == {}
            assert br.caller_backoff_status(f"gitcode:test/i7549-cred",
                                            operation="issue_read") == status

    def test_pr_missing_short_circuits_with_header(self, _api, monkeypatch):
        owner, repo, pr = "test", "i7549-missing", 90
        rk = f"gitcode:{owner}/{repo}"
        caller = prl.caller_subject({"id": 1}, provider="gitcode",
                                    owner=owner, repo=repo)
        _fail_three(pr=pr, caller=caller, rk=rk)
        monkeypatch.setattr(_api, "_vcs_req", lambda *a, **k: pytest.fail("must not hit upstream"))
        with pytest.raises(HTTPException) as ei:
            _api.get_pull(owner, repo, pr, user={"id": 1}, p="gitcode")
        assert ei.value.status_code == 404
        assert isinstance(ei.value.detail, dict)
        assert ei.value.detail.get("error_code") == "PR_MISSING"
        assert (ei.value.headers or {}).get("X-Grape-PR-Missing") == "1"