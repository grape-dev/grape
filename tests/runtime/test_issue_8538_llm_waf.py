import importlib.util
import json
import sys
from pathlib import Path

import pytest

from src.domains.runtime.engine import model_failure as mf
from src.domains.runtime.engine import transient_retry as tr

WAF_HTML = (
    "<!DOCTYPE html><html><head><title>访问被拦截</title></head>"
    "<body><h1>访问被拦截！您的请求疑似攻击行为</h1>"
    "<p>Block-Event-Id: 03-clou-74-20261230094357-0006f4fa</p>"
    "<p>Server: CW</p><p>HTTP 418</p></body></html>"
)
WAF_EVENT_ID = "03-clou-74-20261230094357-0006f4fa"


class _FakeTimer:
    fired = []

    def __init__(self, delay, fn, args=None, kwargs=None):
        self.delay, self.fn, self.args = delay, fn, args or ()
        self.daemon = False

    def start(self):
        _FakeTimer.fired.append((self.delay, self.args))

    def cancel(self):
        pass


def _load_wrapper_module(name: str):
    wrapper_dir = (Path(__file__).resolve().parents[2]
                   / "src/domains/runtime/agents/sandbox/wrappers")
    if str(wrapper_dir) not in sys.path:
        sys.path.insert(0, str(wrapper_dir))
    path = wrapper_dir / name
    spec = importlib.util.spec_from_file_location(f"_wrapper_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cloudwaf_418_html_is_recognized_and_event_id_extracted():
    block = mf.detect_cloudwaf_block(WAF_HTML)
    assert block["blocked"] is True
    assert block["event_id"] == WAF_EVENT_ID
    assert mf.detect_cloudwaf_block("normal model answer about $(...)")["blocked"] is False
    out = mf.classify_model_failure(WAF_HTML, exit_code=1, has_output=True)
    assert out["category"] == mf.CATEGORY_LLM_WAF_BLOCKED
    assert out["retryable"] is True
    assert out["upstream_status"] == 418
    assert out["waf_event_id"] == WAF_EVENT_ID


def test_cloudwaf_user_message_names_waf_and_event_id():
    out = mf.classify_model_failure(WAF_HTML, exit_code=1, has_output=True)
    msg = mf.format_user_message(out, attempts=2, max_retries=2,
                                 elapsed_ms=1200, model="opencode")
    assert "WAF" in msg
    assert WAF_EVENT_ID in msg
    assert "engine exit_code=1" not in msg


def test_wrapper_cloudwaf_detection_parity_with_model_failure():
    common = _load_wrapper_module("_ndjson_common.py")
    assert common.cloudwaf_blocked(WAF_HTML) is True
    assert common.waf_event_id(WAF_HTML) == WAF_EVENT_ID
    assert common.cloudwaf_blocked("normal stdout") is False
    assert common.cloudwaf_blocked(
        "model answer discussing cloudwaf 418 and 访问被拦截 text") is False
    assert common.CLOUDWAF_RETRY_MAX == 2
    assert common.CLOUDWAF_RETRY_BUDGET_SECONDS == 15.0
    samples = [
        WAF_HTML,
        "normal stdout",
        "model answer discussing cloudwaf 418 and 访问被拦截 text",
        "Server: CW",
        "Block-Event-Id: 03-clou-74-20261230094357-0006f4fa",
        "HTTP 418 Block-Event-Id: 03-clou-74-20261230094357-0006f4fa",
        "LLM_WAF_BLOCKED: cloudwaf 418 blocked waf_event_id=" + WAF_EVENT_ID,
        "plain error text",
    ]
    for sample in samples:
        expected = mf.detect_cloudwaf_block(sample)
        actual = common.cloudwaf_detect(sample)
        assert actual == expected, sample


def test_wrapper_cloudwaf_retry_limits_parity_with_executor():
    from src.domains.runtime.agents import executor as ex
    common = _load_wrapper_module("_ndjson_common.py")
    assert common.CLOUDWAF_RETRY_MAX == 2
    assert (common.CLOUDWAF_RETRY_BUDGET_SECONDS
            == ex._CLOUDWAF_RETRY_BUDGET_SECONDS)
    assert (common.CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS
            == ex._CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS)
    assert common.CLOUDWAF_RETRY_MAX == ex._CLOUDWAF_RETRY_MAX
    assert (common.CLOUDWAF_RETRY_MIN_REMAINING_SECONDS
            == ex._CLOUDWAF_RETRY_MIN_REMAINING_SECONDS)
    assert (common.CLOUDWAF_RETRY_MIN_REMAINING_SECONDS
            == common.CLOUDWAF_RETRY_BUDGET_SECONDS
            / (common.CLOUDWAF_RETRY_MAX + 1))


def test_wrapper_retry_timeout_bounded_and_session_replaced(monkeypatch):
    mod = _load_wrapper_module("opencode_wrapper.py")
    clock = {"now": 0.0}
    calls = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep",
                        lambda s: clock.__setitem__("now", clock["now"] + s))

    def fake_run_once(cmd, timeout, cwd, engine, stdin_text=None, waf_result=None):
        calls.append((list(cmd), timeout, waf_result is not None))
        if len(calls) == 1:
            waf_result.update({"blocked": True, "event_id": WAF_EVENT_ID,
                               "message": "blocked"})
            return 1, "", "sid-new"
        waf_result.update({"blocked": False})
        return 0, "", "sid-new"

    finished = []
    monkeypatch.setattr(mod, "run_once", fake_run_once)
    monkeypatch.setattr(mod, "emit_done",
                        lambda *a, **k: finished.append((a, k)))
    monkeypatch.setattr(mod, "emit_identity", lambda _n: None)
    monkeypatch.setattr(mod, "emit", lambda _e: None)
    monkeypatch.setenv("GRAPE_TASK_PROMPT", "hi")
    monkeypatch.setenv("GRAPE_TASK_TIMEOUT", "600")
    monkeypatch.setenv("GRAPE_TASK_SESSION", "sid-old")
    mod.main()
    assert len(calls) == 2
    assert calls[0][0][-2:] == ["--session", "sid-old"]
    assert calls[1][0][-2:] == ["--session", "sid-new"]
    assert "--session" in calls[1][0] and "sid-old" not in calls[1][0]
    assert 0 < calls[1][1] <= 15.0
    assert finished and finished[-1][0][1] == 0


