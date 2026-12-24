"""Issue #6849：CloudWAF 418 拦截不得被拆批后静默 dropped。

覆盖：
- client.report_messages：418 抛 WafBlockedError（仍是 ReportBatchError 子类），
  与 413 的批次级失败区分；响应头线索进入错误对象。
- message_report.degrade_failed_batch：418 不拆批、不 dropped、不入补报队列，
  占位含状态码/命中线索/受影响步骤；占位仍被拦时退到最小占位。
- agent._flush_report_batch：418 降级后返回 "ok" 且无补报入队。
- worker_report_queue：418 单条重放后出队，不无限重放。
- service.report_messages：环境阻断占位计入 grape_waf_blocked_total。
"""
import asyncio
import json

import pytest

from src.domains.runtime.engine.client import (
    ReportBatchError,
    WafBlockedError,
)
from tests.runtime.test_runtime_client import _Ctx, _client, _run


class _WafResp:
    """418 响应：带 WAF 命中线索头（server / x-waf-rule-id / x-request-id）。"""

    def __init__(self, status=418, text="request blocked by waf", headers=None):
        self.status = status
        self._text = text
        self.headers = headers or {
            "Server": "CloudWAF",
            "X-Waf-Rule-Id": "rule-1001",
            "X-Request-Id": "req-abc",
            "Content-Length": "31",
        }

    async def json(self):
        return None

    async def text(self):
        return self._text


class TestClientWafStatus:
    def test_418_raises_waf_blocked_with_hint_headers(self):
        c = _client(_Ctx(_WafResp()))
        with pytest.raises(WafBlockedError) as ei:
            _run(c.report_messages("t1", [{"type": "tool_use", "data": "x"}]))
        err = ei.value
        assert isinstance(err, ReportBatchError), "必须是批次级失败的子类，旧 except 不失效"
        assert err.status == 418
        assert err.headers.get("server") == "CloudWAF"
        assert err.headers.get("x-waf-rule-id") == "rule-1001"
        assert "content-length" not in err.headers, "只保留白名单线索头"

    def test_413_still_plain_report_batch_error(self):
        c = _client(_Ctx(_WafResp(status=413, text="payload too large", headers={})))
        with pytest.raises(ReportBatchError) as ei:
            _run(c.report_messages("t1", [{"type": "text", "data": "x"}]))
        assert not isinstance(ei.value, WafBlockedError), "413 不得走 418 专用语义"


def _waf_batch(n=4):
    return [
        {"type": "step_start", "data": "扫描配置"},
        {"type": "tool_use", "data": {"tool": "bash", "input": "grep -rn login"}},
        {"type": "text", "data": "输出包含敏感串"},
        {"type": "log", "data": "x" * 50},
    ][:n]


