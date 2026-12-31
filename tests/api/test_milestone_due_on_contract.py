import importlib

import pytest
from fastapi import HTTPException

gra = importlib.import_module("src.api.git_repo_api")
gitcode = importlib.import_module("src.domains.runtime.vcs.providers.gitcode")
gitee = importlib.import_module("src.domains.runtime.vcs.providers.gitee")
github = importlib.import_module("src.domains.runtime.vcs.providers.github")

_USER = {"id": 1, "username": "milestone_contract_tester"}


def test_contract_switches_declared():
    assert gitcode.MILESTONE_DUE_ON_REQUIRED is True
    assert gitee.MILESTONE_DUE_ON_REQUIRED is True
    assert getattr(github, "MILESTONE_DUE_ON_REQUIRED", False) is False
    assert gitcode.MILESTONE_UPDATE_PRESERVE_STATE is True
    assert getattr(github, "MILESTONE_UPDATE_PRESERVE_STATE", False) is False
    assert getattr(gitee, "MILESTONE_UPDATE_PRESERVE_STATE", False) is False


def _mock_transport(monkeypatch):
    calls = []

    def fake_req(provider, method, url, token, payload=None):
        calls.append({"provider": provider, "method": method,
                      "url": url, "payload": payload})
        _due = (payload or {}).get("due_on") if isinstance(payload, dict) else None
        return {"number": 1070827, "title": "probe", "state": "active",
                **({"due_on": _due} if _due else {})}

    monkeypatch.setattr(gra, "_vcs_req", fake_req)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    return calls


def test_github_missing_due_on_passes_through(monkeypatch):
    calls = _mock_transport(monkeypatch)
    out = gra.create_milestone("example-user", "example-repo",
                               gra.MilestoneCreateBody(title="probe"),
                               user=_USER, p="github")
    assert len(calls) == 1, "github 缺 due_on 必须放行到上游"
    assert "due_on" not in (calls[0]["payload"] or {})
    assert out["state"] == "open", "active→open 归一化保持"


@pytest.mark.parametrize("provider", ["gitcode", "gitee"])
def test_v5_family_missing_due_on_rejected_readable(provider, monkeypatch):
    calls = _mock_transport(monkeypatch)
    with pytest.raises(HTTPException) as ei:
        gra.create_milestone("example-user", "example-repo",
                             gra.MilestoneCreateBody(title="probe"),
                             user=_USER, p=provider)
    assert ei.value.status_code == 400
    msg = str(ei.value.detail)
    assert "due_on" in msg and "到期日" in msg, f"400 文案必须可读且点明字段: {msg}"
    assert "GitHub 可省略" in msg, "文案需写死契约差异，帮调用方定位"
    assert not calls, "拦截必须发生在上游调用之前（缺 due_on 不得外呼）"


def test_gitcode_due_on_still_date_only(monkeypatch):
    calls = _mock_transport(monkeypatch)
    gra.create_milestone("example-user", "example-repo",
                         gra.MilestoneCreateBody(title="probe", due_on="2026-12-31T23:59:59Z"),
                         user=_USER, p="gitcode")
    assert calls[0]["payload"]["due_on"] == "2026-12-31", (
        "MILESTONE_DUE_DATE_ONLY 裁剪必须与必填拦截正交共存")


def test_gitee_due_on_passthrough_format_kept(monkeypatch):
    calls = _mock_transport(monkeypatch)
    gra.create_milestone("example-user", "example-repo",
                         gra.MilestoneCreateBody(title="probe", due_on="2026-12-31"),
                         user=_USER, p="gitee")
    assert calls[0]["payload"]["due_on"] == "2026-12-31"


def test_github_date_only_due_on_normalized_to_datetime(monkeypatch):
    calls = _mock_transport(monkeypatch)
    gra.create_milestone("example-user", "example-repo",
                         gra.MilestoneCreateBody(title="probe", due_on="2026-12-11"),
                         user=_USER, p="github")
    assert calls[0]["payload"]["due_on"] == "2026-12-11T00:00:00Z"


def test_github_datetime_due_on_passthrough(monkeypatch):
    calls = _mock_transport(monkeypatch)
    gra.create_milestone("example-user", "example-repo",
                         gra.MilestoneCreateBody(title="probe",
                                                due_on="2026-12-11T00:00:00Z"),
                         user=_USER, p="github")
    assert calls[0]["payload"]["due_on"] == "2026-12-11T00:00:00Z"


def test_update_milestone_due_on_dialect_normalized(monkeypatch):
    calls = _mock_transport(monkeypatch)
    gra.update_milestone("example-user", "example-repo", "1070827",
                         gra.MilestoneUpdateBody(due_on="2026-12-11T23:59:59Z"),
                         user=_USER, p="gitcode")
    patch = next(c for c in calls if c["method"] == "PATCH")
    assert patch["payload"]["due_on"] == "2026-12-11", "v5 侧截日期（create 同口径）"
    calls = _mock_transport(monkeypatch)
    gra.update_milestone("example-user", "example-repo", "1070827",
                         gra.MilestoneUpdateBody(due_on="2026-12-11"),
                         user=_USER, p="github")
    patch = next(c for c in calls if c["method"] == "PATCH")
    assert patch["payload"]["due_on"] == "2026-12-11T00:00:00Z", (
        "github 侧补时间（create 同口径）")
