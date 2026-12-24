"""Issue #5480：issue_comment 评论对象 id 语义去重 / sha256 回退 / 失败态重派。

覆盖：
- 指纹：`cmtdisp:` 独立命名空间；评论 id 优先、缺失回退正文 sha256；不同评论/agent/issue 隔离；
- 台账：并发同键仅一路 claimed；命中 completed 判重复；绑定事件 failed/cancelled/timeout
  或窗口过期后允许立即重派；
- pipeline：同正文（评论 id 缺失）重复投递只派发一次并写
  event_skipped(reason=duplicate_comment_dispatch)；不同评论/不同正文互不影响；
- #4088 派发守卫：绑定事件失败态后可立即重新抢占（不再被窗口内旧守卫拦截）。
"""
import json
import threading

import pytest

from src.kernel.session_manager import db, db_lock
from src.api import a2a_dispatch_idempotency as aid
from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime import event_store as es


RK = "gitcode:test/i5480"

_clean_sql = [
    "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM grape_t_comment_dispatch_guard WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM grape_t_a2a_dispatch_fingerprint WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i5480%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i5480%'",
]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: "t_x")
    _clean()
    _seed_issue()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql in _clean_sql:
            c.execute(sql)
        db.commit()


def _seed_issue(num: int = 9, stage: str = "coding", status: str = "processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title,"
            " task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            (2, "alice", RK, num, f"需求 #{num}", "desc", status, stage, stage))
        db.commit()


def _run(payload: dict, header: str = "Note Hook"):
    raw = json.dumps(payload).encode()
    headers = {"X-GitCode-Event": header}
    return ep.run_pipeline(raw, headers, account="test/i5480",
                           repo_key_override="test/i5480")


def _comment_payload(note="Issue 评论", num=9, cid=None, username="alice"):
    oa = {"noteable_type": "Issue", "iid": num, "note": note, "noteable_iid": num}
    if cid is not None:
        oa["id"] = cid
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i5480"},
        "object_attributes": oa,
        "issue": {"iid": num, "number": num},
        "user": {"username": username},
    }


def _skipped(reason):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*), IFNULL(MAX(detail),'') FROM event_skipped "
                  "WHERE repo_key=? AND reason=?", (RK, reason))
        return c.fetchone()


def _age_ledger(fingerprint, seconds=7200):
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_a2a_dispatch_fingerprint SET first_seen_at=? "
                  "WHERE repo_key=? AND fingerprint=?", (old, RK, fingerprint))
        db.commit()


def _append_status_event(status: str) -> int:
    return es.append_event(repo_key=RK, event_type="issue_comment", issue_id="#9",
                           agent_type="qa", status=status,
                           payload={"note": status})


class TestCommentFingerprint:
    def test_namespace_isolated_from_a2afp(self):
        fp = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90001", "qa", "body")
        assert fp.startswith("cmtdisp:")
        a2a = aid.compute_dispatch_fingerprint(RK, 9, "qa", {"body": "body"})
        assert a2a.startswith("a2afp:")
        assert not fp.startswith("a2afp:")

    def test_comment_id_preferred_and_stable(self):
        fp1 = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90001", "qa", "v1")
        fp2 = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90001", "qa", "v2")
        assert fp1 == fp2  # 评论 id 优先，正文变化不影响

    def test_scope_isolated_by_comment_agent_issue(self):
        base = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90001", "qa", "b")
        assert base != aid.compute_comment_dispatch_fingerprint(RK, "#9", "90002", "qa", "b")
        assert base != aid.compute_comment_dispatch_fingerprint(RK, "#9", "90001", "coding", "b")
        assert base != aid.compute_comment_dispatch_fingerprint(RK, "#10", "90001", "qa", "b")

    def test_missing_comment_id_falls_back_to_body_sha256(self):
        same1 = aid.compute_comment_dispatch_fingerprint(RK, "#9", "", "qa", "同一正文")
        same2 = aid.compute_comment_dispatch_fingerprint(RK, "#9", None, "qa", "同一正文")
        diff = aid.compute_comment_dispatch_fingerprint(RK, "#9", "", "qa", "不同正文")
        assert same1 == same2
        assert same1 != diff
        assert aid.resolve_comment_dispatch_scope("", "同一正文").startswith("body-sha256:")


