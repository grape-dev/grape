import asyncio
import json

import pytest


class FakeClient:
    def __init__(self, fail_times: int = 0):
        self.calls = []
        self.fail_times = fail_times

    async def report_usage(self, task_id, usage):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("network down")
        self.calls.append((task_id, dict(usage)))

    async def report_messages(self, task_id, messages):
        return {}


class FakeSandbox:
    def __init__(self, files=None, home: str = "/home/user", read_error=None):
        self.files = dict(files or {})
        self.home = home
        self.read_error = read_error
        self.read_paths = []

    def get_home(self):
        return self.home

    def read_file_bytes(self, path):
        self.read_paths.append(path)
        if self.read_error:
            raise self.read_error
        return self.files.get(path, b"")


def _reporter(client, engine="hermes", task_id="t_4461", cwd="/home/user/repo",
              task_model="", warn=None):
    from src.domains.runtime.engine.cloud_worker import _CloudUsageReporter

    return _CloudUsageReporter(client, task_id, engine, cwd=cwd,
                               session_id="s-1", task_model=task_model, warn=warn)


class TestRealtimeReport:
    def test_usage_dict_reported_immediately(self):
        client = FakeClient()
        rep = _reporter(client)
        ok = asyncio.run(rep.feed_and_report(
            "usage", {"model": "deepseek-v4", "input": 120, "output": 30,
                      "cache_read": 5, "cache_write": 0, "reasoning": 2}))
        assert ok is True
        tid, payload = client.calls[0]
        assert tid == "t_4461"
        assert payload["source"] == "hermes"
        assert payload["model"] == "deepseek-v4"
        assert payload["input"] == 120 and payload["output"] == 30
        assert payload["cache_read"] == 5 and payload["reasoning"] == 2
        assert payload["turn"] == 1

    def test_turn_increments_per_round(self):
        client = FakeClient()
        rep = _reporter(client, engine="atomcode")
        asyncio.run(rep.feed_and_report("usage", {"input": 10, "output": 1}))
        asyncio.run(rep.feed_and_report("usage", {"input": 20, "output": 2}))
        assert [c[1]["turn"] for c in client.calls] == [1, 2]

    def test_model_filled_from_task_snapshot_only_when_missing(self):
        client = FakeClient()
        rep = _reporter(client, task_model="qwen2.5-vl-72b")
        asyncio.run(rep.feed_and_report("usage", {"input": 10, "output": 1}))
        asyncio.run(rep.feed_and_report("usage", {"model": "glm-5.3", "input": 1, "output": 0}))
        assert client.calls[0][1]["model"] == "qwen2.5-vl-72b"
        assert client.calls[1][1]["model"] == "glm-5.3"


class TestSemanticIsolation:
    def test_context_usage_string_not_reported(self):
        client = FakeClient()
        rep = _reporter(client, engine="aishell")
        assert asyncio.run(rep.feed_and_report(
            "usage", "context usage 1200 / 8000 tokens (15%)")) is False
        assert client.calls == []
        assert asyncio.run(rep.drain()) == 0
        assert client.calls == []

    def test_unknown_event_ignored(self):
        client = FakeClient()
        rep = _reporter(client)
        assert asyncio.run(rep.feed_and_report("text", "hello")) is False
        assert client.calls == []


class TestDrain:
    def test_drain_resends_failed_and_skips_already_sent(self):
        client = FakeClient(fail_times=1)
        rep = _reporter(client, engine="codex")
        assert asyncio.run(rep.feed_and_report("usage", {"input": 5, "output": 1})) is False
        assert client.calls == []
        assert asyncio.run(rep.drain()) == 1
        assert len(client.calls) == 1
        assert asyncio.run(rep.drain()) == 0
        assert len(client.calls) == 1

    def test_drain_never_raises_when_client_broken(self):
        class Broken(FakeClient):
            async def report_usage(self, task_id, usage):
                raise RuntimeError("boom")

        rep = _reporter(Broken())
        assert asyncio.run(rep.drain()) == 0