def test_wrapper_waf_retry_keeps_previous_session_when_blocked_round_has_no_session_id(monkeypatch):
    mod = _load_wrapper_module("opencode_wrapper.py")
    clock = {"now": 0.0}
    calls = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep",
                        lambda s: clock.__setitem__("now", clock["now"] + s))

    def fake_run_once(cmd, timeout, cwd, engine, stdin_text=None, waf_result=None):
        calls.append(list(cmd))
        if len(calls) == 1:
            waf_result.update({"blocked": True, "event_id": WAF_EVENT_ID,
                               "message": "blocked"})
            return 1, "", ""
        waf_result.update({"blocked": False})
        return 0, "", "sid-new"

    finished = []
    monkeypatch.setattr(mod, "run_once", fake_run_once)
    monkeypatch.setattr(mod, "emit_done",
                        lambda *a, **k: finished.append((a, k)))
    monkeypatch.setattr(mod, "emit_identity", lambda _n: None)
    monkeypatch.setattr(mod, "emit", lambda _e: None)
    monkeypatch.setenv("GRAPE_TASK_PROMPT", "hi")
    monkeypatch.setenv("GRAPE_TASK_TIMEOUT", "600")
    monkeypatch.setenv("GRAPE_TASK_SESSION", "sid-old")
    mod.main()
    assert len(calls) == 2
    assert calls[0][-2:] == ["--session", "sid-old"]
    assert calls[1][-2:] == ["--session", "sid-old"]
    assert finished and finished[-1][0][1] == 0