class TestDegradeWafBlocked:
    @staticmethod
    def _report(recorded):
        calls = []

        async def report(msgs):
            calls.append(len(msgs))
            data = msgs[0].get("data") if msgs else ""
            if isinstance(data, str) and "environment_blocked" in data:
                recorded.append(json.loads(data))
                return {"status": "ok"}
            raise WafBlockedError(418, "blocked", {"server": "CloudWAF"})

        return report, calls

    def test_418_does_not_split_and_emits_blocked_placeholder(self):
        from src.domains.runtime.engine.message_report import degrade_failed_batch
        recorded = []
        report, calls = self._report(recorded)
        batch = _waf_batch()
        err = WafBlockedError(418, "blocked", {"server": "CloudWAF", "x-request-id": "req-abc"})
        out = asyncio.run(degrade_failed_batch(report, "t1", batch, err))
        assert calls == [1], "418 不重发原批次（拆批对内容型拦截无效），只发送一次占位"
        assert out["blocked"] == len(batch) and out["dropped"] == 0
        assert out["error_kind"] == "environment_blocked"
        ph = recorded[0]
        assert ph["blocked"] is True and ph["status"] == 418
        assert "dropped" not in ph, "418 不再是静默 dropped 占位"
        assert ph["types"] == {"step_start": 1, "tool_use": 1, "text": 1, "log": 1}
        assert "step" in ph["affected_steps"] and "tool:bash" in ph["affected_steps"]
        assert "扫描配置" not in json.dumps(ph, ensure_ascii=False), "占位不复制被拦步骤正文"
        assert "server=CloudWAF" in ph["hint"] and "req-abc" in ph["hint"]
        assert "blocked" not in ph["hint"], "hint 只取白名单响应头，不拼响应体"
        assert "data_head" not in ph, "占位不携带被拦原文（只读降级的落点）"

    def test_418_placeholder_still_blocked_falls_back_to_minimal(self):
        from src.domains.runtime.engine.message_report import degrade_failed_batch
        sent = []
        calls = []

        async def report(msgs):
            calls.append(msgs[0].get("data"))
            if len(calls) == 1:
                raise WafBlockedError(418, "still blocked", {})
            sent.append(json.loads(msgs[0]["data"]))
            return {"status": "ok"}

        out = asyncio.run(degrade_failed_batch(
            report, "t1", _waf_batch(), WafBlockedError(418, "blocked", {})))
        assert len(calls) == 2, "摘要占位被拦后必须再试最小占位"
        assert out["blocked"] == 4
        minimal = sent[0]
        assert minimal["blocked"] is True and minimal["status"] == 418
        assert "hint" not in minimal and "types" not in minimal
        assert "data_len" not in minimal

    def test_mixed_413_then_418_keeps_blocked_semantics(self):
        """413 拆批后的子批次命中 418，必须按自身类型走环境阻断占位，不得回落 dropped。"""
        from src.domains.runtime.engine.message_report import degrade_failed_batch
        recorded = []
        queued = []

        async def report(msgs):
            data = msgs[0].get("data") if msgs else ""
            if isinstance(data, str) and "environment_blocked" in data:
                recorded.append(json.loads(data))
                return {"status": "ok"}
            if len(msgs) == 2:
                raise ReportBatchError(413, "payload too large")
            if msgs[0].get("type") == "text":
                raise WafBlockedError(418, "blocked", {"server": "CloudWAF"})
            return {"status": "ok"}

        batch = [
            {"type": "step_start", "data": "正常步骤"},
            {"type": "text", "data": "命中 WAF 规则的内容原文"},
        ]
        out = asyncio.run(degrade_failed_batch(
            report, "t1", batch, ReportBatchError(413, "payload too large"),
            enqueue=queued.append))
        assert out["delivered"] == 1
        assert out["blocked"] == 1 and out["dropped"] == 0
        assert out["error_kind"] == "environment_blocked"
        assert queued == [], "418 子批次不入补报队列"
        ph = recorded[0]
        assert ph["blocked"] is True and ph["status"] == 418
        assert "dropped" not in ph and "data_head" not in ph
        assert "命中 WAF 规则的内容原文" not in json.dumps(ph, ensure_ascii=False)

    def test_placeholder_undelivered_enqueues_minimal(self):
        """两次占位都没送达时必须落补报队列，不能按已处理清批。"""
        from src.domains.runtime.engine.message_report import degrade_failed_batch

        async def report(msgs):
            raise WafBlockedError(418, "blocked", {})

        queued = []
        out = asyncio.run(degrade_failed_batch(
            report, "t1", _waf_batch(), WafBlockedError(418, "blocked", {}),
            enqueue=lambda e: (queued.append(e) or True)))
        assert out["blocked"] == 4
        assert out["queued"] == 1 and out["retry"] is False
        minimal = json.loads(queued[0]["message"]["data"])
        assert minimal["error_kind"] == "environment_blocked"
        assert "hint" not in minimal and "types" not in minimal

    def test_placeholder_undelivered_without_queue_reports_retry(self):
        """无补报队列时，未送达的占位向调用方报 retry，由调用方保留/落盘。"""
        from src.domains.runtime.engine.message_report import degrade_failed_batch

        async def report(msgs):
            raise WafBlockedError(418, "blocked", {})

        out = asyncio.run(degrade_failed_batch(
            report, "t1", _waf_batch(), WafBlockedError(418, "blocked", {})))
        assert out["retry"] is True

    def test_placeholder_enqueue_failure_reports_retry(self):
        """enqueue 落盘失败（返回 False）不等于已入队：必须报 retry 并交出最小占位。"""
        from src.domains.runtime.engine.message_report import degrade_failed_batch

        async def report(msgs):
            raise WafBlockedError(418, "blocked", {})

        out = asyncio.run(degrade_failed_batch(
            report, "t1", _waf_batch(), WafBlockedError(418, "blocked", {}),
            enqueue=lambda e: False))
        assert out["queued"] == 0 and out["retry"] is True
        assert out["placeholder"]["type"] == "log"
        ph = json.loads(out["placeholder"]["data"])
        assert ph["error_kind"] == "environment_blocked" and "hint" not in ph

    def test_credential_revoked_propagates(self):
        """401 凭据吊销不得被 418 占位发送路径吞掉（与 413 降级同口径）。"""
        from src.domains.runtime.engine.client import CredentialRevokedError
        from src.domains.runtime.engine.message_report import degrade_failed_batch

        async def report(msgs):
            raise CredentialRevokedError("revoked")

        with pytest.raises(CredentialRevokedError):
            asyncio.run(degrade_failed_batch(
                report, "t1", _waf_batch(), WafBlockedError(418, "blocked", {})))

    def test_413_still_splits_and_drops_with_enqueue(self):
        """对照组：413 保持原语义——拆批、dropped 占位、失败条目入队。"""
        from src.domains.runtime.engine.message_report import degrade_failed_batch
        calls = []
        placeholders = []

        async def report(msgs):
            calls.append(len(msgs))
            data = msgs[0].get("data") if msgs else ""
            if isinstance(data, str) and ('"dropped"' in data or "environment_blocked" in data):
                placeholders.append(json.loads(data))
                return {"status": "ok"}
            raise ReportBatchError(413, "payload too large")

        queued = []
        out = asyncio.run(degrade_failed_batch(
            report, "t1", _waf_batch(), ReportBatchError(413, "payload too large"),
            enqueue=queued.append))
        assert len(calls) > 1, "413 仍要拆批重发"
        assert out["dropped"] == 4 and out["queued"] == 4
        assert placeholders and placeholders[0]["dropped"] is True
        assert "blocked" not in placeholders[0]


