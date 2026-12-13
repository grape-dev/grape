"""Issue #6562：env 可见性闸门（派发准入）与迁移登记。

闸门口径：只有「显式 fail 且结论未过期」才拦；未上报/unknown/过期/查无行一律放行
（老 worker 不上报 → 行为零变化）。
"""
from __future__ import annotations

import time

import pytest

import pytest

from src.domains.runtime.engine import service as svc
from src.domains.runtime.migrations.env_visibility_columns import MIGRATION


class _Cur:
    def __init__(self, row):
        self._row = row
        self.sql = ""

    def execute(self, sql, params=()):
        self.sql = sql
        return self

    def fetchone(self):
        return self._row


def _allow(row, now=None):
    return svc._env_visibility_allows(123, cursor=_Cur(row), now=now)


def test_missing_row_allows():
    assert _allow(None) is True


def test_empty_verdict_allows():
    assert _allow(("", "2026-12-12T00:00:00+00:00")) is True


def test_unknown_verdict_allows():
    assert _allow(("unknown", "2026-12-12T00:00:00+00:00")) is True


def test_ok_allows():
    assert _allow(("ok", "2026-12-12T00:00:00+00:00")) is True


def test_fresh_fail_blocks():
    now = time.time()
    assert _allow(("fail", "2099-01-01T00:00:00+00:00"), now=now) is False


def test_stale_fail_allows():
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - 48 * 3600))
    assert _allow(("fail", old), now=now) is True


def test_unparsable_time_allows():
    assert _allow(("fail", ""), now=time.time()) is True


def test_runtime_id_zero_allows():
    assert svc._env_visibility_allows(0) is True


@pytest.fixture(autouse=True)
def _reset_gate_latch(monkeypatch):
    """闸门闭锁标记是模块级状态，全量跑时会被别的用例/真实库置位；用例内固定为未闭锁。"""
    from src.domains.runtime.engine import service as _svc
    monkeypatch.setattr(_svc, "_env_vis_columns_missing", False, raising=False)


def test_contract_fail_blocks(monkeypatch):
    """verdict=fail（连续失败累计后的契约失败）→ 拒绝认领。"""
    now = time.time()
    row = ("fail", "2099-01-01T00:00:00+00:00",
           '{"verdict": "fail", "channel": "GRAPE_AUTH_FILE", "consecutive_fails": 3}')
    assert svc._env_visibility_allows(123, cursor=_Cur(row), now=now) is False


def test_unknown_verdict_allows(monkeypatch):
    """unknown（单次失败/无凭据任务）不拦。"""
    now = time.time()
    row = ("unknown", "2099-01-01T00:00:00+00:00", '{"verdict": "unknown"}')
    assert svc._env_visibility_allows(123, cursor=_Cur(row), now=now) is True


def test_block_warning_is_throttled(caplog):
    """worker 每 15s 轮询，被拦告警必须节流，否则一天几千条。"""
    import logging
    now = time.time()
    row = ("fail", "2099-01-01T00:00:00+00:00")
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            svc._env_visibility_allows(97, cursor=_Cur(row), now=now)
        first = len([r for r in caplog.records if "blocked by env visibility" in r.getMessage()])
        svc._env_visibility_allows(97, cursor=_Cur(row), now=now + 601)
        second = len([r for r in caplog.records if "blocked by env visibility" in r.getMessage()])
    assert first == 1 and second == 2


def test_metrics_helpers_accept_unknown_labels():
    from src.domains.insight.observability import (
        record_env_visibility_block, record_session_token_leak)
    record_env_visibility_block("weird-reason")
    record_session_token_leak("whatever")


def test_missing_columns_disable_gate(monkeypatch):
    """存量库没有 env_* 列：闸门一次失败即休眠（fail-open），不再每单查/刷告警。"""
    class _BadCur:
        def execute(self, *a, **k):
            raise RuntimeError("no such column: env_probe_verdict")

    monkeypatch.setattr(svc, "_env_vis_columns_missing", False, raising=False)
    assert svc._env_visibility_allows(31, cursor=_BadCur()) is True
    assert svc._env_vis_columns_missing is True

    class _Boom:
        def execute(self, *a, **k):
            raise AssertionError("disabled gate must not query")

    assert svc._env_visibility_allows(32, cursor=_Boom()) is True


def test_transient_error_does_not_latch_gate_off(monkeypatch):
    """连接抖动 → fail-open 但不得永久闭锁（只有列缺失才闭锁）。"""
    monkeypatch.setattr(svc, "_env_vis_columns_missing", False, raising=False)

    class _Boom:
        def execute(self, *a, **k):
            raise RuntimeError("database is locked")

    assert svc._env_visibility_allows(41, cursor=_Boom()) is True
    assert svc._env_vis_columns_missing is False


def test_bound_claim_ignores_gate():
    """显式定向认领（许可链/交棒链）不被闸门拦——拦它只会让链路卡 24h。"""
    assert _allow(("fail", "2099-01-01T00:00:00+00:00"), now=time.time()) is False
    assert svc._env_visibility_allows(123, cursor=_Cur(("fail", "2099-01-01T00:00:00+00:00")),
                                      now=time.time(), bound=True) is True


def test_gate_kill_switch_disables_blocking(monkeypatch):
    monkeypatch.setenv("GRAPE_ENV_VIS_GATE", "off")
    assert _allow(("fail", "2099-01-01T00:00:00+00:00"), now=time.time()) is True


def test_sweep_extends_candidates_in_token_order(monkeypatch):
    """续期候选顺序由 token 到期时间保证；运行集合不能再按 id 排序/截断。"""
    from src.domains.runtime.engine import service as svc2
    from src.domains.runtime.engine import env_extra_security as ees
    from src.kernel.auth_sdk import auth_token as _at

    captured = {}

    class _C:
        def execute(self, sql, params=()):
            captured["sql"] = sql
            captured["params"] = [str(x) for x in params]
            return self

        def fetchall(self):
            return [(k,) for k in captured["params"] if k == "7"]

    class _DB:
        def cursor(self):
            return _C()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(ees, "runtime_agent_tasks_write", lambda **kw: _DB())
    from src.kernel.ports import tokens as _ports
    monkeypatch.setattr(_ports, "session_token_list_expiring",
                        lambda threshold, limit=2000: [("7", 1), ("8", 2)], raising=False)
    extended = []
    monkeypatch.setattr(_at, "extend_session_token",
                        lambda key, ttl=None: extended.append(key) or 1)
    res = svc2.sweep_extend_running_session_tokens(ttl=2700)
    assert extended == ["7"] and res["extended"] == 1
    assert "ORDER BY" not in captured["sql"] and "LIMIT" not in captured["sql"]
    assert "id IN (" in captured["sql"]


def test_migration_declares_expected_columns():
    assert MIGRATION["version"] == "202612120001"
    assert MIGRATION["domains"] == ("runtime",)
    names = [c for c, _ddl in __import__(
        "src.domains.runtime.migrations.env_visibility_columns",
        fromlist=["COLUMNS"]).COLUMNS]
    assert names == ["env_visibility", "env_probe_verdict", "env_probed_at"]