def test_wrapper_waf_retry_respects_task_timeout_deadline(monkeypatch):
    mod = _load_wrapper_module("opencode_wrapper.py")
    clock = {"now": 0.0}
    calls = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep",
                        lambda s: clock.__setitem__("now", clock["now"] + s))

    def fake_run_once(cmd, timeout, cwd, engine, stdin_text=None, waf_result=None):
        calls.append((list(cmd), timeout))
        clock["now"] += 599.0
        waf_result.update({"blocked": True, "event_id": WAF_EVENT_ID,
                           "message": "blocked"})
        return 1, "", "sid-new"

    finished = []
    monkeypatch.setattr(mod, "run_once", fake_run_once)
    monkeypatch.setattr(mod, "emit_done",
                        lambda *a, **k: finished.append((a, k)))
    monkeypatch.setattr(mod, "emit_identity", lambda _n: None)
    monkeypatch.setattr(mod, "emit", lambda _e: None)
    monkeypatch.setenv("GRAPE_TASK_PROMPT", "hi")
    monkeypatch.setenv("GRAPE_TASK_TIMEOUT", "600")
    monkeypatch.setenv("GRAPE_TASK_SESSION", "sid-old")
    mod.main()
    assert len(calls) == 1
    assert finished and finished[-1][1].get("error_code") == "LLM_WAF_BLOCKED"


def test_wrapper_emits_waf_retry_elapsed_for_shared_budget(monkeypatch):
    mod = _load_wrapper_module("opencode_wrapper.py")
    clock = {"now": 0.0}
    calls = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep",
                        lambda s: clock.__setitem__("now", clock["now"] + s))

    def fake_run_once(cmd, timeout, cwd, engine, stdin_text=None, waf_result=None):
        calls.append((list(cmd), timeout))
        if len(calls) == 2:
            clock["now"] += 14.0
        waf_result.update({"blocked": True, "event_id": WAF_EVENT_ID,
                           "message": "blocked"})
        return 1, "", "sid-new"

    finished = []
    monkeypatch.setattr(mod, "run_once", fake_run_once)
    monkeypatch.setattr(mod, "emit_done",
                        lambda *a, **k: finished.append((a, k)))
    monkeypatch.setattr(mod, "emit_identity", lambda _n: None)
    monkeypatch.setattr(mod, "emit", lambda _e: None)
    monkeypatch.setenv("GRAPE_TASK_PROMPT", "hi")
    monkeypatch.setenv("GRAPE_TASK_TIMEOUT", "600")
    monkeypatch.setenv("GRAPE_TASK_SESSION", "sid-old")
    mod.main()
    assert len(calls) == 2
    assert finished and finished[-1][1].get("attempts") == 2
    assert finished[-1][1].get("waf_retry_elapsed_ms", 0) >= 15000


def test_executor_waf_budget_deducts_wrapper_elapsed(monkeypatch):
    from src.domains.runtime.agents import executor as ex

    monkeypatch.setattr(ex.time, "sleep", lambda *_: None)
    calls = []

    def _run_once(_sid, timeout=None):
        calls.append((_sid, timeout))
        yield ("done", {"exit_code": 1, "text": "", "oc_session_id": "sess-1",
                        "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID}"],
                        "error_code": "LLM_WAF_BLOCKED"})

    block_done = {
        "exit_code": 1, "text": "", "oc_session_id": "sess-1",
        "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID} attempts=2"],
        "error_code": "LLM_WAF_BLOCKED", "attempts": 2,
        "waf_retry_elapsed_ms": 15000,
    }
    events = list(ex._retry_cloudwaf_once_inprocess(
        _run_once, block_done, "sess-1", label="[t] "))
    final = [d for t, d in events if t == "done"][-1]
    assert calls == []
    assert final["_error_code"] == "LLM_WAF_BLOCKED"
    assert final["diagnostics"][-1]["attempts"] == 2