class _ScriptedClient:
    def __init__(self, policy):
        self.policy = policy
        self.delivered = []

    async def report_messages(self, task_id, messages):
        return await self.policy(self, messages)


class TestFlushBatchWaf:
    def test_418_flushes_ok_without_queue(self):
        from src.domains.runtime.engine.agent import _flush_report_batch
        import src.domains.runtime.engine.agent as agent_mod

        async def policy(cli, messages):
            data = messages[0].get("data") if messages else ""
            if isinstance(data, str) and "environment_blocked" in data:
                cli.delivered.extend(messages)
                return {"status": "ok"}
            raise WafBlockedError(418, "blocked", {"server": "CloudWAF"})

        queued = []
        orig_q = agent_mod._report_queue
        agent_mod._report_queue = lambda: type(
            "Q", (), {"add": staticmethod(queued.append)})()
        cli = _ScriptedClient(policy)
        try:
            outcome = asyncio.run(_flush_report_batch(cli, "t1", _waf_batch()))
        finally:
            agent_mod._report_queue = orig_q
        assert outcome == "ok", "环境阻断事实已上报，本批按已处理清空"
        assert queued == [], "418 不入补报队列（重放同一内容必然再次 418）"
        payloads = [json.loads(m["data"]) for m in cli.delivered]
        assert payloads and payloads[0]["error_kind"] == "environment_blocked"

    def test_418_undelivered_retry_enqueues_minimal_placeholder_not_original(self):
        """占位未送达进入 retry 出口时，落补报队列的是最小占位，不是被拦原文。"""
        from src.domains.runtime.engine.agent import _flush_report_batch
        import src.domains.runtime.engine.agent as agent_mod

        async def policy(cli, messages):
            raise WafBlockedError(418, "blocked", {})

        queued = []
        calls = {"n": 0}

        def add(entry):
            calls["n"] += 1
            if calls["n"] == 1:
                return False  # 降级层首次入队落盘失败 → retry
            queued.append(entry)
            return True

        orig_q = agent_mod._report_queue
        agent_mod._report_queue = lambda: type("Q", (), {"add": staticmethod(add)})()
        cli = _ScriptedClient(policy)
        try:
            outcome = asyncio.run(_flush_report_batch(cli, "t1", _waf_batch()))
        finally:
            agent_mod._report_queue = orig_q
        assert outcome == "ok"
        assert len(queued) == 1, "retry 出口只入队一个最小占位"
        payload = json.loads(queued[0]["message"]["data"])
        assert payload["error_kind"] == "environment_blocked"
        assert "hint" not in payload and "types" not in payload
        assert "扫描配置" not in json.dumps(payload, ensure_ascii=False), "不落被拦原文"


