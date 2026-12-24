"""Issue #6822: probe stale fuse observability without deleting managed rows.

Baseline (Issue #6876) stops treating a 404 as proof of deletion: the probe
keeps every managed row and only marks missing webhooks as pending repair.
This change keeps that safety rule and turns the old whole-round abort into an
observability fuse: a round with more unreachable repos than the configured
batch publishes one obs event, bumps the fuse counter, reports pending and
writes an audit record with every repo_key and both probe signals.
"""
import os

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC_DIR, "data", "test_sessions.db"))
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import unittest
import urllib.error
from unittest.mock import patch

from src.domains.mgmt.routes import repos as repos_mod
from src.domains.insight.observability.events import bus
from src.kernel.token_resolver import TokenResolver

USER_TOKEN = "user-tok"
BOT_TOKEN = "bot-tok"


class _FakeResp:
    def __init__(self, body=b"[]"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _api_root(owner, name):
    return f"https://gitcode.com/api/v5/repos/{owner}/{name}"


def _urlopen(status_map, hooks_map):
    def _fake(req, timeout=None):
        bare = req.full_url.split("?", 1)[0]
        if bare in hooks_map:
            code, body = hooks_map[bare]
        elif bare in status_map:
            code, body = status_map[bare], b"[]"
        else:
            raise AssertionError(f"unexpected url: {bare}")
        if code != 200:
            raise urllib.error.HTTPError(req.full_url, code, "err", {}, None)
        return _FakeResp(body)

    return _fake


def _repo_row(repo_key, owner, name, webhook_id=0):
    return {"repo_key": repo_key, "repo_owner": owner, "repo_name": name, "webhook_id": webhook_id}


def _run_probe(n_stale, bot_token=BOT_TOKEN):
    stale = [f"gitcode:del-org/repo-{i}" for i in range(n_stale)]
    live = "gitcode:live-org/live-repo"
    repos = [_repo_row(k, *k.split(":")[1].split("/")) for k in stale]
    repos.append(_repo_row(live, "live-org", "live-repo", webhook_id=999))

    status_map = {_api_root(*k.split(":")[1].split("/")): 404 for k in stale}
    status_map[_api_root("live-org", "live-repo")] = 200
    hooks_map = {_api_root("live-org", "live-repo") + "/hooks": (200, b'[{"id": 1}]')}

    audit_calls = []
    published = []

    with patch.object(repos_mod, "user_db") as udb, \
         patch.object(repos_mod, "_probe_repo_token", return_value=USER_TOKEN), \
         patch.object(TokenResolver, "read_stored_token", return_value=bot_token), \
         patch("src.domains.mgmt.vcs.create_provider"), \
         patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
               return_value={"username": "t"}), \
         patch.object(repos_mod, "log_audit", side_effect=lambda *a, **k: audit_calls.append((a, k))), \
         patch.object(repos_mod, "_probe_stale_obs") as obs, \
         patch.object(bus, "publish", side_effect=lambda ev: published.append(ev)), \
         patch("src.kernel.repo_cleanup.cascade_cleanup_repo_data") as cascade, \
         patch("urllib.request.urlopen", side_effect=_urlopen(status_map, hooks_map)):
        udb.get_managed_repos.return_value = list(repos)
        udb.set_host_status.return_value = None
        repos_mod._probe_stale_repos(1)
        return udb, obs, audit_calls, published, cascade


def test_fuse_round_keeps_managed_rows_and_marks_webhook_missing():
    udb, _, _, _, cascade = _run_probe(n_stale=5)
    cascade.assert_not_called()
    udb.remove_managed_repo.assert_not_called()
    udb.set_host_status.assert_any_call(
        "gitcode:live-org/live-repo", "webhook_missing", "create_webhook",
        repos_mod._host_error_text("webhook_lost"))


