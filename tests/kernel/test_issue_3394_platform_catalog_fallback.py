from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

FILE_PLATFORMS = {"gitcode", "github", "gitee", "gitlab"}


def _port_unbound(monkeypatch):
    from src.kernel.ports import vcs_cards

    def _boom():
        raise RuntimeError("kernel port 'vcs_cards' is not bound")

    monkeypatch.setattr(vcs_cards, "list_vcs_platforms", _boom)


def test_catalog_from_dir_resolves_repo_root():
    from src.kernel import repo_key

    assert repo_key._catalog_providers_from_dir() >= FILE_PLATFORMS


def test_catalog_falls_back_when_port_raises(monkeypatch):
    from src.kernel import repo_key

    _port_unbound(monkeypatch)
    assert repo_key._catalog_providers() >= FILE_PLATFORMS
    cands = repo_key.repo_key_candidates("gitcode:o/r")
    assert {"gitee:o/r", "github:o/r", "gitlab:o/r"} <= set(cands)


def test_catalog_falls_back_when_port_returns_empty(monkeypatch):
    from src.kernel import repo_key
    from src.kernel.ports import vcs_cards

    monkeypatch.setattr(vcs_cards, "list_vcs_platforms", lambda: [])
    assert repo_key._catalog_providers() >= FILE_PLATFORMS
    assert "gitee:o/r" in repo_key.repo_key_candidates("gitcode:o/r")


def test_check_repo_access_accepts_non_default_prefix(monkeypatch):
    from fastapi import HTTPException

    from src.api import deps

    _port_unbound(monkeypatch)
    monkeypatch.setattr(deps.user_db, "get_managed_repos",
                        lambda uid: [{"repo_key": "gitee:o/r"}])
    user = {"id": "it3394-user", "auth_type": "jwt"}

    deps.check_repo_access(user, "o/r")
    with pytest.raises(HTTPException):
        deps.check_repo_access(user, "other/repo")


def test_three_db_bootstrap_binds_kernel_ports(monkeypatch):
    from src.api import contracts_wiring, server_common

    bind_calls = []
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setattr(contracts_wiring, "bind_all",
                        lambda **kw: bind_calls.append(kw) or [])
    monkeypatch.setattr("src.api.db_setup.run_domain_migrations", lambda: None)

    server_common.init_process_db()

    assert bind_calls, "三库模式进程启动必须绑定 kernel 端口（装配层职责）"
