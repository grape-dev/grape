# -*- coding: utf-8 -*-
"""Issue #6072：bot 自身评论回灌为 issue_comment / 空转回执链回归。

覆盖：
- 作者过滤：评论作者是平台 bot 账号时事件在 L1 判 skip（不依赖正文 ``[Role Agent]``
  前缀，也不把 Issue 作者误当评论作者）；
- 阶段过滤：评论在无活跃 Issue 阶段时不回退上游 vod（不补建 vod 阶段、不派发）；
- 增量校验：评论内容 + Issue 阶段/状态未变化时判无增量并留 skip 原因；阶段/内容变化放行；
- seq 口径：跨段引用只认同仓库 live events 表序号。
"""
import json
import os
import sys

import pytest

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

RK = "gitcode:test/i6072"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i6072%'",
            "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i6072%'",
            "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i6072%'",
            "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i6072%'",
            "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i6072%'",
            "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i6072%'",
        ):
            c.execute(sql)
        db.commit()


def _note_payload(note, author="alice", num=5, cid=6072001):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i6072"},
        "object_attributes": {"noteable_type": "Issue", "iid": num, "note": note,
                              "id": cid, "noteable_iid": num},
        "issue": {"iid": num, "number": num},
        "user": {"username": author},
    }


def _skipped_reasons():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        rows = db.cursor().execute(
            "SELECT reason FROM event_skipped WHERE repo_key=?", (RK,)).fetchall()
    return [r[0] for r in rows]


def _comment_events():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        return db.cursor().execute(
            "SELECT seq FROM events WHERE repo_key=? AND event_type='issue_comment'",
            (RK,)).fetchall()


class TestBotCommentAuthorFilter:
    def test_bot_author_without_prefix_is_skipped(self, monkeypatch):
        from src.api import event_rule as er
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        d = er.evaluate_event_action("issue_comment", _note_payload("任务已完成", author="grape_bot"))
        assert d["decision"] == "skip", d
        assert d["reason"] == "bot_self_comment:grape_bot", d
        assert d["self_generated"] is True

    def test_human_author_not_filtered(self, monkeypatch):
        from src.api import event_rule as er
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        d = er.evaluate_event_action("issue_comment", _note_payload("请看一下这个报错"))
        assert not str(d.get("reason", "")).startswith("bot_self_comment"), d

    def test_issue_author_is_not_comment_author(self, monkeypatch):
        """评论无自身作者时不得回退到 Issue 作者（否则 bot 评论被误记成人类）。"""
        from src.api import event_rule as er
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        payload = {
            "object_attributes": {"note": "无作者字段"},
            "issue": {"user": {"username": "grape_bot"}},
        }
        assert er.extract_comment_author(payload) == ""
        d = er.evaluate_event_action("issue_comment", payload)
        assert not str(d.get("reason", "")).startswith("bot_self_comment"), d

    def test_agent_prefix_still_filtered(self, monkeypatch):
        from src.api import event_rule as er
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames", lambda: [])
        d = er.evaluate_event_action("issue_comment", _note_payload("[Coding Agent] 完成"))
        assert d["decision"] == "skip"
        assert d["reason"].startswith("agent_self_comment_prefix:")

    def test_bot_author_via_user_name_is_skipped(self, monkeypatch):
        """仅带 user_name 的 GitCode note（无 user 对象）也必须按 bot 作者过滤。"""
        from src.api import event_rule as er
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        payload = {"user_name": "grape_bot",
                   "object_attributes": {"note": "任务已完成"}}
        assert er.extract_comment_author(payload) == "grape_bot"
        d = er.evaluate_event_action("issue_comment", payload)
        assert d["decision"] == "skip", d
        assert d["reason"] == "bot_self_comment:grape_bot", d

    def test_human_user_name_not_filtered(self, monkeypatch):
        from src.api import event_rule as er
        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        payload = {"user_name": "alice", "object_attributes": {"note": "请看一下"}}
        d = er.evaluate_event_action("issue_comment", payload)
        assert not str(d.get("reason", "")).startswith("bot_self_comment"), d

    def test_bot_names_passed_in_skip_requery(self, monkeypatch):
        """调用方已传 bot 名单时不再查库（热路径复用，Issue #6072 复审）。"""
        from src.api import event_rule as er

        def _boom():
            raise AssertionError("should not query bot usernames when provided")

        monkeypatch.setattr("src.domains.mgmt.user.db.get_all_bot_usernames", _boom)
        d = er.evaluate_event_action(
            "issue_comment", _note_payload("任务已完成", author="grape_bot"),
            bot_usernames={"grape_bot"})
        assert d["decision"] == "skip", d
        assert d["reason"] == "bot_self_comment:grape_bot"


