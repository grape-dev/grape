# -*- coding: utf-8 -*-
"""Issue #4350 回归：级联终态收敛不得再恒定抛 TypeError「not all arguments converted」。

背景
----
生产 grape-event 每小时 28 条 ``_cascade_event_terminal: failed for event <seq> ->
<status>: not all arguments converted during string formatting``，只涉及 3 个固定事件
（107358 / 108362 / 108367），4 台主控各按 15 分钟周期重试、永不收敛。

根因是**两件事**叠加：
1. 占位符与实参一旦错配（历史变体/清单改动），错配语句被直接送进数据库驱动，
   pymysql 的 ``query % args`` 只抛一句 ``TypeError: not all arguments converted
   during string formatting``，被同一 try 的 ``except`` 吞成 WARNING —— 事件终态、
   归因字段、真实结论全部丢失且无从归因；
2. ``?`` 占位符只有 ``_CompatCursor`` / ``MySQLCompatCursor`` 会翻译成 ``%s``；
   调用方传入裸 pymysql 游标（``c.connection.cursor()`` 经 ``__getattr__`` 透传）时
   方言层被整个绕过，``_cascade_event_terminal_impl`` 第一条含 ``?`` 的语句必抛同类
   TypeError（Issue #4303 修掉 sweeper 的一个调用点，本单在唯一写入点封死这一类）。

覆盖
----
1. 任意列集下终态 UPDATE 的「占位符数 == 实参数」恒成立（含全列写与逐列裁剪）；
2. 清单错配 → 生成阶段就抛 ``CascadeSqlArityError``（带 event_seq/列名/计数）；
3. 收敛路径把错配显式报成 ``stage=update`` ERROR + 失败指标，且守卫仍释放；
4. 裸 pymysql 游标在写入点被包回 ``_CompatCursor``：复现 TypeError 的驱动行为不再触发；
5. 恒定失败 seq 的退避去重：同一失败原因只告警一次，收敛成功即清空。
"""
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test4350/repo"
CASCADE_COLUMNS = (
    "cascade_reason", "report_missing", "triggered_by",
    "cascade_task_status", "cascade_prev_event_status",
)


@pytest.fixture(autouse=True)
def _clean():
    service._reset_cascade_failure_backoff()
    _purge()
    yield
    service._reset_cascade_failure_backoff()
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test4350/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test4350/%'")
        db.commit()


def _insert_event(seq, status="running", issue_id="#4350"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at) VALUES (?, ?, 'a2a_event', ?, 'coding', ?, 'scene-4350', ?)",
            (seq, REPO, status, issue_id, datetime.now(timezone.utc).isoformat()))
        db.commit()


def _claim_guard(seq):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO event_active_guard (repo_key, issue_id, agent_type, seq) "
            "VALUES (?, '#4350', 'coding', ?)", (REPO, seq))
        db.commit()


