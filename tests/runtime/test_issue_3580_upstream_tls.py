from __future__ import annotations

import inspect
import os

import pytest

from src.kernel import upstream_http as uh


class _FakeCard:
    def __init__(self, provider, api_base, dialect, ca_bundle=""):
        self.provider = provider
        self.api_base = api_base
        self.dialect = dialect
        self.ca_bundle = ca_bundle


@pytest.fixture()
def cards(monkeypatch):
    cards = {
        "gitlab-corp": _FakeCard("gitlab-corp", "https://gl.corp/api/v4", "gitlab", "/tmp/gl-ca.pem"),
        "gitcode": _FakeCard("gitcode", "https://gitcode.com/api/v5", "gitcode"),
        "gitlab": _FakeCard("gitlab", "https://gitlab.com/api/v4", "gitlab"),
    }
    monkeypatch.setattr("src.domains.runtime.vcs.platform_card.get_platform_card",
                        lambda p: cards.get(p))
    monkeypatch.setattr("src.kernel.ports.vcs_cards.list_vcs_platforms",
                        lambda: list(cards.keys()))
    monkeypatch.setattr("src.kernel.ports.vcs_cards.get_platform_card",
                        lambda p: cards.get(p))
    uh.reset_cache()
    yield cards
    uh.reset_cache()


def test_policy_takes_card_ca_and_disables_redirects_for_gitlab(cards):
    ca, follow = uh.policy_for("https://gl.corp/api/v4/projects/a%2Fb/issues")
    assert ca == "/tmp/gl-ca.pem"
    assert follow is False


def test_policy_keeps_legacy_semantics_for_other_platforms(cards):
    assert uh.policy_for("https://gitcode.com/api/v5/repos/a/b/issues") == ("", True)
    assert uh.policy_for("https://example.com/whatever") == ("", True)


def test_no_redirect_handler_refuses_to_follow():
    assert uh._NoRedirect().redirect_request(
        None, None, 302, "", {}, "https://evil") is None


def test_ssl_context_plain_and_missing_ca():
    assert uh.ssl_context("") is None
    assert uh.ssl_context("/definitely/missing/ca.pem") is None


def test_ssl_context_with_system_bundle():
    for cand in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
        if os.path.exists(cand):
            assert uh.ssl_context(cand) is not None
            return
    pytest.skip("no system CA bundle on this host")


def test_all_upstream_call_sites_use_the_policy_entry():
    from src.domains.mgmt.vcs import base as vcs_base
    from src.domains.runtime.vcs import api_client
    from src.kernel import vcs_gitlab_hooks

    for fn in (vcs_base.GenericVcsProvider._http_with_headers,
               api_client.VcsApiClient._do_request,
               vcs_gitlab_hooks._request):
        assert "open_with_policy" in inspect.getsource(fn), f"{fn} 未走上游统一入口"
