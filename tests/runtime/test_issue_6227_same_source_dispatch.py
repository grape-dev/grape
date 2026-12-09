"""Issue #6227：a2a_event 派发入口同源幂等去重。

覆盖验收：
- 同源键优先级：event seq > a2a 业务去重键，title/summary 不单独作判据；
- 同 Issue + 同源事件已 running/completed → 拦截派发并落 skipped 原因；
- 台账原子占位（同源键并发只有一路 claimed）+ 失败后可回收重派；
- force / reissue 人工语义不被同源闸阻断。
"""
import uuid

from src.kernel.session_manager import db, db_lock


def _repo(tag="same-source"):
    return f"gitcode:issue6227/{tag}-{uuid.uuid4().hex[:8]}"


def _seed_event(repo_key, *, issue_id="#6227", agent="qa", payload=None,
                title="Issue #6227 同源派发", summary="A2A: → qa", status="running",
                idempotency_key=""):
    from src.api.event_store import append_event
    return append_event(
        repo_key=repo_key, event_type="a2a_event", title=title, issue_id=issue_id,
        source="a2a", agent_type=agent, actor="tester", summary=summary,
        payload=payload if payload is not None else {}, status=status,
        idempotency_key=idempotency_key)


def _event_status(repo_key, seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM events WHERE seq=? AND repo_key=?", (seq, repo_key)).fetchone()
    return row[0] if row else ""


def _skips(repo_key, reason="duplicate_same_source"):
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=? AND reason=? "
            "ORDER BY id", (repo_key, reason)).fetchall()


class TestSourceDispatchKey:
    def test_event_seq_has_priority_over_business_key(self):
        from src.api.a2a_dispatch_idempotency import compute_source_dispatch_key
        repo = _repo("key")
        a = compute_source_dispatch_key(repo, "6227", "qa",
                                        {"source_seq": 10, "idempotency_key": "a"})
        b = compute_source_dispatch_key(repo, "6227", "qa",
                                        {"source_seq": 10, "idempotency_key": "b"})
        assert a and a == b and a.startswith("a2asrc:")
        c = compute_source_dispatch_key(repo, "6227", "qa", {"source_seq": 11})
        assert c != a

    def test_business_key_fallback_without_source_seq(self):
        from src.api.a2a_dispatch_idempotency import compute_source_dispatch_key
        repo = _repo("biz")
        a = compute_source_dispatch_key(repo, "6227", "qa", {"idempotency_key": "k1"})
        b = compute_source_dispatch_key(repo, "6227", "qa", {"idempotency_key": "k1"})
        c = compute_source_dispatch_key(repo, "6227", "qa", {"idempotency_key": "k2"})
        assert a and a == b and a != c

    def test_title_summary_alone_is_not_a_dedup_key(self):
        from src.api.a2a_dispatch_idempotency import compute_source_dispatch_key
        repo = _repo("title")
        # 无 source seq、无业务去重键 → 不判定同源（title/summary 不单独作判据）。
        assert compute_source_dispatch_key(
            repo, "6227", "qa", {"context": "identical body"}) == ""


class TestSourceDispatchClaim:
    def test_same_source_concurrently_claims_only_once(self):
        from src.api.a2a_dispatch_idempotency import claim_source_dispatch
        repo = _repo("claim")
        payload = {"source_seq": 4242}
        s1 = _seed_event(repo, payload=payload)
        s2 = _seed_event(repo, payload=payload)
        assert claim_source_dispatch(repo, "6227", "qa", payload, s1)[0] == "claimed"
        kind, info = claim_source_dispatch(repo, "6227", "qa", payload, s2)
        assert kind == "duplicate", (kind, info)
        assert int(info.get("seq") or 0) == s1, info

    def test_claim_and_bind_are_single_transaction(self):
        from src.api.a2a_dispatch_idempotency import claim_source_dispatch
        repo = _repo("atomic")
        payload = {"source_seq": 4243}
        s1 = _seed_event(repo, payload=payload)
        assert claim_source_dispatch(repo, "6227", "qa", payload, s1)[0] == "claimed"
        # 台账行在 claim 事务内即绑定真实 seq/status=running，无 event_seq=0 空占位。
        with db_lock:
            row = db.cursor().execute(
                "SELECT event_seq, status FROM grape_t_a2a_dispatch_fingerprint "
                "WHERE repo_key=?", (repo,)).fetchone()
        assert row and int(row[0] or 0) == s1, row
        assert str(row[1] or "") == "running", row

    def test_self_event_reentry_is_duplicate_not_claimed(self):
        from src.api.a2a_dispatch_idempotency import claim_source_dispatch
        repo = _repo("selfdup")
        payload = {"source_seq": 4244}
        s1 = _seed_event(repo, payload=payload)
        assert claim_source_dispatch(repo, "6227", "qa", payload, s1)[0] == "claimed"
        # 同一事件 seq 再次到达 → 台账指向自身，按 duplicate 拦截，不重复起会话。
        kind, info = claim_source_dispatch(repo, "6227", "qa", payload, s1)
        assert kind == "duplicate", (kind, info)
        assert int(info.get("seq") or 0) == s1, info

    def test_entry_payload_without_key_is_no_key_without_stored_read(self):
        from src.api.a2a_dispatch_idempotency import claim_source_dispatch
        repo = _repo("nostored")
        s1 = _seed_event(repo, payload={"source_seq": 7777})
        # 派发入口 payload 未带同源键 → no_key 放行（不回读 events 兜底）。
        assert claim_source_dispatch(repo, "6227", "qa", {}, s1) == ("no_key", 0)

    def test_failed_bound_event_releases_claim(self):
        from src.api.a2a_dispatch_idempotency import claim_source_dispatch
        from src.api.event_store import update_event_status
        repo = _repo("reclaim")
        payload = {"source_seq": 5150}
        s1 = _seed_event(repo, payload=payload)
        s2 = _seed_event(repo, payload=payload)
        assert claim_source_dispatch(repo, "6227", "qa", payload, s1)[0] == "claimed"
        update_event_status(s1, "failed", result="agent crashed")
        assert claim_source_dispatch(repo, "6227", "qa", payload, s2)[0] == "claimed"