def _guard_count(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT COUNT(*) FROM event_active_guard WHERE seq=?", (seq,)).fetchone()[0]


def _insert_task(task_id, event_seq, status="completed", exit_code=0, result_text=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at, exit_code, result_text) "
            "VALUES (?, 'sess-4350', 0, ?, '#4350', ?, 'coding', 'p', ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, result_text))
        db.commit()


def _terminal_values(seq):
    return {
        "event_seq": seq,
        "status": "completed",
        "exit_code": 0,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "result": "级联收敛结果",
        "structured_output": None,
        "cascade_reason": cascade.REASON_SYNTHESIZED,
        "triggered_by": cascade.TRIGGER_UPDATE_TASK_STATUS,
        "cascade_task_status": "completed",
        "cascade_prev_event_status": "running",
    }


def _broken_specs():
    """把 ``report_missing`` 改成「带 ? 却声明不带参数」——占位符多于实参的错配变体。"""
    return tuple(
        ("report_missing", "report_missing=?", False) if col == "report_missing"
        else (col, frag, has)
        for col, frag, has in service._CASCADE_TERMINAL_UPDATE_SPECS)


class _FakeRawPymysqlCursor:
    """裸 pymysql 游标替身：复刻其 ``query % args`` 行为（TypeError 的产生点）。

    ``__module__`` 必须是 ``pymysql.cursors`` —— 写入点的方言护栏按模块名识别
    「没有 ``?``→``%s`` 翻译层」的裸游标。
    """

    __module__ = "pymysql.cursors"

    def __init__(self, status_by_seq):
        self.status = dict(status_by_seq)
        self.executed = []
        self._rows = []

    def execute(self, sql, params=None):
        if params is not None:
            # pymysql: query = query % args → 语句里格式符少于实参即抛这句 TypeError
            sql % tuple(params)  # noqa: B018 - 复刻驱动行为，抛错即测试目标
        self.executed.append((sql, params))
        self._rows = self._rows_for(sql, params)
        return self

    def _rows_for(self, sql, params):
        _p = tuple(params or ())
        if sql.startswith("SELECT status FROM events"):
            return [(self.status.get(_p[0]),)]
        return []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


# ---------------------------------------------------------------- ① 数量一致性


def test_terminal_update_placeholders_match_params_for_every_column_subset():
    """任意 events 列集下：``?`` 个数恒等于实参个数（同源生成的机械证明）。"""
    _vals = _terminal_values(43500)
    _full = tuple(service._EVENTS_CASCADE_COLUMNS)
    _always = {"status", "exit_code", "completed_at", "result", "structured_output"}

    # 全列写（探列失败/未知 → cols=空集）
    _sql, _params, _missing = service._build_cascade_terminal_update(set(), _vals)
    assert service._count_qmark_placeholders(_sql) == len(_params) == 10
    assert _missing == []
    assert _sql.endswith("WHERE seq=?")

    # 逐列裁剪：归因列任意子集都不许错配
    for _mask in range(1 << len(_full)):
        _known = set(_always)
        for _i, _col in enumerate(_full):
            if _mask & (1 << _i):
                _known.add(_col)
        _sql, _params, _missing = service._build_cascade_terminal_update(_known, _vals)
        assert service._count_qmark_placeholders(_sql) == len(_params), (
            f"列集 {sorted(_known)} 下占位符与实参数量错配")
        assert _params[-1] == 43500, "WHERE seq=? 的实参必须是 event_seq"
        assert _missing == [_c for _c in _full if _c not in _known]


def test_count_qmark_placeholders_skips_literals():
    """字面量里的 ``?`` / ``%`` 不计入占位符（避免校验本身误判）。"""
    assert service._count_qmark_placeholders("SELECT '?' , ? FROM t WHERE a=?") == 2
    assert service._count_qmark_placeholders('SELECT "?,?" AS c WHERE x=?') == 1
    assert service._count_qmark_placeholders("UPDATE `t?` SET a=? WHERE b=?") == 2


# ---------------------------------------------------------------- ② 显式报错


def test_builder_raises_explicit_arity_error(monkeypatch):
    """清单错配 → 生成阶段抛带上下文的 ``CascadeSqlArityError``（不流进驱动）。"""
    monkeypatch.setattr(service, "_CASCADE_TERMINAL_UPDATE_SPECS", _broken_specs())

    with pytest.raises(service.CascadeSqlArityError) as _ei:
        service._build_cascade_terminal_update(set(), _terminal_values(43509))

    _msg = str(_ei.value)
    assert "placeholder/param arity mismatch" in _msg
    assert "placeholders=11 params=10" in _msg
    assert "event_seq=43509" in _msg
    assert "context=events terminal update" in _msg
    assert "report_missing" in _msg, "异常必须带出参与的列清单，便于定位"


def test_impl_reports_arity_error_explicitly(monkeypatch, caplog):
    """收敛路径：错配 → ``stage=update`` ERROR + 失败指标，且守卫仍在 finally 释放。"""
    from src.domains.insight import observability as obs

    _insert_event(43501)
    _claim_guard(43501)
    monkeypatch.setattr(service, "_CASCADE_TERMINAL_UPDATE_SPECS", _broken_specs())
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)

    _before = obs.registry.get_sample_value(
        "grape_event_cascade_converge_failed_total",
        labels={"reason": "db_error", "stage": "update"}) or 0.0

    with caplog.at_level("ERROR"):
        with db_lock:
            ok = service._cascade_event_terminal_impl(
                db.cursor(), 43501, "completed", exit_code=0, task_status="completed",
                task_result_text="真实结论")

    assert ok is False, "错配必须判失败（不静默收敛）"
    _text = "\n".join(r.message for r in caplog.records)
    assert "placeholder/param arity mismatch" in _text, "错误原文必须可检索"
    assert "placeholders=11 params=10" in _text, "日志必须带数量，便于一眼归因"
    assert "stage=update" in _text and "event 43501" in _text
    assert "not all arguments converted" not in _text, "不得再以驱动 TypeError 形态出现"
    assert _guard_count(43501) == 0, "错配时守卫也必须释放（finally）"
    _after = obs.registry.get_sample_value(
        "grape_event_cascade_converge_failed_total",
        labels={"reason": "db_error", "stage": "update"}) or 0.0
    assert _after == _before + 1.0