class TestLedgerExport:
    def test_export_then_drain_reports_ledger_rows(self):
        from src.domains.runtime.engine.usage_collect import _cwd_hash

        client = FakeClient()
        rep = _reporter(client, engine="hwcloud", cwd="/home/user/repo")
        remote = ("/home/user/.cache/hwcloud-acp-homes/"
                  f"{_cwd_hash('/home/user/repo')}/logs/hwcloud.log")
        blob = (json.dumps({"msg": "agent end", "model": "deepseek-v4",
                            "prompt_tokens": 700, "completion_tokens": 40}) + "\n").encode()
        sb = FakeSandbox(files={remote: blob})

        assert asyncio.run(rep.export_ledgers(sb)) == 1
        assert rep._collector.sandbox_home == "/home/user"
        assert sb.read_paths == [remote]
        assert asyncio.run(rep.drain()) == 1
        payload = client.calls[0][1]
        assert payload["source"] == "hwcloud"
        assert payload["model"] == "deepseek-v4"
        assert payload["input"] == 700 and payload["output"] == 40

    def test_export_failure_warns_explicitly(self):
        warns = []

        async def _warn(stage, detail):
            warns.append((stage, detail))

        client = FakeClient()
        rep = _reporter(client, engine="hwcloud", cwd="/home/user/repo", warn=_warn)
        sb = FakeSandbox(read_error=IOError("files api 500"))

        assert asyncio.run(rep.export_ledgers(sb)) == 0
        assert rep.export_failures and "ledger export failed" in rep.export_failures[0]
        assert warns and warns[0][0] == "usage_ledger_export_fail"
        assert "t_4461" in warns[0][1]
        assert asyncio.run(rep.drain()) == 0
        assert client.calls == []

    def test_absent_ledger_is_not_an_export_failure(self):
        client = FakeClient()
        rep = _reporter(client, engine="hwcloud", cwd="/home/user/repo")
        sb = FakeSandbox(files={})
        assert asyncio.run(rep.export_ledgers(sb)) == 0
        assert rep.export_failures == []

    def test_hermes_exports_nothing(self):
        client = FakeClient()
        rep = _reporter(client, engine="hermes")
        sb = FakeSandbox()
        assert asyncio.run(rep.export_ledgers(sb)) == 0
        assert sb.read_paths == []


class TestTemplateModelRegistration:
    def setup_method(self):
        from src.domains.runtime.engine import cloud_worker as cw
        self.cw = cw
        cw._engine_model_snapshot.clear()

    def teardown_method(self):
        self.cw._engine_model_snapshot.clear()

    @staticmethod
    def _template():
        return [{
            "id": 1, "name": "tmpl-a", "provider_id": 7, "template_id": "tpl-1",
            "engines": json.dumps(["hermes"]), "platform": "cubesandbox",
            "provider_name": "cube", "scope": "global",
            "template_uid": "tu-1", "provider_uid": "pu-1",
        }]

    def test_no_model_key_without_real_model(self):
        rt = self.cw._expand_templates(self._template())
        assert rt and "model" not in rt[0]
        assert "model_name" not in json.loads(rt[0]["runtime_info"])

    def test_model_written_when_resolved(self):
        self.cw._remember_engine_model("hermes", "deepseek-v4.1-flash")
        rt = self.cw._expand_templates(self._template())
        assert rt[0]["model"] == "deepseek-v4.1-flash"

    def test_model_snapshot_ignores_empty(self):
        self.cw._remember_engine_model("hermes", "   ")
        assert self.cw._template_model("hermes") == ""
        rt = self.cw._expand_templates(self._template())
        assert "model" not in rt[0]

    def test_model_diff_triggers_reregister(self, monkeypatch):
        import inspect
        src = inspect.getsource(self.cw._refresh_templates)
        assert 'r.get("model", "")' in src, "模型变化未纳入 _changed 判定"