def _patch_dispatch(monkeypatch):
    """把 run_a2a_dispatch 的引擎/入队重活替换为可控假派发。"""
    import src.api.a2a_dispatch as ad
    monkeypatch.setattr(ad, "apply_a2a_sha_authority", lambda *a, **k: None)
    monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
    monkeypatch.setattr("src.api.event_store.find_terminal_event_replay",
                        lambda *a, **k: {})
    monkeypatch.setattr("src.api.event_store.is_event_reissue",
                        lambda *a, **k: False)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.resolve_directive_engine",
        lambda *a, **k: {"hit": False})
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "",
                                  "pool_explicit": 0}, None))
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: 1)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.engine_name",
        lambda *a, **k: "opencode")
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.runtime_execution_kind",
        lambda *a, **k: "queue_remote")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
        lambda *a, **k: "t_fake_6227")


class TestRunA2ADispatchSameSource:
    def test_second_same_source_event_is_skipped_and_audited(self, monkeypatch):
        _patch_dispatch(monkeypatch)
        from src.api.a2a_dispatch import run_a2a_dispatch
        repo = _repo("dispatch")
        payload = {"issue_number": "6227", "source_seq": 9001, "context": "同一源事件"}
        s1 = _seed_event(repo, payload=payload)
        s2 = _seed_event(repo, payload=payload)

        first = run_a2a_dispatch(repo, s1, "qa", {"payload": payload},
                                 issue_number="6227")
        assert first.get("status") == "ok", first
        assert first.get("seq") == s1, first

        second = run_a2a_dispatch(repo, s2, "qa", {"payload": payload},
                                  issue_number="6227")
        assert second.get("status") == "skipped", second
        assert second.get("skipped") == "duplicate_same_source", second
        assert second.get("dup_of") == s1, second
        assert second.get("dedup_reason") == "same_source", second

        assert _event_status(repo, s1) == "running"
        assert _event_status(repo, s2) == "skipped"
        skips = _skips(repo)
        assert skips, "duplicate same-source dispatch must be audited"
        assert f"existing_seq={s1}" in skips[-1][1]

    def test_force_bypasses_same_source_guard(self, monkeypatch):
        _patch_dispatch(monkeypatch)
        from src.api.a2a_dispatch import run_a2a_dispatch
        repo = _repo("force")
        payload = {"issue_number": "6227", "source_seq": 9100}
        s1 = _seed_event(repo, payload=payload)
        s2 = _seed_event(repo, payload=payload)
        assert run_a2a_dispatch(repo, s1, "qa", {"payload": payload},
                                issue_number="6227").get("status") == "ok"
        forced = run_a2a_dispatch(repo, s2, "qa", {"payload": payload},
                                  issue_number="6227", force=True)
        assert forced.get("skipped") != "duplicate_same_source", forced
        assert _event_status(repo, s2) != "skipped"

    def test_no_source_key_does_not_block_identical_titles(self, monkeypatch):
        _patch_dispatch(monkeypatch)
        from src.api.a2a_dispatch import run_a2a_dispatch
        repo = _repo("nokey")
        # 复现事故形态（seq=190363/190364）：仅同 title/summary/created_at，
        # payload 无 source_seq / idempotency_key / dispatch_fingerprint。
        # 无同源键 → 本闸 no-op，两条均放行（title/summary 不单独作判据）。
        payload = {"issue_number": "6227"}
        s1 = _seed_event(repo, payload=payload, title="事故同源标题", summary="A2A: → qa")
        s2 = _seed_event(repo, payload=payload, title="事故同源标题", summary="A2A: → qa")
        r1 = run_a2a_dispatch(repo, s1, "qa", {"payload": payload},
                              issue_number="6227")
        r2 = run_a2a_dispatch(repo, s2, "qa", {"payload": payload},
                              issue_number="6227")
        assert r1.get("skipped") != "duplicate_same_source", r1
        assert r2.get("skipped") != "duplicate_same_source", r2
        assert _skips(repo) == [], "no-source-key shape must not fabricate a same-source dedup"