# ---------------------------------------------------------------- ③ 方言护栏


def test_raw_pymysql_cursor_would_reproduce_type_error():
    """锚点：裸 pymysql 游标 + ``?`` 语句 → 生产那句 TypeError（护栏前的行为）。"""
    _cur = _FakeRawPymysqlCursor({43502: "running"})
    with pytest.raises(TypeError) as _ei:
        _cur.execute("SELECT status FROM events WHERE seq=?", (43502,))
    assert "not all arguments converted during string formatting" in str(_ei.value)


def test_raw_pymysql_cursor_is_wrapped_at_write_point(monkeypatch, caplog):
    """写入点护栏：裸游标被包回 ``_CompatCursor``，``?`` 全部译成 ``%s`` 后收敛成功。"""
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)

    _raw = _FakeRawPymysqlCursor({107358: "running"})
    with caplog.at_level("WARNING"):
        ok = service._cascade_event_terminal_impl(
            _raw, 107358, "completed", exit_code=0, task_status="completed",
            task_result_text="")

    assert ok is True, "护栏后必须能收敛（裸游标不再导致恒定 TypeError）"
    _text = "\n".join(r.message for r in caplog.records)
    assert "raw pymysql cursor" in _text and "Issue #4350" in _text, "调用方漂移必须可见"

    _sql_used = [s for s, _p in _raw.executed]
    assert _sql_used, "至少执行了事件读取与终态 UPDATE"
    for _sql in _sql_used:
        assert "?" not in _sql, f"裸游标返回值一律是翻译后的 %s 语句: {_sql[:80]}"
    _update = [s for s in _sql_used if s.startswith("UPDATE events SET")]
    assert _update and _update[0].count("%s") == 10, "终态 UPDATE 的 %s 个数 = 实参个数"


def test_native_qmark_cursor_is_not_wrapped(monkeypatch):
    """sqlite/兼容游标原样透传：不得被护栏多重包装（否则 sqlite 上 ? 被译坏）。"""
    _plain = _FakeRawPymysqlCursor({43503: "running"})
    type(_plain).__module__ = "sqlite3"  # 模拟原生方言游标（模块名不在护栏名单内）
    try:
        assert service._as_terminal_cursor(_plain) is _plain
    finally:
        type(_plain).__module__ = "pymysql.cursors"


# ---------------------------------------------------------------- ④ 退避去重


def test_repeated_failure_backs_off_and_logs_once(monkeypatch, caplog):
    """同一 seq 同一失败原因：只告警一次，后续重试进退避窗口被跳过。"""
    _insert_event(43504)
    _claim_guard(43504)
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)

    def _boom(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(service, "_build_cascade_terminal_update", _boom)

    with caplog.at_level("ERROR"):
        _results = [
            service._cascade_event_terminal_impl(
                db.cursor(), 43504, "completed", exit_code=0, task_status="completed",
                task_result_text="")
            for _ in range(4)
        ]

    assert _results[0] is False
    assert all(r is service.CASCADE_SKIPPED for r in _results[1:]), (
        "退避窗口内必须返回可区分的 skipped，而不是与写失败同值的 False")
    _hits = [r for r in caplog.records if "failed for event 43504" in r.message]
    assert len(_hits) == 1, f"恒定失败只告警一次，实际 {len(_hits)} 次（4 副本刷屏根因）"
    assert "backoff=60s" in _hits[0].message
    assert _guard_count(43504) == 0


def test_backoff_clears_after_success(monkeypatch, caplog):
    """收敛成功即清空退避状态：修复/恢复后第一次重试立刻生效。"""
    _insert_event(43505)
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)

    _real_build = service._build_cascade_terminal_update
    _flag = {"fail": True}

    def _maybe(*a, **k):
        if _flag["fail"]:
            raise RuntimeError("database is locked")
        return _real_build(*a, **k)

    monkeypatch.setattr(service, "_build_cascade_terminal_update", _maybe)
    with caplog.at_level("ERROR"):
        assert service._cascade_event_terminal_impl(
            db.cursor(), 43505, "completed", exit_code=0, task_status="completed",
            task_result_text="") is False
    assert service._cascade_in_backoff(43505) is True

    # 退避窗口内重试被跳过（这是「不再周期重试」的机制本身）
    assert service._cascade_event_terminal_impl(
        db.cursor(), 43505, "completed", exit_code=0, task_status="completed",
        task_result_text="") is service.CASCADE_SKIPPED

    # 模拟退避窗口到期（真实环境里由 60s 计时器到期）
    with service._CASCADE_FAIL_LOCK:
        service._CASCADE_FAIL_STATE[43505]["next"] = 0.0
    _flag["fail"] = False

    with db_lock:
        ok = service._cascade_event_terminal_impl(
            db.cursor(), 43505, "completed", exit_code=0, task_status="completed",
            task_result_text="真实结论")
        db.commit()
    assert ok is True
    assert service._cascade_in_backoff(43505) is False, "收敛成功后必须清空退避状态"

