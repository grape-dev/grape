"""Issue #4461：UsageCollector 的 ACP 直报 / 云沙箱账本导出口径。

覆盖 Spec 关键选型 4/6：
- `feed()` 返回本条记录并给单调 `turn`（云沙箱实时逐轮上报依赖它拿记录）；
- `finish()` 直报优先（#727 口径）→ 账本兜底（#4461），两路互斥不双计；
- aishell 的 "context usage ..." 上下文占用字符串不产生台账行（语义隔离）；
- 云沙箱账本型引擎（hwcloud 日志 / aishell 会话文件）导出到本机镜像后可解析；
- 同一条记录重放得到同一个稳定 dedup_key（幂等，不翻倍）。
"""
import json
import sqlite3

import pytest


def _tmp_sqlite(statements, db_path):
    """建临时 sqlite 账本（同 tests/insight/test_obs_llm_usage.py 的口径）。"""
    conn = sqlite3.connect(db_path)
    try:
        for stmt in statements:
            if isinstance(stmt, str):
                conn.execute(stmt)
            else:
                conn.execute(*stmt)
        conn.commit()
    finally:
        conn.close()


class TestFeedTurn:
    def test_feed_returns_record_with_monotonic_turn(self):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("hermes", cwd="/tmp/none")
        assert col.feed("text", "hi") is None
        assert col.feed("usage", "not-a-dict") is None
        r1 = col.feed("usage", {"model": "m1", "input": 10, "output": 2})
        r2 = col.feed("usage", {"model": "m1", "input": 3, "output": 1})
        assert r1 == {"model": "m1", "input": 10, "output": 2, "turn": 1}
        assert r2["turn"] == 2 and r2["input"] == 3

    def test_step_finish_usage_dict_recorded(self):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("codex", cwd="/tmp/none")
        rec = col.feed("step_finish", {"usage": {"input": 7, "output": 1}})
        assert rec is not None and rec["turn"] == 1
        assert col.finish() == [{"input": 7, "output": 1, "turn": 1}]

    def test_fed_deduplicated_by_turn(self):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("codex", cwd="/tmp/none")
        col.feed("usage", {"input": 1, "output": 0})
        col._fed.append({"input": 9, "output": 9, "turn": 1})   # 同 turn 覆盖
        got = col.finish()
        assert len(got) == 1 and got[0]["input"] == 9


class TestContextUsageIsolation:
    """aishell 的 usage_update = {used,size} 上下文占用，不是计费 token。"""

    @pytest.mark.parametrize("engine", ["aishell", "aishell-dsh", "hwcloud"])
    def test_context_usage_string_never_recorded(self, engine):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector(engine, cwd="/tmp/none")
        assert col.feed("usage", "context usage 1200 / 8000 tokens (15%)") is None
        assert col.finish() == []


class TestFinishPrecedence:
    def test_direct_report_wins_over_ledger(self, tmp_path, monkeypatch):
        """PR !2367 裁定（2026-11-27）：hermes_cumulative 改账本优先、直报兜底
        （_prefer_ledger）。两路仍是同一笔开销的两路观察、互斥防双计——但方向
        反转：本机 de facto 一直是账本口径（直报链路从未成功过），且直报不含
        辅助调用。账本可读时账本赢（500/50），fed 仅在账本不可读时兜底
        （见 test_fed_fallback_when_sandbox_ledger_unreadable）。"""
        from src.domains.runtime.engine import usage_collect as uc

        db_path = str(tmp_path / "state.db")
        _tmp_sqlite([
            "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
            " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
            " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
            ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','', 500, 50, 0, 0, 0)"),
        ], db_path)
        monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))

        col = uc.UsageCollector("hermes", cwd="/whatever")
        col.feed("usage", {"model": "glm-5.3", "input": 120, "output": 30})
        got = col.finish()
        assert len(got) == 1, "两路只取一条，混用会双计"
        # 账本优先（裁定反转）：500/50 来自账本，120/30 的直报不混入
        assert got[0]["input"] == 500 and got[0]["output"] == 50
        assert got[0]["_tier"] == "ledger"

    def test_fed_fallback_when_sandbox_ledger_unreadable(self, tmp_path):
        """云沙箱：账本在沙箱内、主机读不到 → 返回直报记录（#4461 回退），不假装 0。"""
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("hermes", cwd="/home/user/repo",
                             sandbox_home=str(tmp_path / "empty-home"))
        col.start()
        col.feed("usage", {"model": "deepseek-v4", "input": 100, "output": 20})
        got = col.finish()
        assert len(got) == 1
        assert got[0]["input"] == 100 and got[0]["output"] == 20

    def test_ledger_used_when_no_direct_report(self, tmp_path, monkeypatch):
        """无直报（账本型引擎）→ 仍以账本为准。"""
        from src.domains.runtime.engine import usage_collect as uc

        db_path = str(tmp_path / "state.db")
        _tmp_sqlite([
            "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
            " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
            " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
            ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','', 40, 8, 0, 0, 0)"),
        ], db_path)
        monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))
        got = uc.UsageCollector("hermes", cwd="/whatever").finish()
        assert len(got) == 1 and got[0]["input"] == 40 and got[0]["output"] == 8


