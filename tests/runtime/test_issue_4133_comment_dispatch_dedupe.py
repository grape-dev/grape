"""Issue #4133：issue_comment 派发按 comment id 幂等去重 + 同链旧件丢弃。

覆盖：
- 入口观察行：平台评论时间/作者/止链声明解析；
- 幂等：同 comment id 同 Agent 二次派发判 duplicate，绑定事件失败可接管；
- 陈旧件：更晚同作者评论、更晚止链声明（不同作者）使旧件判 stale；更晚的普通
  第三方追问不误伤；
- 时间戳缺失不判陈旧（放行）；
- 重派闸门：同 seq 放行、跨 seq 拒绝、stale 拒绝；
- pipeline：旧件 stale 短路，不建任务段且 event_skipped 留痕含 comment_id/decision。
"""
import json
import time

import pytest

from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime import comment_dispatch_ledger as lgr
from src.kernel.session_manager import db, db_lock

RK = "gitcode:test/i4133"

_clean_sql = [
    "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM grape_t_comment_dispatch_guard WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM grape_t_comment_dispatch_ledger WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i4133%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i4133%'",
]


def _clean():
    with db_lock:
        c = db.cursor()
        for sql in _clean_sql:
            try:
                c.execute(sql)
            except Exception:  # noqa: BLE001, S112 - 测试库可能尚未建账本表
                continue
        db.commit()


def _seed_issue(num: int = 9, stage: str = "coding", status: str = "processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
            " task_description, status, stage, owner_agent)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (2, "alice", RK, num, f"需求 #{num}", "desc", status, stage, stage))
        db.commit()


def _run(payload: dict):
    raw = json.dumps(payload).encode()
    return ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                           account="test/i4133", repo_key_override="test/i4133")


def _payload(note="Issue 评论", num=9, cid=93001, username="alice", created_at=None):
    oa = {"noteable_type": "Issue", "iid": num, "note": note, "id": cid,
          "noteable_iid": num}
    if created_at is not None:
        oa["created_at"] = created_at
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i4133"},
        "object_attributes": oa,
        "issue": {"iid": num, "number": num},
        "user": {"username": username},
    }


def _ledger_row(comment_id, agent_type="") -> dict:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT decision, event_seq, comment_ts, author, chain_terminal "
            "FROM grape_t_comment_dispatch_ledger WHERE repo_key=? AND comment_id=? "
            "AND agent_type=?", (RK, str(comment_id), agent_type))
        row = c.fetchone()
    if not row:
        return {}
    return {"decision": row[0], "event_seq": row[1], "comment_ts": row[2],
            "author": row[3], "chain_terminal": row[4]}


def _insert_event(seq: int, status: str = "running", agent: str = "coding") -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, issue_id) "
            "VALUES (?,?,?,?,?,?)",
            (seq, RK, "issue_comment", agent, status, "#9"))
        db.commit()
    return seq


def _insert_comment_event(seq: int, payload: dict, *, issue_id: str = "#9",
                          status: str = "failed", agent: str = "coding") -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, status, "
            "payload, source, actor) VALUES (?,?,?,?,?,?,?,?,?)",
            (seq, RK, issue_id, "issue_comment", agent, status,
             json.dumps(payload), "gitcode", "alice"))
        db.commit()
    return seq


def _skipped(reason):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*), IFNULL(MAX(detail),'') FROM event_skipped "
                  "WHERE repo_key=? AND reason=?", (RK, reason))
        return c.fetchone()


