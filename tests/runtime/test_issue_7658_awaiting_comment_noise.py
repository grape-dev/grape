# -*- coding: utf-8 -*-
"""Issue #7658：等待态卡片的评论止噪（弱词门槛 / 阶段否决 / agent 标记归档）。"""
import json
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.api.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

RK = "gitcode:test/i7658"
NUM = 7658


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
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
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


def _clean():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i7658%'",
            "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i7658%'",
            "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i7658%'",
            "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i7658%'",
            "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i7658%'",
            "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i7658%'",
        ):
            try:
                c.execute(sql)
            except Exception:
                pass
        _sm.db.commit()


def _seed(status="awaiting_input", stage="vod"):
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        c = _sm.db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            (2, "realuser", RK, NUM, "待澄清需求", "desc", status, stage, "vod"))
        c.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) "
            "VALUES (?,?,?,?)", (RK, f"#{NUM}", stage, "vod"))
        _sm.db.commit()


def _status():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        row = _sm.db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, NUM)).fetchone()
        return row[0] if row else None


def _event_count():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        row = _sm.db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=?", (RK,)).fetchone()
        return int(row[0])


def _skipped_reasons():
    import src.kernel.session_manager as _sm
    with _sm.db_lock:
        rows = _sm.db.cursor().execute(
            "SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY rowid",
            (RK,)).fetchall()
        return [r[0] for r in rows]


def _payload(note, username="realuser", cid=7658001):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i7658"},
        "object_attributes": {"noteable_type": "Issue", "noteable_iid": NUM,
                              "note": note, "id": cid},
        "user": {"username": username},
    }


def _run(note, username="realuser", cid=7658001):
    import src.domains.runtime.pipeline.event_pipeline as ep
    raw = json.dumps(_payload(note, username, cid)).encode()
    return ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                           account="test/i7658", repo_key_override=RK)


def _route(note, monkeypatch, stage, status):
    import src.api.session_store as store
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(store, "get_issue_stage_read",
                        lambda *_a, **_k: ({"stage": stage, "owner_agent": stage}, False))
    monkeypatch.setattr(store, "get_issue_status", lambda *_a, **_k: status)
    payload = {"issue": {"number": NUM}, "object_attributes": {"note": note}}
    return ep._resolve_issue_stage_agent(RK, "issue_comment", payload, "issue")


class TestWeakWordThreshold:
    def test_three_weak_words_do_not_classify(self):
        from src.domains.runtime.pipeline.comment_semantic_routing import classify_comment
        out = classify_comment("这里建议、方案、支持都要一并考虑")
        assert out["category"] == "", out
        assert out["weak_only"] is True

    def test_four_weak_words_do_not_classify(self):
        from src.domains.runtime.pipeline.comment_semantic_routing import classify_comment
        out = classify_comment("建议、方案、支持、希望一并纳入")
        assert out["category"] == "", out
        assert out["weak_only"] is True

    def test_single_strong_word_still_classifies(self):
        from src.domains.runtime.pipeline.comment_semantic_routing import classify_comment
        assert classify_comment("bug")["category"] == "qa"

    def test_explicit_prefix_outranks_many_strong_words(self):
        from src.domains.runtime.pipeline.comment_semantic_routing import classify_comment
        out = classify_comment("【缺陷】新增功能需求优化调整改造补充细化文案交互界面")
        assert out["category"] == "qa", out

    def test_weak_only_helper_ignores_explicit_prefix(self):
        from src.domains.runtime.pipeline.comment_semantic_routing import is_weak_suggestion
        assert is_weak_suggestion("建议再考虑一下导出能力") is True
        assert is_weak_suggestion("【缺陷】建议修复导出报错") is False


