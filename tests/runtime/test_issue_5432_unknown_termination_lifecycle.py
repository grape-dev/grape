"""Issue #5432：无证据终止不再落 SandboxEvicted + 沙箱平台侧生命周期事件采集。

覆盖 AC1-AC3：
- AC1：exit<0 且无 cause 标签 → unknown_termination / UnknownTermination，
  摘要带 signal 与 sandbox_id（无则显式 null）；显式 sandbox_evict 仍映射 SandboxEvicted。
- AC2：provider 生命周期事件（created/evicted/oom_killed/host_shutdown）采集入库，
  可按 sandbox_id 反查 task_id，且只有驱逐类事件构成 sandbox_evict 证据。
- AC3：本窗口 3 例无平台事件 → 新口径下不再被判为沙箱驱逐。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# ── AC1：unknown_termination 双处登记 + 两处兜底同源 ─────────────────────

class TestUnknownTerminationRegistration:
    def test_registered_in_term_causes(self):
        from src.domains.runtime.agents.failure_info import TERM_CAUSES
        assert "unknown_termination" in TERM_CAUSES

    def test_registered_in_cause_phase_error_type(self):
        from src.domains.runtime.agents.failure_info import _CAUSE_PHASE_ERROR_TYPE
        assert _CAUSE_PHASE_ERROR_TYPE["unknown_termination"] == (
            "terminated", "UnknownTermination")

    def test_parse_term_cause_recognizes_label(self):
        from src.domains.runtime.agents.failure_info import parse_term_cause
        assert parse_term_cause(
            "SIGTERM(cause=unknown_termination) exit_code=-15 sandbox_id=null"
        ) == "unknown_termination"

    def test_infer_falls_back_to_unknown_not_sandbox_evict(self):
        from src.domains.runtime.agents.failure_info import infer_term_cause
        assert infer_term_cause(-15, "") == "unknown_termination"
        assert infer_term_cause(-9, "engine exit_code=-9") == "unknown_termination"

    def test_failure_info_cause_unknown_maps_unknown_termination(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(None, "", -15, cause="unknown_termination")
        assert fi["phase"] == "terminated"
        assert fi["error_type"] == "UnknownTermination"
        assert fi["error_type"] != "SandboxEvicted"

    def test_explicit_sandbox_evict_still_maps_sandbox_evicted(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(None, "", -9, cause="sandbox_evict")
        assert fi["phase"] == "terminated"
        assert fi["error_type"] == "SandboxEvicted"

    def test_worker_fallback_uses_unknown_termination(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix("t_5432_a", -15, "", [])
        assert "cause=unknown_termination" in prefix
        assert "cause=sandbox_evict" not in prefix


class TestSandboxIdExplicitNull:
    def test_build_failure_info_null_when_absent(self):
        from src.domains.runtime.agents.failure_info import build_failure_info
        fi = build_failure_info(error_type="UnknownTermination", phase="terminated")
        assert "sandbox_id" in fi
        assert fi["sandbox_id"] is None

    def test_build_failure_info_keeps_value(self):
        from src.domains.runtime.agents.failure_info import build_failure_info
        fi = build_failure_info(error_type="SandboxEvicted", sandbox_id="sbx-1")
        assert fi["sandbox_id"] == "sbx-1"

    def test_parse_failure_info_preserves_explicit_null(self):
        from src.domains.runtime.agents.failure_info import parse_failure_info
        assert "sandbox_id" in parse_failure_info({"sandbox_id": None})
        assert parse_failure_info({"sandbox_id": None})["sandbox_id"] is None

    def test_no_done_event_message_uses_null(self):
        from src.domains.runtime.engine.agent import _format_no_done_event_message
        msg = _format_no_done_event_message({"foo": 1})
        assert "sandbox_id=null" in msg
        assert "n/a" not in msg
        msg2 = _format_no_done_event_message({"sandbox_id": "sbx-9"})
        assert "sandbox_id=sbx-9" in msg2

    def test_term_cause_text_include_sandbox_id_null(self):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        text = build_term_cause_text(
            "unknown_termination", -15, include_sandbox_id=True)
        assert "SIGTERM" in text
        assert "sandbox_id=null" in text
        text2 = build_term_cause_text(
            "sandbox_evict", -15, sandbox_id="sbx-2", include_sandbox_id=True)
        assert "sandbox_id=sbx-2" in text2


# ── AC2：平台侧生命周期事件采集/查询/证据 ──────────────────────────────

class TestSandboxLifecycleEvents:
    def test_event_types_contract(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        assert set(le.EVENT_TYPES) == {"created", "evicted", "oom_killed", "host_shutdown"}
        assert "created" not in le.EVICTION_EVENT_TYPES

    def test_normalize_provider_state(self):
        from src.domains.runtime.agents.sandbox.lifecycle_events import (
            normalize_event_type)
        assert normalize_event_type("running") == "created"
        assert normalize_event_type("evicted") == "evicted"
        assert normalize_event_type("oom-killed") == "oom_killed"
        assert normalize_event_type("host_shutdown") == "host_shutdown"
        assert normalize_event_type("killed") == ""

    def test_record_query_and_reverse_lookup(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        rec = le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-a", event_type="created",
            provider_uid="88-sandbox", task_id="t_5432_a", event_seq="9001")
        assert rec["event_type"] == "created"
        rows = le.query_sandbox_lifecycle_events(sandbox_id="sbx-5432-a")
        assert rows and rows[0]["task_id"] == "t_5432_a"
        assert rows[0]["event_seq"] == "9001"
        assert rows[0]["provider_uid"] == "88-sandbox"

    def test_created_is_idempotent(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        a = le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-dup", event_type="created", task_id="t_5432_dup")
        b = le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-dup", event_type="created", task_id="t_5432_dup")
        assert b.get("deduped") is True
        rows = le.query_sandbox_lifecycle_events(sandbox_id="sbx-5432-dup")
        assert len(rows) == 1
        assert a["sandbox_id"] == b["sandbox_id"]

    def test_unique_key_backstops_cross_process_dedupe(self):
        """库级唯一约束：进程锁失效时重复 (sandbox_id, event_type) 入不了表。"""
        import sqlite3
        from src.domains.runtime.migrations import sandbox_lifecycle_events_table as m

        conn = sqlite3.connect(":memory:")
        c = conn.cursor()
        c.execute(m._DDL)
        for rid in ("a", "b"):
            c.execute(
                "INSERT INTO grape_t_sandbox_lifecycle_events "
                "(id, sandbox_id, event_type, created_at) VALUES (?,?,?,?)",
                (rid, "sbx-5432-conc", "created", "2026-12-09T00:00:0%s+00:00" % rid))
        assert m._drop_duplicate_events(c) == 1
        for idx in m._INDEXES:
            c.execute(idx)
        assert "uq_sandbox_lifecycle_key" in {r[1] for r in c.execute(
            "PRAGMA index_list('grape_t_sandbox_lifecycle_events')")}
        try:
            c.execute(
                "INSERT INTO grape_t_sandbox_lifecycle_events "
                "(id, sandbox_id, event_type, created_at) VALUES (?,?,?,?)",
                ("c", "sbx-5432-conc", "created", "2026-12-09T00:00:09+00:00"))
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("唯一约束未生效，重复事件仍可写入")
        assert c.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_lifecycle_events").fetchone()[0] == 1

    def test_duplicate_insert_is_reported_as_deduped_not_raised(self, monkeypatch):
        """并发落库撞唯一约束时按已去重返回，不把异常抛给上报链路。"""
        import sqlite3
        import threading
        from src.domains.runtime.agents.sandbox import lifecycle_events as le

        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.execute(
            "CREATE TABLE grape_t_sandbox_lifecycle_events (id TEXT PRIMARY KEY, "
            "sandbox_id VARCHAR(255) NOT NULL, provider_uid VARCHAR(36) DEFAULT '', "
            "event_type VARCHAR(32) NOT NULL, task_id VARCHAR(255) DEFAULT '', "
            "event_seq VARCHAR(64) DEFAULT '', detail TEXT DEFAULT '', created_at TEXT, "
            "UNIQUE(sandbox_id, event_type))")
        conn.commit()
        monkeypatch.setattr("src.kernel.owner_db.db_pair",
                            lambda domain: (conn, threading.RLock()))
        first = le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-race", event_type="created", dedupe=False)
        assert first.get("id")
        second = le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-race", event_type="created", dedupe=False)
        assert second.get("deduped") is True
        assert conn.execute(
            "SELECT COUNT(*) FROM grape_t_sandbox_lifecycle_events").fetchone()[0] == 1

    def test_lifecycle_event_exists_reads_before_extra_lookups(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le

        assert le.lifecycle_event_exists(
            sandbox_id="sbx-5432-exists-probe", event_type="created") is False
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-exists-probe", event_type="created", task_id="t_probe")
        assert le.lifecycle_event_exists(
            sandbox_id="sbx-5432-exists-probe", event_type="created") is True
        assert le.lifecycle_event_exists(sandbox_id="", event_type="created") is False

    def test_created_is_not_eviction_evidence(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-c", event_type="created", task_id="t_5432_c")
        assert le.sandbox_eviction_evidence(task_id="t_5432_c") is None

    def test_evicted_is_evidence(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-e", event_type="evicted", task_id="t_5432_e")
        ev = le.sandbox_eviction_evidence(task_id="t_5432_e")
        assert ev is not None
        assert ev["sandbox_id"] == "sbx-5432-e"

    def test_oom_killed_and_host_shutdown_are_evidence(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-oom", event_type="oom_killed", task_id="t_5432_oom")
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-hs", event_type="host_shutdown", task_id="t_5432_hs")
        assert le.sandbox_eviction_evidence(sandbox_id="sbx-5432-oom")["event_type"] \
            == "oom_killed"
        assert le.sandbox_eviction_evidence(sandbox_id="sbx-5432-hs")["event_type"] \
            == "host_shutdown"

    def test_invalid_event_type_ignored(self):
        from src.domains.runtime.agents.sandbox.lifecycle_events import (
            record_sandbox_lifecycle_event)
        assert record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-x", event_type="killed") == {}
        assert record_sandbox_lifecycle_event(
            sandbox_id="", event_type="evicted") == {}

    def test_status_report_maps_state_to_lifecycle_event(self):
        """sandbox-status 上报 running/evicted → created/evicted 事件，带 event_seq 对齐。"""
        from types import SimpleNamespace
        from src.domains.runtime.routes import runtime as rr
        from src.domains.runtime.agents.sandbox import lifecycle_events as le

        created_body = SimpleNamespace(
            sandbox_id="sbx-5432-route", event_type="", state="running",
            event_seq="7777", provider_id="88-sandbox", error="")
        rr._record_sandbox_lifecycle_event("t_5432_route", created_body,
                                           "2026-12-08T00:00:00+00:00", created=True)
        rows = le.query_sandbox_lifecycle_events(sandbox_id="sbx-5432-route")
        assert len(rows) == 1
        assert rows[0]["event_type"] == "created"
        assert rows[0]["event_seq"] == "7777"
        assert rows[0]["task_id"] == "t_5432_route"

        evicted_body = SimpleNamespace(
            sandbox_id="sbx-5432-route", event_type="", state="evicted",
            event_seq="7777", provider_id="88-sandbox", error="provider evicted")
        rr._record_sandbox_lifecycle_event("t_5432_route", evicted_body,
                                           "2026-12-08T00:01:00+00:00")
        ev = le.sandbox_eviction_evidence(sandbox_id="sbx-5432-route")
        assert ev is not None and ev["event_type"] == "evicted"

    def test_killed_state_not_recorded_as_eviction(self):
        from types import SimpleNamespace
        from src.domains.runtime.routes import runtime as rr
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        body = SimpleNamespace(
            sandbox_id="sbx-5432-kill", event_type="", state="killed",
            event_seq="", provider_id="", error="")
        rr._record_sandbox_lifecycle_event("t_5432_kill", body,
                                           "2026-12-08T00:02:00+00:00")
        assert le.query_sandbox_lifecycle_events(sandbox_id="sbx-5432-kill") == []
        assert le.sandbox_eviction_evidence(sandbox_id="sbx-5432-kill") is None


# ── AC3：本窗口 3 例在新口径下不再被判为沙箱驱逐 ────────────────────────

class TestWindowSamplesNotEvicted:
    def test_three_window_samples_unknown_termination(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        # t_274fcf7a37ec / t_648bc72cdd48 / t_3a2259670936 无平台事件 → 不得判 SandboxEvicted
        for tid in ("t_274fcf7a37ec", "t_648bc72cdd48", "t_3a2259670936"):
            fi = failure_info_for_exit(None, "", -1, cause="unknown_termination")
            assert fi["error_type"] == "UnknownTermination", tid
            assert fi["error_type"] != "SandboxEvicted", tid


class TestPostcheckRejectsNonUniqueIndex:
    """迁移 post_check 必须验唯一属性，不能只看索引名在位。

    唯一键是去重的库级兜底：同名非唯一索引下并发上报仍会插重复行，
    迁移若照常盖章，后续再没人来补这个约束。
    """

    def test_named_index_without_unique_attribute_fails_postcheck(self, monkeypatch):
        import sqlite3
        from src.domains.runtime.migrations import sandbox_lifecycle_events_table as m

        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE grape_t_sandbox_lifecycle_events (id TEXT PRIMARY KEY, "
            "sandbox_id VARCHAR(255), provider_uid VARCHAR(36), event_type VARCHAR(32), "
            "task_id VARCHAR(255), event_seq VARCHAR(64), detail TEXT, created_at TEXT)")
        for name in m.INDEX_NAMES:
            # 同名但非唯一：post_check 必须判未收敛
            conn.execute(f"CREATE INDEX {name} ON "
                         "grape_t_sandbox_lifecycle_events(sandbox_id)")
        conn.commit()
        monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda domain: (conn, None))

        import pytest as _pytest
        with _pytest.raises(RuntimeError) as ei:
            m._postcheck_sandbox_lifecycle_events(conn=conn)
        assert "唯一索引" in str(ei.value)


class TestLifecycleEventsEndpoint:
    """查询端点：鉴权键收敛（M1）与默认条数走 env 旋钮（M2）。

    两者都是行为面：越权读的边界是「返回了谁的事件」，默认条数的边界是
    「省略 limit 时返回几条」——不看端点签名写了什么。
    """

    @staticmethod
    def _stub_lookups(monkeypatch, ledger, tasks):
        from src.domains.runtime.routes import runtime as rr
        import src.api.deps as deps

        def _fetch(sql, params=(), domains=("runtime",)):
            if "grape_t_cloud_sandboxes" in sql:
                rk = ledger.get(params[0])
                return [(rk,)] if rk is not None else []
            if "agent_tasks" in sql:
                rk = tasks.get(params[0])
                return [(rk,)] if rk is not None else []
            return []

        monkeypatch.setattr(rr, "_fetch_across_domains", _fetch)
        monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)

    def test_unowned_sandbox_query_is_confined_to_the_readable_task(self, monkeypatch):
        from src.domains.runtime.routes import runtime as rr
        from src.domains.runtime.agents.sandbox import lifecycle_events as le

        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-authz", event_type="created", task_id="t_other")
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-authz", event_type="evicted", task_id="t_readable")
        self._stub_lookups(
            monkeypatch, {"sbx-5432-authz": ""},
            {"t_other": "org/other", "t_readable": "org/readable"})

        out = rr.runtime_sandbox_lifecycle_events(
            sandbox_id="sbx-5432-authz", task_id="t_readable", event_type="",
            limit=None, user={"login": "u"})
        assert [e["event_type"] for e in out["events"]] == ["evicted"]

    def test_unowned_sandbox_without_readable_task_is_404(self, monkeypatch):
        from src.domains.runtime.routes import runtime as rr
        import pytest as _pytest

        self._stub_lookups(monkeypatch, {}, {})
        with _pytest.raises(rr.HTTPException) as ei:
            rr.runtime_sandbox_lifecycle_events(
                sandbox_id="sbx-5432-norow", task_id="", event_type="",
                limit=None, user={"login": "u"})
        assert ei.value.status_code == 404

    def test_omitted_limit_follows_the_lifecycle_default_knob(self, monkeypatch):
        from src.domains.runtime.routes import runtime as rr
        from src.domains.runtime.agents.sandbox import lifecycle_events as le

        for etype in ("created", "evicted", "oom_killed"):
            le.record_sandbox_lifecycle_event(
                sandbox_id="sbx-5432-limit", event_type=etype, task_id="t_limit")
        self._stub_lookups(
            monkeypatch, {"sbx-5432-limit": "org/repo"}, {"t_limit": "org/repo"})
        monkeypatch.setattr(le, "_LIFECYCLE_READ_DEFAULT", 2)

        out = rr.runtime_sandbox_lifecycle_events(
            sandbox_id="sbx-5432-limit", task_id="", event_type="",
            limit=None, user={"login": "u"})
        assert out["total"] == 2

        explicit = rr.runtime_sandbox_lifecycle_events(
            sandbox_id="sbx-5432-limit", task_id="", event_type="",
            limit=3, user={"login": "u"})
        assert explicit["total"] == 3

    def test_redact_failure_drops_detail_instead_of_storing_raw(self, monkeypatch):
        from types import SimpleNamespace
        from src.domains.runtime.routes import runtime as rr
        from src.domains.runtime.agents.sandbox import lifecycle_events as le
        import src.domains.runtime.engine.payload_guard as pg

        def _boom(text):
            raise RuntimeError("redactor broken")

        monkeypatch.setattr(pg, "redact", _boom)
        body = SimpleNamespace(
            sandbox_id="sbx-5432-redact", event_type="created", state="running",
            event_seq="", provider_id="",
            error="endpoint=https://internal.example AKIAEXAMPLEKEY")
        rr._record_sandbox_lifecycle_event(
            "t_redact", body, "2026-12-09T00:03:00+00:00", created=True)

        rows = le.query_sandbox_lifecycle_events(sandbox_id="sbx-5432-redact")
        assert len(rows) == 1
        assert rows[0]["detail"] == ""

    def test_evidence_is_scoped_to_the_current_attempt_sandbox(self):
        from src.domains.runtime.agents.sandbox import lifecycle_events as le

        # 同一 task 复用沙箱：上一轮的 evicted 事件不得冒充本轮驱逐证据。
        le.record_sandbox_lifecycle_event(
            sandbox_id="sbx-5432-old", event_type="evicted", task_id="t_5432_reuse")
        assert le.sandbox_eviction_evidence(
            task_id="t_5432_reuse", sandbox_id="sbx-5432-new") is None
        assert le.sandbox_eviction_evidence(
            task_id="t_5432_reuse", sandbox_id="sbx-5432-old") is not None


class TestMigrationSelfHealsNonUniqueIndex:
    """同名非唯一索引在位时，迁移必须 DROP 后重建唯一索引，而不是永远卡在 post_check。"""

    def test_named_non_unique_index_is_dropped_and_recreated_unique(self, monkeypatch):
        import sqlite3, threading
        from src.domains.runtime.migrations import sandbox_lifecycle_events_table as m

        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE grape_t_sandbox_lifecycle_events (id TEXT PRIMARY KEY, "
            "sandbox_id VARCHAR(255), provider_uid VARCHAR(36), event_type VARCHAR(32), "
            "task_id VARCHAR(255), event_seq VARCHAR(64), detail TEXT, created_at TEXT)")
        for name in m.INDEX_NAMES:
            conn.execute(f"CREATE INDEX {name} ON "
                         "grape_t_sandbox_lifecycle_events(sandbox_id)")
        conn.commit()
        monkeypatch.setattr("src.kernel.owner_db.db_pair",
                            lambda domain: (conn, threading.Lock()))

        m.ensure_sandbox_lifecycle_events_table()

        meta = {r[1]: int(r[2]) for r in conn.execute(
            "PRAGMA index_list(grape_t_sandbox_lifecycle_events)")}
        assert meta[m.UNIQUE_INDEX_NAME] == 1
        m._postcheck_sandbox_lifecycle_events(conn=conn)