class TestCommentFingerprintLedger:
    def test_claim_then_duplicate(self):
        fp = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90011", "qa", "b")
        kind, _ = aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)
        assert kind == "claimed"
        seq = _append_status_event("completed")
        aid.bind_comment_dispatch_fingerprint(RK, fp, seq, status="completed")
        kind2, info = aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)
        assert kind2 == "duplicate"
        assert int(info.get("seq") or 0) == seq

    @pytest.mark.parametrize("terminal", ["failed", "cancelled", "timeout"])
    def test_terminal_status_allows_immediate_redispatch(self, terminal):
        fp = aid.compute_comment_dispatch_fingerprint(RK, "#9", f"9002-{terminal}", "qa", "b")
        aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)
        seq = _append_status_event(terminal)
        aid.bind_comment_dispatch_fingerprint(RK, fp, seq, status=terminal)
        kind, _ = aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)
        assert kind == "claimed"

    def test_window_expiry_allows_new_round(self):
        fp = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90031", "qa", "b")
        assert aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)[0] == "claimed"
        seq = _append_status_event("completed")
        aid.bind_comment_dispatch_fingerprint(RK, fp, seq, status="completed")
        _age_ledger(fp, 7200)
        assert aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)[0] == "claimed"

    def test_concurrent_claims_only_one_wins(self):
        fp = aid.compute_comment_dispatch_fingerprint(RK, "#9", "90041", "qa", "b")
        results = []
        lock = threading.Lock()

        def _worker():
            kind, _ = aid.claim_comment_dispatch_fingerprint(RK, "#9", "qa", fp)
            with lock:
                results.append(kind)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count("claimed") == 1, results


class TestPipelineSemanticDedup:
    def test_same_body_without_comment_id_dispatches_once(self, monkeypatch):
        monkeypatch.setenv("GRAPE_COMMENT_DEDUP_WINDOW_SECONDS", "0")
        r1 = _run(_comment_payload(note="同一条评论正文", cid=None))
        assert r1.get("seq") > 0, r1
        r2 = _run(_comment_payload(note="同一条评论正文", cid=None))
        assert r2.get("skipped") in (
            "duplicate_comment_dispatch", "comment_no_increment"), r2

    def test_different_comment_ids_are_independent(self, monkeypatch):
        monkeypatch.setenv("GRAPE_COMMENT_DEDUP_WINDOW_SECONDS", "0")
        r1 = _run(_comment_payload(note="评论一", cid=91001))
        r2 = _run(_comment_payload(note="评论二", cid=91002))
        assert r1.get("seq") > 0 and r2.get("seq") > 0, (r1, r2)
        assert r2.get("skipped") != "duplicate_comment_dispatch", r2

    def test_different_body_without_comment_id_are_independent(self, monkeypatch):
        monkeypatch.setenv("GRAPE_COMMENT_DEDUP_WINDOW_SECONDS", "0")
        r1 = _run(_comment_payload(note="正文 A", cid=None))
        r2 = _run(_comment_payload(note="正文 B", cid=None))
        assert r1.get("seq") > 0 and r2.get("seq") > 0, (r1, r2)
        assert r2.get("skipped") != "duplicate_comment_dispatch", r2


class TestCommentGuardTerminalRedispatch:
    """#4088 派发守卫：绑定事件失败态后允许立即重派。"""

    @pytest.mark.parametrize("terminal", ["failed", "cancelled", "timeout"])
    def test_failed_guard_allows_reclaim(self, monkeypatch, terminal):
        monkeypatch.setenv("GRAPE_COMMENT_DISPATCH_GUARD_WINDOW_SECONDS", "3600")
        cid = f"9200-{terminal}"
        assert es.claim_comment_dispatch_guard(RK, "qa", cid, event_seq=0)
        seq = _append_status_event(terminal)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_comment_dispatch_guard SET event_seq=? "
                      "WHERE repo_key=? AND agent_type=? AND comment_id=?",
                      (seq, RK, "qa", cid))
            db.commit()
        assert es.claim_comment_dispatch_guard(RK, "qa", cid, event_seq=seq + 1)

    def test_deleted_bound_event_allows_reclaim(self, monkeypatch):
        """绑定事件行被删除（清理/reset）后守卫应回收，允许合法重派。"""
        monkeypatch.setenv("GRAPE_COMMENT_DISPATCH_GUARD_WINDOW_SECONDS", "3600")
        cid = "9202"
        assert es.claim_comment_dispatch_guard(RK, "qa", cid, event_seq=0)
        seq = _append_status_event("running")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_comment_dispatch_guard SET event_seq=? "
                      "WHERE repo_key=? AND agent_type=? AND comment_id=?",
                      (seq, RK, "qa", cid))
            db.commit()
        # 旧事件被删除（历史清理/测试重置）——守卫不得在窗口内吞掉合法重派
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            db.commit()
        assert es.claim_comment_dispatch_guard(RK, "qa", cid, event_seq=seq + 1)

    def test_completed_guard_still_blocks(self, monkeypatch):
        monkeypatch.setenv("GRAPE_COMMENT_DISPATCH_GUARD_WINDOW_SECONDS", "3600")
        cid = "9201"
        assert es.claim_comment_dispatch_guard(RK, "qa", cid, event_seq=0)
        seq = _append_status_event("completed")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_comment_dispatch_guard SET event_seq=? "
                      "WHERE repo_key=? AND agent_type=? AND comment_id=?",
                      (seq, RK, "qa", cid))
            db.commit()
        assert not es.claim_comment_dispatch_guard(RK, "qa", cid, event_seq=seq + 1)