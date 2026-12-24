"""Issue #7290：target_base_sha_unresolved 派发 fail-closed + 同 Issue 派发互斥。

覆盖验收路径：
- 基线不可解析 → 派发在建会话前阻断，事件落 failed/failure_info 并带原因码；
- 真实 ``apply_a2a_sha_authority`` 解析失败把 unresolved 写回卡片后闸门阻断，
  重新解析成功写回 sha 后放行并只产生单个会话；
- 同 Issue 已有一条 coding 派发在跑 → 后到者 skipped=duplicate_dispatch_inflight
  并指向在跑会话，不产生第二个会话（含高 seq 先跑、低 seq 后补派的乱序）。
"""
import uuid

from src.kernel.session_manager import db, db_lock


def _repo(tag="issue7290"):
    return f"gitcode:issue7290/{tag}-{uuid.uuid4().hex[:8]}"


def _seed_event(repo_key, *, issue_id="#7290", agent="coding", payload=None,
                status="running"):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=repo_key, event_type="a2a_event", title="Issue #7290 dispatch",
        issue_id=issue_id, source="a2a", agent_type=agent, actor="tester",
        summary="A2A: → coding",
        payload=payload if payload is not None else {}, status=status)


def _event_row(repo_key, seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, failure_info FROM events WHERE seq=? AND repo_key=?",
            (seq, repo_key)).fetchone()


def _skips(repo_key, reason):
    with db_lock:
        return db.cursor().execute(
            "SELECT detail FROM event_skipped WHERE repo_key=? AND reason=? ORDER BY id",
            (repo_key, reason)).fetchall()


def _dispatch(repo, seq, payload, **kwargs):
    from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
    return run_a2a_dispatch(repo, seq, "coding", {"payload": payload},
                            issue_number="7290", **kwargs)


class TestBaseShaGate:
    def test_unresolved_card_blocks_before_session(self, patch_dispatch):
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        repo = _repo("unresolved")
        payload = {"issue_number": "7290", "context": "coding card",
                   "target_base_sha_unresolved": True,
                   "target_base_sha_error": "vcs_unreachable",
                   "target_base_ref": "weekly-mys"}
        seq = _seed_event(repo, payload=payload)

        res = _dispatch(repo, seq, payload)
        assert res.get("status") == "failed", res
        assert res.get("error_code") == "target_base_sha_unresolved", res
        assert enqueued == [], "阻断后不得建会话"
        row = _event_row(repo, seq)
        assert row is not None and row[0] == "failed", row
        assert "target_base_sha_unresolved" in (row[2] or ""), row
        assert "target_base_sha_unresolved" in (row[1] or ""), row

    def test_resolved_card_is_not_blocked(self, patch_dispatch):
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        repo = _repo("resolved")
        payload = {"issue_number": "7290", "context": "coding card",
                   "target_base_sha": "a" * 40}
        seq = _seed_event(repo, payload=payload)

        res = _dispatch(repo, seq, payload)
        assert res.get("status") == "ok", res
        assert len(enqueued) == 1, enqueued

    def test_undeclared_base_is_not_blocked(self, patch_dispatch):
        """未声明目标分支（target_branch_unresolved）不是「已知基线解析失败」，
        不拦下正常派发；只对已声明基线的解析失败 fail-closed。"""
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        repo = _repo("nobase")
        payload = {"issue_number": "7290", "context": "coding card",
                   "target_base_sha_unresolved": True,
                   "target_base_sha_error": "target_branch_unresolved"}
        seq = _seed_event(repo, payload=payload)

        res = _dispatch(repo, seq, payload)
        assert res.get("status") == "ok", res
        assert enqueued == [1], "未声明基线的卡片不应被基线闸阻断"

    def test_undeclared_branch_resolved_card_is_not_blocked(self, patch_dispatch):
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        from src.domains.runtime.engine.a2a_sha_authority import (
            build_sha_authority_payload,
        )

        fields = build_sha_authority_payload(
            "coding card", "", "gitcode:issue7290/nobase2", "coding",
            capture_base=True, target_branch="",
            open_pr_resolver=lambda repo_key, issue_number: {},
            default_branch_resolver=lambda repo_key: "main")
        assert fields["target_base_sha_error"] == "target_branch_unresolved"
        payload = {"issue_number": "7290", **fields}
        repo = _repo("nobase2")
        seq = _seed_event(repo, payload=payload)

        res = _dispatch(repo, seq, payload)
        assert res.get("status") == "ok", res
        assert enqueued == [1], "未声明基线的解析结果不应被基线闸阻断"

    def test_non_coding_agent_is_not_blocked_by_base_gate(self, patch_dispatch):
        """qa 等非建 PR 卡不因 base 解析失败被拦（避免误伤正常移交）。"""
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch

        repo = _repo("noncoding")
        payload = {"issue_number": "7290", "context": "qa card",
                   "target_base_sha_unresolved": True,
                   "target_base_sha_error": "vcs_unreachable",
                   "target_base_ref": "weekly-mys"}
        seq = _seed_event(repo, agent="qa", payload=payload)

        res = run_a2a_dispatch(repo, seq, "qa", {"payload": payload},
                               issue_number="7290")
        assert res.get("status") == "ok", res
        assert enqueued == [1], "非 coding 卡不应被基线闸阻断"

    def test_real_apply_unresolved_then_resolved(self, monkeypatch, patch_dispatch):
        """不 stub apply：解析失败 → 真实 apply 写 unresolved → 闸门阻断；
        重新解析成功 → apply 写回 sha → 放行，只产生单个会话。"""
        enqueued = []
        patch_dispatch(enqueued=enqueued, stub_apply=False)
        calls = {"n": 0}

        def _fake_build(context, pr_number, repo_key, agent_name, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"context": context, "target_base_sha": "",
                        "target_base_sha_unresolved": True,
                        "target_base_sha_error": "vcs_unreachable"}
            return {"context": context, "target_base_sha": "d" * 40,
                    "target_base_sha_unresolved": False}

        monkeypatch.setattr(
            "src.domains.runtime.engine.a2a_sha_authority.build_sha_authority_payload",
            _fake_build)

        repo = _repo("apply")
        blocked_payload = {"issue_number": "7290", "context": "coding card",
                           "target_base_ref": "weekly-mys"}
        retry_payload = {"issue_number": "7290", "context": "coding card",
                         "target_base_ref": "weekly-mys"}
        blocked_seq = _seed_event(repo, payload=blocked_payload)
        retry_seq = _seed_event(repo, payload=retry_payload)

        blocked = _dispatch(repo, blocked_seq, blocked_payload)
        assert blocked.get("status") == "failed", blocked
        assert blocked.get("error_code") == "target_base_sha_unresolved", blocked
        assert enqueued == [], "解析失败时 apply 写回的 unresolved 应被闸门拦下"

        retry = _dispatch(repo, retry_seq, retry_payload)
        assert retry.get("status") == "ok", retry
        assert enqueued == [1], "解析成功后重派只产生单个会话"
        assert _event_row(repo, blocked_seq)[0] == "failed"