class TestStageMatrixVeto:
    def test_vod_ordinary_requirement_not_rerouted_to_issue(self, monkeypatch):
        # stage=vod 尚未分诊：语义再强也不改派，保持阶段矩阵结论。
        assert _route("请新增一个批量导出功能", monkeypatch, "vod", "processing") == "vod"

    def test_vod_explicit_defect_still_routes_qa(self, monkeypatch):
        assert _route("【缺陷】保存时报错无法复现", monkeypatch, "vod", "processing") == "qa"

    def test_awaiting_input_strong_semantic_not_rerouted(self, monkeypatch):
        # 等待人工输入的卡片不接受普通语义改派，避免外部评论空跑一轮。
        assert _route("请新增批量导出功能", monkeypatch, "sre", "awaiting_input") == "sre"

    def test_awaiting_input_explicit_prefix_still_reroutes(self, monkeypatch):
        # 作者显式声明的前缀是拍板信号，等待态下仍按语义派发。
        assert _route("【缺陷】保存时报错", monkeypatch, "sre", "awaiting_input") == "qa"


class TestAwaitingCommentDeferral:
    def test_weak_suggestion_defers_without_dispatch(self):
        _clean()
        _seed(status="awaiting_input", stage="vod")
        result = _run("【建议归属】建议归属到运行域")
        assert result.get("skipped") == "awaiting_input_comment", result
        assert _status() == "awaiting_input", _status()
        assert _event_count() == 0
        assert "awaiting_input_comment" in _skipped_reasons()

    def test_agent_marker_archived_without_dispatch(self):
        _clean()
        _seed(status="awaiting_input", stage="vod")
        result = _run("外部巡查完成 <!-- agent:patcher role=assign -->")
        assert result.get("skipped") == "agent_comment", result
        assert _status() == "awaiting_input", _status()
        assert _event_count() == 0
        assert "agent_comment" in _skipped_reasons()

    def test_agent_account_without_marker_archived(self, monkeypatch):
        _clean()
        _seed(status="awaiting_input", stage="vod")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_all_bot_usernames",
            lambda: ["grape_bot"])
        result = _run("外部巡查完成", username="grape_bot")
        assert result.get("skipped") == "agent_comment", result
        assert _status() == "awaiting_input", _status()
        assert _event_count() == 0

    def test_weak_suggestion_defers_on_non_vod_stage(self):
        _clean()
        _seed(status="awaiting_input", stage="sre")
        result = _run("建议归属到运行域")
        assert result.get("skipped") == "awaiting_input_comment", result
        assert _status() == "awaiting_input", _status()
        assert _event_count() == 0

    def test_weak_suggestion_defers_on_pending_review(self):
        _clean()
        _seed(status="pending_review", stage="sre")
        result = _run("建议归属到运行域")
        assert result.get("skipped") == "awaiting_input_comment", result
        assert _status() == "pending_review", _status()
        assert _event_count() == 0
        assert "awaiting_input_comment" in _skipped_reasons()

    def test_weak_suggestion_defers_on_failed(self):
        _clean()
        _seed(status="failed", stage="sre")
        result = _run("建议归属到运行域")
        assert result.get("skipped") == "awaiting_input_comment", result
        assert _status() == "failed", _status()
        assert _event_count() == 0

    def test_pending_review_explicit_prefix_still_reroutes(self, monkeypatch):
        assert _route("【缺陷】保存时报错", monkeypatch, "sre", "pending_review") == "qa"

    def test_pending_review_selection_reply_not_deferred(self):
        _clean()
        _seed(status="pending_review", stage="sre")
        _run("支持方案一")
        assert "awaiting_input_comment" not in _skipped_reasons()

    def test_genuine_reply_still_resumes(self):
        _clean()
        _seed(status="awaiting_input", stage="vod")
        _run("补充：用 CSV 格式导出即可")
        assert _status() == "processing", _status()

    def test_selection_reply_not_deferred(self):
        _clean()
        _seed(status="awaiting_input", stage="vod")
        _run("支持方案一")
        assert _status() == "processing", _status()