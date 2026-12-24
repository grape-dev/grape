import logging
import time
import uuid

import pytest

import src.kernel.repo_bot_observability as obs
import src.kernel.token_resolver as tr
from src.kernel.ports import vcs_provider as _vcs_provider

_NS = "x3740"


def _rk(tag=""):
    return f"gitcode:{_NS}{tag}{uuid.uuid4().hex[:8]}/repo"


def _strategy(rk):
    return tr.RepoBotToken(_vcs_provider.create_provider_from_repo_key(rk))


@pytest.fixture
def fake_ports(monkeypatch):
    state = {"rc": "", "legacy": "", "rc_reads": 0, "legacy_reads": 0, "audit": []}

    class _FakeTokens:
        def get_repo_credential_meta(self, repo_key, cred_type):
            state["rc_reads"] += 1
            if cred_type != "bot" or not state["rc"]:
                return None
            return {"value": state["rc"], "id": "rc-id-1"}

        def get_host_user_id(self, repo_key):
            return ""

        def repo_secret_decrypt(self, raw):
            return raw

    class _FakeRepos:
        def repo_bot_token_from_legacy_column_any(self, repo_key, column):
            state["legacy_reads"] += 1
            return state["legacy"]

        def repo_bot_token_status_any(self, repo_key):
            return ""

        def set_repo_bot_token_status_any(self, repo_key, status):
            return True

    import src.kernel.persistence.credential_usage_log as cul

    fake_tokens = _FakeTokens()
    monkeypatch.setattr(tr, "_tokens", fake_tokens)
    monkeypatch.setattr(tr, "_repos", _FakeRepos())
    state["tokens"] = fake_tokens

    def _log_usage(credential_id="", user_id=0, **kwargs):
        state["audit"].append(kwargs.get("operation", ""))

    monkeypatch.setattr(cul, "log_usage", _log_usage)
    tr.invalidate_repo_bot_token_cache()
    tr._fallback_warn_at.clear()
    yield state
    tr.invalidate_repo_bot_token_cache()
    tr._fallback_warn_at.clear()


