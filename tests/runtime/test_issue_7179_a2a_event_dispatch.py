"""Issue #7179：a2a_event 派发幂等闸与报告单槽合并回归。

覆盖：
- 幂等键：(repo, pr, head_sha) 优先，无 head 回落事件 seq；
- 派发前判重并登记：命中在途/已终态返回已有 seq；可重试终态与窗口过期允许抢占；
- 同一事件首个派发放行、重入判重（不再双副本执行）；
- 事件创建期同时登记（append_guarded_a2a_event），并发同键只落一行；
- 报告发布侧 marker 单槽合并：并发只保留一条评论。
"""
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.api.a2a_dispatch_guard", "src.domains.mgmt.user.db", "src.api.session_store",
    "src.domains.runtime.issues_center", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

RK = "gitcode:test/i7179"


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    # 2026-12-22 轮1219-1 squash 合并修复：dev #7715 把 event_store 读路径改成
    # runtime_read()（线程只读连接，绕开模块 db 全局），mock 的内存库对它不可见，
    # find_event_by_seq 等读函数会落到真实文件库 → 读不到 mock 数据。把线程读
    # 连接也指到 mock 库，保证「写 mock、读 mock」一致。
    import src.domains.runtime.db_read as _dbread
    monkeypatch.setattr(_dbread, "_thread_reader_conn", lambda: _conn, raising=False)
    monkeypatch.setattr("src.domains.mgmt.public.get_org_id_by_repo_key",
                        lambda repo_key: "", raising=False)
    yield
    _conn.close()


def _db():
    import src.kernel.session_manager as _sm
    return _sm.db


def _clean():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i7179%'",
            "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i7179%'",
            "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i7179%'",
            "DELETE FROM grape_t_a2a_event_dispatch WHERE repo_key LIKE 'gitcode:test/i7179%'",
            "DELETE FROM grape_t_report_slot WHERE repo_key LIKE 'gitcode:test/i7179%'",
        ):
            try:
                c.execute(sql)
            except Exception:
                pass
        _sm.db.commit()


def _seed_event(seq, status="running", repo_key=RK, event_type="a2a_event"):
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        _sm.db.cursor().execute(
            "INSERT INTO events (seq, repo_key, event_type, status) "
            "VALUES (?, ?, ?, ?)", (seq, repo_key, event_type, status))
        _sm.db.commit()


def _age_ledger(key, created_at):
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        _sm.db.cursor().execute(
            "UPDATE grape_t_a2a_event_dispatch SET created_at=? "
            "WHERE repo_key=? AND dispatch_key=?", (created_at, RK, key))
        _sm.db.commit()


def _age_slot(key, updated_at):
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        _sm.db.cursor().execute(
            "UPDATE grape_t_report_slot SET updated_at=? "
            "WHERE repo_key=? AND slot_key=?", (updated_at, RK, key))
        _sm.db.commit()


class TestDispatchKey:
    def test_pr_head_key_is_stable(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            compute_a2a_event_dispatch_key,
        )
        a = compute_a2a_event_dispatch_key(RK, 210, "abcdef123456", "qa")
        b = compute_a2a_event_dispatch_key(RK, "#210", "ABCDEF123456", "QA")
        assert a and a == b and a.startswith("a2aev:")

    def test_head_change_is_new_key(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            compute_a2a_event_dispatch_key,
        )
        a = compute_a2a_event_dispatch_key(RK, 210, "abcdef123456", "qa")
        b = compute_a2a_event_dispatch_key(RK, 210, "ffffffffffff", "qa")
        assert a != b

    def test_agent_and_round_partition_key(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            compute_a2a_event_dispatch_key,
        )
        qa = compute_a2a_event_dispatch_key(RK, 210, "abcdef123456", "qa")
        coding = compute_a2a_event_dispatch_key(RK, 210, "abcdef123456", "coding")
        r6 = compute_a2a_event_dispatch_key(RK, 210, "abcdef123456", "qa", round_number=6)
        assert qa != coding and qa != r6

    def test_no_head_falls_back_to_event_seq(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            compute_a2a_event_dispatch_key,
        )
        a = compute_a2a_event_dispatch_key(RK, "", "", "qa", event_seq=12)
        b = compute_a2a_event_dispatch_key(RK, "", "", "qa", event_seq=12)
        c = compute_a2a_event_dispatch_key(RK, "", "", "qa", event_seq=13)
        assert a and a == b and a.startswith("a2aseq:") and a != c


