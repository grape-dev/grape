from __future__ import annotations

import json

import pytest

from src.kernel import token_service as ts


@pytest.fixture()
def unbound(monkeypatch):
    import src.kernel.ports.vcs_provider as vp
    from src.kernel.ports._base import PortNotBound

    def _raise(*a, **k):
        raise PortNotBound("ports not bound in worker")

    monkeypatch.setattr(vp, "create_provider_from_repo_key", _raise)
    monkeypatch.setattr(ts, "_PortNotBound", PortNotBound, raising=False)
    monkeypatch.setattr(ts, "_PORT_UNBOUND_WARNED", False, raising=False)
    return ts


def test_provider_or_none_degrades_without_nameerror(unbound):
    assert unbound._provider_or_none("gitcode:org-a/repo-a") is None


def test_warning_is_logged_once_per_process(unbound, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        assert unbound._provider_or_none("gitcode:org-a/repo-a") is None
    first = [r for r in caplog.records if "端口未绑定" in r.getMessage()]
    assert len(first) == 1

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert unbound._provider_or_none("gitcode:org-b/repo-b") is None
    again = [r for r in caplog.records if "端口未绑定" in r.getMessage()]
    assert again == []


def test_bot_token_reads_empty_when_unbound(unbound):
    assert unbound.get_repo_bot_token("gitcode:org-a/repo-a") == ""
    assert unbound.get_bot_identity_token("gitcode:org-a/repo-a") == ""
