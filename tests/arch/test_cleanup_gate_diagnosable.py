"""cleanup gate 必须能说出「为什么拦」。

`meta.min_code_version` 是「让落后实例别跑 cleanup」的协调机制：15 条
`kind="cleanup"` 迁移、61 处 `_destructive_ddl` 调用全靠它挡。原来的判定是：

    def _cleanup_gate_passed() -> bool:
        min_ver = get_min_code_version()
        if not min_ver:
            return True
        ok = _version_ge(current_code_version(), min_ver)
        if not ok:
            log.info(...)          # ← INFO 级别，默认日志下看不到
        return ok

两个问题：

1. 被拦的那一刻只有一行 INFO，而且「实例真的落后」和「版本根本没法比」长得一模一样。
2. `_version_ge('fp-a01fb79d1cde', '2026.12.01')` 是 **False**：指纹版本没有任何
   数值点分段，函数退回字符串相等，对任何不同的 min_code_version 都恒 False。
   于是按 `scripts/set_min_code_version.py` 的说明设一个正常版本号，结果是把全部
   cleanup 迁移永久锁死，`_LEGACY_BLOCKED_DDL` 非空 → legacy-stamp 永不盖章 →
   每次启动重跑全量 bootstrap。

本文件钉住的是**可诊断性**，不改变 fail-open / fail-closed 的选择：
拦就是拦，但要说清是「落后」还是「不可比」。
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _ds():
    import src.api.db_setup as ds

    return ds


def test_version_ge_is_false_for_fingerprint_versions():
    """把「不可比 → 恒 False」这个行为钉住，防止有人以为它在做数值比较。"""
    ds = _ds()
    assert ds._version_ge("fp-a01fb79d1cde", "2026.12.01") is False
    assert ds._version_ge("fp-a01fb79d1cde", "fp-abc123def456") is False
    # 同样是 fp- 前缀，且目标等于自身时才成立
    assert ds._version_ge("fp-a01fb79d1cde", "fp-a01fb79d1cde") is True


def test_version_ge_still_works_for_dotted_versions():
    ds = _ds()
    assert ds._version_ge("2026.12.01", "2026.12.01") is True
    assert ds._version_ge("2026.12.02", "2026.12.01") is True
    assert ds._version_ge("2026.10.30", "2026.12.01") is False
    assert ds._version_ge("g-2026.10.30-abc123", "2026.12.01") is False
    assert ds._version_ge("g-2027.01.05-abc123", "2026.12.01") is True


def test_comparable_rejects_fingerprint_against_dotted():
    ds = _ds()
    assert ds._version_comparable("fp-a01fb79d1cde", "2026.12.01") is False
    assert ds._version_comparable("fp-a01fb79d1cde", "fp-abc123def456") is False
    assert ds._version_comparable("2026.12.01", "2026.11.30") is True
    assert ds._version_comparable("g-2026.10.30-abc123", "2026.12.01") is True


def test_no_reason_when_gate_is_unset(monkeypatch):
    """没设 min_code_version 就是放行，且不该产生任何「被拦」理由。"""
    ds = _ds()
    monkeypatch.setattr(ds, "get_min_code_version", lambda: "")
    assert ds._cleanup_gate_blocked_reason() == ""
    assert ds._cleanup_gate_passed() is True


def test_reason_says_incomparable_not_just_behind(monkeypatch):
    """指纹版本 vs 数值版本：原因里必须出现「不可比」，并给出处置办法。"""
    ds = _ds()
    monkeypatch.setattr(ds, "get_min_code_version", lambda: "2026.12.01")
    monkeypatch.setattr(ds, "current_code_version", lambda: "fp-a01fb79d1cde")

    reason = ds._cleanup_gate_blocked_reason()
    assert "不可比" in reason
    assert "fp-a01fb79d1cde" in reason and "2026.12.01" in reason
    assert "GRAPE_DEPLOY_VERSION" in reason, "原因里要给出可执行的处置办法"
    assert ds._cleanup_gate_passed() is False


def test_reason_says_behind_when_versions_are_comparable(monkeypatch):
    ds = _ds()
    monkeypatch.setattr(ds, "get_min_code_version", lambda: "2026.12.01")
    monkeypatch.setattr(ds, "current_code_version", lambda: "2026.10.30")

    reason = ds._cleanup_gate_blocked_reason()
    assert "落后" in reason
    assert "不可比" not in reason
    assert ds._cleanup_gate_passed() is False


def test_blocked_gate_logs_at_error_level(monkeypatch, caplog):
    """被拦是 ERROR 不是 INFO —— 15 条 cleanup 迁移集体停摆不能只留一行 info。"""
    import logging

    ds = _ds()
    monkeypatch.setattr(ds, "get_min_code_version", lambda: "2026.12.01")
    monkeypatch.setattr(ds, "current_code_version", lambda: "fp-a01fb79d1cde")

    with caplog.at_level(logging.INFO):
        assert ds._cleanup_gate_passed() is False

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors, "cleanup gate 被拦时必须在 ERROR 级别留下记录"
    assert any("cleanup gate 未过" in r.getMessage() for r in errors)


def test_destructive_ddl_blocks_but_stays_invisible_on_sqlite(monkeypatch):
    """记录当前行为：`_destructive_ddl` 的门槛只在 MySQL 后端生效。

    SQLite 上哪怕 gate 不过也照跑 DROP。这是既有的不对称（另一个调用点
    「表副本清理审计」没有这个后端条件），这里只把它钉住，是否统一交给 owner 定。
    """
    ds = _ds()
    monkeypatch.setattr(ds, "get_min_code_version", lambda: "2026.12.01")
    monkeypatch.setattr(ds, "current_code_version", lambda: "fp-a01fb79d1cde")
    monkeypatch.setattr(ds, "_mysql_backend", lambda: False)

    ran = []

    class _Cur:
        def execute(self, sql):
            ran.append(sql)

    ds._LEGACY_BLOCKED_DDL.clear()
    ok = ds._destructive_ddl(_Cur(), "DROP TABLE t")

    assert ok is True, "SQLite 上门槛不生效，DDL 会照跑"
    assert ran == ["DROP TABLE t"]
    assert ds._LEGACY_BLOCKED_DDL == []
