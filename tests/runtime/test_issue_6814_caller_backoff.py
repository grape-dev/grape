import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.domains.runtime.vcs import issue_poll_breaker as br
from src.domains.runtime.pipeline import event_pipeline as ep
from src.kernel import issue_read_caller_metrics as metrics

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
        br.note_caller_error(RK, 404, operation="issue_read", now=T0)
        assert br.allow_caller_read(RK, operation="issue_read", now=T0) is True
        assert br.caller_backoff_status(RK, operation="issue_read", now=T0) is None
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
        br.note_caller_error(RK, 403, operation="issues/62")
        assert reg.get_sample_value(
            metrics.CALLER_FAIL_TOTAL_METRIC,
            {"repo_key": RK, "status_code": "403", "operation": "issues/_"}) == 1.0

    def test_hint_emitted_once_per_key(self, store, caplog):
        with caplog.at_level("INFO"):
            br.note_caller_error(RK, 403, operation="issue_read")
            br._caller_log_deduper().reset()
            br.note_caller_error(RK, 403, operation="issue_read")
        hints = [r for r in caplog.records if "hint=caller credential issue" in r.getMessage()]
        assert len(hints) == 1

    def test_hint_not_repeated_after_backoff_expiry(self, store, caplog):
        with caplog.at_level("INFO"):
            br.note_caller_error(RK, 403, operation="issue_read", now=T0)
            assert br.allow_caller_read(
                RK, operation="issue_read", now=T0 + timedelta(seconds=3600)) is True
            br._caller_log_deduper().reset()
            br.note_caller_error(
                RK, 403, operation="issue_read", now=T0 + timedelta(seconds=3601))
        hints = [r for r in caplog.records if "hint=caller credential issue" in r.getMessage()]
        assert len(hints) == 1

    def test_failure_hint_discriminates_status(self):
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
        assert br.allow_caller_read(RK, operation="issue_read") is False

    def test_get_issue_success_clears_shared_backoff(self, store, monkeypatch):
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
        assert detail["error_code"] != "TOKEN_PERMISSION_INSUFFICIENT"
