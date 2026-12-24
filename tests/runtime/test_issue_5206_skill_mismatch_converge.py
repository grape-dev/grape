# -*- coding: utf-8 -*-
"""Issue #5206：skill_mismatch fail-closed 失败收敛回归。

覆盖：
1. 默认关闭的显式降级开关；开启时按可恢复处理并记录降级原因。
2. 缺失文件清单 / mismatch 项提取。
3. 可恢复 → awaiting_input，不可恢复 → failed；降级开关覆盖不可恢复判定。
4. 收敛出口：失败评论（含缺失文件清单/event seq/修复指引）+ 状态收敛 + payload 留痕。
5. 同一 seq 幂等（重复失败上报不重复收敛）。
6. 失败通知携带原因 + 修复指引。
7. 三个守卫收口点（_fail_event / fail_task / 物料校验门禁）均已接入收敛出口。
"""
import inspect
import json
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import skill_mismatch_converge as cv

_REPO = "gitcode:issue5206-owner/repo"
_NUM = 5206
_SEQ = 5206001


def _clean(seq=_SEQ):
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
        except Exception:
            pass
        try:
            c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        except Exception:
            pass
        db.commit()


def _seed_event(seq=_SEQ, status="running", result=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, "
            "summary, actor, payload, agent_type, runtime, skill, status, exit_code, "
            "duration, agent_logs, result, created_at, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),"
            "CASE WHEN ? IN ('completed','failed','cancelled') THEN datetime('now') ELSE '' END)",
            (seq, _REPO, "a2a_event", "webhook", f"#{_NUM}", "t", "s", "", "{}",
             "coding", "opencode", "coding-cli", status, None, None, "[]", result,
             status))
        db.commit()


def _payload(seq=_SEQ):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    return json.loads(row[0] or "{}") if row and row[0] else {}


# ---------------------------------------------------------------- 开关 / 判定

def test_degrade_switch_defaults_off(monkeypatch):
    monkeypatch.delenv(cv.DEGRADE_ENV, raising=False)
    assert cv.degrade_enabled() is False
    st = cv.build_convergence_status({}, "[skill_mismatch] bound skill not materialized")
    assert st["degrade"] is False
    assert st["recoverable"] is True
    assert st["status"] == "awaiting_input"


def test_degrade_switch_on_forces_recoverable_and_records_reason(monkeypatch):
    monkeypatch.setenv(cv.DEGRADE_ENV, "1")
    assert cv.degrade_enabled() is True
    st = cv.build_convergence_status({"recoverable": False, "code": "skill_mismatch"},
                                     "[skill_mismatch] unrecoverable")
    assert st["degrade"] is True
    assert st["recoverable"] is True
    assert st["status"] == "awaiting_input"
    assert cv.DEGRADE_ENV in st["degrade_reason"]


def test_unrecoverable_without_degrade_is_failed(monkeypatch):
    monkeypatch.delenv(cv.DEGRADE_ENV, raising=False)
    st = cv.build_convergence_status({"recoverable": False}, "[skill_mismatch] x")
    assert st["status"] == "failed"


def test_collect_missing_files_lists_bound_skill_and_actual():
    diag = {"skill": "vod-cli", "actual": "casegen-prep",
            "local_cache": ["casegen-prep"], "source": "local_cache"}
    files = cv.collect_missing_files(diag, "[skill_mismatch] not materialized")
    assert any("vod-cli/SKILL.md" in f for f in files)
    assert any("casegen-prep" in f for f in files)


def test_is_skill_mismatch_reason_markers():
    assert cv.is_skill_mismatch_reason("[skill_mismatch] x")
    assert cv.is_skill_mismatch_reason("技能物化校验未通过，已阻断派发")
    assert cv.is_skill_mismatch_reason("whatever", {"code": "skill_gate"})
    assert not cv.is_skill_mismatch_reason("plain failure")


# ---------------------------------------------------------------- 评论 / 通知

def test_build_comment_contains_missing_files_seq_and_guidance():
    st = cv.build_convergence_status({"skill": "vod-cli", "actual": "casegen-prep",
                                      "local_cache": ["casegen-prep"]},
                                     "[skill_mismatch] bound skill 'vod-cli' not materialized")
    body = cv.build_comment(_REPO, _NUM, 999, "[skill_mismatch] bound skill not materialized",
                            {"skill": "vod-cli", "actual": "casegen-prep",
                             "local_cache": ["casegen-prep"]}, st, "coding")
    assert "缺失文件" in body
    assert "vod-cli/SKILL.md" in body
    assert "事件 seq：999" in body
    assert "修复指引" in body
    assert st["status"] in body