# ------------------------------------------------- ⑤ 退避跳过可见性（复审 R1）


def test_backoff_skip_is_distinguishable_from_write_failure(monkeypatch):
    """退避跳过 = 第三种状态：``bool()`` 为 False，但 ``is not False``（可区分）。"""
    _insert_event(43506)
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)

    def _boom(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(service, "_build_cascade_terminal_update", _boom)
    with db_lock:
        assert service._cascade_event_terminal_impl(
            db.cursor(), 43506, "completed", exit_code=0, task_status="completed",
            task_result_text="") is False
    with db_lock:
        _skipped = service._cascade_event_terminal_impl(
            db.cursor(), 43506, "completed", exit_code=0, task_status="completed",
            task_result_text="")
    assert _skipped is service.CASCADE_SKIPPED
    assert _skipped is not False and bool(_skipped) is False, (
        "skipped 必须可与写失败区分，同时保持既有 if 调用方语义不变")


def test_ignore_backoff_forces_same_round_retry(monkeypatch):
    """复审 R2：``ignore_backoff=True`` 穿透退避窗口，同轮恢复瞬时故障。"""
    _insert_event(43507)
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)
    _real = service._build_cascade_terminal_update
    _flag = {"fail": True}

    def _maybe(*a, **k):
        if _flag["fail"]:
            raise RuntimeError("database is locked")
        return _real(*a, **k)

    monkeypatch.setattr(service, "_build_cascade_terminal_update", _maybe)
    with db_lock:
        assert service._cascade_event_terminal_impl(
            db.cursor(), 43507, "completed", exit_code=0, task_status="completed",
            task_result_text="") is False
    assert service._cascade_in_backoff(43507) is True
    with db_lock:
        assert service._cascade_event_terminal_impl(
            db.cursor(), 43507, "completed", exit_code=0, task_status="completed",
            task_result_text="") is service.CASCADE_SKIPPED

    _flag["fail"] = False
    with db_lock:
        ok = service._cascade_event_terminal_impl(
            db.cursor(), 43507, "completed", exit_code=0, task_status="completed",
            task_result_text="真实结论", ignore_backoff=True)
        db.commit()
    assert ok is True, "同轮降级重试必须能在退避窗口内真正尝试并收敛"
    assert service._cascade_in_backoff(43507) is False


def test_sweeper_backoff_skip_logs_no_failure(monkeypatch, caplog):
    """复审 R1：sweeper 退避中只打 debug，不计数失败、不再同轮降级重试。"""
    from src.domains.runtime.engine import cleanup

    _insert_event(43508)
    service._cascade_note_failure(43508, "completed", "update:db_error:RuntimeError")
    _calls: list = []

    def _spy(_cursor, _seq, _status, exit_code=None, **kwargs):
        _calls.append(kwargs.get("ignore_backoff"))
        return service.CASCADE_SKIPPED

    monkeypatch.setattr(service, "_cascade_event_terminal", _spy)
    with caplog.at_level("DEBUG"):
        fixed = cleanup._recover_stuck_events(
            [43508], {43508: ("completed", 0, "task-43508")}, "2026-11-25T00:00:00+00:00")

    assert fixed == 0
    assert _calls == [None], "退避中主路径只调用一次（未传 ignore_backoff），不得触发同轮降级重试"
    _msgs = [r.message for r in caplog.records]
    assert not any("did not converge" in m for m in _msgs), "退避跳过不得打 warning"
    assert not any("cascade retry failed" in m for m in _msgs), "退避跳过不得打 error"