class TestIssueDispatchLease:
    def test_second_inflight_coding_dispatch_is_skipped_and_audited(
            self, patch_dispatch):
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        repo = _repo("lease")
        payload = {"issue_number": "7290", "context": "coding card",
                   "target_base_sha": "b" * 40}
        s1 = _seed_event(repo, payload=payload)
        s2 = _seed_event(repo, payload=payload)

        first = _dispatch(repo, s1, payload)
        assert first.get("status") == "ok", first
        second = _dispatch(repo, s2, payload)
        assert second.get("status") == "skipped", second
        assert second.get("skipped") == "duplicate_dispatch_inflight", second
        assert second.get("existing_seq") == s1, second
        assert second.get("dup_of") == s1, second
        assert len(enqueued) == 1, "同一 Issue 只允许一个 coding 会话"
        assert _event_row(repo, s2)[0] == "skipped"
        skips = _skips(repo, "duplicate_dispatch_inflight")
        assert skips and f"existing_seq={s1}" in skips[-1][0], skips

    def test_late_lower_seq_yields_to_running_higher_seq(self, patch_dispatch):
        """乱序/补派：高 seq 先拿到会话，低 seq 随后派发也必须让位（≤1 会话）。"""
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        repo = _repo("reorder")
        payload = {"issue_number": "7290", "context": "coding card",
                   "target_base_sha": "e" * 40}
        low = _seed_event(repo, payload=payload)
        high = _seed_event(repo, payload=payload)

        first = _dispatch(repo, high, payload)
        assert first.get("status") == "ok", first
        late = _dispatch(repo, low, payload)
        assert late.get("status") == "skipped", late
        assert late.get("skipped") == "duplicate_dispatch_inflight", late
        assert late.get("existing_seq") == high, late
        assert len(enqueued) == 1, "高 seq 在跑时低 seq 补派不得再建会话"

    def test_redispatch_after_base_resolved_yields_single_session(
            self, patch_dispatch):
        enqueued = []
        patch_dispatch(enqueued=enqueued)
        repo = _repo("redispatch")
        blocked_payload = {"issue_number": "7290", "context": "coding card",
                           "target_base_ref": "weekly-mys",
                           "target_base_sha_unresolved": True,
                           "target_base_sha_error": "vcs_unreachable"}
        resolved_payload = {"issue_number": "7290", "context": "coding card",
                            "target_base_sha": "c" * 40}
        blocked_seq = _seed_event(repo, payload=blocked_payload)
        retry_seq = _seed_event(repo, payload=resolved_payload)

        blocked = _dispatch(repo, blocked_seq, blocked_payload)
        assert blocked.get("status") == "failed", blocked
        retry = _dispatch(repo, retry_seq, resolved_payload)
        assert retry.get("status") == "ok", retry
        assert retry.get("seq") == retry_seq, retry
        assert enqueued == [1], "重派仅产生单个会话"
        assert _event_row(repo, blocked_seq)[0] == "failed"
        assert _event_row(repo, retry_seq)[0] != "skipped"