class TestNoActiveStageRouting:
    def test_issue_comment_without_stage_not_routed_to_vod(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_issue_stage_agent
        payload = {"issue": {"number": 5}, "object_attributes": {"iid": 5, "number": 5}}
        assert _resolve_issue_stage_agent(RK, "issue_comment", payload, "issue") == ""

    def test_pipeline_records_no_active_stage_skip(self, monkeypatch):
        from src.domains.runtime.pipeline import event_pipeline as ep
        _clean()
        monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.public.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        raw = json.dumps(_note_payload("请确认一下进度", author="alice", cid=6072011)).encode()
        ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                        account="test/i6072", repo_key_override="test/i6072")
        assert "no_active_stage" in _skipped_reasons()
        assert _comment_events() == []


class TestCommentIncrementGuard:
    def _seed_stage(self, stage="coding", status="processing", num=5):
        from src.api.session_store import set_issue_stage
        from src.kernel.session_manager import db, db_lock
        set_issue_stage(RK, f"#{num}", stage, stage)
        with db_lock:
            db.cursor().execute(
                "UPDATE issue SET status=? WHERE repo_key=? AND issue_number=?",
                (status, RK, num))
            db.commit()

    def _store_prev(self, fp, note="状态同步", num=5, status="pending"):
        from src.domains.runtime.event_store import append_event
        append_event(RK, "issue_comment", issue_id=f"#{num}", agent_type="coding",
                     payload={"_comment_increment": fp, "object_attributes": {"note": note}},
                     status=status)

    def test_same_content_and_state_is_no_increment(self):
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        self._seed_stage()
        payload = _note_payload("状态同步")
        fp = comment_increment_fingerprint(RK, "#5", "issue_comment", "coding", payload)
        self._store_prev(fp)
        out = evaluate_comment_increment(RK, "#5", "issue_comment", "coding", payload)
        assert out["skip"] is True, out
        assert out["reason"] == "comment_no_increment"

    def test_stage_change_is_increment(self):
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        self._seed_stage(stage="coding")
        payload = _note_payload("状态同步")
        fp = comment_increment_fingerprint(RK, "#5", "issue_comment", "coding", payload)
        self._store_prev(fp)
        self._seed_stage(stage="qa")
        out = evaluate_comment_increment(RK, "#5", "issue_comment", "coding", payload)
        assert out["skip"] is False, out

    def test_content_change_is_increment(self):
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        self._seed_stage()
        self._store_prev(
            comment_increment_fingerprint(RK, "#5", "issue_comment", "coding",
                                          _note_payload("状态同步")),
            note="状态同步")
        out = evaluate_comment_increment(
            RK, "#5", "issue_comment", "coding", _note_payload("发现新报错"))
        assert out["skip"] is False, out

    def test_first_comment_always_increment(self):
        from src.domains.runtime.pipeline.comment_increment import evaluate_comment_increment
        _clean()
        self._seed_stage()
        out = evaluate_comment_increment(
            RK, "#5", "issue_comment", "coding", _note_payload("首次反馈"))
        assert out["skip"] is False, out

    def test_failed_dispatch_does_not_block_retry(self):
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        self._seed_stage()
        payload = _note_payload("状态同步")
        self._store_prev(
            comment_increment_fingerprint(RK, "#5", "issue_comment", "coding", payload),
            status="failed")
        out = evaluate_comment_increment(RK, "#5", "issue_comment", "coding", payload)
        assert out["skip"] is False, out

    def test_different_actor_same_text_is_increment(self):
        """不同人发相同文本是各自的新业务动作，不能互相吞并（Issue #6072 复审）。"""
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        self._seed_stage()
        payload = _note_payload("请确认一下进度")
        self._store_prev(
            comment_increment_fingerprint(RK, "#5", "issue_comment", "coding", payload,
                                          actor="alice"))
        out = evaluate_comment_increment(RK, "#5", "issue_comment", "coding", payload,
                                         actor="bob")
        assert out["skip"] is False, out

    def test_same_actor_same_text_still_no_increment(self):
        """同一人同内容同阶段/状态仍判无增量（压制同一 Agent 的回执回声）。"""
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        self._seed_stage()
        payload = _note_payload("状态同步")
        fp = comment_increment_fingerprint(RK, "#5", "issue_comment", "coding", payload,
                                           actor="grape_bot")
        self._store_prev(fp)
        out = evaluate_comment_increment(RK, "#5", "issue_comment", "coding", payload,
                                         actor="grape_bot")
        assert out["skip"] is True, out


