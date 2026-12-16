"""Issue #6814：caller 级永久 403 的退避、指标与 403 分型。

验收口径：
1. 同一 (repo_key, operation) 凭据域永久失败（401/403/422）后退避 1h，退避期内 0 上游请求；
   404/410 是资源级，保持既有每 issue 语义，不建仓库级退避；
2. 读到 200 清退避；429 不进退避；
3. 每次失败计入 grape_issue_read_caller_fail_total{repo_key,status_code,operation}；
4. 同一键只在首次告警时输出一次归属人提示；
5. `_repo_token` 凭据类型 403 带稳定 error_code + vcs_proxy，HTTP 仍为 403。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.domains.runtime.vcs import issue_poll_breaker as br  # noqa: E402
from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402
from src.kernel import issue_read_caller_metrics as metrics  # noqa: E402

RK = "gitcode:hd-vector/pmloop"
T0 = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_cache():
    br.clear_cache()
    yield
    br.clear_cache()


@pytest.fixture
def store(monkeypatch):
    rows: dict[str, dict] = {}

    def _read(repo_key):
        return dict(rows.get(repo_key, {}))

    def _write(repo_key, fields):
        rows[repo_key] = {**rows.get(repo_key, {}), **fields}
        return True

    monkeypatch.setattr(br, "_read_state_db", _read)
    monkeypatch.setattr(br, "_write_state_db", _write)
    return rows


class TestCallerBackoff:
    def test_permanent_failure_backs_off_for_one_hour(self, store):
        br.note_caller_error(RK, 403, operation="issue_read", now=T0)
        assert br.allow_caller_read(RK, operation="issue_read", now=T0) is False
        assert br.allow_caller_read(
            RK, operation="issue_read", now=T0 + timedelta(minutes=59)) is False
        assert br.allow_caller_read(
            RK, operation="issue_read", now=T0 + timedelta(seconds=3600)) is True

    def test_recovery_clears_backoff(self, store):
        br.note_caller_error(RK, 403, operation="issue_read", now=T0)
        assert br.note_caller_recovery(RK, operation="issue_read") is True
        assert br.allow_caller_read(RK, operation="issue_read", now=T0) is True

    def test_429_does_not_back_off(self, store):
        br.note_caller_error(RK, 429, operation="issue_read", now=T0)
        assert br.allow_caller_read(RK, operation="issue_read", now=T0) is True

    def test_404_does_not_build_repo_level_backoff(self, store):
        # 资源级 404（某条 issue 不存在）不得升级为仓库级退避：任意 issue 读仍放行，
        # 也不回放 404（既有每 issue 语义不被覆盖）。
        br.note_caller_error(RK, 404, operation="issue_read", now=T0)
        assert br.allow_caller_read(RK, operation="issue_read", now=T0) is True
        assert br.caller_backoff_status(RK, operation="issue_read", now=T0) is None
        # 也不影响后续凭据域 403 正常建退避
        br.note_caller_error(RK, 403, operation="issue_read", now=T0)
        assert br.caller_backoff_status(RK, operation="issue_read", now=T0) == 403

    def test_404_does_not_consume_credential_hint(self, store, caplog):
        with caplog.at_level("INFO"):
            br.note_caller_error(RK, 404, operation="issue_read", now=T0)
            br.note_caller_error(RK, 403, operation="issue_read", now=T0)
        hints = [r for r in caplog.records if "hint=caller credential issue" in r.getMessage()]
        assert len(hints) == 1

    def test_issue_numbers_share_one_operation_key(self, store):
        br.note_caller_error(RK, 403, operation="issues/62", now=T0)
        # 同一语义操作的另一 issue 号不再新开退避键（控基数）
        assert br.allow_caller_read(RK, operation="issues/63", now=T0) is False

    def test_vcs_get_issue_short_circuits_during_backoff(self, store, monkeypatch):
        br.note_caller_error(RK, 403, operation="issue_read")
        calls = []

        class _Client:
            def get_issue(self, *a, **kw):
                calls.append(1)
                return {"number": 1}

        monkeypatch.setattr(ep, "_build_issue_read_client", lambda rk, tok: _Client())
        monkeypatch.setattr(ep, "_resolve_issue_read_token", lambda rk: "tk_fake")
        assert ep._vcs_get_issue(RK, "2") == ("unknown", {})
        assert calls == []

    def test_vcs_get_issue_success_clears_backoff(self, store, monkeypatch):
        br.note_caller_error(RK, 403, operation="issue_read", now=datetime.now(timezone.utc))

        class _Client:
            def get_issue(self, *a, **kw):
                return {"number": 2, "title": "back"}

        monkeypatch.setattr(ep, "_build_issue_read_client", lambda rk, tok: _Client())
        monkeypatch.setattr(ep, "_resolve_issue_read_token", lambda rk: "tk_fake")
        # 到期后放行一次成功读 → 清退避
        br._CALLER_BACKOFF[br._caller_key(RK, "issue_read")] = (
            datetime.now(timezone.utc) - timedelta(seconds=1))
        assert ep._vcs_get_issue(RK, "2") == ("exists", {"number": 2, "title": "back"})
        assert br.allow_caller_read(RK, operation="issue_read") is True


class TestCallerMetrics:
    def test_failures_counted_by_repo_status_operation(self, store):
        from prometheus_client import CollectorRegistry

        reg = CollectorRegistry()
        assert metrics.install(reg) is True
        br.note_caller_error(RK, 403, operation="issue_read")
        br.note_caller_error(RK, 403, operation="issue_read")
        assert reg.get_sample_value(
            metrics.CALLER_FAIL_TOTAL_METRIC,
            {"repo_key": RK, "status_code": "403", "operation": "issue_read"}) == 2.0
        # 高基数 issue 号被归一，不进入标签
        br.note_caller_error(RK, 403, operation="issues/62")
        assert reg.get_sample_value(
            metrics.CALLER_FAIL_TOTAL_METRIC,
            {"repo_key": RK, "status_code": "403", "operation": "issues/_"}) == 1.0

    def test_hint_emitted_once_per_key(self, store, caplog):
        with caplog.at_level("INFO"):
            br.note_caller_error(RK, 403, operation="issue_read")
            # 滚动日志窗口，确认窗口首条会再次输出日志、但归属人提示不再重复
            br._caller_log_deduper().reset()
            br.note_caller_error(RK, 403, operation="issue_read")
        hints = [r for r in caplog.records if "hint=caller credential issue" in r.getMessage()]
        assert len(hints) == 1

    def test_hint_not_repeated_after_backoff_expiry(self, store, caplog):
        with caplog.at_level("INFO"):
            br.note_caller_error(RK, 403, operation="issue_read", now=T0)
            assert br.allow_caller_read(
                RK, operation="issue_read", now=T0 + timedelta(seconds=3600)) is True
            # 到期放行的探测再次失败：仍属同一键的首次告警，不再重复 hint
            br._caller_log_deduper().reset()
            br.note_caller_error(
                RK, 403, operation="issue_read", now=T0 + timedelta(seconds=3601))
        hints = [r for r in caplog.records if "hint=caller credential issue" in r.getMessage()]
        assert len(hints) == 1

    def test_failure_hint_discriminates_status(self):
        # 404 是「该凭据看不到资源」，与 403 的「凭据/权限」提示不同型
        assert br._caller_failure_hint(404) != br._caller_failure_hint(403)


class TestHttpRouteCallerBackoff:
    def test_get_issue_short_circuits_during_backoff(self, store, monkeypatch):
        from fastapi import HTTPException
        from src.api import git_repo_api as api

        br.note_caller_error(RK, 403, operation="issue_read")
        calls = []
        monkeypatch.setattr(api, "_vcs_req", lambda *a, **kw: calls.append(1))
        monkeypatch.setattr(api, "_repo_token", lambda *a, **kw: "tk_fake")
        with pytest.raises(HTTPException) as exc:
            api.get_issue("hd-vector", "pmloop", 2, user={"id": 1}, p="gitcode")
        assert exc.value.status_code == 403
        assert calls == []

    def test_get_issue_failure_arms_shared_backoff(self, store, monkeypatch):
        from fastapi import HTTPException
        from src.api import git_repo_api as api

        def _raise(*a, **kw):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "denied"})

        monkeypatch.setattr(api, "_vcs_req", _raise)
        monkeypatch.setattr(api, "_repo_token", lambda *a, **kw: "tk_fake")
        with pytest.raises(HTTPException):
            api.get_issue("hd-vector", "pmloop", 2, user={"id": 1}, p="gitcode")
        # 与平台读路径共用 issue_read 键：路由失败后平台读也被短路
        assert br.allow_caller_read(RK, operation="issue_read") is False

    def test_get_issue_success_clears_shared_backoff(self, store, monkeypatch):
        # 验收「恢复 200 清退退避」：HTTP 路由读到 200 必须清键，否则仅经本路由读取
        # 的调用方要等退避状态自然过期才恢复（提示/指标状态也一并残留）。
        from src.api import git_repo_api as api

        br.note_caller_error(RK, 403, operation="issue_read",
                             now=datetime.now(timezone.utc) - timedelta(hours=2))
        monkeypatch.setattr(api, "_vcs_req", lambda *a, **kw: {"number": 2, "title": "back"})
        monkeypatch.setattr(api, "_repo_token", lambda *a, **kw: "tk_fake")
        resp = api.get_issue("hd-vector", "pmloop", 2, user={"id": 1}, p="gitcode")
        assert resp.get("number") == 2
        assert br.note_caller_recovery(RK, operation="issue_read") is False

    def test_404_failure_does_not_short_circuit_other_issue(self, store, monkeypatch):
        from fastapi import HTTPException
        from src.api import git_repo_api as api

        def _raise(*a, **kw):
            raise HTTPException(status_code=404, detail={"code": 404, "message": "missing"})

        monkeypatch.setattr(api, "_vcs_req", _raise)
        monkeypatch.setattr(api, "_repo_token", lambda *a, **kw: "tk_fake")
        monkeypatch.setattr(api, "_platform_issue_sync_gap", lambda *a, **kw: None)
        with pytest.raises(HTTPException) as exc:
            api.get_issue("hd-vector", "pmloop", 999, user={"id": 1}, p="gitcode")
        assert exc.value.status_code == 404
        # 普通 404 不建仓库级退避：随后读存在的 issue 必须仍打上游拿到 200，而不是回放 404
        assert br.caller_backoff_status(RK, operation="issue_read") is None
        monkeypatch.setattr(api, "_vcs_req", lambda *a, **kw: {"number": 1, "title": "ok"})
        resp = api.get_issue("hd-vector", "pmloop", 1, user={"id": 1}, p="gitcode")
        assert resp.get("number") == 1


class TestCredentialTypeErrorCode:
    def test_session_credential_type_403_has_stable_error_code(self):
        from fastapi import HTTPException
        from src.api import git_repo_api as api
        from src.kernel.credential_errors import CredentialErrorCode

        with pytest.raises(HTTPException) as exc:
            api._repo_token("hd-vector", "pmloop", {"id": 1, "auth_type": "unknown_type"}, "gitcode")
        detail = exc.value.detail
        assert exc.value.status_code == 403
        assert detail["error_code"] == (
            CredentialErrorCode.SESSION_CREDENTIAL_TYPE_UNSUPPORTED.value)
        assert detail["failure_layer"] == "vcs_proxy"
        # 与上游 403 的判别码不同（上游 = TOKEN_PERMISSION_INSUFFICIENT + token_resolve）
        assert detail["error_code"] != "TOKEN_PERMISSION_INSUFFICIENT"