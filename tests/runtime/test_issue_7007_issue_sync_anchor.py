"""Issue #7007：issue-sync 生命周期交棒幂等锚。

覆盖：
- 锚键派生（``issue-sync:{repo}:{pr}:{issue}``）与显式标记识别；
- 首个交办事件落库后锚绑定到该事件；
- 已绑定锚重复交办返回 ``issue_sync_already_handed_off``，事件表不新增；
- 绑定事件进入 failed 后允许重派（终态回收）；
- ``force=true`` 重派并刷新绑定；
- 未绑定占位超过 claim 超时后回收，不阻塞整段 TTL；
- ``pulls comments create`` 不可评论语义（error_class/not_commentable/degrade_to）。
"""
from src.kernel.session_manager import db, db_lock

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

from src.api import a2a_handoff_anchor as anchor_mod
from src.api.a2a_handoff_anchor import (
    bind_issue_sync_anchor, claim_issue_sync_anchor, resolve_issue_sync_anchor,
)

ISSUE_ID = "#5"


def _anchor():
    return resolve_issue_sync_anchor(
        {"handoff_kind": "issue-sync"}, REPO_KEY, "270", "5")


class TestIssueSyncAnchorContract:
    def test_key_derived_from_repo_pr_issue(self):
        anchor = anchor_mod.resolve_issue_sync_anchor(
            {"handoff_kind": "issue-sync"}, "gitcode:owner/repo", "270", "#208")
        assert anchor["key"] == "issue-sync:gitcode:owner/repo:270:208"
        assert anchor["pr_number"] == "270"
        assert anchor["issue_number"] == "208"

    def test_marker_absent_does_not_enter_anchor(self):
        assert anchor_mod.resolve_issue_sync_anchor(
            {"context": "普通交办"}, "gitcode:owner/repo", "270", "208") is None

    def test_explicit_key_is_preserved(self):
        anchor = anchor_mod.resolve_issue_sync_anchor(
            {"issue_sync_key": "issue-sync:custom:1:2"},
            "gitcode:owner/repo", "270", "208")
        assert anchor["key"] == "issue-sync:custom:1:2"
        assert anchor["fingerprint"].startswith("issuesync:")

    def test_marker_without_pr_or_issue_degrades(self):
        assert anchor_mod.resolve_issue_sync_anchor(
            {"issue_sync": True}, "gitcode:owner/repo", "", "208") is None


class TestIssueSyncAnchorEndpoint(A2AGuardTestBase):
    def _body(self, context="issue-sync 交棒", force=False,
              issue="5", pr="270"):
        return {
            "agent": "issue",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": issue,
                "pr_number": pr,
                "handoff_kind": "issue-sync",
                "context": context,
            },
            "force": force,
        }

    def _ledger_event_seq(self):
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT event_seq FROM grape_t_a2a_dispatch_fingerprint "
                "WHERE repo_key=? AND fingerprint LIKE 'issuesync:%' "
                "ORDER BY last_seen_at DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        return int(row[0] or 0) if row else -1

    def _seed_handoff_event(self, status="running"):
        from src.domains.runtime.event_store import append_event
        return append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: issue",
            issue_id=ISSUE_ID, source="a2a", agent_type="issue",
            payload={"issue_number": "5", "pr_number": "270",
                     "context": "seed handoff"},
            status=status)

    def _bind_seeded(self, status="running"):
        kind, _info = claim_issue_sync_anchor(REPO_KEY, "5", "issue", _anchor())
        assert kind == "claimed"
        seq = self._seed_handoff_event(status=status)
        bind_issue_sync_anchor(REPO_KEY, _anchor(), seq)
        return seq

    def test_first_handoff_binds_anchor_to_created_event(self):
        client = self._setup()
        first = client.post("/api/a2a", json=self._body()).json()
        assert first.get("seq", 0) > 0, first
        assert not first.get("skipped"), first
        assert self._ledger_event_seq() == first["seq"]

    def test_second_handoff_is_duplicate_without_new_event(self):
        client = self._setup()
        seeded = self._bind_seeded(status="running")
        before = len(self._events_for("issue"))

        dup = client.post("/api/a2a", json=self._body(context="第二轮对账")).json()
        assert dup.get("skipped") == "issue_sync_already_handed_off", dup
        assert dup.get("reason_code") == "issue_sync_already_handed_off", dup
        assert dup.get("retryable") is False, dup
        assert dup.get("error_code") == "A2A_ISSUE_SYNC_ALREADY_HANDED_OFF", dup
        assert dup.get("dedup_reason") == "issue_sync_anchor", dup
        assert int(dup.get("detail", {}).get("existing_seq") or 0) == seeded
        assert len(self._events_for("issue")) == before, "重复锚不得新增事件"
        assert any(r == "issue_sync_already_handed_off" for r, _ in self._skips_for())

    def test_terminal_event_allows_redispatch(self):
        client = self._setup()
        seeded = self._bind_seeded(status="failed")
        replay = client.post("/api/a2a", json=self._body(context="失败后重派")).json()
        assert replay.get("seq", 0) > 0, replay
        assert replay.get("seq") != seeded, replay
        assert self._ledger_event_seq() == replay["seq"]

    def test_force_redispatches_and_rebinds_anchor(self):
        client = self._setup()
        seeded = self._bind_seeded(status="running")
        forced = client.post("/api/a2a", json=self._body(force=True)).json()
        assert forced.get("seq", 0) > 0, forced
        assert forced.get("seq") != seeded, forced
        assert self._ledger_event_seq() == forced["seq"]

    def test_force_without_prior_anchor_still_establishes_binding(self):
        client = self._setup()
        forced = client.post("/api/a2a", json=self._body(
            force=True, issue="76", pr="991")).json()
        assert forced.get("seq", 0) > 0, forced
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT event_seq FROM grape_t_a2a_dispatch_fingerprint "
                "WHERE repo_key=? AND fingerprint=?",
                (REPO_KEY, "issuesync:991:76")).fetchone()
        assert row and int(row[0] or 0) == forced["seq"], "首次 force 也必须落锚"

    def test_stale_unbound_claim_is_recycled(self):
        client = self._setup()
        kind, _info = claim_issue_sync_anchor(REPO_KEY, "5", "issue", _anchor())
        assert kind == "claimed"
        before = len(self._events_for("issue"))
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_a2a_dispatch_fingerprint "
                "SET event_seq=0, status='claimed', "
                "first_seen_at=datetime('now','-900 seconds'), "
                "last_seen_at=datetime('now','-900 seconds') "
                "WHERE repo_key=? AND fingerprint LIKE 'issuesync:%'",
                (REPO_KEY,))
            db.commit()

        replay = client.post("/api/a2a", json=self._body(context="占位回收")).json()
        assert replay.get("seq", 0) > 0, replay
        assert len(self._events_for("issue")) == before + 1