def _clear_idem_key(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET idempotency_key='' WHERE seq=?", (seq,))
        db.commit()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    dispatched = []
    monkeypatch.setattr(ep, "_enqueue_pipeline_task",
                        lambda *a, **k: dispatched.append(a) or "t_x")
    _clean()
    _seed_issue()
    yield dispatched
    _clean()


class TestPayloadFacts:
    def test_comment_ts_reads_iso_and_epoch(self):
        assert lgr.comment_created_ts(
            {"object_attributes": {"created_at": "2026-12-18T00:00:00Z"}}) > 0
        assert lgr.comment_created_ts(
            {"object_attributes": {"created_at": 1766016000}}) == 1766016000
        assert lgr.comment_created_ts({"object_attributes": {"created_at": 1766016000000}}) \
            == pytest.approx(1766016000.0)
        assert lgr.comment_created_ts({}) == 0

    def test_source_comment_id_nested(self):
        assert lgr.extract_source_comment_id(
            {"object_attributes": {"parent_id": 123}}) == "123"
        assert lgr.extract_source_comment_id({"source_comment_id": "9"}) == "9"
        assert lgr.extract_source_comment_id({}) == ""

    def test_chain_terminal_requires_marker_and_no_question(self):
        assert lgr.is_chain_terminal_comment("本条为止，链路终点，止链。")
        assert lgr.is_chain_terminal_comment("Chain end. No further reply.")
        assert not lgr.is_chain_terminal_comment("止链，但还需要确认吗？")
        assert not lgr.is_chain_terminal_comment("请再看一下这个问题")
        assert not lgr.is_chain_terminal_comment("")


class TestLedgerClaim:
    def test_observe_then_duplicate(self):
        assert lgr.observe_comment(RK, "#9", "c1", comment_ts=1000.0, author="alice")
        assert lgr.claim_comment_dispatch(RK, "#9", "coding", "c1", 11) == ("claimed", {})
        kind, info = lgr.claim_comment_dispatch(RK, "#9", "coding", "c1", 12)
        assert kind == "duplicate", info
        assert info["event_seq"] == 11

    def test_retryable_event_allows_takeover(self):
        lgr.observe_comment(RK, "#9", "c2", comment_ts=1000.0, author="alice")
        _insert_event(21, status="failed")
        assert lgr.claim_comment_dispatch(RK, "#9", "coding", "c2", 21)[0] == "claimed"
        tmp_seq = _ledger_row("c2", "coding")["event_seq"]
        assert tmp_seq == 21
        assert lgr.claim_comment_dispatch(RK, "#9", "coding", "c2", 22)[0] == "claimed"
        assert _ledger_row("c2", "coding")["event_seq"] == 22

    def test_same_author_newer_comment_makes_old_stale(self):
        lgr.observe_comment(RK, "#9", "old", comment_ts=1000.0, author="alice",
                            source_comment_id="root")
        lgr.observe_comment(RK, "#9", "new", comment_ts=1200.0, author="alice",
                            source_comment_id="root")
        kind, info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old", 31, source_comment_id="root",
            comment_ts=1000.0, author="alice")
        assert kind == "stale", info
        assert info["comment_id"] == "new"
        assert info["event_seq"] == 0
        assert _ledger_row("old", "coding")["decision"] == "stale"

    def test_stale_row_retrigger_keeps_real_newer_comment(self):
        lgr.observe_comment(RK, "#9", "stop", comment_ts=1200.0, author="qa",
                            source_comment_id="old", chain_terminal=True)
        first = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old", 41, comment_ts=1000.0, author="alice")
        assert first[0] == "stale", first
        second = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old", 42, comment_ts=1000.0, author="alice")
        assert second[0] == "stale", second
        assert second[1]["comment_id"] == "stop", second
        assert second[1]["event_seq"] == 0, second

    def test_terminal_comment_by_other_author_makes_old_stale(self):
        lgr.observe_comment(RK, "#9", "stop", comment_ts=1200.0, author="qa",
                            source_comment_id="old", chain_terminal=True)
        kind, info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old", 41, comment_ts=1000.0, author="alice")
        assert kind == "stale", info
        assert info["comment_id"] == "stop"

    def test_other_chain_comment_does_not_stale(self):
        lgr.observe_comment(RK, "#9", "other-chain", comment_ts=1200.0, author="alice",
                            source_comment_id="root-b")
        kind, _info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old", 51, source_comment_id="root-a",
            comment_ts=1000.0, author="alice")
        assert kind == "claimed"

    def test_other_author_plain_newer_comment_does_not_stale(self):
        lgr.observe_comment(RK, "#9", "other", comment_ts=1200.0, author="bob",
                            source_comment_id="old2")
        kind, _info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old2", 51, comment_ts=1000.0, author="alice")
        assert kind == "claimed"

    def test_missing_comment_ts_never_stale(self):
        lgr.observe_comment(RK, "#9", "new2", comment_ts=1200.0, author="alice")
        kind, _info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old3", 61, comment_ts=0.0, author="alice")
        assert kind == "claimed"

    def test_redispatch_gate(self):
        lgr.observe_comment(RK, "#9", "c3", comment_ts=1000.0, author="alice")
        assert lgr.claim_comment_dispatch(RK, "#9", "coding", "c3", 71)[0] == "claimed"
        assert lgr.comment_dispatch_allows_redispatch(
            RK, "#9", "coding", "c3", 71)["allowed"] is True
        blocked = lgr.comment_dispatch_allows_redispatch(RK, "#9", "coding", "c3", 72)
        assert blocked["allowed"] is False
        assert blocked["hit_seq"] == 71
        lgr.observe_comment(RK, "#9", "c4", comment_ts=1000.0, author="alice")
        lgr.observe_comment(RK, "#9", "c4-new", comment_ts=1200.0, author="alice",
                            source_comment_id="c4")
        assert lgr.claim_comment_dispatch(
            RK, "#9", "coding", "c4", 81, comment_ts=1000.0, author="alice")[0] == "stale"
        stale_gate = lgr.comment_dispatch_allows_redispatch(RK, "#9", "coding", "c4", 82)
        assert stale_gate["allowed"] is False
        assert stale_gate["decision"] == "stale"

    def test_empty_issue_id_canonical_matches_zero_placeholder(self):
        assert lgr.observe_comment(RK, "", "zero-cid", comment_ts=1000.0, author="alice")
        assert lgr.claim_comment_dispatch(
            RK, "#0", "coding", "zero-cid", 91, comment_ts=1000.0,
            author="alice")[0] == "claimed"
        gate = lgr.comment_dispatch_allows_redispatch(
            RK, "", "coding", "zero-cid", 92)
        assert gate["allowed"] is False
        assert gate["hit_seq"] == 91

    def test_observe_enriches_missing_facts_for_chain_root(self):
        assert lgr.observe_comment(RK, "#9", "late-cid")
        lgr.observe_comment(RK, "#9", "root-cid", comment_ts=1000.0, author="alice")
        lgr.observe_comment(RK, "#9", "late-cid", source_comment_id="root-cid",
                            comment_ts=1200.0, author="alice")
        lgr.observe_comment(RK, "#9", "chain-new", source_comment_id="late-cid",
                            comment_ts=1300.0, author="alice")
        kind, info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "root-cid", 100,
            comment_ts=1000.0, author="alice")
        assert kind == "stale", info
        assert info["comment_id"] == "chain-new", info

    def test_stale_gate_echoes_newer_comment_and_dispatched_seq(self):
        lgr.observe_comment(RK, "#9", "old-cid", comment_ts=1000.0, author="alice")
        lgr.observe_comment(RK, "#9", "new-cid", comment_ts=1200.0, author="alice",
                            source_comment_id="old-cid")
        assert lgr.claim_comment_dispatch(
            RK, "#9", "coding", "new-cid", 111, source_comment_id="old-cid",
            comment_ts=1200.0, author="alice")[0] == "claimed"
        kind, info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old-cid", 112,
            comment_ts=1000.0, author="alice")
        assert kind == "stale", info
        assert info["comment_id"] == "new-cid", info
        assert info["event_seq"] == 111, info
        gate = lgr.comment_dispatch_allows_redispatch(
            RK, "#9", "coding", "old-cid", 113)
        assert gate["allowed"] is False
        assert gate["decision"] == "stale"
        assert gate["newer_comment_id"] == "new-cid"
        assert gate["stale_by_comment_id"] == "new-cid"
        assert gate["hit_seq"] == 111

    def test_stale_insert_race_returns_stale(self, monkeypatch):
        lgr.observe_comment(RK, "#9", "old-race", comment_ts=1000.0, author="alice")
        lgr.observe_comment(RK, "#9", "new-race", comment_ts=1200.0, author="alice",
                            source_comment_id="old-race")
        original = lgr._newer_stale_row
        winner = {}

        def _racing(db, repo_key, issue_id, comment_id, source_comment_id,
                    comment_ts, author):
            newer = original(db, repo_key, issue_id, comment_id, source_comment_id,
                             comment_ts, author)
            if newer is not None and not winner:
                winner["done"] = True
                lgr._insert_row(
                    db, repo_key, issue_id, "coding", comment_id,
                    source_comment_id=source_comment_id, comment_ts=1200.0,
                    author=author, chain_terminal=False, decision="stale",
                    event_seq=99, now=time.time(),
                    stale_by_comment_id=newer["comment_id"])
                db.commit()
            return newer

        monkeypatch.setattr(lgr, "_newer_stale_row", _racing)
        kind, info = lgr.claim_comment_dispatch(
            RK, "#9", "coding", "old-race", 98,
            comment_ts=1000.0, author="alice")
        assert kind == "stale", (kind, info)
        assert info["comment_id"] == "new-race", info