class TestDispatchClaim:
    def test_duplicate_returns_existing_seq(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:dup"
        assert claim_a2a_event_dispatch(
            RK, key, pr_number=210, head_sha="abcdef123456", agent="qa",
            event_seq=101)[0] == "claimed"
        _seed_event(101, "running")
        kind, info = claim_a2a_event_dispatch(
            RK, key, pr_number=210, head_sha="abcdef123456", agent="qa",
            event_seq=102)
        assert kind == "duplicate"
        assert info["seq"] == 101

    def test_same_event_first_dispatch_allowed_then_duplicate(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            bind_a2a_event_dispatch,
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:self"
        assert claim_a2a_event_dispatch(RK, key, event_seq=0)[0] == "claimed"
        bind_a2a_event_dispatch(RK, key, 201, status="registered")
        _seed_event(201, "running")
        assert claim_a2a_event_dispatch(RK, key, event_seq=201)[0] == "claimed"
        kind, info = claim_a2a_event_dispatch(RK, key, event_seq=201)
        assert kind == "duplicate" and info["seq"] == 201

    def test_retryable_terminal_allows_reclaim(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:retry"
        assert claim_a2a_event_dispatch(RK, key, event_seq=301)[0] == "claimed"
        _seed_event(301, "failed")
        kind, info = claim_a2a_event_dispatch(RK, key, event_seq=302)
        assert kind == "claimed", info

    def test_creation_reclaims_retryable_bound_event(self):
        """S3：创建期同键重投，绑定事件已 failed → 接管，不静默判重。"""
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:creation-retry"
        assert claim_a2a_event_dispatch(RK, key, event_seq=701)[0] == "claimed"
        _seed_event(701, "failed")
        kind, info = claim_a2a_event_dispatch(
            RK, key, pr_number=210, head_sha="abcdef123456", agent="qa")
        assert kind == "claimed", info

    def test_creation_keeps_duplicate_for_running_bound_event(self):
        """S6：创建期命中在途绑定事件 → 返回已有 seq，不重复派发。"""
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:creation-running"
        assert claim_a2a_event_dispatch(RK, key, event_seq=702)[0] == "claimed"
        _seed_event(702, "running")
        kind, info = claim_a2a_event_dispatch(
            RK, key, pr_number=210, head_sha="abcdef123456", agent="qa")
        assert kind == "duplicate" and info["seq"] == 702, info

    def test_creation_takes_over_after_grace_on_empty_placeholder(self, monkeypatch):
        """S3：崩溃留下的未绑定占位，宽限结束仍空 → 创建期接管，不判重丢事件。"""
        import src.domains.runtime.a2a_event_dispatch_dedupe as _mod
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:creation-grace"
        assert claim_a2a_event_dispatch(RK, key, event_seq=0)[0] == "claimed"
        monkeypatch.setattr(_mod, "_CREATION_BIND_GRACE_SECONDS", 0.0)
        kind, info = claim_a2a_event_dispatch(RK, key, event_seq=0)
        assert kind == "claimed", info

    def test_read_by_key(self):
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            bind_a2a_event_dispatch,
            claim_a2a_event_dispatch,
            find_a2a_event_dispatch,
        )
        _clean()
        key = "a2aseq:read"
        claim_a2a_event_dispatch(RK, key, event_seq=401)
        bind_a2a_event_dispatch(RK, key, 401, status="dispatched")
        row = find_a2a_event_dispatch(RK, key)
        assert row["event_seq"] == 401 and row["status"] == "dispatched"

    def test_unbound_placeholder_taken_by_dispatch(self):
        """S3：创建期占位尚未绑定（event_seq=0）时派发层接管，不判重复。"""
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
            find_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:unbound"
        assert claim_a2a_event_dispatch(RK, key, event_seq=0)[0] == "claimed"
        _seed_event(502, "running")
        kind, info = claim_a2a_event_dispatch(RK, key, event_seq=502)
        assert kind == "claimed", info
        assert find_a2a_event_dispatch(RK, key)["event_seq"] == 502

    def test_running_event_not_stolen_after_window(self):
        """S4：窗口过期但绑定事件在途 → 仍判重复，不抢占长跑派发。"""
        import time

        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            claim_a2a_event_dispatch,
        )
        _clean()
        key = "a2aev:inflight"
        assert claim_a2a_event_dispatch(RK, key, event_seq=503)[0] == "claimed"
        _seed_event(503, "running")
        _age_ledger(key, time.time() - 5000)
        kind, info = claim_a2a_event_dispatch(RK, key, event_seq=504,
                                              window_seconds=600)
        assert kind == "duplicate" and info["seq"] == 503


class TestCreationRegistration:
    def test_append_guarded_registers_business_key(self, monkeypatch):
        """创建期同一业务键只落一行；第二路返回已有 seq（不新建可执行事件）。"""
        import src.domains.runtime.event_store as _es
        from src.api.a2a_dispatch_guard import append_guarded_a2a_event
        _clean()
        monkeypatch.setattr(_es, "append_event", lambda **kw: 501, raising=False)
        key = "a2aev:append"
        # 不同 issue 锚点避开既有时间窗/阶段守卫，只触发业务键闸。
        k1, s1 = append_guarded_a2a_event(
            RK, "1", "qa", "scene-a", title="t", summary="s",
            payload={"pr_number": "210"}, dispatch_key=key)
        assert k1 == "ok" and int(s1 or 0) == 501
        k2, info = append_guarded_a2a_event(
            RK, "2", "qa", "scene-b", title="t", summary="s",
            payload={"pr_number": "210"}, dispatch_key=key)
        assert k2 == "duplicate_dispatch_key", (k2, info)
        assert int((info or {}).get("seq") or 0) == 501


class TestReportSlot:
    def test_marker_extract_ignores_plain_body(self):
        from src.domains.runtime.report_slot_merge import (
            attach_report_marker,
            extract_report_marker,
        )
        assert extract_report_marker("no marker here") == ""
        body = attach_report_marker("report", "a2aev:abc")
        assert extract_report_marker(body) == "a2aev:abc"
        assert attach_report_marker(body, "a2aev:abc") == body

    def test_single_slot_published_reused(self):
        from src.domains.runtime.report_slot_merge import (
            bind_report_slot,
            claim_report_slot,
        )
        _clean()
        key = "a2aev:slot"
        assert claim_report_slot(RK, key)[0] == "claimed"
        bind_report_slot(RK, key, "9001")
        kind, info = claim_report_slot(RK, key)
        assert kind == "published" and info["comment_id"] == "9001"

    def test_stale_pending_slot_reclaimed(self):
        """S1：崩溃残留的 pending 空槽（无 comment_id）可被同槽下次发布接管。"""
        import time

        from src.domains.runtime.report_slot_merge import claim_report_slot
        _clean()
        key = "a2aev:stale"
        assert claim_report_slot(RK, key)[0] == "claimed"
        _age_slot(key, time.time() - 5000)
        kind, info = claim_report_slot(RK, key, wait_seconds=0, stale_seconds=600)
        assert kind == "claimed", info

    def test_concurrent_publish_only_one_claims(self):
        from src.domains.runtime.report_slot_merge import claim_report_slot
        _clean()
        key = "a2aev:concurrent"
        results = []

        def _run():
            results.append(claim_report_slot(RK, key, wait_seconds=0)[0])

        threads = [threading.Thread(target=_run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count("claimed") == 1, results
        assert results.count("in_progress") == 3, results

    def test_gateway_precheck_published_and_claimed(self):
        """网关发布入口按 marker 单槽分支：首次抢占、已发布复用。"""
        from src.api.git_repo_api import _report_slot_precheck
        from src.domains.runtime.report_slot_merge import (
            bind_report_slot,
            report_marker,
        )
        _clean()
        body = "report\n" + report_marker("a2aev:gw")
        first = _report_slot_precheck(RK, "issues", 1, body)
        assert first["kind"] == "claimed", first
        bind_report_slot(RK, "a2aev:gw", "9100")
        second = _report_slot_precheck(RK, "issues", 1, body)
        assert second["kind"] == "published"
        assert second["info"]["comment_id"] == "9100"


class TestReportSlotKeyFromPayload:
    def test_no_head_a2aseq_key_roundtrip(self):
        """S5：无 head 事件把 a2aseq 键写回 payload 后，报告槽位可按键查询。"""
        from src.domains.runtime.event_store import merge_event_payload
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            DISPATCH_KEY_PAYLOAD_FIELD,
            compute_a2a_event_dispatch_key,
        )
        from src.domains.runtime.pipeline.event_pipeline import (
            _report_slot_key_for_event,
        )
        _clean()
        _seed_event(601, "running")
        key = compute_a2a_event_dispatch_key(RK, "", "", "qa", event_seq=601)
        assert key.startswith("a2aseq:")
        assert merge_event_payload(601, {DISPATCH_KEY_PAYLOAD_FIELD: key})
        assert _report_slot_key_for_event(RK, 601) == key