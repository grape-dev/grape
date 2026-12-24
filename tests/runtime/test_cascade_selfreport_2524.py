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
    c = _Cursor("running")
    assert _cascade_event_terminal(c, 8385, "completed") is True
    for sql, params in c.updates:
        assert service._count_qmark_placeholders(sql) == len(params or ()), sql