class TestPipelineStale:
    def test_old_piece_after_terminal_comment_is_not_dispatched(self, _isolate):
        now = time.time()
        lgr.observe_comment(RK, "#9", "stop-4133", comment_ts=now + 1000.0,
                            author="qa", source_comment_id="94001",
                            chain_terminal=True)
        r = _run(_payload(note="旧件追问", cid=94001, created_at=now - 1000.0))
        assert r.get("skipped") == lgr.STALE_REASON, r
        assert r.get("idempotent") is True, r
        assert len(_isolate) == 0, "旧件不得建任务段"
        cnt, detail = _skipped(lgr.STALE_REASON)
        assert cnt == 1, detail
        assert "comment_id=94001" in detail, detail
        assert "decision=stale" in detail, detail
        assert "newer_comment_id=stop-4133" in detail, detail
        assert _ledger_row("94001", r.get("skill"))["decision"] == "stale"

    def test_stale_retrigger_trace_keeps_real_newer_comment(self, _isolate):
        now = time.time()
        lgr.observe_comment(RK, "#9", "stop-94004", comment_ts=now + 1000.0,
                            author="qa", source_comment_id="94004",
                            chain_terminal=True)
        first = _run(_payload(note="旧件追问", cid=94004, created_at=now - 1000.0))
        assert first.get("skipped") == lgr.STALE_REASON, first
        _clear_idem_key(first["seq"])
        second = _run(_payload(note="旧件追问", cid=94004, created_at=now - 1000.0))
        assert second.get("skipped") == lgr.STALE_REASON, second
        assert "idempotent_hit_seq" not in second, second
        with db_lock:
            c = db.cursor()
            c.execute("SELECT detail FROM event_skipped WHERE repo_key=? AND reason=? "
                      "ORDER BY id DESC LIMIT 1", (RK, lgr.STALE_REASON))
            detail = (c.fetchone() or [""])[0]
        assert "comment_id=94004" in detail, detail
        assert "newer_comment_id=stop-94004" in detail, detail
        assert "newer_comment_id=94004 " not in detail, detail
        assert "idempotent_hit_seq=unknown" in detail, detail

    def test_first_delivery_is_dispatched_and_recorded(self, _isolate):
        now = time.time()
        r = _run(_payload(note="首条派发", cid=94002, created_at=now))
        assert r.get("seq") > 0, r
        assert r.get("skipped") != lgr.STALE_REASON, r
        row = _ledger_row("94002", r.get("skill"))
        assert row.get("decision") == "dispatched", row
        assert row.get("event_seq") == r["seq"], row

    def test_duplicate_trigger_is_skipped_with_trace(self, _isolate):
        now = time.time()
        first = _run(_payload(note="首条派发", cid=94003, created_at=now))
        assert first.get("seq") > 0, first
        _clear_idem_key(first["seq"])
        second = _run(_payload(note="首条派发-重投", cid=94003, created_at=now))
        assert second.get("skipped") == lgr.DUPLICATE_REASON, second
        assert second.get("idempotent") is True, second
        assert second.get("idempotent_hit_seq") == first["seq"], second
        assert len(_isolate) == 1, "重复触发不得再次建任务段"
        cnt, detail = _skipped(lgr.DUPLICATE_REASON)
        assert cnt == 1, detail
        assert "comment_id=94003" in detail, detail
        assert "decision=duplicate" in detail, detail
        assert f"idempotent_hit_seq={first['seq']}" in detail, detail

    def test_timeout_bound_event_allows_takeover(self, _isolate):
        now = time.time()
        payload = _payload(note="超时接管", cid=94005, created_at=now)
        timed_out_seq = _insert_comment_event(98005, payload, status="timeout")
        assert lgr.observe_comment(RK, "#9", "94005", comment_ts=now, author="alice")
        assert lgr.claim_comment_dispatch(
            RK, "#9", "coding", "94005", timed_out_seq,
            comment_ts=now, author="alice")[0] == "claimed"
        r = _run(payload)
        assert r.get("seq") > 0, r
        assert r.get("skipped") != lgr.DUPLICATE_REASON, r
        assert r["seq"] != timed_out_seq, r
        row = _ledger_row("94005", r.get("skill"))
        assert row.get("decision") == "dispatched", row
        assert row.get("event_seq") == r["seq"], row
        assert len(_isolate) == 1