class TestCommentIncrementDbClock:
    """Issue #6072 复审：增量窗口 cutoff 必须按存储层时间口径（db_now_str）生成。"""

    def test_recent_rows_uses_db_wall_clock_cutoff(self, monkeypatch):
        from src.domains.runtime.pipeline import comment_increment as ci
        calls = {}

        def _fake_db_now(offset=0):
            calls["offset"] = offset
            calls["invoked"] = True
            return "2000-01-01 00:00:00"

        monkeypatch.setattr("src.kernel.time_utils.db_now_str", _fake_db_now)
        _clean()
        ci._recent_event_rows(RK, "#5", "issue_comment", "coding", 86400)
        assert calls.get("invoked") is True, "cutoff 必须走 db_now_str（非 datetime.now(utc)）"
        assert calls.get("offset") == -86400, calls

    def test_snapshot_read_failure_does_not_skip(self):
        """权威读口失败时快照不可信，必须放行而非误判无增量（Issue #6072 复审）。"""
        from src.domains.runtime.pipeline.comment_increment import (
            comment_increment_fingerprint, evaluate_comment_increment)
        _clean()
        TestCommentIncrementGuard()._seed_stage()
        payload = _note_payload("状态同步")
        fp = comment_increment_fingerprint(RK, "#5", "issue_comment", "coding", payload)
        TestCommentIncrementGuard()._store_prev(fp)
        orig = __import__("src.api.session_store", fromlist=["get_issue_stage_read"]).get_issue_stage_read
        import src.api.session_store as ss
        ss.get_issue_stage_read = lambda rk, i: (None, True)
        try:
            out = evaluate_comment_increment(RK, "#5", "issue_comment", "coding", payload)
        finally:
            ss.get_issue_stage_read = orig
        assert out["skip"] is False, out
        assert out["fingerprint"].get("snapshot_ready") is False, out