def test_sweeper_degraded_retry_passes_ignore_backoff(monkeypatch, caplog):
    """复审 R2：同轮降级重试显式 ``ignore_backoff=True``。"""
    from src.domains.runtime.engine import cleanup

    _insert_event(43509)
    _insert_task("task-43509", 43509, status="completed", exit_code=0)
    service._cascade_note_failure(43509, "completed", "update:db_error:RuntimeError")
    _calls: list = []

    def _spy(_cursor, _seq, _status, exit_code=None, **kwargs):
        _calls.append(kwargs.get("ignore_backoff"))
        return False

    monkeypatch.setattr(service, "_cascade_event_terminal", _spy)
    with caplog.at_level("DEBUG"):
        fixed = cleanup._recover_stuck_events(
            [43509], {43509: ("completed", 0, "task-43509")}, "2026-11-25T00:00:00+00:00")

    assert fixed == 0
    assert _calls == [None, True], "主路径默认（未传）+ 降级重试必须强制穿透退避"


# ------------------------------------------------- ⑥ 去重键/指标/Cap（复审 Optional）


def test_new_exception_class_realerts_with_same_reason(monkeypatch, caplog):
    """复审 Optional#3：同一 classify_failure 枚举下的新异常类必须重新告警。"""
    _insert_event(43510)
    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)
    _exc = {"e": TypeError("not all arguments converted")}

    def _boom(*_a, **_k):
        raise _exc["e"]

    monkeypatch.setattr(service, "_build_cascade_terminal_update", _boom)
    with caplog.at_level("ERROR"):
        with db_lock:
            assert service._cascade_event_terminal_impl(
                db.cursor(), 43510, "completed", exit_code=0, task_status="completed",
                task_result_text="") is False
        with service._CASCADE_FAIL_LOCK:
            service._CASCADE_FAIL_STATE[43510]["next"] = 0.0
        _exc["e"] = ValueError("connection reset")
        with db_lock:
            assert service._cascade_event_terminal_impl(
                db.cursor(), 43510, "completed", exit_code=0, task_status="completed",
                task_result_text="") is False

    _hits = [r for r in caplog.records if "failed for event 43510" in r.message]
    assert len(_hits) == 2, (
        "reason 只到 4 值枚举会把新故障类判成「原因未变」；补异常类名后必须再告警一次")


def test_raw_cursor_metric_counts_wrap(monkeypatch):
    """复审 Optional#4：护栏命中必须进 ``grape_event_cascade_raw_cursor_total``。"""
    from src.domains.insight import observability as obs
    from src.kernel import cascade_converge_metrics as cm

    monkeypatch.setattr(service, "_events_columns", lambda: set(), raising=False)
    _labels = {"cursor_type": cm.cursor_type_label("_FakeRawPymysqlCursor")}
    _before = obs.registry.get_sample_value(cm.RAW_CURSOR_METRIC, labels=_labels) or 0.0
    assert service._cascade_event_terminal_impl(
        _FakeRawPymysqlCursor({43511: "running"}), 43511, "completed", exit_code=0,
        task_status="completed", task_result_text="") is True
    _after = obs.registry.get_sample_value(cm.RAW_CURSOR_METRIC, labels=_labels) or 0.0
    assert _after == _before + 1.0, "调用方漂移必须可跨副本聚合观测"


def test_fail_state_is_capped():
    """复审 Nit#1：退避状态条目有上限，长跑进程不得无界累积。"""
    for _i in range(service._CASCADE_FAIL_STATE_MAX + 10):
        service._cascade_note_failure(900000 + _i, "completed", "update:db_error:X")
    assert len(service._CASCADE_FAIL_STATE) == service._CASCADE_FAIL_STATE_MAX


def test_invalid_backoff_env_falls_back(monkeypatch):
    """复审 Nit#2：非法 env 值回落默认，不让 import 期 ``float()`` 抛错。"""
    monkeypatch.setenv("CASCADE_FAIL_BACKOFF_BASE_SECONDS", "60s")
    assert service._cascade_backoff_seconds(
        "CASCADE_FAIL_BACKOFF_BASE_SECONDS", "60") == 60.0
    monkeypatch.delenv("CASCADE_FAIL_BACKOFF_BASE_SECONDS")
    assert service._cascade_backoff_seconds(
        "CASCADE_FAIL_BACKOFF_BASE_SECONDS", "60") == 60.0