class TestRedispatchE2E:
    def test_redispatch_of_already_dispatched_comment_is_rejected(self, _isolate, monkeypatch):
        from fastapi import HTTPException
        from src.api import deps as api_deps
        from src.domains.runtime.pipeline.redispatch_flow import redispatch_event_impl

        monkeypatch.setattr(api_deps, "check_repo_write_access", lambda *a, **k: None)
        payload = _payload(note="已派发评论", cid=95001, created_at=1000.0)
        first_seq = _insert_comment_event(98001, payload, issue_id="#0")
        assert lgr.observe_comment(RK, "", "95001", comment_ts=1000.0, author="alice")
        assert lgr.claim_comment_dispatch(
            RK, "#0", "coding", "95001", first_seq,
            comment_ts=1000.0, author="alice")[0] == "claimed"
        second_seq = _insert_comment_event(98002, payload, issue_id="#0")
        with pytest.raises(HTTPException) as ei:
            redispatch_event_impl(
                seq=second_seq, user={"id": "u-1", "username": "owner"},
                skip_debounce=True, refresh_binding=False)
        assert ei.value.status_code == 409
        assert ei.value.detail.get("idempotent") is True
        assert ei.value.detail.get("idempotent_hit_seq") == first_seq

    def test_redispatch_of_stale_comment_is_rejected(self, _isolate, monkeypatch):
        from fastapi import HTTPException
        from src.api import deps as api_deps
        from src.domains.runtime.pipeline.redispatch_flow import redispatch_event_impl

        monkeypatch.setattr(api_deps, "check_repo_write_access", lambda *a, **k: None)
        payload = _payload(note="旧件重派", cid=95002, created_at=1000.0)
        stale_seq = _insert_comment_event(98003, payload)
        lgr.observe_comment(RK, "#9", "stop-95002", comment_ts=1200.0, author="qa",
                            source_comment_id="95002", chain_terminal=True)
        assert lgr.claim_comment_dispatch(
            RK, "#9", "coding", "95002", stale_seq,
            comment_ts=1000.0, author="alice")[0] == "stale"
        with pytest.raises(HTTPException) as ei:
            redispatch_event_impl(
                seq=stale_seq, user={"id": "u-1", "username": "owner"},
                skip_debounce=True, refresh_binding=False)
        assert ei.value.status_code == 409
        assert ei.value.detail.get("decision") == "stale"
        assert ei.value.detail.get("newer_comment_id") == "stop-95002"
        assert ei.value.detail.get("stale_by_comment_id") == "stop-95002"
        assert ei.value.detail.get("idempotent_hit_seq") == 0