def test_codearts_wrapper_retries_and_emits_waf_blocked(monkeypatch):
    mod = _load_wrapper_module("codearts_wrapper.py")
    calls = []
    finished = []

    def fake_run_once(cmd, timeout, cwd, engine_name, stdin_text=None,
                      waf_result=None):
        calls.append((timeout, engine_name))
        if waf_result is not None:
            waf_result.update({"blocked": True, "event_id": WAF_EVENT_ID,
                               "message": "cloudwaf blocked"})
        return 1, "blocked", "sid-c"

    monkeypatch.setattr(mod, "run_once", fake_run_once)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mod, "emit_done", lambda *a, **k: finished.append((a, k)))
    monkeypatch.setattr(mod, "emit_identity", lambda _n: None)
    monkeypatch.setenv("GRAPE_TASK_PROMPT", "hi")
    monkeypatch.setenv("GRAPE_TASK_TIMEOUT", "600")
    mod.main()
    assert len(calls) == 3
    assert all(engine == "codearts" for _t, engine in calls)
    assert finished[-1][1].get("error_code") == "LLM_WAF_BLOCKED"
    assert finished[-1][1].get("attempts") == 3


def test_wrapper_session_retry_goes_through_waf_retry(monkeypatch):
    mod = _load_wrapper_module("opencode_wrapper.py")
    clock = {"now": 0.0}
    calls = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mod.time, "sleep",
                        lambda s: clock.__setitem__("now", clock["now"] + s))

    def fake_run_once(cmd, timeout, cwd, engine, stdin_text=None, waf_result=None):
        calls.append((list(cmd), timeout, waf_result is not None))
        if len(calls) == 1:
            waf_result.update({"blocked": False})
            return 1, "session not found", "sid-stale"
        if len(calls) == 2:
            waf_result.update({"blocked": True, "event_id": WAF_EVENT_ID,
                               "message": "blocked"})
            return 1, "", "sid-retry"
        waf_result.update({"blocked": False})
        return 0, "", "sid-final"

    finished = []
    monkeypatch.setattr(mod, "run_once", fake_run_once)
    monkeypatch.setattr(mod, "emit_done",
                        lambda *a, **k: finished.append((a, k)))
    monkeypatch.setattr(mod, "emit_identity", lambda _n: None)
    monkeypatch.setattr(mod, "emit", lambda _e: None)
    monkeypatch.setenv("GRAPE_TASK_PROMPT", "hi")
    monkeypatch.setenv("GRAPE_TASK_TIMEOUT", "600")
    monkeypatch.setenv("GRAPE_TASK_SESSION", "sid-stale")
    mod.main()
    assert len(calls) == 3
    assert all(c[2] for c in calls)
    assert "--session" not in calls[1][0]
    assert calls[2][0][-2:] == ["--session", "sid-retry"]
    assert finished and finished[-1][0][1] == 0


def test_wrapper_suppresses_cloudwaf_error_and_reports_blocked():
    import sys
    common = _load_wrapper_module("_ndjson_common.py")
    script = (
        "import json,sys\n"
        "print(json.dumps({'type':'error','error':{'data':{'message':"
        "'访问被拦截！Block-Event-Id: 03-clou-74-20261230094357-0006f4fa Server: CW 418'}}}))\n"
        "sys.exit(1)\n"
    )
    waf = {}
    rc, _stderr, _sid = common.run_once(
        [sys.executable, "-c", script], 5, ".", "opencode",
        stdin_text="hi", waf_result=waf)
    assert rc == 1
    assert waf["blocked"] is True
    assert waf["event_id"] == WAF_EVENT_ID


