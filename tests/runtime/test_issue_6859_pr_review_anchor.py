"""Issue #6859：逐 (repo, PR) 审查锚点的持久化 / 读写端点 / 复评回退。

覆盖验收关键面：
- upsert 幂等 + 40 位 sha 校验；
- 端点 PUT→GET 往返、缺失 404 明确 error_code；
- 复评锚点解析优先平台表、缺失回退 PR [QA Agent] 评论并记录来源；
- 复评去重在事件链缺失时用平台锚点折叠同 head 派发；
- 建表迁移登记且可重复执行（跨库 DDL 单一事实源）。
"""
import os
import uuid

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.main import app
from src.domains.runtime import pr_review_anchor as anchor
from src.kernel.session_manager import db, db_lock
from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

client = TestClient(app)

HEAD = "a" * 40
OTHER = "b" * 40


def _rk() -> str:
    return f"gitcode:anchor-{uuid.uuid4().hex[:8]}/r"


def _session_tk(repo_key: str) -> str:
    return auth_token.issue_session_token(
        session_key="sess-anchor", repo_key=repo_key, agent_type="qa", user_id=0)


def _headers(repo_key: str) -> dict:
    return {"Authorization": f"Bearer {_session_tk(repo_key)}"}


def _clean(repo_key: str) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_pr_review_anchor WHERE repo_key=?", (repo_key,))
        db.commit()


def test_upsert_idempotent_and_sha_validation():
    rk = _rk()
    _clean(rk)
    first = anchor.upsert_anchor(rk, 7, HEAD, updated_by="t")
    again = anchor.upsert_anchor(rk, "#7", HEAD, updated_by="t")
    assert first["reviewed_head_sha"] == HEAD
    assert again["updated_at"] == first["updated_at"]
    assert again["pr_number"] == 7
    assert again["updated_at"] == first["updated_at"]  # 同输入不刷新时点
    assert again["pr_number"] == 7
    # sha 变化才覆盖
    changed = anchor.upsert_anchor(rk, 7, OTHER, updated_by="t")
    assert changed["reviewed_head_sha"] == OTHER
    assert changed["updated_at"] >= first["updated_at"]
    with pytest.raises(anchor.AnchorInvalid):
        anchor.upsert_anchor(rk, 7, "abc")


def test_route_put_get_roundtrip_and_missing_404():
    rk = _rk()
    _clean(rk)
    missing = client.get("/api/runtime/pr-review-anchor",
                         params={"pr_number": 9}, headers=_headers(rk))
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"]["error_code"] == anchor.ERROR_NOT_FOUND

    put = client.put("/api/runtime/pr-review-anchor", headers=_headers(rk),
                     json={"pr_number": 9, "reviewed_head_sha": HEAD,
                           "anchor_source": "spoofed_source",
                           "updated_by": "spoofed"})
    assert put.status_code == 200, put.text
    assert put.json()["anchor"]["reviewed_head_sha"] == HEAD
    assert put.json()["anchor"]["updated_by"] == "session:qa:sess-anchor"
    # 非管理员不能伪造来源：服务端派生的 platform_anchor 覆盖客户端值
    assert put.json()["anchor"]["anchor_source"] == anchor.SOURCE_PLATFORM

    got = client.get("/api/runtime/pr-review-anchor",
                     params={"pr_number": 9}, headers=_headers(rk))
    assert got.status_code == 200, got.text
    body = got.json()["anchor"]
    assert body["reviewed_head_sha"] == HEAD
    assert body["anchor_source"] == "platform_anchor"

    bad = client.put("/api/runtime/pr-review-anchor", headers=_headers(rk),
                     json={"pr_number": 9, "reviewed_head_sha": "short"})
    assert bad.status_code == 400
    assert bad.json()["detail"]["error_code"] == anchor.ERROR_INVALID