def test_fuse_publishes_obs_event_with_batch_and_pending():
    _, obs, _, published, _ = _run_probe(n_stale=5)
    assert len(published) == 1
    event = published[0]
    assert event.type == "probe_stale_fuse"
    payload = event.payload
    assert payload["stale_count"] == 5
    assert payload["batch"] == repos_mod.PROBE_STALE_BATCH == 2
    assert payload["pending"] == 5
    assert len(payload["repos"]) == 5
    assert all(set(r) >= {"repo_key", "user_token_404", "bot_token_404"} for r in payload["repos"])
    assert all(r["user_token_404"] is True and r["bot_token_404"] is True
               for r in payload["repos"])
    obs.observe_fuse.assert_called_once_with(5)


def test_fuse_writes_audit_detail_with_pending_and_signals():
    _, _, audit_calls, _, _ = _run_probe(n_stale=5)
    fuse_audits = [k for a, k in audit_calls if a[0] == "probe_stale_fuse"]
    assert fuse_audits, audit_calls
    detail = fuse_audits[0]["detail"]
    assert detail["stale_count"] == 5
    assert detail["batch"] == repos_mod.PROBE_STALE_BATCH
    assert detail["pending"] == 5
    assert len(detail["repos"]) == 5
    assert all(r["user_token_404"] is True and r["bot_token_404"] is True
               for r in detail["repos"])


def test_bot_signal_is_false_when_no_bot_token():
    _, _, _, published, _ = _run_probe(n_stale=3, bot_token="")
    payload = published[0].payload
    assert all(r["user_token_404"] is True and r["bot_token_404"] is False
               for r in payload["repos"])


def test_non_fuse_round_sets_pending_without_event():
    _, obs, audit_calls, published, _ = _run_probe(n_stale=2)
    assert published == []
    assert [a for a, _ in audit_calls if a[0] == "probe_stale_fuse"] == []
    obs.set_pending.assert_called_once_with(2)
    obs.observe_fuse.assert_not_called()


def test_zero_stale_clears_pending():
    _, obs, _, published, _ = _run_probe(n_stale=0)
    assert published == []
    obs.set_pending.assert_called_once_with(0)


def test_batch_default_env_override_and_clamp():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("PROBE_STALE_BATCH", None)
        assert repos_mod._resolve_probe_stale_batch(None) == 2
    assert repos_mod._resolve_probe_stale_batch("") == 2
    assert repos_mod._resolve_probe_stale_batch("abc") == 2
    assert repos_mod._resolve_probe_stale_batch("5") == 5
    assert repos_mod._resolve_probe_stale_batch("0") == 1
    assert repos_mod._resolve_probe_stale_batch("-3") == 1
    assert repos_mod._resolve_probe_stale_batch("999") == repos_mod.PROBE_STALE_BATCH_MAX
    with patch.dict(os.environ, {"PROBE_STALE_BATCH": "7"}, clear=False):
        assert repos_mod._resolve_probe_stale_batch(None) == 7


def test_install_registers_metrics_idempotently_and_tracks_values():
    from src.kernel import probe_stale_observability as obs_mod
    try:
        from prometheus_client import CollectorRegistry
    except Exception:
        raise unittest.SkipTest("prometheus_client unavailable")
    registry = CollectorRegistry()
    obs_mod.install(registry)
    obs_mod.install(registry)
    obs_mod.observe_fuse(3)
    obs_mod.observe_fuse(5)
    samples = {s.name: s.value for m in registry.collect() for s in m.samples}
    assert samples["probe_stale_fuse_total"] == 2.0
    assert samples["probe_stale_pending"] == 5.0
    obs_mod.set_pending(0)
    samples = {s.name: s.value for m in registry.collect() for s in m.samples}
    assert samples["probe_stale_pending"] == 0.0
    from src.domains.insight.observability import registry as insight_registry
    obs_mod.observe_fuse(1)
    obs_mod.set_pending(0)
    insight_samples = {s.name: s.value for m in insight_registry.collect() for s in m.samples}
    assert "probe_stale_fuse_total" in insight_samples
    assert "probe_stale_pending" in insight_samples