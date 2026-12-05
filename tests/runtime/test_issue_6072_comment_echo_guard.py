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


class TestNoActiveStageRouting:
    def test_issue_comment_without_stage_not_routed_to_vod(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_issue_stage_agent
        payload = {"issue": {"number": 5}, "object_attributes": {"iid": 5, "number": 5}}
        assert _resolve_issue_stage_agent(RK, "issue_comment", payload, "issue") == ""

    def test_pipeline_records_no_active_stage_skip(self, monkeypatch):
        from src.api import event_pipeline as ep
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