class TestSandboxLedgerExport:
    def test_hwcloud_export_spec_uses_sandbox_home(self):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("hwcloud", cwd="/home/user/repo", sandbox_home="/home/user")
        spec = col.ledger_export_specs()[0]
        assert spec["local_name"] == col.EXPORT_HWCLOUD_LOG
        assert spec["remote_path"].startswith("/home/user/.cache/hwcloud-acp-homes/")
        assert spec["remote_path"].endswith("/logs/hwcloud.log")

    def test_aishell_export_spec_uses_sandbox_home(self):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("aishell-dsh", cwd="/home/user/repo", session_id="s-1",
                            sandbox_home="/home/user")
        spec = col.ledger_export_specs()[0]
        assert spec["local_name"] == col.EXPORT_AISHELL_SESSION
        assert spec["remote_path"] == (
            "/home/user/.aishell/sessions/--home-user-repo--/s-1/session.v4.jsonl.zstd")

    def test_hermes_has_no_db_export_spec(self):
        """hermes 走 ACP 直报，不导 state.db（WAL 多文件导出易残缺）。"""
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("hermes", cwd="/home/user/repo", session_id="s-1",
                            sandbox_home="/home/user")
        assert col.ledger_export_specs() == []

    def test_exported_hwcloud_log_parsed(self, tmp_path):
        from src.domains.runtime.engine.usage_collect import UsageCollector

        col = UsageCollector("hwcloud", cwd="/home/user/repo", sandbox_home="/home/user")
        lines = [
            json.dumps({"msg": "agent end", "model": "deepseek-v4",
                        "prompt_tokens": 700, "completion_tokens": 40}),
            json.dumps({"msg": "agent end", "model": "deepseek-v4",
                        "prompt_tokens": 300, "completion_tokens": 20}),
            json.dumps({"msg": "tool start"}),
        ]
        blob = ("\n".join(lines) + "\n").encode("utf-8")
        assert col.accept_exported(col.EXPORT_HWCLOUD_LOG, blob) is True
        got = col.finish()
        assert len(got) == 1, "同模型多次 run 聚合为一条"
        assert got[0]["input"] == 1000 and got[0]["output"] == 60
        assert got[0]["model"] == "deepseek-v4"

    def test_exported_aishell_session_file_is_used(self, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc

        col = uc.UsageCollector("aishell-dsh", cwd="/home/user/repo", session_id="s-1",
                               sandbox_home="/home/user")
        assert col.accept_exported(col.EXPORT_AISHELL_SESSION, b"zstd-bytes") is True
        seen = {}

        def _fake_parse(cwd, sid, sessions_root="", session_file=""):
            seen["cwd"], seen["sid"], seen["session_file"] = cwd, sid, session_file
            return [{"input": 5, "output": 1, "model": "m", "turn": 1}]

        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake_parse)
        got = col.finish()
        assert seen["session_file"] == col._exported[col.EXPORT_AISHELL_SESSION]
        assert seen["cwd"] == "/home/user/repo" and seen["sid"] == "s-1"
        assert got and got[0]["input"] == 5

    def test_parse_aishell_session_file_param_reads_that_file(self, tmp_path):
        """`session_file` 直指导出镜像（不经 sessions_root 推导）。"""
        from src.domains.runtime.engine import usage_collect as uc

        path = tmp_path / "session.v4.jsonl.zstd"
        path.write_bytes(b"not-a-real-zstd")
        # 解码失败必须 fail-open（返回 []），不能抛给任务主链路
        assert uc.parse_aishell_session_usage("/repo", "s-1", session_file=str(path)) == []


