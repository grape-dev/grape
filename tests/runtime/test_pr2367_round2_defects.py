import asyncio
import inspect

from src.domains.runtime.engine import worker_report_queue as wrq



def test_revoke_lib_branch_calls_sb_revoke_cleanup_before_return():
    from src.domains.mgmt.routes import settings
    src = inspect.getsource(settings._revoke_runtime_credential_impl)
    lines = src.splitlines()
    via_lib_idx = next(i for i, l in enumerate(lines) if '"revoke {cid} via lib' in l or 'revoke {cid} via lib' in l)
    cleanup_idx = [i for i, l in enumerate(lines) if "_sb_revoke_cleanup(cid)" in l and "=" in l and "def " not in l]
    assert cleanup_idx, "revoke 路由必须调用 _sb_revoke_cleanup（沙箱级联契约）"
    returns_after_lib = [i for i, l in enumerate(lines) if i > via_lib_idx and l.strip().startswith("return ")]
    assert returns_after_lib, "lib 分支必须有 return"
    first_return = min(returns_after_lib)
    assert any(via_lib_idx < ci < first_return for ci in cleanup_idx), (
        "lib 分支的 return 之前必须先完成 _sb_revoke_cleanup 级联（回归点：此前提前 return 跳过级联，"
        "provider/templates 行残留、台账不置 orphaned）"
    )



def test_cloud_worker_consumes_report_messages_none():
    from src.domains.runtime.engine import cloud_worker as cw
    src = inspect.getsource(cw._cloud_execute_task)
    assert "async def _report_messages(" in src, "必须有 report_messages 三态契约包装（None=终态）"
    assert "_task_gone.set()" in src, "包装收到 None 必须置 _task_gone"
    assert "_task_gone.is_set()" in src, "主循环必须检测 _task_gone 并中断执行"
    assert "_GONE_RESULT" in src, "中断必须带可归因结果（terminated_by_server）"
    loop_src = src[src.index("async for evt_type, data in"):] if "async for evt_type, data in" in src else src
    assert "await client.report_messages(tid, [" not in loop_src, (
        "主循环内禁止裸调 client.report_messages（吞 None 是包装缺位根因，必须经 _report_messages 包装）"
    )


def test_cloud_worker_log_stops_after_terminal():
    from src.domains.runtime.engine import cloud_worker as cw
    src = inspect.getsource(cw._cloud_execute_task)
    assert "if _task_gone.is_set():\n            return" in src, "_log 必须先查 _task_gone 再上报"



def _entry(tid="t1", status="failed", run_token="tok-1"):
    return {"task_id": tid, "status": status, "result_text": "r",
            "exit_code": -1, "run_token": run_token, "session_id": "s",
            "work_dir": ".", "engine": "opencode", "runtime_id": 9}


class _SinkClient:

    def __init__(self, sink_status, kind="fail"):
        self.sink_status = sink_status
        self.kind = kind
        self.calls = []

    async def fail(self, tid, err, exit_code=-1, **kw):
        self.calls.append(("fail", tid, kw.get("error_sink")))
        return self._respond(kw)

    async def complete(self, tid, text, exit_code=0, **kw):
        self.calls.append(("complete", tid, kw.get("error_sink")))
        return self._respond(kw)

    def _respond(self, kw):
        sink = kw.get("error_sink")
        if sink is not None:
            sink.update({"status": self.sink_status, "text": "simulated"})
        return None


def test_replay_drops_entry_on_404_task_gone(tmp_path):
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_gone", "failed", "tok-g"))
    client = _SinkClient(404)
    asyncio.run(wrq.replay_pending_reports(client, q))
    assert q.size() == 0, "404=任务行已删，报告无处可落，必须丢弃（live 实证 4 分钟+不自愈的根因）"


def test_replay_drops_entry_on_410_terminal(tmp_path):
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_term", "completed", "tok-t"))
    client = _SinkClient(410, kind="complete")
    asyncio.run(wrq.replay_pending_reports(client, q))
    assert q.size() == 0, "410=任务终态，补报条目必须丢弃（与 _replay_messages 终态出队同口径）"


def test_replay_keeps_entry_on_network_exhausted(tmp_path):
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_net", "failed", "tok-n"))
    client = _SinkClient(0)
    asyncio.run(wrq.replay_pending_reports(client, q))
    assert q.size() == 1, "网络错误是瞬态，条目必须保留待下轮重放"


def test_replay_keeps_entry_when_sink_untouched(tmp_path):
    class _OldClient:
        async def fail(self, tid, err, exit_code=-1, **kw):
            return None
        async def complete(self, tid, text, exit_code=0, **kw):
            return None
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_old", "failed", "tok-o"))
    asyncio.run(wrq.replay_pending_reports(_OldClient(), q))
    assert q.size() == 1


def test_client_fail_passes_error_sink_to_request(monkeypatch):
    from src.domains.runtime.engine.client import RuntimeClient
    c = RuntimeClient.__new__(RuntimeClient)
    seen = {}

    async def _fake_request(method, path, body=None, retries=4, error_sink=None, session=None):
        seen["error_sink"] = error_sink
        return {"status": "failed"}

    c._request = _fake_request
    c._v2_enabled = False
    sink = {}
    out = asyncio.run(c.fail("t1", "boom", run_token="tok", error_sink=sink))
    assert out == {"status": "failed"}
    assert seen["error_sink"] is sink, "fail 必须透传 error_sink（replay 以此区分终态/网络错误）"