class TestPipelineCommentIncrementIntegration:
    """验收 (c) 集成路径：run_pipeline 的增量拦截与指纹落库（非仅 helper 单测）。"""

    def _seed_stage(self, stage="coding", status="processing", num=5):
        from src.api.session_store import set_issue_stage
        from src.kernel.session_manager import db, db_lock
        set_issue_stage(RK, f"#{num}", stage, stage)
        with db_lock:
            db.cursor().execute(
                "UPDATE issue SET status=? WHERE repo_key=? AND issue_number=?",
                (status, RK, num))
            db.commit()

    def _run(self, monkeypatch, note, cid=6072101, author="alice"):
        from src.domains.runtime.pipeline import event_pipeline as ep
        monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.public.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        raw = json.dumps(_note_payload(note, author=author, cid=cid)).encode()
        return ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                               account="test/i6072", repo_key_override="test/i6072")

    def _event_payloads(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            rows = db.cursor().execute(
                "SELECT payload FROM events WHERE repo_key=? AND event_type='issue_comment'",
                (RK,)).fetchall()
        return [json.loads(r[0]) for r in rows if r and r[0]]

    def test_dispatch_persists_comment_increment_fingerprint(self, monkeypatch):
        _clean()
        self._seed_stage()
        out = self._run(monkeypatch, "请确认一下进度", cid=6072111)
        assert out.get("skipped", "") == "", out
        payloads = self._event_payloads()
        assert payloads, "放行派发必须落评论事件"
        meta = payloads[-1].get("_comment_increment") or {}
        assert meta.get("digest"), payloads[-1]

    def test_repeat_same_comment_skipped_as_comment_no_increment(self, monkeypatch):
        _clean()
        self._seed_stage()
        first = self._run(monkeypatch, "状态同步", cid=6072121)
        assert first.get("skipped", "") == "", first
        before = len(self._event_payloads())
        second = self._run(monkeypatch, "状态同步", cid=6072122)
        assert second.get("skipped") == "comment_no_increment", second
        assert "comment_no_increment" in _skipped_reasons()
        assert len(self._event_payloads()) == before, "无增量不得新增评论事件"


    def test_bot_author_comment_not_persisted(self, monkeypatch):
        """验收 (a) 集成路径：run_pipeline 对 bot 自身评论不落 events（非仅 helper 单测）。

        构造「评论作者=bot、webhook 操作者=托管人」的真实形态（user-token 仓回执），
        actor 判定为人类、不触发 self_loop，必须由作者过滤在 L1 拦下。
        """
        from src.domains.runtime.pipeline import event_pipeline as ep
        _clean()
        self._seed_stage()
        monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.public.get_all_bot_usernames",
                            lambda: ["grape_bot"])
        payload = _note_payload("任务已完成", author="alice", cid=6072131)
        payload["object_attributes"]["author"] = {"username": "grape_bot"}
        raw = json.dumps(payload).encode()
        out = ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                              account="test/i6072", repo_key_override="test/i6072")
        assert out.get("skipped", "") == "", out
        assert any(r.startswith("bot_self_comment:grape_bot") for r in _skipped_reasons()), \
            _skipped_reasons()
        assert self._event_payloads() == []
        assert _comment_events() == []


