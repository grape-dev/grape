"""Verification of the four fixes (untracked evidence).

Fixes under test:
  F1 #2508 content-dimension replay gate (new seq + empty idem key)
  F2 #2508 redispatch receipt carries token_reissued
  F3 #2432 a redispatch inside the same failure cycle starts a new cycle
  F4 #2381 illegal next values (0) no longer count as the last node
"""
import json
import os
from datetime import datetime, timedelta, timezone

from src.kernel.session_manager import db, db_lock
from src.api.event_store import (
    append_event, find_terminal_event_replay, mark_event_reissue,
    update_event_complete,
)

REPO = "gitcode:fix1116/r"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("events", "agent_tasks", "event_skipped", "im_outbox"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'gitcode:fix1116/%'")
            except Exception:
                pass
        db.commit()


def _seed(agent="coding", issue="#8100", fp="fp-fix", status="running", idem="",
          context="ctx-round-1", pr_number=""):
    return append_event(
        repo_key=REPO, event_type="a2a_event", title=f"A2A: {agent}", issue_id=issue,
        source="a2a", agent_type=agent, summary="fix-probe", status=status,
        idempotency_key=idem,
        payload={"issue_number": issue.lstrip("#"), "fingerprint": fp,
                 "context": context, "pr_number": pr_number,
                 "idempotency_key": idem})


def _ck(payload):
    from src.api.event_store import _content_key
    return _content_key(payload)


def _set_completed_at(seq, when):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET completed_at=? WHERE seq=?",
                  (when.isoformat(), seq))
        db.commit()


# ── F1 ───────────────────────────────────────────────────────────────────

def test_f1_new_seq_same_fingerprint_is_now_caught():
    _clean()
    first = _seed()
    update_event_complete(first, "completed", result="done")
    second = _seed()
    hit = find_terminal_event_replay(
        REPO, event_seq=second, agent_type="coding", issue_id="#8100",
        fingerprint="fp-fix", content_key=_ck({"context": "ctx-round-1", "pr_number": ""}))
    print("F1 hit:", {k: hit.get(k) for k in ("seq", "status", "reason")})
    assert hit, "gate must catch the same-content redelivery"
    assert hit.get("reason") == "fingerprint_window"
    assert hit.get("seq") == first


def test_f1_outside_window_is_not_caught():
    _clean()
    first = _seed()
    update_event_complete(first, "completed", result="done")
    _set_completed_at(first, datetime.now(timezone.utc) - timedelta(hours=2))
    second = _seed()
    hit = find_terminal_event_replay(
        REPO, event_seq=second, agent_type="coding", issue_id="#8100",
        fingerprint="fp-fix", content_key=_ck({"context": "ctx-round-1", "pr_number": ""}),
        fingerprint_window_s=300)
    print("F1 outside window hit:", hit)
    assert hit == {}, "old failures must not block a legitimate next round"


def test_f1_env_switch_disables_the_window():
    _clean()
    first = _seed()
    update_event_complete(first, "completed", result="done")
    second = _seed()
    os.environ["GRAPE_REPLAY_FP_WINDOW"] = "0"
    try:
        hit = find_terminal_event_replay(
            REPO, event_seq=second, agent_type="coding", issue_id="#8100",
            fingerprint="fp-fix", content_key=_ck({"context": "ctx-round-1", "pr_number": ""}))
    finally:
        os.environ.pop("GRAPE_REPLAY_FP_WINDOW", None)
    print("F1 disabled hit:", hit)
    assert hit == {}


def test_f1_queue_copy_with_same_fingerprint_is_also_caught():
    """C3: drain copies (empty idem) now hit the same gate before dispatch."""
    _clean()
    first = _seed()
    update_event_complete(first, "completed", result="done")
    copy = _seed(status="queued")   # what a drain path would try to dispatch
    hit = find_terminal_event_replay(
        REPO, event_seq=copy, agent_type="coding", issue_id="#8100",
        fingerprint="fp-fix", content_key=_ck({"context": "ctx-round-1", "pr_number": ""}))
    print("F1 queued copy hit:", bool(hit), hit.get("reason"))
    assert hit and hit.get("reason") == "fingerprint_window"


# ── F2 ───────────────────────────────────────────────────────────────────

def test_f2_redispatch_receipt_declares_token_reissue():
    src = open("src/domains/runtime/routes/events.py").read()
    assert 'resp["token_reissued"]' in src
    assert src.count("token_reissued=bool(_tok_reissued)") == 3, \
        "all three reuse paths must report the outcome"


# ── F3 ───────────────────────────────────────────────────────────────────

