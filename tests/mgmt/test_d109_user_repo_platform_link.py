from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.api.platform_object_ddl import PLATFORM_OBJECT_DDL
from src.kernel.persistence.repositories_platform_object import (
    ChannelRepoLinkRepo,
    UserRepoPlatformLinkRepo,
)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    raw = engine.raw_connection()
    raw.executescript(PLATFORM_OBJECT_DDL)
    raw.commit()
    s = Session(engine)
    s.execute(text(
        "INSERT INTO grape_t_repo_platforms (id,provider,name,enabled) VALUES "
        "('p1','gitee','Gitee',1),('p2','gitcode','GitCode',1),('p3','codearts','CodeArts',1)"
    ))
    s.execute(text(
        "INSERT INTO grape_t_channel_repo_link (id,oauth_provider,repo_provider,source) VALUES "
        "('l1','gitee','gitee','derived'),"
        "('l2','gitcode','gitcode','derived')"
    ))
    s.commit()
    yield s
    s.close()
    engine.dispose()


def test_relation_table_has_no_state_columns(session):
    cols = {r[1] for r in session.execute(text("PRAGMA table_info(grape_t_user_repo_platform_link)"))}
    assert {"user_id", "repo_provider", "linked_at", "revoked_at", "revoked_reason"} <= cols
    assert "via_bits" not in cols and "status" not in cols


def test_link_expands_targets_by_channel_repo_link(session, monkeypatch):
    from src.domains.platform import hooks

    monkeypatch.setattr("src.kernel.persistence.uow.uow", lambda: _Passthrough(session))
    hooks.on_oauth_login("u1", "gitee")
    assert UserRepoPlatformLinkRepo.get(session, "u1", "gitee") is not None
    hooks.on_oauth_login("u1", "huawei")
    assert UserRepoPlatformLinkRepo.get(session, "u1", "huawei") is None


def test_pat_saved_links_without_channel(session, monkeypatch):
    from src.domains.platform import hooks

    monkeypatch.setattr("src.kernel.persistence.uow.uow", lambda: _Passthrough(session))
    hooks.on_pat_saved("u9", "gitcode")
    row = UserRepoPlatformLinkRepo.get(session, "u9", "gitcode")
    assert row is not None and row.revoked_at == ""


def test_platform_disabled_writes_reason(session, monkeypatch):
    from src.domains.platform import hooks

    monkeypatch.setattr("src.kernel.persistence.uow.uow", lambda: _Passthrough(session))
    UserRepoPlatformLinkRepo.link(session, "u1", "gitee")
    hooks.on_platform_disabled("u1", "gitee")
    row = UserRepoPlatformLinkRepo.get(session, "u1", "gitee")
    assert row.revoked_at and row.revoked_reason == "disabled_by_user"


def test_link_merge_keeps_manual_rows_and_cleans_config_rows(session):
    ChannelRepoLinkRepo.merge_for_oauth(session, "gitee", [
        {"repo_provider": "gitee", "source": "config"},
    ], "h1")
    session.execute(text(
        "INSERT INTO grape_t_channel_repo_link (id,oauth_provider,repo_provider,source) "
        "VALUES ('m1','gitee','codearts','manual')"
    ))
    session.commit()

    ChannelRepoLinkRepo.merge_for_oauth(session, "gitee", [
        {"repo_provider": "gitee", "source": "config"},
    ], "h2")
    rows = {r.repo_provider: r.source for r in ChannelRepoLinkRepo.list_by_oauth(session, "gitee")}
    assert rows.get("codearts") == "manual", "manual 行被配置覆盖/删除"
    assert rows.get("gitee") == "config"

    n = ChannelRepoLinkRepo.merge_for_oauth(session, "gitee", [
        {"repo_provider": "codearts", "source": "config"},
    ], "h3")
    rows = [r for r in ChannelRepoLinkRepo.list_by_oauth(session, "gitee")]
    assert n == 0 and len(rows) == 1 and rows[0].source == "manual"