class TestA2AEndpointSeqScopeIntegration:
    """验收 (d) 集成路径：a2a_endpoint 的 ref/source seq 归一与 scope 写入。"""

    A2A_RK = "gitcode:test/i6072"
    A2A_REPO = "test/i6072"

    def _seed(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (self.A2A_RK,))
            c.execute("DELETE FROM issue WHERE repo_key=?", (self.A2A_RK,))
            c.execute("INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                      "VALUES (?,?,?,?)", (self.A2A_RK, "test", "i6072", self.A2A_REPO))
            c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, "
                      "scene_id, carried_context) VALUES (0,'',?,?, 'processing','','')",
                      (self.A2A_RK, 5))
            db.commit()

    def _seed_source_task(self, session_key, live_seq):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (session_key,))
            c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
                      "repo_key, agent_type, prompt, status) VALUES (?,?,?,?,?,?,?,?)",
                      (session_key, "sess-1", 0, live_seq, self.A2A_RK, "coding", "",
                       "completed"))
            db.commit()

    def test_non_live_source_seq_normalized_to_live_ref(self, monkeypatch):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.runtime.event_store import append_event
        from src.kernel.auth_sdk.auth_token import issue_session_token
        from src.kernel.session_manager import db, db_lock

        _clean()
        self._seed()
        live_seq = append_event(self.A2A_RK, "issue_comment", issue_id="#5",
                                agent_type="coding", status="completed")
        assert live_seq > 0
        session_key = "sess-i6072-seq"
        self._seed_source_task(session_key, live_seq)
        token = issue_session_token(session_key=session_key, repo_key=self.A2A_RK,
                                    agent_type="coding")
        monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token",
                            lambda self, rk: "")
        body = {
            "agent": "coding",
            "payload": {
                "repository": self.A2A_REPO, "account": "alice",
                "issue_number": "5", "context": "seq scope integration",
                # 调用方自报源段 seq 落在 archive 域（非 live）→ 应被归一
                "source_event_seq": 38001,
            },
        }
        resp = TestClient(app).post(
            "/api/a2a", json=body,
            headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT payload FROM events WHERE repo_key=? AND event_type='a2a_event' "
                "ORDER BY seq DESC LIMIT 1", (self.A2A_RK,)).fetchone()
        assert row and row[0], "a2a 派发必须落事件"
        payload = json.loads(row[0])
        assert payload.get("ref_seq") == live_seq, payload
        assert payload.get("source_seq") == live_seq, payload
        assert payload.get("ref_seq_scope") == "live", payload
        assert payload.get("source_seq_scope") == "live", payload


    def _post_and_payload(self, monkeypatch, session_key, source_seq, token):
        from fastapi.testclient import TestClient
        from src.api.main import app
        body = {
            "agent": "coding",
            "payload": {
                "repository": self.A2A_REPO, "account": "alice",
                "issue_number": "5", "context": "seq scope integration",
                "source_event_seq": source_seq,
            },
        }
        resp = TestClient(app).post(
            "/api/a2a", json=body,
            headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT payload FROM events WHERE repo_key=? AND event_type='a2a_event' "
                "ORDER BY seq DESC LIMIT 1", (self.A2A_RK,)).fetchone()
        assert row and row[0], "a2a 派发必须落事件"
        return json.loads(row[0])

    def test_non_live_ref_normalized_to_live_source(self, monkeypatch):
        """ref 非 live、source live → ref 归一为 source（非静默覆盖，留日志）。"""
        from src.domains.runtime.event_store import append_event
        from src.kernel.auth_sdk.auth_token import issue_session_token

        _clean()
        self._seed()
        live_seq = append_event(self.A2A_RK, "issue_comment", issue_id="#5",
                                agent_type="coding", status="completed")
        session_key = "sess-i6072-ref-nonlive"
        self._seed_source_task(session_key, 38001)
        token = issue_session_token(session_key=session_key, repo_key=self.A2A_RK,
                                    agent_type="coding")
        monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token",
                            lambda self, rk: "")
        payload = self._post_and_payload(monkeypatch, session_key, live_seq, token)
        assert payload.get("ref_seq") == live_seq, payload
        assert payload.get("source_seq") == live_seq, payload
        assert payload.get("ref_seq_scope") == "live", payload
        assert payload.get("source_seq_scope") == "live", payload

    def test_both_non_live_kept_for_audit(self, monkeypatch):
        """ref/source 皆非 live → 保留原值 + scope 空，不静默丢弃审计线索。"""
        from src.kernel.auth_sdk.auth_token import issue_session_token

        _clean()
        self._seed()
        session_key = "sess-i6072-both-nonlive"
        self._seed_source_task(session_key, 38001)
        token = issue_session_token(session_key=session_key, repo_key=self.A2A_RK,
                                    agent_type="coding")
        monkeypatch.setattr("src.kernel.token_resolver.TokenResolver.get_token",
                            lambda self, rk: "")
        payload = self._post_and_payload(monkeypatch, session_key, 38002, token)
        assert payload.get("ref_seq") == 38001, payload
        assert payload.get("source_seq") == 38002, payload
        assert payload.get("ref_seq_scope") == "", payload
        assert payload.get("source_seq_scope") == "", payload


class TestLiveSeqScope:
    def test_live_event_seq_resolves(self):
        from src.domains.runtime.event_store import append_event, is_live_event_seq
        _clean()
        seq = append_event(RK, "issue_comment", issue_id="#5")
        assert seq > 0
        assert is_live_event_seq(RK, seq) is True
        assert is_live_event_seq(RK, 999999999) is False

    def test_archive_or_foreign_seq_is_not_live(self):
        from src.domains.runtime.event_store import is_live_event_seq
        _clean()
        assert is_live_event_seq(RK, 38001) is False
        assert is_live_event_seq(RK, 0) is False