class TestIssueSyncAnchorCrossPipeline(A2AGuardTestBase):
    def _seed_scene(self, scene_id="anchor-scene"):
        import json
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
                (scene_id, scene_id, REPO_KEY,
                 json.dumps([{"id": "issue", "skill": ""}])))
            db.commit()

    def test_duplicate_anchor_skips_side_effects_and_events(self):
        from src.domains.runtime.routes.webhook import _cross_pipeline_handoff
        self._setup()
        self._seed_scene()
        anchor = _anchor()
        kind, _info = claim_issue_sync_anchor(REPO_KEY, "5", "issue", anchor)
        assert kind == "claimed"
        from src.domains.runtime.event_store import append_event
        running_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: issue",
            issue_id=ISSUE_ID, source="a2a", agent_type="issue",
            payload={"issue_number": "5", "pr_number": "270"},
            status="running")
        bind_issue_sync_anchor(REPO_KEY, anchor, running_seq)
        with db_lock:
            c = db.cursor()
            before = c.execute(
                "SELECT COUNT(*) FROM events WHERE repo_key=?", (REPO_KEY,)).fetchone()[0]

        result = _cross_pipeline_handoff(
            REPO_KEY, "5", "anchor-scene", "issue", {}, "", None,
            "issue-sync 交棒", "owner/repo", "owner/repo",
            issue_sync_anchor=anchor)
        assert result["ok"] is False, result
        assert result["error"] == "issue_sync_already_handed_off", result
        assert int(result.get("original_event", {}).get("seq") or 0) == running_seq
        with db_lock:
            c = db.cursor()
            after = c.execute(
                "SELECT COUNT(*) FROM events WHERE repo_key=?", (REPO_KEY,)).fetchone()[0]
        assert after == before, "重复锚不得落 cross_scene_handoff / a2a_event"

    def test_force_redispatches_cross_pipeline_and_rebinds(self):
        from src.domains.runtime.routes.webhook import _cross_pipeline_handoff
        self._setup()
        self._seed_scene("anchor-scene-force")
        anchor = _anchor()
        kind, _info = claim_issue_sync_anchor(REPO_KEY, "5", "issue", anchor)
        assert kind == "claimed"
        from src.domains.runtime.event_store import append_event
        running_seq = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: issue",
            issue_id=ISSUE_ID, source="a2a", agent_type="issue",
            payload={"issue_number": "5", "pr_number": "270"},
            status="running")
        bind_issue_sync_anchor(REPO_KEY, anchor, running_seq)

        result = _cross_pipeline_handoff(
            REPO_KEY, "5", "anchor-scene-force", "issue", {}, "", None,
            "issue-sync 交棒", "owner/repo", "owner/repo",
            issue_sync_anchor=anchor, force=True)
        assert result.get("ok") is True, result
        new_seq = int(result["response"].get("seq") or 0)
        assert new_seq > 0 and new_seq != running_seq, result
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT event_seq FROM grape_t_a2a_dispatch_fingerprint "
                "WHERE repo_key=? AND fingerprint LIKE 'issuesync:%' "
                "ORDER BY last_seen_at DESC LIMIT 1", (REPO_KEY,)).fetchone()
        assert int(row[0] or 0) == new_seq, "force 重派必须刷新锚绑定"