def test_bind_path_writes_relation_hook():
    src = Path(__file__).resolve().parents[2] / "src" / "domains" / "mgmt" / "routes" / "grape_auth.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_handle_oauth_bind")
    calls = {c.func.id for c in ast.walk(fn)
             if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    assert "_hook_platform_link" in calls, "绑定路径未写关系（此前只在登录路径写）"


class _Passthrough:

    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *a):
        self.session.flush()
        return False

def test_link_pair_is_the_only_criterion(session, monkeypatch):
    from src.domains.platform import hooks

    monkeypatch.setattr("src.kernel.persistence.uow.uow", lambda: _Passthrough(session))
    session.execute(text(
        "INSERT INTO grape_t_channel_repo_link (id,oauth_provider,repo_provider,source) VALUES "
        "('x1','huawei','codearts','config'),"
        "('x2','gitlab','gitee','config'),"
        "('x3','github','codearts','config')"
    ))
    session.commit()
    hooks.on_oauth_login("u2", "huawei")
    assert UserRepoPlatformLinkRepo.get(session, "u2", "codearts") is not None, "配了配对就建行（不看 relation 档位）"
    hooks.on_oauth_login("u3", "gitlab")
    assert UserRepoPlatformLinkRepo.get(session, "u3", "gitee") is not None, "跨名配对同样建行"
    hooks.on_oauth_login("u5", "github")
    assert UserRepoPlatformLinkRepo.get(session, "u5", "codearts") is not None, "建行不看 drivers 声明"


def test_self_domain_is_implicit_but_cross_name_needs_a_pair(session, monkeypatch):
    from src.domains.platform import hooks

    monkeypatch.setattr("src.kernel.persistence.uow.uow", lambda: _Passthrough(session))
    session.execute(text("DELETE FROM grape_t_channel_repo_link"))
    session.commit()
    hooks.on_oauth_login("u6", "gitcode")
    assert UserRepoPlatformLinkRepo.get(session, "u6", "gitcode") is not None, "同域应天然建行（无需配对）"
    hooks.on_oauth_login("u7", "huawei")
    assert UserRepoPlatformLinkRepo.get(session, "u7", "huawei") is None, "纯登录渠道无配对不建行"


def test_clear_pat_cascade_syncs_relation(monkeypatch):
    import inspect

    from src.domains.mgmt.routes import settings as st

    src = inspect.getsource(st._cascade_pat_clear)
    assert "on_pat_deleted" in src, "清 PAT 级联没有同步关系表（关系行残留 → has_any 仍为 true）"


def test_login_kicks_projects_refresh(monkeypatch):
    from src.domains.platform import hooks

    calls = []
    monkeypatch.setattr(hooks, "_kick_user_projects_refresh", lambda uid: calls.append(uid))
    monkeypatch.setattr(hooks, "_targets", lambda s, p: [])
    monkeypatch.setattr("src.kernel.persistence.uow.uow", lambda: _Passthrough(None))
    hooks.on_oauth_login("u4", "gitee")
    hooks.on_pat_saved("u4", "gitee")
    assert calls == ["u4", "u4"]


def test_link_is_single_statement_idempotent(session):
    from sqlalchemy import text as _t

    uid = "01a1da93-25f3-7050-b873-85070cf15f5e"
    UserRepoPlatformLinkRepo.link(session, uid, "gitee")
    UserRepoPlatformLinkRepo.link(session, uid, "gitee")
    session.commit()

    rows = session.execute(_t(
        "SELECT COUNT(*) FROM grape_t_user_repo_platform_link WHERE user_id=:u"
    ), {"u": uid}).scalar_one()
    assert rows == 1, f"重复 link 产生了多行：{rows}"

    UserRepoPlatformLinkRepo.revoke(session, uid, "gitee", "unbound")
    session.commit()
    row = UserRepoPlatformLinkRepo.get(session, uid, "gitee")
    assert row.revoked_at, "撤销后应带 revoked_at"

    UserRepoPlatformLinkRepo.link(session, uid, "gitee")
    session.commit()
    row = UserRepoPlatformLinkRepo.get(session, uid, "gitee")
    assert row.revoked_at == "" and row.revoked_reason == "", "重新 link 应复活关系行"