def test_resolve_falls_back_to_pr_comment_source(monkeypatch):
    rk = _rk()
    _clean(rk)
    monkeypatch.setattr(anchor, "_trusted_bot_login", lambda rk: "grape_bot")

    class _FakeClient:
        def list_pr_comments(self, pr_number):
            return [{"user": {"login": "grape_bot"},
                     "body": f"[QA Agent] 已完成审查，被审 head: {HEAD}"}]

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda repo_key: _FakeClient())
    out = anchor.resolve_reviewed_head(rk, 11)
    assert out["reviewed_head_sha"] == HEAD
    assert out["anchor_source"] == anchor.SOURCE_PR_COMMENT
    assert out["from_platform"] is False

    # 平台锚点存在时优先，且不再解析评论
    anchor.upsert_anchor(rk, 11, OTHER)

    def _boom(repo_key):
        raise AssertionError("platform anchor present must not parse PR comments")

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client", _boom)
    out2 = anchor.resolve_reviewed_head(rk, 11)
    assert out2["reviewed_head_sha"] == OTHER
    assert out2["from_platform"] is True


def test_dedupe_uses_platform_anchor_when_events_missing():
    from src.domains.runtime.engine.qa_review_dispatch_guard import (
        REASON_DEDUP_BY_REVIEWED_HEAD, evaluate_reviewed_head_dedupe,
    )
    rk = _rk()
    _clean(rk)
    anchor.upsert_anchor(rk, 13, HEAD)
    out = evaluate_reviewed_head_dedupe(rk, 13, HEAD)
    assert out["fold"] is True
    assert out["reason"] == REASON_DEDUP_BY_REVIEWED_HEAD
    assert out["reviewed_head_sha"] == HEAD
    assert out["anchor_source"] == "platform_anchor"
    assert evaluate_reviewed_head_dedupe(rk, 13, OTHER)["fold"] is False
    # head 已前移（派发锚点不是被审 head 的后代）→ 不折叠
    assert evaluate_reviewed_head_dedupe(rk, 13, OTHER)["fold"] is False
    # 事件缺失时无法用锚点比对轮次：显式新轮 fail-open 放行，不误折叠 r5→r6
    assert evaluate_reviewed_head_dedupe(rk, 13, HEAD, round_number=6)["fold"] is False


def test_upsert_write_failure_uses_write_error(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(anchor.db_registry, "transaction_for", _boom)
    with pytest.raises(anchor.AnchorWriteError) as exc:
        anchor.upsert_anchor(_rk(), 1, HEAD)
    assert not isinstance(exc.value, anchor.AnchorReadError)


def test_dispatch_gate_backfills_anchor_head_and_round(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.engine import qa_review_dispatch_guard as guard

    rk = _rk()
    _clean(rk)
    anchor.upsert_anchor(rk, 15, HEAD, anchor_source=anchor.SOURCE_PLATFORM)
    latest = {"seq": 31, "status": "completed", "result": "历史复审完成",
              "summary": "", "payload": {"pr_number": "15", "context": "历史复审"},
              "idempotency_key": "legacy-key", "round": 5}

    def _find_latest(repo_key, pr, round_number=0, **_kw):
        if round_number and round_number != 5:
            return {}
        return latest

    monkeypatch.setattr(guard, "resolve_live_pr_head", lambda *a, **k: (HEAD, ""))
    monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr", _find_latest)
    monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                        lambda *a, **k: {})
    gate = guard.evaluate_qa_review_dispatch(
        rk, 15, "5", idempotency_key="new-key")
    assert gate["action"] == "dedupe", gate
    assert gate["last_qa_head_sha"] == HEAD
    assert gate["anchor_source"] == anchor.SOURCE_PLATFORM
    markers = guard.qa_review_gate_markers(gate)
    assert markers["_qa_review_anchor_source"] == anchor.SOURCE_PLATFORM
    gate6 = guard.evaluate_qa_review_dispatch(
        rk, 15, "5", idempotency_key="coding-pr15-fix-qa-r6")
    assert gate6["action"] == "allow", gate6
    assert gate6["reason"] == guard.REASON_ROUND_CHANGED, gate6


def test_dispatch_gate_explicit_round_ignores_anchor_when_legacy_latest_has_no_head(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.engine import qa_review_dispatch_guard as guard

    rk = _rk()
    _clean(rk)
    anchor.upsert_anchor(rk, 17, HEAD, anchor_source=anchor.SOURCE_PLATFORM)
    legacy = {"seq": 32, "status": "completed", "result": "历史复审完成",
              "summary": "", "payload": {"pr_number": "17", "context": "历史复审"},
              "idempotency_key": "legacy-key", "round": 0}
    monkeypatch.setattr(guard, "resolve_live_pr_head", lambda *a, **k: (HEAD, ""))
    monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                        lambda *a, **k: legacy)
    monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                        lambda *a, **k: {})
    gate = guard.evaluate_qa_review_dispatch(
        rk, 17, "5", idempotency_key="coding-pr17-fix-qa-r6")
    assert gate["action"] == "allow", gate
    assert gate["reason"] != guard.REASON_SAME_HEAD_DEDUPE, gate
    assert gate["anchor_source"] == anchor.SOURCE_PLATFORM, gate