class TestWorkerReplayWaf:
    def test_replay_418_dequeues_after_placeholder(self, tmp_path):
        from src.domains.runtime.engine import worker_report_queue as wrq

        class _FakeClient:
            def __init__(self):
                self.calls = 0

            async def report_messages(self, tid, messages):
                self.calls += 1
                if self.calls == 1:
                    raise WafBlockedError(418, "blocked", {})
                assert "environment_blocked" in (messages[0].get("data") or "")
                return {"status": "ok"}

        q = wrq.WorkerReportQueue(path=str(tmp_path / "q418.jsonl"))
        q.add({"kind": "messages", "task_id": "t9#msg-1-0", "task": "t9",
               "message": {"type": "text", "data": "blocked content"}})
        asyncio.run(wrq.replay_pending_reports(_FakeClient(), q))
        assert q.size() == 0, "占位送达后出队，避免无限重放"

    def test_replay_418_placeholder_undelivered_keeps_entry(self, tmp_path):
        """占位两次都没送达时条目必须保留，不得按已处理出队（事实未落地）。"""
        from src.domains.runtime.engine import worker_report_queue as wrq

        class _FakeClient:
            async def report_messages(self, tid, messages):
                raise WafBlockedError(418, "blocked", {})

        q = wrq.WorkerReportQueue(path=str(tmp_path / "q418keep.jsonl"))
        q.add({"kind": "messages", "task_id": "t9#msg-1-0", "task": "t9",
               "message": {"type": "text", "data": "blocked content"}})
        asyncio.run(wrq.replay_pending_reports(_FakeClient(), q))
        assert q.size() == 1, "未送达保留条目等下一轮重放"


class TestServiceWafMetric:
    TASK_ID = "t_waf6849"

    def _make_task(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR IGNORE INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status) "
                      "VALUES (?, 's1', 1, 'p', 'running')", (self.TASK_ID,))
            db.commit()

    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM task_messages WHERE task_id=?", (self.TASK_ID,))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (self.TASK_ID,))
            db.commit()

    def test_waf_placeholder_counted_on_persist(self, monkeypatch):
        from src.domains.runtime.engine import service
        from src.domains.runtime.engine.message_report import build_waf_blocked_placeholder

        recorded = []
        monkeypatch.setattr("src.kernel.waf_blocked_metrics.record_waf_blocked",
                            lambda *a, **k: recorded.append((a, k)))
        placeholder = build_waf_blocked_placeholder(
            [{"type": "tool_use", "data": {"tool": "bash"}}], WafBlockedError(418, "blocked", {}))
        self._clean()
        self._make_task()
        try:
            service.report_messages(self.TASK_ID, [placeholder])
        finally:
            self._clean()
        assert recorded, "环境阻断占位必须在主控落库路径计数"
        assert recorded[0][0][0] == 418
        assert recorded[0][1]["count"] == 1

    def test_placeholder_count_and_status_from_payload(self, monkeypatch):
        """主控指标读占位 payload 的 status/count，与 worker 记录的被拦条数同口径。"""
        from src.domains.runtime.engine import service
        from src.domains.runtime.engine.message_report import build_waf_blocked_placeholder

        recorded = []
        monkeypatch.setattr("src.kernel.waf_blocked_metrics.record_waf_blocked",
                            lambda *a, **k: recorded.append((a, k)))
        placeholder = build_waf_blocked_placeholder(
            [{"type": "log", "data": str(i)} for i in range(7)],
            WafBlockedError(418, "blocked", {}))
        self._clean()
        self._make_task()
        try:
            service.report_messages(self.TASK_ID, [placeholder])
        finally:
            self._clean()
        assert recorded
        assert recorded[0][0][0] == 418
        assert recorded[0][1]["count"] == 7

    def test_regular_log_not_counted(self, monkeypatch):
        from src.domains.runtime.engine import service

        recorded = []
        monkeypatch.setattr("src.kernel.waf_blocked_metrics.record_waf_blocked",
                            lambda *a, **k: recorded.append((a, k)))
        self._clean()
        self._make_task()
        try:
            service.report_messages(self.TASK_ID, [{"type": "log", "data": "plain 418 text"}])
        finally:
            self._clean()
        assert recorded == [], "普通日志（含 418 字样）不得计入环境阻断"