def test_f3_redispatch_after_failure_opens_a_new_cycle():
    _clean()
    from src.api.pipeline_failure_notify import (
        load_prior_terminal_statuses, should_notify_for_cycle,
        _redispatch_after_last_failure,
    )
    failed = _seed()
    update_event_complete(failed, "failed", result="boom")
    redo = _seed()
    mark_event_reissue(redo, True)
    current = _seed()
    prior = load_prior_terminal_statuses(REPO, "#8100", "coding", current)
    detected = _redispatch_after_last_failure(REPO, "#8100", "coding", current)
    print("F3 prior=", prior, "cycle_blocked=", not should_notify_for_cycle(prior),
          "redispatch_after_fail=", detected)
    assert should_notify_for_cycle(prior) is False
    assert detected is True, "redispatch inside the cycle must open a new one"


def test_f3_without_redispatch_stays_silent():
    _clean()
    from src.api.pipeline_failure_notify import _redispatch_after_last_failure
    failed = _seed()
    update_event_complete(failed, "failed", result="boom")
    current = _seed()
    assert _redispatch_after_last_failure(REPO, "#8100", "coding", current) is False


# ── F4 ───────────────────────────────────────────────────────────────────

def test_f4_illegal_next_values_are_not_last_nodes():
    from src.api.issues_center import _next_is_last_node
    print("F4 next=0 ->", _next_is_last_node(0), "| False ->", _next_is_last_node(False),
          "| None ->", _next_is_last_node(None), "| '' ->", _next_is_last_node(""))
    assert _next_is_last_node(0) is False
    assert _next_is_last_node(False) is False
    assert _next_is_last_node(None) is True
    assert _next_is_last_node("") is True
    assert _next_is_last_node("done") is True

def test_f1_new_content_is_not_blocked():
    """The same node handed off again with a new context is a new round."""
    _clean()
    first = _seed(context="round-1")
    update_event_complete(first, "completed", result="done")
    second = _seed(context="round-2 after qa bounce")
    hit = find_terminal_event_replay(
        REPO, event_seq=second, agent_type="coding", issue_id="#8100",
        fingerprint="fp-fix", content_key=_ck({"context": "round-2 after qa bounce", "pr_number": ""}))
    print("F1 different content hit:", hit)
    assert hit == {}, "a legitimate next round must not be blocked"


def test_f1_without_content_key_is_conservative():
    """No content dimension -> do not block on fingerprint alone."""
    _clean()
    first = _seed()
    update_event_complete(first, "completed", result="done")
    second = _seed()
    hit = find_terminal_event_replay(REPO, event_seq=second, agent_type="coding",
                                     issue_id="#8100", fingerprint="fp-fix")
    print("F1 no content key hit:", hit)
    assert hit == {}


def test_f2b_force_rotates_even_when_snapshot_token_is_valid():
    """F2b: redispatch forces a rotation; normal sync still reuses."""
    _clean()
    from src.domains.runtime.engine.service import (
        sync_task_session_token, enqueue_task,
    )
    from src.domains.runtime.routes.events import _reissue_task_session_token
    import uuid
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO devops_agent_session "
                  "(id, repo_key, agent_type, status) VALUES (?,?,?,'idle')",
                  ("fix1116sess", REPO, "coding"))
        name = "fix1116rt-" + uuid.uuid4().hex[:6]
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, "
                  "installed, healthy, status, scope, owner_id) "
                  "VALUES (?,?,'0',1,1,'online','global','')", (name, name))
        rid = c.lastrowid
        db.commit()
    tid = enqueue_task(agent_session_id="fix1116sess", runtime_id=rid, prompt="p",
                       cwd=".", repo_key=REPO, agent_type="coding", env_extra={})
    first = sync_task_session_token(tid)
    reused = sync_task_session_token(tid)
    forced = sync_task_session_token(tid, force=True)
    via_helper = _reissue_task_session_token(tid)
    print("F2b first/ reused/ forced/ helper:", bool(first), first == reused,
          forced != first, via_helper != forced)
    assert first and reused == first, "normal sync must reuse a valid token"
    assert forced and forced != first, "force must rotate"
    assert via_helper and via_helper != forced, "helper must force-rotate every time"


def test_f3b_redispatch_of_marker_opens_new_cycle():
    """F3b: the new-event redispatch paths write redispatch_of."""
    _clean()
    from src.api.event_store import mark_event_redispatch_of
    from src.api.pipeline_failure_notify import _redispatch_after_last_failure
    failed = _seed()
    update_event_complete(failed, "failed", result="boom")
    new_evt = _seed()
    mark_event_redispatch_of(new_evt, failed)
    current = _seed()
    assert _redispatch_after_last_failure(REPO, "#8100", "coding", current) is True