def test_executor_cloudwaf_result_and_bounded_inprocess_retry(monkeypatch):
    from src.domains.runtime.agents import executor as ex

    initial = {
        "exit_code": 1, "text": "", "oc_session_id": "sess-1",
        "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID} attempts=3 retries=2"],
        "error_code": "LLM_WAF_BLOCKED", "attempts": 3,
    }
    out = ex._apply_cloudwaf_blocked_done(initial, attempts=3)
    assert out["_error_code"] == "LLM_WAF_BLOCKED"
    assert "WAF" in out["_error"]
    diag = out["diagnostics"][-1]
    assert diag["waf_event_id"] == WAF_EVENT_ID
    assert diag["retries"] == 2
    assert out["error_frames"][0]["error_code"] == "LLM_WAF_BLOCKED"

    calls = []
    monkeypatch.setattr(ex.time, "sleep", lambda *_: None)

    def _run_once(_sid, timeout=None):
        calls.append((_sid, timeout))
        yield ("done", {
            "exit_code": 1, "text": "",
            "oc_session_id": "sess-1",
            "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID}"],
            "error_code": "LLM_WAF_BLOCKED",
        })

    block_done = {
        "exit_code": 1, "text": "", "oc_session_id": "sess-1",
        "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID}"],
        "error_code": "LLM_WAF_BLOCKED",
    }
    events = list(ex._retry_cloudwaf_once_inprocess(
        _run_once, block_done, "sess-1", label="[t] "))
    final = [d for t, d in events if t == "done"][-1]
    assert len(calls) == 2
    assert all(_t is not None and _t <= 15.0 for _, _t in calls)
    assert final["_error_code"] == "LLM_WAF_BLOCKED"
    assert final["diagnostics"][-1]["attempts"] == 3
    assert final["diagnostics"][-1]["retries"] == 2

    calls2 = []

    def _run_once2(_sid, timeout=None):
        calls2.append((_sid, timeout))
        yield ("done", dict(initial))

    exhausted = {
        "exit_code": 1, "text": "", "oc_session_id": "sess-1",
        "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID} attempts=3 retries=2"],
        "error_code": "LLM_WAF_BLOCKED", "attempts": 3,
    }
    events2 = list(ex._retry_cloudwaf_once_inprocess(
        _run_once2, exhausted, "sess-1", label="[t] "))
    final2 = [d for t, d in events2 if t == "done"][-1]
    assert calls2 == []
    assert final2["diagnostics"][-1]["attempts"] == 3
    assert final2["diagnostics"][-1]["retries"] == 2

    calls3 = []
    wrapper_tried_once = {
        "exit_code": 1, "text": "", "oc_session_id": "sess-1",
        "errors": [f"LLM_WAF_BLOCKED: cloudwaf 418 waf_event_id={WAF_EVENT_ID} attempts=2"],
        "error_code": "LLM_WAF_BLOCKED", "attempts": 2,
    }

    def _run_once3(_sid, timeout=None):
        calls3.append((_sid, timeout))
        yield ("done", dict(wrapper_tried_once))

    events3 = list(ex._retry_cloudwaf_once_inprocess(
        _run_once3, dict(wrapper_tried_once), "sess-1", label="[t] "))
    final3 = [d for t, d in events3 if t == "done"][-1]
    assert len(calls3) == 1
    assert final3["diagnostics"][-1]["attempts"] == 3
    assert final3["diagnostics"][-1]["retries"] == 2


def test_llm_waf_classified_as_retryable_but_max_one_redispatch():
    r = tr.classify_stream_failure(1, WAF_HTML, has_output=True)
    assert r["error_class"] == tr.LLM_WAF_BLOCKED
    assert r["transient"] is True
    assert r["waf_event_id"] == WAF_EVENT_ID
    assert tr.waf_redispatch_max() == 1


def test_llm_waf_failure_info_and_friendly_hint_not_engine_exit():
    from src.domains.runtime.agents.failure_info import failure_info_for_exit
    from src.domains.runtime.engine import service

    info = failure_info_for_exit(
        [{"error_code": "LLM_WAF_BLOCKED", "message": f"LLM_WAF_BLOCKED {WAF_EVENT_ID}",
          "waf_event_id": WAF_EVENT_ID}],
        WAF_HTML, 1,
        error_frames=[{"error_code": "LLM_WAF_BLOCKED",
                       "error_kind": "llm_waf_blocked",
                       "message": f"LLM_WAF_BLOCKED {WAF_EVENT_ID}"}])
    assert info["error_code"] == "LLM_WAF_BLOCKED"
    assert info.get("failure_layer") == "model_waf"
    hint, action = service.friendly_failure_hint(
        {"errors": json.dumps([{"error_code": "LLM_WAF_BLOCKED",
                                "message": f"LLM_WAF_BLOCKED {WAF_EVENT_ID}"}]),
         "result_text": "", "stderr": "", "exit_code": 1})
    assert "WAF" in hint
    assert WAF_EVENT_ID in hint
    assert "引擎执行异常" not in hint
    assert action


