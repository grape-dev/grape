"""架构守护 MR !4337 第 2 轮 B2/CS 整改回归（CS8-02 等）。

- GRAPE_PR_RESYNC_DEGRADE_TTL / GRAPE_LOCAL_CLAIMER_WAKE_TTL 两个新增 env
  覆盖此前无测试（CS8-02）；
- GRAPE_DIRECTED_WAKE_CAPACITY：定向唤醒表超容量按最旧优先真淘汰（旧实现只清
  过期条目、清不掉放任增长，B2 Critical）；
- GRAPE_PROBE_DETAIL_ENV_MAX_CHARS：取证明细 env 截断上限可覆盖（B2 Critical）。
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_directed_wake():
    from src.domains.runtime.engine import local_claimer as lc
    with lc._WAKE_LOCK:
        lc._DIRECTED_WAKE.clear()
    yield
    with lc._WAKE_LOCK:
        lc._DIRECTED_WAKE.clear()


def test_local_claimer_wake_ttl_env_override(monkeypatch):
    """CS8-02：GRAPE_LOCAL_CLAIMER_WAKE_TTL 覆盖定向唤醒 TTL。"""
    from src.domains.runtime.engine import local_claimer as lc
    for k in ("GRAPE_LOCAL_CLAIMER_WAKE_TTL",):
        monkeypatch.delenv(k, raising=False)
    assert lc._directed_wake_ttl_seconds() == 30.0
    monkeypatch.setenv("GRAPE_LOCAL_CLAIMER_WAKE_TTL", "0.5")
    assert lc._directed_wake_ttl_seconds() == 0.5
    monkeypatch.setenv("GRAPE_LOCAL_CLAIMER_WAKE_TTL", "not-a-number")
    assert lc._directed_wake_ttl_seconds() == 30.0
    monkeypatch.setenv("GRAPE_LOCAL_CLAIMER_WAKE_TTL", "-3")
    assert lc._directed_wake_ttl_seconds() == 30.0


def test_pr_resync_degrade_ttl_env_override(monkeypatch):
    """CS8-02：GRAPE_PR_RESYNC_DEGRADE_TTL 覆盖降级档 TTL。"""
    from src.domains.runtime.vcs import pr_resync
    for k in ("GRAPE_PR_HEAD_AUTHORITY_DEGRADED_TTL",
              "GRAPE_PR_RESYNC_DEGRADE_TTL", "GRAPE_PR_HEAD_AUTHORITY_TTL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GRAPE_PR_RESYNC_DEGRADE_TTL", "7.5")
    assert pr_resync.pr_head_authority_ttl_seconds(live=False) == 7.5
    monkeypatch.setenv("GRAPE_PR_RESYNC_DEGRADE_TTL", "not-a-number")
    assert pr_resync.pr_head_authority_ttl_seconds(live=False) == 15.0
    monkeypatch.setenv("GRAPE_PR_RESYNC_DEGRADE_TTL", "-1")
    assert pr_resync.pr_head_authority_ttl_seconds(live=False) == 15.0


def test_directed_wake_capacity_evicts_oldest(monkeypatch):
    """B2：超容量按最旧优先真淘汰（未过期也淘汰），表不再无限增长。"""
    from src.domains.runtime.engine import local_claimer as lc
    monkeypatch.setenv("GRAPE_DIRECTED_WAKE_CAPACITY", "3")
    monkeypatch.delenv("GRAPE_LOCAL_CLAIMER_WAKE_TTL", raising=False)

    def _ts(seq):
        return 1000.0 + seq

    real_monotonic = __import__("time").monotonic
    monkeypatch.setattr("time.monotonic", lambda: real_monotonic())
    with lc._WAKE_LOCK:
        for seq, rid in enumerate((1, 2, 3), start=1):
            lc._DIRECTED_WAKE[rid] = {"ts": _ts(seq), "task_id": f"t{rid}",
                                      "event_seq": 0, "tag": ""}
    # 注册第 4 条：容量 3，最旧的 rid=1 应被淘汰（即使远未过期）。
    monkeypatch.setattr("time.monotonic", lambda: _ts(4))
    lc._register_directed_claim(4, "t4", 0, "")
    with lc._WAKE_LOCK:
        assert set(lc._DIRECTED_WAKE) == {2, 3, 4}
    taken = lc.take_directed_wake([1, 2, 3, 4])
    assert {e["runtime_id"] for e in taken} == {2, 3, 4}
    assert {e["task_id"] for e in taken} == {"t2", "t3", "t4"}


def test_directed_wake_capacity_default_no_evict(monkeypatch):
    """默认容量 4096：少量条目不受影响，非正容量回落默认。"""
    from src.domains.runtime.engine import local_claimer as lc
    monkeypatch.delenv("GRAPE_DIRECTED_WAKE_CAPACITY", raising=False)
    assert lc._directed_wake_capacity() == 4096
    monkeypatch.setenv("GRAPE_DIRECTED_WAKE_CAPACITY", "0")
    assert lc._directed_wake_capacity() == 4096
    monkeypatch.setenv("GRAPE_DIRECTED_WAKE_CAPACITY", "bad")
    assert lc._directed_wake_capacity() == 4096


def test_probe_detail_env_max_chars_override(monkeypatch):
    """B2：GRAPE_PROBE_DETAIL_ENV_MAX_CHARS 覆盖取证明细截断上限。"""
    from src.kernel import prompt_builder as pb
    detail = {"a": "x" * 1500}
    monkeypatch.delenv("GRAPE_PROBE_DETAIL_ENV_MAX_CHARS", raising=False)
    out = pb._format_probe_detail_env(detail)
    assert len(out) == 1000 + len("...[truncated]")
    monkeypatch.setenv("GRAPE_PROBE_DETAIL_ENV_MAX_CHARS", "50")
    out = pb._format_probe_detail_env(detail)
    assert out.endswith("...[truncated]")
    assert len(out) == 50 + len("...[truncated]")
    monkeypatch.setenv("GRAPE_PROBE_DETAIL_ENV_MAX_CHARS", "bad")
    assert len(pb._format_probe_detail_env(detail)) == 1000 + len("...[truncated]")


def test_env_positive_float_shared_semantics(monkeypatch):
    """CS1-14：收敛后的 env_positive_float 与原两份拷贝语义一致。"""
    from src.kernel.env_values import env_positive_float
    monkeypatch.delenv("GRAPE_TEST_POS_FLOAT", raising=False)
    assert env_positive_float("GRAPE_TEST_POS_FLOAT", 1.5) == 1.5
    monkeypatch.setenv("GRAPE_TEST_POS_FLOAT", "2.5")
    assert env_positive_float("GRAPE_TEST_POS_FLOAT", 1.5) == 2.5
    monkeypatch.setenv("GRAPE_TEST_POS_FLOAT", "abc")
    assert env_positive_float("GRAPE_TEST_POS_FLOAT", 1.5) == 1.5
    monkeypatch.setenv("GRAPE_TEST_POS_FLOAT", "0")
    assert env_positive_float("GRAPE_TEST_POS_FLOAT", 1.5) == 1.5
