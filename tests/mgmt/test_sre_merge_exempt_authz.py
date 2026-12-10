# -*- coding: utf-8 -*-
"""sre 豁免 / 自动收口两个仓库级开关端点的鉴权（A9 水平越权防护）。

任意已登录用户不得读改他人托管仓的开关：非成员 JWT 必须 403，
且 403 发生在任何读写之前。
"""
import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from src.api import deps  # noqa: E402
from src.domains.mgmt.routes import repos  # noqa: E402


def _user(uid="9"):
    return {"id": uid, "auth_type": "jwt"}


@pytest.fixture()
def writes(monkeypatch):
    """任何写操作都不应发生：直接计数。"""
    calls = []
    from src.domains.runtime import meta_switch

    def _save(*a, **kw):
        calls.append(("save", a))
        return {"ok": True, "scope": "repo", "repo_key": a[1], "enabled": True}

    monkeypatch.setattr(meta_switch, "save", _save)
    monkeypatch.setattr(meta_switch, "snapshot", lambda *a, **kw: calls.append(("snapshot", a)) or {})
    monkeypatch.setattr(repos, "_resolve_scene_recommend_repo_key",
                        lambda o, r, provider="": f"gitcode:{o}/{r}")
    monkeypatch.setattr(repos, "log_audit", lambda *a, **kw: None)
    return calls


def _non_member(monkeypatch):
    monkeypatch.setattr(deps.user_db, "get_managed_repos", lambda uid: [])
    monkeypatch.setattr("src.domains.mgmt.repo_hosting.is_repo_hosted", lambda rk: True)


def _member(monkeypatch, repo_key="gitcode:other/repo"):
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": repo_key}])


@pytest.mark.parametrize("endpoint", [
    lambda u: repos.get_sre_merge_exempt("other", "repo", provider="", scene_id="", user=u),
    lambda u: repos.set_sre_merge_exempt("other", "repo", repos.SreMergeExemptBody(enabled=False),
                                         provider="", user=u),
    lambda u: repos.get_issue_closed_autoclose("other", "repo", provider="", scene_id="", user=u),
    lambda u: repos.set_issue_closed_autoclose("other", "repo",
                                               repos.IssueClosedAutocloseBody(enabled=True),
                                               provider="", user=u),
])
def test_non_member_gets_403_before_any_io(monkeypatch, writes, endpoint):
    _non_member(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        endpoint(_user())
    assert exc.value.status_code == 403, exc.value.detail
    assert writes == [], "鉴权失败时不得读写开关"


def test_member_can_write_sre_switch(monkeypatch, writes):
    _member(monkeypatch)
    out = repos.set_sre_merge_exempt("other", "repo", repos.SreMergeExemptBody(enabled=True),
                                     provider="", user=_user())
    assert out["ok"] is True
    assert [c[0] for c in writes] == ["save"]


def test_member_can_read_scene_switch(monkeypatch, writes):
    _member(monkeypatch)
    repos.get_sre_merge_exempt("other", "repo", provider="", scene_id="scene-1", user=_user())
    assert [c[0] for c in writes] == ["snapshot"]


def test_sre_switch_audit_event_is_registered(monkeypatch):
    """F1（C3）：开关 PUT 的审计事件类型必须已登记，否则审计行被静默丢弃。"""
    from src.domains.mgmt.auth import audit

    assert "repos_sre_merge_exempt_set" in audit.EVENT_TYPES
    assert "repos_issue_closed_autoclose_set" in audit.EVENT_TYPES


def test_sre_switch_put_writes_real_audit_row(monkeypatch):
    """不 stub log_audit：走真实审计链，落库后能查到该 event_type 的行。"""
    import src.api.deps as deps
    from src.domains.mgmt.auth import audit
    from src.domains.runtime import meta_switch
    from src.kernel.session_manager import db, db_lock

    store = {}
    monkeypatch.setattr(meta_switch, "set_repo",
                        lambda prefix, repo, enabled: store.__setitem__(repo, enabled))
    monkeypatch.setattr(meta_switch, "get_repo", lambda prefix, repo: store.get(repo))
    monkeypatch.setattr(repos, "_resolve_scene_recommend_repo_key",
                        lambda o, r, provider="": f"gitcode:{o}/{r}")
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitcode:owner/repo"}])

    repos.set_sre_merge_exempt("owner", "repo", repos.SreMergeExemptBody(enabled=False),
                               provider="", user={"id": 77, "auth_type": "jwt"})

    with db_lock:
        c = db.cursor()
        c.execute("SELECT event_type, user_id, operator_id FROM audit_logs "
                  "WHERE event_type='repos_sre_merge_exempt_set' ORDER BY seq DESC LIMIT 1")
        row = c.fetchone()
    assert row is not None, "开关写入必须留审计行"
    assert str(row[1]) == "77" and str(row[2]) == "77"
    assert audit  # 保持 import 明确用途