def test_dispatch_gate_anchor_fallback_without_events_round_aware(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.engine import qa_review_dispatch_guard as guard

    rk = _rk()
    _clean(rk)
    anchor.upsert_anchor(rk, 16, HEAD)
    monkeypatch.setattr(guard, "resolve_live_pr_head", lambda *a, **k: (HEAD, ""))
    monkeypatch.setattr(event_store, "find_latest_qa_event_by_pr",
                        lambda *a, **k: {})
    monkeypatch.setattr(event_store, "find_active_coding_event_by_pr",
                        lambda *a, **k: {})
    gate = guard.evaluate_qa_review_dispatch(rk, 16, "5")
    assert gate["action"] == "dedupe", gate
    assert gate["last_qa_head_sha"] == HEAD
    gate6 = guard.evaluate_qa_review_dispatch(
        rk, 16, "5", idempotency_key="coding-pr16-fix-qa-r6")
    assert gate6["action"] == "allow", gate6
    assert gate6["last_qa_head_sha"] == HEAD


def test_route_put_restricted_to_qa_sre_session_and_derives_source():
    rk = _rk()
    _clean(rk)
    coding = {"Authorization": "Bearer " + auth_token.issue_session_token(
        session_key='sess-coding', repo_key=rk, agent_type='coding', user_id=0)}
    coding = {"Authorization": f"Bearer {auth_token.issue_session_token(
        session_key='sess-coding', repo_key=rk, agent_type='coding', user_id=0)}"}
    denied = client.put("/api/runtime/pr-review-anchor", headers=coding,
                        json={"pr_number": 21, "reviewed_head_sha": HEAD,
                              "anchor_source": "platform_anchor"})
    assert denied.status_code == 403, denied.text
    assert not anchor.read_anchor(rk, 21)

    ok = client.put("/api/runtime/pr-review-anchor", headers=_headers(rk),
                    json={"pr_number": 21, "reviewed_head_sha": HEAD,
                          "anchor_source": "forged"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["anchor"]["anchor_source"] == anchor.SOURCE_PLATFORM


def test_resolve_repo_key_normalizes_bare_and_repo_session_scope():
    from src.domains.runtime.routes.pr_review_anchor import _resolve_repo_key

    assert _resolve_repo_key(
        {"auth_type": "api_key", "id": 1},
        "anchor-unique-owner/repo") == "gitcode:anchor-unique-owner/repo"
    # 用户级裸 owner/repo 补 provider 前缀，与内部 <provider>:owner/repo 约定一致
    assert _resolve_repo_key(
        {"auth_type": "api_key", "id": 1},
        "anchor-unique-owner/repo") == "gitcode:anchor-unique-owner/repo"
    # 会话作用域大小写/provider 不敏感：裸请求按绑定仓平台补齐后判同仓
    assert _resolve_repo_key(
        {"auth_type": "takeover", "repo_key": "GitCode:Anchor-Owner/RepoTarget"},
        "anchor-owner/repotarget") == "gitcode:Anchor-Owner/RepoTarget"


def test_parse_pr_comment_anchor_order_independent(monkeypatch):
    rk = _rk()
    monkeypatch.setattr(anchor, "_trusted_bot_login", lambda rk: "grape_bot")
    old = {"id": 1, "created_at": "2026-12-01T00:00:00Z", "user": {"login": "grape_bot"},
           "body": f"[QA Agent] 被审 head: {'d' * 40}"}
    new = {"id": 2, "created_at": "2026-12-10T00:00:00Z", "user": {"login": "grape_bot"},
           "body": f"[QA Agent] 被审 head: {'c' * 40}"}

    for order in ([old, new], [new, old]):
        class _FakeClient:
            def list_pr_comments(self, pr_number, **_kw):
                return order

        monkeypatch.setattr(
            "src.domains.runtime.vcs.api_client.create_client",
            lambda repo_key: _FakeClient())
        assert anchor._parse_pr_comment_anchor(rk, 31) == "c" * 40


def test_parse_pr_comment_anchor_rejects_forged_comment_author(monkeypatch):
    rk = _rk()
    _clean(rk)
    monkeypatch.setattr(anchor, "_trusted_bot_login", lambda rk: "grape_bot")

    forged = [{"id": 1, "created_at": "2026-12-10T00:00:00Z",
               "user": {"login": "attacker"},
               "body": f"[QA Agent] 被审 head: {HEAD}"}]

    class _FakeClient:
        def list_pr_comments(self, pr_number, **_kw):
            return forged

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda repo_key: _FakeClient())
    assert anchor._parse_pr_comment_anchor(rk, 31) == ""
    out = anchor.resolve_reviewed_head(rk, 31)
    assert out["reviewed_head_sha"] == ""
    assert out["anchor_source"] == ""
    assert out["from_platform"] is False

    from src.domains.runtime.engine.qa_review_dispatch_guard import (
        evaluate_reviewed_head_dedupe,
    )
    _ded = evaluate_reviewed_head_dedupe(rk, 31, HEAD)
    assert _ded["fold"] is not True, _ded


def test_parse_pr_comment_anchor_disabled_without_trusted_bot(monkeypatch):
    rk = _rk()
    _clean(rk)
    monkeypatch.setattr(anchor, "_trusted_bot_login", lambda rk: "")

    class _FakeClient:
        def list_pr_comments(self, pr_number, **_kw):
            return [{"id": 1, "user": {"login": "anyone"},
                     "body": f"[QA Agent] 被审 head: {HEAD}"}]

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda repo_key: _FakeClient())
    assert anchor._parse_pr_comment_anchor(rk, 31) == ""
    assert anchor.resolve_reviewed_head(rk, 31)["reviewed_head_sha"] == ""


