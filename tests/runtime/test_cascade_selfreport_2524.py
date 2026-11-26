# -*- coding: utf-8 -*-
"""Issue #2524 现场回归（三）：自报成功的任务，级联不得盖“回报丢失补偿”。

8380/8381 实例：agent 已通过 `tasks complete` 交过结构化结论（self_reported=1，
exit=0，评论已发、A2A 已交办），但 worker 置终态时事件还是 running → 兜底级联
把事件写成「任务已完成：级联收敛（回报丢失补偿）」，随后事件侧真实结果被
终态保护拒写（`Event ... already completed, skip completed overwrite`）。

Issue #4350 期间同步到现行实现：级联入口参数为 `task_result_text`（原 `result_text`
已改名），兜底文案由 `cascade.build_cascade_result` 渲染（原 `_EVENT_CASCADE_RESULTS`
常量已删除），终态 UPDATE 的列清单由 `_CASCADE_TERMINAL_UPDATE_SPECS` 同源生成——
断言改为按 SET 子句列名取值，不再依赖参数下标（列集可能被裁剪）。
"""
from src.domains.runtime.engine import cascade, service
from src.domains.runtime.engine.service import _cascade_event_terminal


class _Cursor:
    def __init__(self, event_status="running"):
        self._status = event_status
        self.updates = []
        self._pending = None

    def execute(self, sql, params=None):
        self._pending = (sql, params)
        self.updates.append((sql, params))
        return self

    def fetchone(self):
        sql, _params = self._pending or ("", None)
        if "SELECT status FROM events" in sql:
            return (self._status,)
        return None


def _split_set_fragments(set_clause: str):
    """按**顶层**逗号切 SET 子句（括号/引号内的逗号不切，Issue #4350 复审 Optional）。

    ``structured_output=COALESCE(?, structured_output)`` 的括号内逗号会让
    ``split(", ")`` 多切一段（片段 11 个 vs 实参 10 个），``zip`` 之后
    ``cascade_reason`` 及其后所有列都取到前移一位的错值。
    """
    _out, _buf, _depth, _quote = [], [], 0, None
    for _ch in set_clause:
        if _quote:
            _buf.append(_ch)
            if _ch == _quote:
                _quote = None
            continue
        if _ch in "'\"`":
            _quote = _ch
            _buf.append(_ch)
            continue
        if _ch == "(":
            _depth += 1
        elif _ch == ")":
            _depth -= 1
        elif _ch == "," and _depth == 0:
            _out.append("".join(_buf).strip())
            _buf = []
            continue
        _buf.append(_ch)
    if _buf:
        _out.append("".join(_buf).strip())
    return _out


def _param_of(c: _Cursor, column: str):
    """按 SET 子句的列名取实参（按顶层片段 + 片段内占位符数累计偏移）。

    不依赖整体下标，也不受括号内逗号影响：每个片段按 ``?`` 个数推进参数游标，
    列名匹配时返回该片段首个实参。
    """
    for sql, params in c.updates:
        if not sql.startswith("UPDATE events SET"):
            continue
        _sets = _split_set_fragments(
            sql[len("UPDATE events SET "):sql.index(" WHERE seq=?")])
        _idx = 0
        for _frag in _sets:
            _n = service._count_qmark_placeholders(_frag)
            if _frag.startswith(column + "="):
                return (params or ())[_idx] if _n else None
            _idx += _n
    return None


def test_cascade_uses_self_reported_result():
    c = _Cursor("running")
    text = '{"actions": ["a"], "conclusion": "done"}'
    assert _cascade_event_terminal(c, 8380, "completed", task_result_text=text) is True
    assert _param_of(c, "result") == text, "自报结果必须原样回写，不能被兜底文案覆盖"
    # COALESCE 内含逗号之后的列：验证按片段占位符数对齐，不再整体错位（#4350 复审）
    assert _param_of(c, "cascade_reason") == cascade.REASON_BACKFILLED
    assert _param_of(c, "triggered_by") == cascade.TRIGGER_UPDATE_TASK_STATUS


def test_cascade_falls_back_when_no_self_report():
    c = _Cursor("running")
    assert _cascade_event_terminal(c, 8383, "completed") is True
    _expected = cascade.build_cascade_result(
        task_status="completed", prev_event_status="running",
        triggered_by=cascade.TRIGGER_UPDATE_TASK_STATUS)
    assert _param_of(c, "result") == _expected
    assert cascade.is_cascade_result_text(_expected), "兜底文案必须可被识别为补偿"


def test_cascade_never_overwrites_terminal_event():
    c = _Cursor("completed")
    assert _cascade_event_terminal(c, 1, "completed", task_result_text="later") is False
    assert not [s for s, _p in c.updates if s.startswith("UPDATE events SET")]


def test_terminal_update_arity_is_mechanically_checked():
    """Issue #4350：级联写出的每条语句都满足「占位符数 == 实参数」。"""
    c = _Cursor("running")
    assert _cascade_event_terminal(c, 8385, "completed") is True
    for sql, params in c.updates:
        assert service._count_qmark_placeholders(sql) == len(params or ()), sql