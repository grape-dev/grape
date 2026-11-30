"""PR !2367 第二轮某环境 live 补测（近期窗口）发现的三个缺陷回归。

内部缺陷（编号脱敏）A：revoke 路由 lib 分支提前 return 跳过 _sb_revoke_cleanup
    —— provider/templates 行残留、台账不置 orphaned（多凭据现场复现）。
内部缺陷（编号脱敏）B：云路径 410 中止契约未实现
    —— report_messages 返回 None（任务终态）被 _log 与主循环全吞，
    判死/终止的云任务在箱内继续烧槽位+token（本机路径有 _abort_task_terminal）。
内部缺陷（编号脱敏）C：任务行被级联删后补报队列条目每 10s 无限重放
    —— replay_pending_reports 对 None 一律保留；404（任务行已删）后
    fail 永远 404，条目要等 TTL 24h 才过期（live 实证 4 分钟+不自愈）。

测试形态说明（QA 口径）：缺陷 C 是纯函数级行为测试；缺陷 A/B 在
大函数内部的**调用序**（lib 分支 return 前没调级联 / 循环没消费 None），
_cloud_execute_task 依赖面过重无法整函数驱动（仓内先例均为 inspect 源码
守卫，见 test_issue_4453/4449），此处沿用同口径：源码序断言 + 某环境 live
E2E 行为验证（见 docs 内部验证报告第二轮记录，文件名脱敏）。
"""
import asyncio
import inspect

from src.domains.runtime.engine import worker_report_queue as wrq


# ── 内部缺陷（编号脱敏）A：lib 分支必须在 return 前调 _sb_revoke_cleanup ──────────────

def test_revoke_lib_branch_calls_sb_revoke_cleanup_before_return():
    """lib 分支（三库拓扑必走）的 return 必须晚于 _sb_revoke_cleanup 调用。

    缺陷形态：lib 分支 `return {"message": ...}` 写在共享级联调用之前 →
    三库拓扑下 provider/templates 行残留、台账不置 orphaned。
    守卫：源码行序上 lib-branch 标记（"via lib"）之后、其 return 之前必须
    出现 _sb_revoke_cleanup 调用。
    """
    from src.domains.mgmt.routes import settings
    src = inspect.getsource(settings._revoke_runtime_credential_impl)
    lines = src.splitlines()
    via_lib_idx = next(i for i, l in enumerate(lines) if '"revoke {cid} via lib' in l or 'revoke {cid} via lib' in l)
    cleanup_idx = [i for i, l in enumerate(lines) if "_sb_revoke_cleanup(cid)" in l and "=" in l and "def " not in l]
    assert cleanup_idx, "revoke 路由必须调用 _sb_revoke_cleanup（沙箱级联契约）"
    # 存在位于 lib 分支日志之后、任何 return 之前的级联调用
    returns_after_lib = [i for i, l in enumerate(lines) if i > via_lib_idx and l.strip().startswith("return ")]
    assert returns_after_lib, "lib 分支必须有 return"
    first_return = min(returns_after_lib)
    assert any(via_lib_idx < ci < first_return for ci in cleanup_idx), (
        "lib 分支的 return 之前必须先完成 _sb_revoke_cleanup 级联（回归点：此前提前 return 跳过级联，"
        "provider/templates 行残留、台账不置 orphaned）"
    )


# ── 内部缺陷（编号脱敏）B：云路径 410 中止契约（源码守卫，行为验证走 live E2E） ──────────

def test_cloud_worker_consumes_report_messages_none():
    """_cloud_execute_task 必须消费 report_messages 的 None（任务终态）并中断执行。

    缺陷形态：所有上报点 `except Exception: pass` 吞 None → 判死任务继续跑。
    守卫：① 统一包装 _report_messages 存在且判 None 置 _task_gone；
          ② 主循环顶有 _task_gone 中断分支；③ 上报点不再直接裸调
          client.report_messages（必须经包装）。
    """
    from src.domains.runtime.engine import cloud_worker as cw
    src = inspect.getsource(cw._cloud_execute_task)
    assert "async def _report_messages(" in src, "必须有 report_messages 三态契约包装（None=终态）"
    assert "_task_gone.set()" in src, "包装收到 None 必须置 _task_gone"
    assert "_task_gone.is_set()" in src, "主循环必须检测 _task_gone 并中断执行"
    assert "_GONE_RESULT" in src, "中断必须带可归因结果（terminated_by_server）"
    # 主循环内的上报必须全部走包装：不允许再出现裸调 + except pass 的吞 None 形态
    loop_src = src[src.index("async for evt_type, data in"):] if "async for evt_type, data in" in src else src
    assert "await client.report_messages(tid, [" not in loop_src, (
        "主循环内禁止裸调 client.report_messages（吞 None 是包装缺位根因，必须经 _report_messages 包装）"
    )


def test_cloud_worker_log_stops_after_terminal():
    """_log 在任务终态后不得再对服务端上报（410 后日志无处可落）。"""
    from src.domains.runtime.engine import cloud_worker as cw
    src = inspect.getsource(cw._cloud_execute_task)
    assert "if _task_gone.is_set():\n            return" in src, "_log 必须先查 _task_gone 再上报"


# ── 内部缺陷（编号脱敏）C：补报队列对 404/410 终态必须出队（行为级） ──────────────────

def _entry(tid="t1", status="failed", run_token="tok-1"):
    return {"task_id": tid, "status": status, "result_text": "r",
            "exit_code": -1, "run_token": run_token, "session_id": "s",
            "work_dir": ".", "engine": "opencode", "runtime_id": 9}


class _SinkClient:
    """按 sink_status 模拟 fail/complete：返回 None 并把终态/网络错误写入 error_sink。"""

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
    """任务行被级联删（404 runtime gone）→ 条目必须出队，不得每 10s 无限重放。"""
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_gone", "failed", "tok-g"))
    client = _SinkClient(404)
    asyncio.run(wrq.replay_pending_reports(client, q))
    assert q.size() == 0, "404=任务行已删，报告无处可落，必须丢弃（live 实证 4 分钟+不自愈的根因）"


def test_replay_drops_entry_on_410_terminal(tmp_path):
    """服务端已标终态（410）→ complete 补报同样必须出队。"""
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_term", "completed", "tok-t"))
    client = _SinkClient(410, kind="complete")
    asyncio.run(wrq.replay_pending_reports(client, q))
    assert q.size() == 0, "410=任务终态，补报条目必须丢弃（与 _replay_messages 终态出队同口径）"


def test_replay_keeps_entry_on_network_exhausted(tmp_path):
    """网络重试耗尽（sink status=0）→ 条目保留，重连后再补报（不得误删）。"""
    q = wrq.WorkerReportQueue(path=str(tmp_path / "q.jsonl"))
    q.add(_entry("t_net", "failed", "tok-n"))
    client = _SinkClient(0)
    asyncio.run(wrq.replay_pending_reports(client, q))
    assert q.size() == 1, "网络错误是瞬态，条目必须保留待下轮重放"


def test_replay_keeps_entry_when_sink_untouched(tmp_path):
    """sink 未写入（老 client/未知语义）→ 沿用保守保留，不误删（向后兼容）。"""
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
    """RuntimeClient.fail/complete 必须把 error_sink 透传给 _request（fail/complete 语义区分判据的载体）。"""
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