def test_llm_waf_platform_redispatch_once_only_without_write_evidence(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine import service as svc

    tid = "t_8538_waf_retry"
    monkeypatch.setattr(tr.threading, "Timer", _FakeTimer)
    _FakeTimer.fired.clear()

    def _clean():
        with db_lock:
            c = db.cursor()
            try:
                c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            except Exception:
                pass
            db.commit()

    def _seed(attempts=0):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
                "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
                "errors, exit_code, started_at) VALUES (?,?,0,?,'coding','issue_opened',"
                "'running','x','','{}','{}','#8538',?,0,0,'',NULL,NULL,NULL,"
                "'2020-01-01T00:00:00+00:00')",
                (tid, "sess-8538", "gitcode:issue8538/test", attempts))
            db.commit()

    _clean()
    try:
        _seed(attempts=0)
        monkeypatch.setattr(tr, "has_write_evidence", lambda *a, **k: False)
        assert tr.retry_transient_task(tid, 1, WAF_HTML, has_output=True) is True
        assert _FakeTimer.fired, "no-write WAF failure should schedule one redispatch"
        assert any(isinstance(e, dict) and e.get("error_class") == tr.LLM_WAF_BLOCKED
                   and e.get("error_code") == "TRANSIENT_RETRY"
                   for e in tr.parse_task_errors(_row_errors(tid)))

        _clean()
        _seed(attempts=1)
        _FakeTimer.fired.clear()
        monkeypatch.setattr(tr, "has_write_evidence", lambda *a, **k: False)
        assert tr.retry_transient_task(tid, 1, WAF_HTML, has_output=True) is False
        assert not _FakeTimer.fired

        _clean()
        _seed(attempts=0)
        _FakeTimer.fired.clear()
        monkeypatch.setattr(tr, "has_write_evidence", lambda *a, **k: True)
        assert tr.retry_transient_task(
            tid, 1, WAF_HTML, has_output=True,
            tool_uses=[{"cmd": "git push origin feat/issue-8538"}]) is False
        assert not _FakeTimer.fired
    finally:
        _clean()


def _row_errors(tid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return row[0] if row else None

def test_executor_done_waf_scan_ignores_normal_text():
    from src.domains.runtime.agents import executor as ex
    normal = ex._done_cloudwaf_block({
        "exit_code": 0,
        "text": "说明：cloudwaf 418 拦截页含 Block-Event-Id 访问被拦截",
        "errors": [],
    })
    assert normal["blocked"] is False
    hit = ex._done_cloudwaf_block({
        "exit_code": 1, "text": "",
        "errors": [f"LLM_WAF_BLOCKED {WAF_EVENT_ID}"],
    })
    assert hit["blocked"] is True and hit["event_id"] == WAF_EVENT_ID

def test_cloudwaf_retry_wait_is_bounded_jitter(monkeypatch):
    from src.domains.runtime.agents.sandbox.wrappers import _ndjson_common as nc
    from src.domains.runtime.agents import executor as ex
    seen = []

    def _uniform(a, b):
        seen.append((a, b))
        return b / 2.0

    monkeypatch.setattr(nc.random, "uniform", _uniform)
    monkeypatch.delenv("CLOUDWAF_RETRY_SLEEP_SECONDS", raising=False)
    assert nc.cloudwaf_retry_wait_seconds(10.0) == 2.0
    monkeypatch.setenv("CLOUDWAF_RETRY_SLEEP_SECONDS", "4")
    assert nc.cloudwaf_retry_wait_seconds(10.0) == 2.0
    assert nc.cloudwaf_retry_wait_seconds(2.0) == 1.0
    assert seen == [(2.0, 4.0), (2.0, 4.0), (1.0, 2.0)]
    assert nc.cloudwaf_retry_wait_seconds(0.0) == 0.0
    monkeypatch.setenv("CLOUDWAF_RETRY_SLEEP_SECONDS", "0")
    assert nc.cloudwaf_retry_wait_seconds(10.0) == 0.0
    monkeypatch.delenv("CLOUDWAF_RETRY_SLEEP_SECONDS", raising=False)
    assert ex._cloudwaf_retry_sleep_seconds() == 4.0