def test_migration_registered_and_idempotent():
    import src.api.db_setup as ds
    from src.domains.runtime.migrations import pr_review_anchor_table as mig

    assert any(m.version == mig.VERSION for m in ds._MIGRATIONS)
    mig.create_table()
    mig.create_table()
    mig.create_table()  # IF NOT EXISTS 幂等
    mig.verify_table()


def test_migration_ddl_is_mysql_translatable_and_registered_for_runtime():
    import src.api.db_setup as ds
    from src.domains.runtime.migrations import pr_review_anchor_table as mig
    from src.kernel.mysql_compat import translate_sql

    mysql_ddl = translate_sql(ds._PR_REVIEW_ANCHOR_DDL)
    assert "grape_t_pr_review_anchor" in mysql_ddl
    assert "PRIMARY KEY (repo_key, pr_number)" in mysql_ddl
    assert "AUTOINCREMENT" not in mysql_ddl.upper()
    # 归属 runtime 的登记分支：只由 runtime 域执行，且带后置校验才盖章。
    entry = next(m for m in ds._MIGRATIONS if m.version == mig.VERSION)
    assert entry.domains == ("runtime",)
    assert entry.kind == "safe"
    assert entry.post_check is mig.verify_table


class TestAnchorOnlyDedupeSkipResponse(A2AGuardTestBase):
    def test_anchor_only_dedupe_skip_response_reports_anchor_not_event_reuse(self, monkeypatch):
        from src.domains.runtime.engine import repogit

        client = self._setup()
        pr = "6859001"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_pr_review_anchor WHERE repo_key=?", (REPO_KEY,))
            db.commit()
        anchor.upsert_anchor(REPO_KEY, pr, HEAD, anchor_source=anchor.SOURCE_PLATFORM)

        def _fake(repo_key, pr_number, attempts=1):
            return {"sha": HEAD, "ref": "feat/issue-6859", "reason": ""}

        monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)
        try:
            resp = client.post("/api/a2a", json={
                "agent": "qa",
                "payload": {
                    "repository": "owner/repo",
                    "account": "owner/repo",
                    "issue_number": "5",
                    "pr_number": pr,
                    "context": "首次复审",
                },
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["skipped"] == "qa_review_same_head_duplicate", data
            assert data["duplicate"] is True, data
            assert data["dedupe_kind"] == "platform_anchor", data
            assert data["reuse_event_seq"] == 0, data
            assert data["reuse_conclusion"] is False, data
            assert data["action"] == "dedupe_by_platform_anchor", data
            assert data["anchor_source"] == anchor.SOURCE_PLATFORM, data
            assert data["gate"]["_qa_review_anchor_source"] == anchor.SOURCE_PLATFORM, data
            assert "no completed qa event conclusion is reused" in data["message"].lower(), data
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_t_pr_review_anchor WHERE repo_key=?",
                          (REPO_KEY,))
                db.commit()

    def test_a2a_dispatch_anchor_only_fold_reports_anchor_semantics(self, monkeypatch):
        from src.domains.runtime.event_store import append_event, append_queued_a2a_event
        from src.domains.runtime import a2a_dispatch as dispatch_mod
        from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a

        self._setup()
        pr = "6859003"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_pr_review_anchor WHERE repo_key=?", (REPO_KEY,))
            db.commit()
        anchor.upsert_anchor(REPO_KEY, pr, HEAD, anchor_source=anchor.SOURCE_PLATFORM)
        prior = append_event(
            repo_key=REPO_KEY, event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "prior"},
            status="completed", result="done")

        def _fake_apply(repo_key, seq, agent_name, evt, payload):
            payload["delivery_sha"] = HEAD
            return {"delivery_sha": HEAD}

        monkeypatch.setattr(dispatch_mod, "apply_a2a_sha_authority", _fake_apply)
        monkeypatch.setattr(
            "src.api.a2a_dispatch_idempotency.claim_source_dispatch",
            lambda *a, **k: ("claimed", 0))
        real_dispatch = dispatch_mod.run_a2a_dispatch
        results = []

        def _capture(*args, **kwargs):
            res = real_dispatch(*args, **kwargs)
            results.append(res)
            return res

        monkeypatch.setattr(dispatch_mod, "run_a2a_dispatch", _capture)
        try:
            evt = {"type": "a2a_event", "issue_id": "#5",
                   "payload": {"issue_number": "5", "pr_number": pr,
                               "context": "anchor-only queue review"}}
            qseq = append_queued_a2a_event(
                REPO_KEY, issue_id="#5", agent_type="qa", title="A2A: qa",
                summary="A2A: → qa (queued)",
                payload={"repository": "owner/repo", "account": "owner/repo",
                         "issue_number": "5", "pr_number": pr,
                         "context": "anchor-only queue review", "queued": True,
                         "_a2a_queue": {"existing_seq": prior, "blocking_seqs": [prior],
                                        "dispatch": {"evt": evt}}},
                context_key="issue-6859-anchor-only",
                idempotency_key="issue-6859-anchor-only")
            dispatched = drain_queued_a2a(prior)
            assert dispatched == [qseq]
            assert results, "expected folded dispatch result"
            got = results[0]
            assert got["status"] == "skipped", got
            assert got["dedupe_kind"] == "platform_anchor", got
            assert got["action"] == "dedupe_by_platform_anchor", got
            assert got["reuse_conclusion"] is False, got
            assert got["reuse_event_seq"] == 0, got
            assert got["anchor_source"] == anchor.SOURCE_PLATFORM, got
            assert "no completed qa event conclusion is reused" in got["message"].lower(), got
            with db_lock:
                c = db.cursor()
                row = c.execute("SELECT status, result FROM events WHERE seq=?",
                                (qseq,)).fetchone()
            assert row[0] == "cancelled"
            assert "anchor_source=platform_anchor" in (row[1] or "")
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM grape_t_pr_review_anchor WHERE repo_key=?",
                          (REPO_KEY,))
                db.commit()