class TestCloudIsolation:
    def test_cloud_never_reads_host_shared_ledger(self, tmp_path, monkeypatch):
        """云沙箱 home 未知时不读主机 `~/.hermes/state.db`（那是别的运行的账本）。"""
        from src.domains.runtime.engine import usage_collect as uc

        host_home = tmp_path / "host-hermes"
        host_home.mkdir()
        _tmp_sqlite([
            "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
            " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
            " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
            ("INSERT INTO session_model_usage VALUES ('s9','other-model','', 999, 99, 0, 0, 0)"),
        ], str(host_home / "state.db"))
        monkeypatch.setenv("HERMES_HOME", str(host_home))

        col = uc.UsageCollector("hermes", cwd="/home/user/repo", cloud=True)
        col.start()
        col.feed("usage", {"model": "m", "input": 42, "output": 1})
        got = col.finish()
        assert len(got) == 1
        assert got[0]["input"] == 42 and got[0]["model"] == "m", "主机账本 999 不得混入"


class TestHostSharedHwcloudLog:
    """主机级 `~/.hwcloud/logs/hwcloud.log` 是所有任务共享的日志（Issue #6456）。

    没有 start() 基线就没有可信起点——整文件回读会把历史行计入本次任务；老版本
    行没有 cwd 键，无法归属到任何任务——两种都不读不算，绝不冒充本次用量。
    """

    def _host_log(self, tmp_path):
        d = tmp_path / ".hwcloud" / "logs"
        d.mkdir(parents=True)
        return str(d / "hwcloud.log")

    @staticmethod
    def _line(cwd, sid, model="glm-5.3", inp=10, out=2):
        o = {"msg": "agent end", "prompt_tokens": inp, "completion_tokens": out}
        if cwd is not None:
            o["cwd"] = cwd
        if sid is not None:
            o["session_id"] = sid
        if model:
            o["model"] = model
        return json.dumps(o) + "\n"

    def test_host_log_not_read_without_start_baseline(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc
        path = self._host_log(tmp_path)
        with open(path, "w", encoding="utf-8") as f:
            # 老版本 CLI 的历史行：没有 cwd/session 键，行级过滤无法排除
            f.write(self._line(None, None, model="", inp=111))
        monkeypatch.setattr(uc, "_home_dir", lambda home="": str(tmp_path))

        col = uc.UsageCollector("hwcloud", cwd="/tmp/this-task", session_id="this-sid")
        assert col.finish() == [], "无 start() 基线时主机共享日志不得整文件回读串账"

    def test_host_log_reads_only_attributed_lines_beyond_baseline(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import usage_collect as uc
        path = self._host_log(tmp_path)
        with open(path, "w", encoding="utf-8") as f:
            f.write(self._line("/tmp/this-task", "this-sid", inp=111))  # start 之前的历史行
        monkeypatch.setattr(uc, "_home_dir", lambda home="": str(tmp_path))

        col = uc.UsageCollector("hwcloud", cwd="/tmp/this-task", session_id="this-sid")
        col.start()
        with open(path, "a", encoding="utf-8") as f:
            f.write(self._line("/tmp/this-task", "this-sid", inp=7))  # 本次新增、可归属
            f.write(self._line(None, "this-sid", inp=5))              # 新增但无 cwd——无法归属
        got = col.finish()
        assert [(r["model"], r["input"]) for r in got] == [("glm-5.3", 7)], got


class TestReplayIdempotency:
    def test_same_record_yields_same_dedup_key(self):
        """服务端稳定键：同 (task_id, source, model, turn) 重放 → 同一个 dedup_key。"""
        from src.domains.insight.observability.llm_usage import (
            dedup_key_for, normalize_model, stable_seq,
        )

        tid = "t_4461"
        seq_a = stable_seq("hermes", normalize_model("DeepSeek/V4"), 1)
        seq_b = stable_seq("hermes", normalize_model("DeepSeek/V4"), 1)
        assert seq_a == seq_b
        assert dedup_key_for("task", tid, tid, seq_a) == f"{tid}:{seq_a}"

    def test_turn_or_source_change_changes_key(self):
        from src.domains.insight.observability.llm_usage import stable_seq

        base = stable_seq("hermes", "m", 1)
        assert stable_seq("hermes", "m", 2) != base
        assert stable_seq("hermes:title_generation", "m", 1) != base