# -*- coding: utf-8 -*-
"""sre 关闭态豁免（sre_merge_exempt）的行为用例。

抓的是判据会错的地方：人工关单被自动化复活、已发布仍重复派发、重投双跑、
短链场景空跑、A2A 无合入证据时被甩给发布。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime import sre_merge_exempt as se  # noqa: E402


def _stub(monkeypatch, *, lifecycle=("pending_review", "", "pending_review", "qa"),
          merge_driven=True, released=False, sre_ran=False, merge=True,
          node=True, enabled=True):
    monkeypatch.setattr(se, "is_enabled", lambda *a, **kw: enabled)
    monkeypatch.setattr(se, "_resolve_scene_id", lambda *a: "scene-1")
    monkeypatch.setattr(se, "_read_lifecycle", lambda *a: lifecycle)
    monkeypatch.setattr(se, "_close_is_merge_driven", lambda *a: merge_driven)
    monkeypatch.setattr(se, "_release_pending", lambda *a: not released)
    monkeypatch.setattr(se, "_read_sre_activity", lambda *a: sre_ran)
    monkeypatch.setattr(se, "_read_merge_evidence", lambda *a: merge)
    monkeypatch.setattr(se, "_scene_has_sre", lambda *a: node)


def test_allows_merge_on_closed_issue_with_sre_node(monkeypatch):
    _stub(monkeypatch)
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (True, "ok")


def test_human_terminal_states_are_never_revived(monkeypatch):
    _stub(monkeypatch, lifecycle=("cancelled", "user_cancelled", "pending_review", "qa"))
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "cancelled")
    _stub(monkeypatch, lifecycle=("completed", "user_confirmed", "done", "issue_closed"))
    ok, why = se.allow_sre_after_close("gitcode:o/r", 7)
    assert ok is False and why.startswith("human_terminal:")


def test_human_close_without_merge_autoclose_is_not_revived(monkeypatch):
    """关单形态 + 非合入驱动（人工关单）→ 不放行。"""
    _stub(monkeypatch, merge_driven=False,
          lifecycle=("pending_review", "", "pending_review", "issue_closed"))
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "closed_by_human")


def test_released_issue_is_not_dispatched_again(monkeypatch):
    _stub(monkeypatch, released=True, lifecycle=("processing", "", "sre", "sre"))
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "release_done")


def test_coding_stage_only_when_coding_is_idle(monkeypatch):
    _stub(monkeypatch, lifecycle=("pending_review", "", "coding", "coding"))
    assert se.allow_sre_after_close("gitcode:o/r", 7, require_merge=False) == (True, "ok")
    _stub(monkeypatch, lifecycle=("processing", "", "coding", "coding"))
    ok, why = se.allow_sre_after_close("gitcode:o/r", 7, require_merge=False)
    assert ok is False and why.startswith("stage_not_exempt:")


def test_stage_before_code_is_not_exempt(monkeypatch):
    for stage in ("issue", "vod"):
        _stub(monkeypatch, lifecycle=("pending_review", "", stage, stage))
        ok, why = se.allow_sre_after_close("gitcode:o/r", 7, require_merge=False)
        assert ok is False and why.startswith("stage_not_exempt:")


def test_sre_that_already_ran_is_not_dispatched_twice(monkeypatch):
    _stub(monkeypatch, sre_ran=True)
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "sre_already_ran")


def test_a2a_handoff_needs_merge_evidence_but_merge_event_does_not(monkeypatch):
    _stub(monkeypatch, merge=False)
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "no_merge_evidence")
    assert se.allow_sre_after_close("gitcode:o/r", 7, require_merge=False) == (True, "ok")


def test_switch_off_restores_the_old_gate(monkeypatch):
    _stub(monkeypatch, enabled=False)
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "switch_off")


def test_repo_switch_overrides_scene_switch(monkeypatch):
    store = {}

    def _read(key):
        return store.get(key, "")

    def _write(key, value):
        store[key] = value

    from src.domains.runtime import meta_switch
    monkeypatch.setattr(meta_switch, "_read", _read)
    monkeypatch.setattr(meta_switch, "_write", _write)
    meta_switch.set_scene(se.SWITCH_PREFIX, "scene-1", True)
    meta_switch.set_repo(se.SWITCH_PREFIX, "gitcode:o/r", False)
    assert se.is_enabled("gitcode:o/r", "scene-1") is False
    assert se.is_enabled("gitcode:o/other", "scene-1") is True


def test_short_chain_scene_without_sre_node_does_not_fire(monkeypatch):
    _stub(monkeypatch, node=False)
    assert se.allow_sre_after_close("gitcode:o/r", 7) == (False, "no_sre_node")


def test_resume_moves_the_card_through_the_single_state_transition(monkeypatch):
    called = {}

    def _rows(repo_key, num, statuses, new_stage="", new_owner="", **kw):
        called.update(dict(repo_key=repo_key, num=num, statuses=statuses,
                           new_stage=new_stage, new_owner=new_owner))
        return True, "pending_review", "qa"

    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "_resume_issue_rows", _rows)
    assert se.resume_card_for_sre("gitcode:o/r", "#7") is True
    assert called["num"] == 7
    assert called["new_stage"] == "sre" and called["new_owner"] == "sre"


def test_resume_keeps_status_when_it_is_not_resumable(monkeypatch):
    """awaiting_input 之类有业务含义的状态：只推进阶段，状态保持原值。"""
    import src.domains.runtime.issues_center as ic
    import src.api.session_store as ss
    monkeypatch.setattr(ic, "_resume_issue_rows", lambda *a, **kw: (False, "qa", "qa"))
    staged = {}
    monkeypatch.setattr(ss, "set_issue_stage",
                        lambda rk, iid, stage, owner: staged.update(
                            dict(rk=rk, iid=iid, stage=stage, owner=owner)))
    assert se.resume_card_for_sre("gitcode:o/r", 7) is True
    assert staged == {"rk": "gitcode:o/r", "iid": "#7", "stage": "sre", "owner": "sre"}
