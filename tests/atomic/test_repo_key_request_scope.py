"""Atomic tests: request-scoped repo platform isolation (X-Repo-Key).

Behavior contract of ``src/kernel/repo_key.py``:

- No request context -> legacy behavior (bare key defaults to ``gitcode:``,
  candidates still span every registered platform).
- Request context carries ``<provider>:<owner>/<repo>`` -> a bare or prefixed
  key for that same repo resolves to that provider only, so a repository view
  reads/writes the repository of its own platform instead of merging with a
  same-named repository on another platform.
- Request context for repo A must not change resolution for repo B.
"""
import os
import sys

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _ROOT)

import pytest

from src.kernel.repo_key import (
    current_request_provider,
    repo_key_candidates,
    reset_request_repo_key,
    set_request_repo_key,
    to_repo_key,
)

pytestmark = pytest.mark.atomic

REPO = "acme/widgets"
OTHER = "acme/other"


@pytest.fixture
def scope():
    """（进入请求级平台上下文；退出时复位，避免上下文泄漏到后续用例）"""
    tokens = []

    def _enter(repo_key):
        tokens.append(set_request_repo_key(repo_key))
        return tokens[-1]

    yield _enter
    for token in reversed(tokens):
        reset_request_repo_key(token)


class TestLegacyBehaviorWithoutContext:
    def test_bare_key_defaults_to_gitcode(self):
        assert to_repo_key(REPO) == f"gitcode:{REPO}"

    def test_prefixed_key_is_idempotent(self):
        assert to_repo_key(f"github:{REPO}") == f"github:{REPO}"

    def test_candidates_span_platforms(self):
        cands = repo_key_candidates(REPO)
        assert REPO in cands
        assert f"gitcode:{REPO}" in cands


class TestScopedResolution:
    def test_bare_key_follows_context_provider(self, scope):
        scope(f"github:{REPO}")
        assert current_request_provider(REPO) == "github"
        assert to_repo_key(REPO) == f"github:{REPO}"

    def test_prefixed_key_collapses_to_single_candidate(self, scope):
        scope(f"github:{REPO}")
        assert repo_key_candidates(REPO) == [f"github:{REPO}"]
        assert repo_key_candidates(f"github:{REPO}") == [f"github:{REPO}"]

    def test_other_repo_keeps_legacy_resolution(self, scope):
        scope(f"github:{REPO}")
        assert current_request_provider(OTHER) == ""
        assert to_repo_key(OTHER) == f"gitcode:{OTHER}"
        assert f"gitcode:{OTHER}" in repo_key_candidates(OTHER)

    def test_explicit_provider_wins_over_context(self, scope):
        scope(f"github:{REPO}")
        assert to_repo_key(REPO, "gitee") == f"gitee:{REPO}"

    def test_reset_restores_legacy(self):
        token = set_request_repo_key(f"github:{REPO}")
        assert to_repo_key(REPO) == f"github:{REPO}"
        reset_request_repo_key(token)
        assert to_repo_key(REPO) == f"gitcode:{REPO}"
