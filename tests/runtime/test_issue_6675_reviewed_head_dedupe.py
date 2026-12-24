"""Issue #6675：A2A 队列 drain 按「实际已审 head」去重。

复现「E1 运行中 head 推进、E2 入队、E1 按新 head 完成」：E1 完成时把实审 head
回写为一等字段，E2 的 drain 锚点已被该 head 覆盖 → 折叠为 no-op，不再派发。
"""
import json
import os
import subprocess

from src.domains.runtime.event_store import append_event, append_queued_a2a_event
from src.domains.runtime.engine import qa_review_dispatch_guard as guard
from src.domains.runtime.engine import qa_verdict_dispatch_guard as verdict_guard
from src.domains.runtime import event_store
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

PR = "6675"
OLD_HEAD = "1111222233334444555566667777888899990000"
NEW_HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"


def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _linear_history(tmp_path, count=3):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    _git("checkout", "-b", "main", cwd=repo)
    shas = []
    for i in range(count):
        (repo / f"f{i}.txt").write_text(str(i))
        _git("add", "-A", cwd=repo)
        _git("commit", "-m", f"c{i}", cwd=repo)
        shas.append(_git("rev-parse", "HEAD", cwd=repo).stdout.strip())
    return repo, shas


class TestReviewedHeadDedupe(A2AGuardTestBase):

    def _payload(self, head=OLD_HEAD, extra=None):
        payload = {"issue_number": "5", "pr_number": PR,
                   "_review_head_sha": head}
        if extra:
            payload.update(extra)
        return payload

    def _seed_qa(self, status="completed", head=NEW_HEAD, result=""):
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload=self._payload(head),
            status=status, result=result or "PR 复审完成")

    def _event_payload(self, seq):
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT payload, status, result FROM events WHERE seq=?",
                            (seq,)).fetchone()
        return {"payload": json.loads(row[0] or "{}"), "status": row[1],
                "result": row[2]}

    def test_completion_persists_reviewed_head_from_anchor_drift(self):
        self._clean()
        seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa",
            payload=self._payload(OLD_HEAD, {
                "_anchor_drift": {"actual_sha": NEW_HEAD, "injected_sha": OLD_HEAD},
            }),
            status="running")
        event_store.update_event_complete(
            seq, "completed", result="被审 head sha=" + NEW_HEAD + " 复审通过")
        ev = self._event_payload(seq)
        assert ev["payload"]["reviewed_head_sha"] == NEW_HEAD
        assert ev["payload"]["_reviewed_head_sha"] == NEW_HEAD

    def test_derive_prefers_reviewed_head_over_dispatch_anchor(self):
        got = verdict_guard.derive_reviewed_head_sha(
            self._payload(OLD_HEAD, {"reviewed_head_sha": NEW_HEAD}),
            "PR 复审完成")
        assert got == NEW_HEAD

    def test_completed_head_covers_equal_anchor(self):
        self._clean()
        seq = self._seed_qa()
        got = guard.evaluate_reviewed_head_dedupe(REPO_KEY, PR, NEW_HEAD)
        assert got["fold"] is True
        assert got["reviewed_head_sha"] == NEW_HEAD
        assert got["covered_by_seq"] == seq
        assert got["reason"] == guard.REASON_DEDUP_BY_REVIEWED_HEAD

    def test_higher_round_same_head_is_not_folded(self):
        self._clean()
        append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
            issue_id="#5", source="a2a", agent_type="qa",
            summary="A2A: → qa", payload=self._payload(NEW_HEAD),
            status="completed", result="PR 复审完成",
            idempotency_key="coding-pr6675-fix-qa-r5")
        same_round = guard.evaluate_reviewed_head_dedupe(
            REPO_KEY, PR, NEW_HEAD, round_number=5)
        assert same_round["fold"] is True
        next_round = guard.evaluate_reviewed_head_dedupe(
            REPO_KEY, PR, NEW_HEAD, round_number=6)
        assert next_round["fold"] is False

    def test_uncovered_anchor_is_not_folded(self):
        self._clean()
        self._seed_qa()
        got = guard.evaluate_reviewed_head_dedupe(
            REPO_KEY, PR, "9999888877776666555544443333222211110000")
        assert got["fold"] is False

    def test_drain_folds_queued_review_after_e1_completed_on_new_head(self, monkeypatch):
        self._clean()
        self._seed()
        e1 = self._seed_qa(head=NEW_HEAD, result="被审 head sha=" + NEW_HEAD)

        def _fake_apply(repo_key, seq, agent_name, evt, payload):
            payload["delivery_sha"] = NEW_HEAD
            return {"delivery_sha": NEW_HEAD}

        monkeypatch.setattr("src.domains.runtime.a2a_dispatch.apply_a2a_sha_authority", _fake_apply)
        monkeypatch.setattr(
            "src.api.a2a_dispatch_idempotency.claim_source_dispatch",
            lambda *a, **k: ("claimed", 0))

        evt = {"type": "a2a_event", "issue_id": "#5",
               "payload": {"issue_number": "5", "pr_number": PR,
                           "context": "E2 排队复审"}}
        e2 = append_queued_a2a_event(
            REPO_KEY, issue_id="#5", agent_type="qa", title="A2A: qa",
            summary="A2A: → qa (queued)",
            payload={"repository": "owner/repo", "account": "owner/repo",
                     "issue_number": "5", "pr_number": PR,
                     "context": "E2 排队复审", "queued": True,
                     "_a2a_queue": {"existing_seq": e1, "blocking_seqs": [e1],
                                    "dispatch": {"evt": evt}}},
            context_key="issue-6675-e2", idempotency_key="issue-6675-e2")

        from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a
        dispatched = drain_queued_a2a(e1)

        assert dispatched == [e2]
        ev = self._event_payload(e2)
        assert ev["status"] == "cancelled"
        assert guard.REASON_DEDUP_BY_REVIEWED_HEAD in (ev["result"] or "")
        with db_lock:
            c = db.cursor()
            assert c.execute("SELECT COUNT(*) FROM agent_tasks WHERE event_seq=?",
                             (e2,)).fetchone()[0] == 0
    def test_ancestor_anchor_is_folded(self, tmp_path):
        self._clean()
        repo, shas = _linear_history(tmp_path)
        seq = self._seed_qa(head=shas[-1])
        got = guard.evaluate_reviewed_head_dedupe(
            REPO_KEY, PR, shas[0], repo_dir=str(repo))
        assert got["fold"] is True
        assert got["reviewed_head_sha"] == shas[-1]
        assert got["covered_by_seq"] == seq
        assert got["reason"] == guard.REASON_DEDUP_BY_REVIEWED_HEAD

    def test_enqueue_maps_same_fingerprint_to_one_idempotency_key(self):
        self._clean()
        self._seed()
        from src.domains.runtime.routes import webhook
        fp = "a2afp:0123456789abcdef0123456789abcdef"

        def _enqueue(idem_key, context_key):
            return webhook._enqueue_a2a_queued(
                REPO_KEY, "5", "qa", repository="owner/repo",
                account="owner/repo", pr_number=PR, context="dup",
                carried_context=None, target_scene_id="", engine_config=None,
                ref_seq=0, idem_key=idem_key, fingerprint="legacy-fp",
                context_key=context_key, existing_seq=0, reason="test",
                runtime_id=0, backend="", skill_name="", skill_id=0,
                skill_path="", evt={"payload": {"dispatch_fingerprint": fp}},
                summary="A2A: → qa (queued: test)")

        qseq = _enqueue("explicit-r5", "ctx-a")
        assert qseq > 0
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT idempotency_key FROM events WHERE seq=?", (qseq,)).fetchone()
        assert row[0] == fp
        # 同 fingerprint、不同显式键 → 仍是同一幂等键，唯一约束命中复用。
        assert _enqueue("explicit-r6", "ctx-b") == -qseq
        with db_lock:
            c = db.cursor()
            assert c.execute(
                "SELECT COUNT(*) FROM events WHERE repo_key=? AND idempotency_key=?",
                (REPO_KEY, fp)).fetchone()[0] == 1

    def test_completed_scan_filters_by_pr_before_limit(self):
        self._clean()
        target = self._seed_qa(head=NEW_HEAD)
        for _ in range(3):
            append_event(
                repo_key=REPO_KEY, event_type="a2a_event", title="A2A: qa",
                issue_id="#5", source="a2a", agent_type="qa",
                summary="A2A: → qa",
                payload={"issue_number": "5", "pr_number": "8888",
                         "_review_head_sha": OLD_HEAD},
                status="completed", result="PR 复审完成")
        events = event_store.find_completed_qa_events_by_pr(REPO_KEY, PR, limit=1)
        assert [e["seq"] for e in events] == [target]
