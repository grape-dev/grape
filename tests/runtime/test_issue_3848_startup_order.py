from __future__ import annotations

import logging
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.kernel.persistence import credential_usage_log as cul
from src.kernel.ports import _base as ports_base
from src.kernel.ports import repos as repos_port
from src.kernel.ports import tokens as tokens_port
from src.kernel.ports._base import PortNotBound

_LOGGER = "devops-bot"


class _FakeTokens:

    def __init__(self, rows: int = 0) -> None:
        self.calls: list[tuple] = []
        self.rows = rows

    def credential_usage_log_prune(self, cutoff: str, batch: int) -> int:
        self.calls.append((cutoff, batch))
        return self.rows


@pytest.fixture(autouse=True)
def _isolate_ports():
    saved = {name: ports_base.get_binding(name) for name in ports_base.bound_names()}
    ports_base.clear_bindings()
    cul.reset_startup_prune_state()
    yield
    ports_base.clear_bindings()
    cul._startup_prune_done = True
    for name, impl in saved.items():
        ports_base._bind_registry().bind(name, impl, replace=True)
    cul.reset_startup_prune_state()


def _warn_messages(caplog) -> list[str]:
    return [r.message for r in caplog.records if r.levelno >= logging.WARNING]


def test_cleanup_returns_zero_and_logs_debug_when_port_unbound(caplog):
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        n = cul.cleanup_expired_retention(force=True)
    assert n == 0
    assert _warn_messages(caplog) == [], "绑定前调用不该告警"
    assert any(
        "not bound" in r.message and r.levelno == logging.DEBUG for r in caplog.records
    ), "应留下 debug 级的 deferred 记录（说明是时序而非故障）"


def test_deferred_cleanup_counts_startup_degraded(caplog):
    reg, _metrics = _fresh_metric_registry()
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert cul.cleanup_expired_retention(force=True) == 0
    assert reg.get_sample_value(
        "grape_startup_degraded_total",
        {"component": "credential_usage_log", "reason": "port_not_bound"},
    ) == 1, "预期时序的 deferred 清理必须可巡检（与 card_source 同口径）"


def test_bind_tokens_runs_startup_prune_exactly_once():
    fake = _FakeTokens(rows=3)
    tokens_port.bind(fake)
    assert len(fake.calls) == 1, "绑定后必须补跑一次保留期清理"
    tokens_port.bind(fake, replace=True)
    assert len(fake.calls) == 1, "重绑（replace=True）不得重复清理"


def test_other_port_bind_does_not_trigger_startup_prune():
    fake = _FakeTokens()
    repos_port.bind(object())
    assert fake.calls == []
    tokens_port.bind(fake)
    assert len(fake.calls) == 1


def test_startup_prune_reports_deleted_rows(caplog):
    fake = _FakeTokens(rows=7)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        tokens_port.bind(fake)
    assert len(fake.calls) == 1
    assert any(
        "7 rows" in r.message and r.levelno >= logging.INFO for r in caplog.records
    ), "清理结果应可巡检（行数打点）"


def test_startup_call_site_arms_cleanup_instead_of_running_it():
    from src.domains.mgmt.user import db as user_db

    fake = _FakeTokens()
    assert fake.calls == [], "模块导入期（端口未绑）不该执行清理"

    user_db._cleanup_usage_log_retention()
    assert fake.calls == [], "布防调用本身不该执行清理"

    tokens_port.bind(fake)
    assert len(fake.calls) == 1, "bind 之后由钩子补跑，恰好一次"


def test_defer_runs_immediately_when_tokens_already_bound():
    fake = _FakeTokens(rows=2)
    tokens_port.bind(fake)
    assert len(fake.calls) == 1, "前序 bind 自身已补跑一次"

    cul.reset_startup_prune_state()
    cul.defer_startup_retention_cleanup()
    assert len(fake.calls) == 2, "已绑端口下布防必须立即执行清理，而不是静默跳过"


def _fresh_metric_registry():
    from prometheus_client import CollectorRegistry

    from src.kernel import startup_metrics

    startup_metrics._reset_for_tests()
    reg = CollectorRegistry()
    startup_metrics.install(reg)
    return reg, startup_metrics


def test_card_source_port_not_bound_is_debug_and_counted(caplog):
    from src.domains.runtime.vcs.card_sources import OwnerTableCardSource

    reg, _metrics = _fresh_metric_registry()

    def _not_bound(*_a, **_k):
        raise PortNotBound("pipeline")

    source = OwnerTableCardSource(
        read_rows=_not_bound, ready=lambda: True, has_owner_dsn=lambda: True)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert source.raws() == {}

    assert _warn_messages(caplog) == [], "启动窗口内端口未绑不该产生 fallback WARNING"
    assert any(r.levelno == logging.DEBUG for r in caplog.records), "应留 debug 说明"
    assert reg.get_sample_value(
        "grape_startup_degraded_total",
        {"component": "card_source", "reason": "port_not_bound"},
    ) == 1


def test_card_source_real_failure_keeps_warning(caplog):
    from src.domains.runtime.vcs.card_sources import OwnerTableCardSource

    reg, _metrics = _fresh_metric_registry()

    def _boom(*_a, **_k):
        raise RuntimeError("no such table: grape_t_repo_platforms")

    source = OwnerTableCardSource(
        read_rows=_boom, ready=lambda: True, has_owner_dsn=lambda: True)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert source.raws() == {}

    warns = _warn_messages(caplog)
    assert any("fallback to meta+file" in m for m in warns), "真故障必须继续响亮"
    assert reg.get_sample_value(
        "grape_startup_degraded_total",
        {"component": "card_source", "reason": "read_failed"},
    ) == 1


def test_startup_metrics_counts_by_component_and_reason():
    reg, metrics = _fresh_metric_registry()
    metrics.record_startup_degraded("card_source", "port_not_bound")
    metrics.record_startup_degraded("card_source", "port_not_bound")
    metrics.record_startup_degraded("credential_usage_log", "port_not_bound")
    assert reg.get_sample_value(
        "grape_startup_degraded_total",
        {"component": "card_source", "reason": "port_not_bound"},
    ) == 2
    assert reg.get_sample_value(
        "grape_startup_degraded_total",
        {"component": "credential_usage_log", "reason": "port_not_bound"},
    ) == 1
    assert reg.get_sample_value(
        "grape_startup_degraded_total",
        {"component": "card_source", "reason": "read_failed"},
    ) in (None, 0)


def test_startup_metrics_noop_before_install():
    from src.kernel import startup_metrics

    startup_metrics._reset_for_tests()
    startup_metrics.record_startup_degraded("card_source", "port_not_bound")
    assert startup_metrics._reset_for_tests() is None
