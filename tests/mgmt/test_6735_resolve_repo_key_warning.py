"""Issue #6735：_resolve_repo_key 的 DB 查询异常不再静默吞掉，改落 warning。"""
import logging

from src.domains.mgmt.routes.scenes import _resolve_repo_key
from src.kernel.repo_key import to_repo_key


def test_resolve_repo_key_logs_warning_and_returns_fallback(monkeypatch, caplog):
    class BoomDB:
        def cursor(self):
            raise RuntimeError("managed_repos unavailable")

    monkeypatch.setattr("src.kernel.repo_key.repo_key_candidates",
                        lambda repo: ("gitcode:acme/web",))

    from src.kernel import session_manager
    monkeypatch.setattr(session_manager, "db", BoomDB())

    repo = "acme/web"
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        got = _resolve_repo_key(repo)

    assert got == to_repo_key(repo)
    assert any("_resolve_repo_key" in r.getMessage() and repo in r.getMessage()
               and "managed_repos unavailable" in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]
