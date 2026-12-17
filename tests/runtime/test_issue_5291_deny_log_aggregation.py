"""Issue #5291：`runtime task access denied` 拒绝日志按 (task, credential, reason) 聚合。

现象：陈旧任务指针被同一凭据以 21–75 条/秒紧循环重试，`_deny()` 每次拒绝无条件写一行
WARNING，dashboard 的 ops 错误日志只展示日志尾部，单条消息把可见窗口 100% 占满，同窗口
`ENGINE_BACKEND_DEGRADED` 等关键告警被挤掉。

修复口径：同一 (task_id, credential_id, reason) 在 60s 窗口内只落首条原文，其余折叠成
计数；窗口翻转 / 计数达阈值 / 缓存淘汰时补一条带累计次数的收尾行。指标
`grape_runtime_task_access_denied_total{reason}` 仍按拒绝次数逐次递增。

窗口时钟经模块内 `_mono()` 单点获取，测试替换它即可确定性驱动窗口翻转，不 sleep。
"""
import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime import task_access as ta


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    """隔离模块级聚合状态与日志/指标出口，避免用例间互相污染。"""
    ta._DENY_LOG.clear()
    monkeypatch.setattr(ta, "_inc_denied", lambda reason: None)
    yield
    ta._DENY_LOG.clear()


def _recorder(monkeypatch):
    lines = []
    monkeypatch.setattr(ta.log, "warning", lambda msg, *a, **k: lines.append(str(msg)))
    return lines


def _clock(monkeypatch, start=1000.0):
    now = [start]
    monkeypatch.setattr(ta, "_mono", lambda: now[0])
    return now


def _deny(times=1, task="t5291-stale", cred=1000709, reason="cross_runtime"):
    for _ in range(times):
        with pytest.raises(HTTPException):
            ta._deny(task, cred, reason)


def test_repeated_denials_collapse_to_one_original_line(monkeypatch):
    """同一键 100 次拒绝 → 只 1 条原文 WARNING；指标调用仍 100 次（不按日志行数计数）。"""
    lines = _recorder(monkeypatch)
    _clock(monkeypatch)
    denied = []
    monkeypatch.setattr(ta, "_inc_denied", lambda reason: denied.append(reason))

    _deny(100)

    assert len(lines) == 1, lines
    assert lines[0] == ("runtime task access denied: task=t5291-stale "
                        "credential_id=1000709 reason=cross_runtime")
    assert len(denied) == 100 and set(denied) == {"cross_runtime"}


def test_window_flip_emits_aggregated_line_with_count_and_bounds(monkeypatch):
    """窗口翻转：为已收口的窗口补 1 条聚合行（count/window/first/last），再开新窗口。"""
    lines = _recorder(monkeypatch)
    now = _clock(monkeypatch)

    _deny(30)
    now[0] += ta.DENY_LOG_WINDOW_SEC + 1
    _deny(1)

    assert len(lines) == 3, lines
    agg = lines[1]
    assert agg.startswith("runtime task access denied (aggregated): ")
    assert "task=t5291-stale" in agg
    assert "credential_id=1000709" in agg
    assert "reason=cross_runtime" in agg
    assert "count=30" in agg
    assert f"window={int(ta.DENY_LOG_WINDOW_SEC)}s" in agg
    assert "first=" in agg and "last=" in agg
    # 新窗口的首条仍是原文
    assert lines[2].startswith("runtime task access denied: ")


def test_distinct_keys_are_not_folded_together(monkeypatch):
    """换任务 / 换凭据 / 换原因都是独立键：各得一条原文行，互不折叠。"""
    lines = _recorder(monkeypatch)
    _clock(monkeypatch)

    _deny(3, task="t5291-a")
    _deny(3, task="t5291-b")
    _deny(3, task="t5291-a", cred=1000708)
    _deny(3, task="t5291-a", reason="cross_account")

    assert len(lines) == 4, lines
    assert any("task=t5291-a credential_id=1000709 reason=cross_runtime" in ln
               for ln in lines)
    assert any("task=t5291-a credential_id=1000708 reason=cross_runtime" in ln
               for ln in lines)
    assert any("task=t5291-a credential_id=1000709 reason=cross_account" in ln
               for ln in lines)
    assert any("task=t5291-b " in ln for ln in lines)


def test_single_denial_per_window_keeps_one_line(monkeypatch):
    """稀疏拒绝（每窗 1 次）不补聚合行：聚合不引入额外日志量。"""
    lines = _recorder(monkeypatch)
    now = _clock(monkeypatch)

    _deny(1)
    now[0] += ta.DENY_LOG_WINDOW_SEC + 1
    _deny(1)

    assert len(lines) == 2, lines
    assert all("aggregated" not in ln for ln in lines)


def test_flush_threshold_closes_window_early(monkeypatch):
    """单键计数达阈值即收口一条聚合行，长洪水不必等窗口结束才显形。"""
    lines = _recorder(monkeypatch)
    _clock(monkeypatch)

    _deny(ta.DENY_LOG_FLUSH_COUNT)

    assert len(lines) == 2, lines[0]
    assert f"count={ta.DENY_LOG_FLUSH_COUNT}" in lines[1]
    # 阈值收口后该键从窗口状态移除，下一次拒绝重新开窗输出原文
    assert ("t5291-stale", 1000709, "cross_runtime") not in ta._DENY_LOG


def test_state_is_bounded_and_evicted_keys_close_their_window(monkeypatch):
    """键含请求方可控的 task_id：超上限按最近触达淘汰，并补该键收尾聚合行。"""
    lines = _recorder(monkeypatch)
    _clock(monkeypatch)
    overflow = 10

    for i in range(ta.DENY_LOG_MAX_KEYS + overflow):
        _deny(2, task=f"t5291-key-{i}")

    assert len(ta._DENY_LOG) == ta.DENY_LOG_MAX_KEYS
    # 每键只在首条输出原文；另有 overflow 条被淘汰键的收尾行（count=2）
    assert sum("aggregated" in ln for ln in lines) >= overflow
    assert any("count=2" in ln for ln in lines if "aggregated" in ln)