@pytest.fixture
def no_cache(monkeypatch):
    monkeypatch.setenv("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "0")


@pytest.fixture
def long_cache(monkeypatch):
    monkeypatch.setenv("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "60")


def _fallback_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and "historical column fallback hit" in r.getMessage()]



def test_legacy_fallback_log_rate_limited_unless_counter(caplog, fake_ports, no_cache):
    from prometheus_client import CollectorRegistry, generate_latest

    rk = _rk("log")
    fake_ports["legacy"] = "tok-legacy"
    strategy = _strategy(rk)
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    registry = CollectorRegistry()
    obs.install(registry)

    for _ in range(999):
        assert strategy.get_token(rk) == "tok-legacy"
    assert len(_fallback_warnings(caplog)) == 1, "同一 (repo, field) 一小时内只留 1 条 WARNING"

    assert strategy.get_token(rk) == "tok-legacy"
    assert len(_fallback_warnings(caplog)) == 1, "限频窗口内不得再打 WARNING"

    assert all("rc miss" in r.getMessage() for r in _fallback_warnings(caplog))
    debug_lines = [r for r in caplog.records
                   if r.levelno == logging.DEBUG and "historical column fallback hit" in r.getMessage()]
    assert len(debug_lines) == 999, f"未限频的记录降 DEBUG（保留定位能力）: {len(debug_lines)}"

    _owner = rk.split(":", 1)[1]
    body = generate_latest(registry).decode()
    assert (f'grape_repo_bot_legacy_fallback_total{{provider="gitcode",repo="{_owner}"}} '
            '1000.0') in body, "计数不随日志限频丢失"


def test_legacy_fallback_log_state_is_per_repo_field(caplog, fake_ports, no_cache):
    fake_ports["legacy"] = "tok-legacy"
    caplog.set_level(logging.DEBUG, logger="devops-bot")
    rk_a, rk_b = _rk("a"), _rk("b")
    assert _strategy(rk_a).get_token(rk_a) == "tok-legacy"
    assert _strategy(rk_a).get_token(rk_a) == "tok-legacy"
    assert _strategy(rk_b).get_token(rk_b) == "tok-legacy"
    assert len(_fallback_warnings(caplog)) == 2



def test_legacy_fallback_counter_counts_every_storage_read(fake_ports, no_cache):
    from prometheus_client import CollectorRegistry, generate_latest

    registry = CollectorRegistry()
    obs.install(registry)
    rk = _rk("metric")
    fake_ports["legacy"] = "tok-legacy"
    strategy = _strategy(rk)
    for _ in range(1000):
        strategy.get_token(rk)

    body = generate_latest(registry).decode()
    _owner = rk.split(":", 1)[1]
    assert "grape_repo_bot_legacy_fallback_total" in body
    expected = f'grape_repo_bot_legacy_fallback_total{{provider="gitcode",repo="{_owner}"}} 1000.0'
    assert expected in body, body


def test_legacy_fallback_counter_ignores_rc_hits(fake_ports, no_cache):
    from prometheus_client import CollectorRegistry, generate_latest

    registry = CollectorRegistry()
    obs.install(registry)
    rk = _rk("rc")
    fake_ports["rc"] = "tok-rc"
    fake_ports["legacy"] = "tok-legacy"
    strategy = _strategy(rk)
    for _ in range(3):
        assert strategy.get_token(rk) == "tok-rc"

    body = generate_latest(registry).decode()
    _owner = rk.split(":", 1)[1]
    assert f'grape_repo_bot_legacy_fallback_total{{provider="gitcode",repo="{_owner}"}}' not in body



def test_fetch_cache_collapses_repeated_resolution(caplog, fake_ports, long_cache):
    rk = _rk("cache")
    fake_ports["legacy"] = "tok-legacy"
    strategy = _strategy(rk)
    caplog.set_level(logging.DEBUG, logger="devops-bot")

    tokens = [strategy.get_token(rk) for _ in range(4)]
    assert tokens == ["tok-legacy"] * 4
    assert fake_ports["legacy_reads"] == 1, f"同 TTL 窗口应只读一次存储: {fake_ports['legacy_reads']}"
    assert fake_ports["rc_reads"] == 1, f"rc 探测也应被缓存: {fake_ports['rc_reads']}"
    assert len(_fallback_warnings(caplog)) == 1, "同请求不应连打 3-4 条同日志"
    assert fake_ports["audit"] == ["repo_bot_hit_legacy_column"], fake_ports["audit"]


def test_rc_hit_cached_and_audited_once_per_storage_read(fake_ports, long_cache):
    rk = _rk("rchit")
    fake_ports["rc"] = "tok-rc"
    strategy = _strategy(rk)

    assert [strategy.get_token(rk) for _ in range(3)] == ["tok-rc"] * 3
    assert fake_ports["rc_reads"] == 1, fake_ports["rc_reads"]
    assert fake_ports["legacy_reads"] == 0
    assert fake_ports["audit"] == ["repo_bot_hit"], fake_ports["audit"]


def test_miss_is_cached_too(fake_ports, long_cache):
    rk = _rk("miss")
    strategy = _strategy(rk)
    assert [strategy.get_token(rk) for _ in range(3)] == ["", "", ""]
    assert fake_ports["rc_reads"] == 1 and fake_ports["legacy_reads"] == 1
    assert fake_ports["audit"] == []



def test_fetch_cache_ttl_expiry(fake_ports, monkeypatch):
    monkeypatch.setenv("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "0.05")
    rk = _rk("ttl")
    fake_ports["legacy"] = "tok-old"
    strategy = _strategy(rk)
    assert strategy.get_token(rk) == "tok-old"
    fake_ports["legacy"] = "tok-new"
    time.sleep(0.12)
    assert strategy.get_token(rk) == "tok-new"
    assert fake_ports["legacy_reads"] == 2


def test_fetch_cache_invalidated_on_rotation(fake_ports, long_cache):
    rk = _rk("rot")
    fake_ports["legacy"] = "tok-old"
    strategy = _strategy(rk)
    assert strategy.get_token(rk) == "tok-old"

    fake_ports["legacy"] = "tok-rotated"
    assert tr.invalidate_repo_bot_token_cache(rk) == 1
    assert strategy.get_token(rk) == "tok-rotated"
    assert tr.invalidate_repo_bot_token_cache() >= 0


def test_mark_expired_invalidates_cache(fake_ports, long_cache):
    rk = _rk("exp")
    fake_ports["legacy"] = "tok-before"
    strategy = _strategy(rk)
    assert strategy.get_token(rk) == "tok-before"
    fake_ports["legacy"] = "tok-after-rotate"
    strategy.mark_expired(rk)
    assert strategy.get_token(rk) == "tok-after-rotate"


def test_cache_ttl_is_clamped_to_spec_ceiling(monkeypatch):
    monkeypatch.setenv("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "3600")
    assert tr.repo_bot_token_cache_ttl() == 60.0
    monkeypatch.setenv("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "0")
    assert tr.repo_bot_token_cache_ttl() == 0.0


def test_rc_read_failure_does_not_cache_legacy(fake_ports, long_cache, monkeypatch):
    rk = _rk("rcerr")
    fake_ports["legacy"] = "tok-legacy"
    calls = {"rc": 0}

    def _rc_boom(repo_key, cred_type):
        calls["rc"] += 1
        raise RuntimeError("rc down")

    monkeypatch.setattr(fake_ports["tokens"], "get_repo_credential_meta", _rc_boom)
    strategy = _strategy(rk)

    assert strategy.get_token(rk) == "tok-legacy"
    assert strategy.get_token(rk) == "tok-legacy"
    assert calls["rc"] == 2, "rc 读失败后的 legacy 结果不得缓存（须重试权威源）"
    assert fake_ports["legacy_reads"] == 2


def test_rc_recovery_after_error_is_immediately_visible(fake_ports, long_cache, monkeypatch):
    rk = _rk("rcrecover")
    fake_ports["legacy"] = "tok-legacy"
    calls = {"n": 0}

    def _flaky_rc(repo_key, cred_type):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("rc transient")
        return {"value": "tok-rc-new", "id": "rc-id-2"}

    monkeypatch.setattr(fake_ports["tokens"], "get_repo_credential_meta", _flaky_rc)
    strategy = _strategy(rk)
    assert strategy.get_token(rk) == "tok-legacy"
    assert strategy.get_token(rk) == "tok-rc-new"