def test_build_notify_text_contains_reason_and_fix_guidance():
    st = cv.build_convergence_status({}, "[skill_mismatch] not materialized")
    text = cv.build_notify_text(_NUM, "[skill_mismatch] not materialized",
                                {"skill": "vod-cli"}, st)
    assert "[skill_mismatch]" in text
    assert "修复" in text


def test_pipeline_failure_notify_enriched_for_skill_mismatch():
    from src.domains.runtime.pipeline_failure_notify import build_failure_text
    text = build_failure_text(_NUM, "title", "coding",
                              reason="[skill_mismatch] bound skill not materialized")
    assert "失败原因" in text
    assert "[skill_mismatch]" in text
    assert "修复指引" in text
    generic = build_failure_text(_NUM, "title", "coding", reason="plain failure")
    assert "修复指引" not in generic


# ---------------------------------------------------------------- 收敛出口

def test_converge_posts_comment_sets_status_and_records_payload(monkeypatch):
    monkeypatch.delenv(cv.DEGRADE_ENV, raising=False)
    _clean()
    _seed_event()
    posted = {}
    status_calls = {}

    def _poster(repo_key, issue_number, body):
        posted["body"] = body
        return True

    def _setter(repo_key, issue_number, target, reason=""):
        status_calls["target"] = target
        return True

    out = cv.converge_skill_mismatch_failure(
        _REPO, f"#{_NUM}", _SEQ,
        "[skill_mismatch] bound skill 'vod-cli' not materialized",
        diag={"code": "skill_mismatch", "skill": "vod-cli", "actual": "casegen-prep",
              "local_cache": ["casegen-prep"]},
        agent_type="coding", poster=_poster, status_setter=_setter)
    assert out["converged"] is True
    assert status_calls["target"] == "awaiting_input"
    assert "vod-cli/SKILL.md" in posted["body"]
    assert f"事件 seq：{_SEQ}" in posted["body"]
    p = _payload()[cv.CONVERGENCE_PAYLOAD_KEY]
    assert p["status"] == "awaiting_input"
    assert p["comment_posted"] is True
    assert p["status_changed"] is True
    assert p["seq"] == _SEQ


def test_converge_is_idempotent_per_seq(monkeypatch):
    monkeypatch.delenv(cv.DEGRADE_ENV, raising=False)
    _clean()
    _seed_event()
    calls = {"n": 0}

    def _poster(*a, **k):
        calls["n"] += 1
        return True

    def _setter(*a, **k):
        calls["n"] += 1
        return True

    kw = dict(diag={"code": "skill_mismatch", "skill": "vod-cli"},
              agent_type="coding", poster=_poster, status_setter=_setter)
    first = cv.converge_skill_mismatch_failure(_REPO, f"#{_NUM}", _SEQ,
                                              "[skill_mismatch] not materialized", **kw)
    second = cv.converge_skill_mismatch_failure(_REPO, f"#{_NUM}", _SEQ,
                                               "[skill_mismatch] not materialized", **kw)
    assert first["converged"] is True
    assert second["converged"] is False
    assert second["reason"] == "already_converged"
    assert calls["n"] == 2  # 仅首次：一次评论 + 一次状态


def test_converge_ignores_non_skill_mismatch(monkeypatch):
    monkeypatch.delenv(cv.DEGRADE_ENV, raising=False)
    out = cv.converge_skill_mismatch_failure(_REPO, f"#{_NUM}", _SEQ, "plain failure")
    assert out["converged"] is False
    assert out["reason"] == "not_skill_mismatch"


# ---------------------------------------------------------------- 收口点接入

def test_guard_exit_points_wired_to_converge():
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.engine import service
    pe = inspect.getsource(event_pipeline._fail_event)
    assert "converge_skill_mismatch_failure" in pe
    assert "skill_gate" in inspect.getsource(event_pipeline)
    ft = inspect.getsource(service.fail_task) + "".join(
        inspect.getsource(f) for f in (service.FAIL_TASK_STAGE_FUNCS + service.FAIL_TASK_STAGE_HELPERS))
    assert "converge_skill_mismatch_failure" in ft