import asyncio
import contextlib
import json
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
    "src.domains.runtime.routes.issues",
)

RK = "gitcode:test/i6789"
SCENE = "scene-6789"
PR_NUM = 6789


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
    import src.domains.mgmt.user.db as _mg_db
    import src.kernel.bulk_read as _bulk
    _mg_db.init_db()
    _dbs.init_database()

    @contextlib.contextmanager
    def _fake_reader(domain=""):
        _c = _conn.cursor()
        try:
            yield _c
        finally:
            _c.close()

    monkeypatch.setattr(_bulk, "reader", _fake_reader)
    from src.domains.mgmt.user.db import _USER_REPOS_DDL
    with _lock:
        _conn.execute(_USER_REPOS_DDL)
    with _lock:
        _c = _conn.cursor()
        for _rk in (RK, "test/i6789"):
            _c.execute(
                "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (_rk, "test", "i6789", "test/i6789"))
        _conn.commit()
    yield _conn
    _conn.close()


from src.domains.runtime.routes import issues as issues_mod
import src.domains.runtime.issues_center as issues_center


def _user(uid=6789, username="owner6789"):
    return {"id": uid, "username": username, "auth_type": "jwt", "org_id": ""}


def _grant(conn, uid=6789):
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_join, is_admin) "
            "VALUES (?,?,?,?,?,?)", (uid, RK, "test", "i6789", 1, 1))


def _seed(conn, seq_statuses, pr_state_event=None):
    with conn:
        c = conn.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        c.execute("DELETE FROM grape_t_pr_failure_disposition WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM grape_t_pr_intervention_ticket WHERE repo_key=?", (RK,))
        seqs = []
        if pr_state_event:
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, scene_id) "
                "VALUES (?,?,?,?,?,?,?)",
                (RK, f"#pr_{PR_NUM}_{SCENE}", pr_state_event, "qa", "PR 事件", "completed", SCENE))
            seqs.append(c.lastrowid)
        for status, title, result in seq_statuses:
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, "
                "result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                (RK, f"#pr_{PR_NUM}_{SCENE}", "a2a_event", "qa", title, status, result, SCENE))
            seqs.append(c.lastrowid)
        conn.commit()
    return seqs


def _card():
    cards = issues_mod._query_pr_subscription_events(["gitcode:test/i6789", "test/i6789"])
    return next(it for it in cards if int(it["number"]) == PR_NUM)


def _diagnosis(scene_id="", event_seq=0):
    return issues_mod.get_pr_failure_diagnosis(
        "test", "i6789", PR_NUM, scene_id, event_seq,
        user={"id": 1, "auth_type": "jwt"})


def _dispose(seq, user, reason="已补验通过", evidence="https://example.com/evidence",
             intervention_issue=""):
    body = issues_mod._PrDispositionBody(
        event_seq=seq, action="mark_disposed", reason=reason, evidence=evidence,
        scene_id=SCENE, intervention_issue=intervention_issue)
    return issues_mod.register_pr_disposition("test", "i6789", PR_NUM, body, user)


def _set_payload(conn, seq, payload):
    with conn:
        conn.execute("UPDATE events SET payload=? WHERE seq=?", (json.dumps(payload), seq))


def _insert_pr_event(conn, status, result, payload=None, scene=SCENE,
                     event_type="a2a_event"):
    with conn:
        c = conn.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, "
            "result, scene_id, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (RK, f"#pr_{PR_NUM}_{scene}", event_type, "qa", "PR 事件", status, result,
             scene, json.dumps(payload or {})))
        conn.commit()
    return c.lastrowid


def _seed_intervention_issue(conn, num, closed=True, own_pr=True):
    _desc = f"原 PR: #{PR_NUM}\nPR 链接: https://x/pull/{PR_NUM}" if own_pr else "与本 PR 无关"
    with conn:
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, int(num), f"介入 {num}", _desc, "active"))
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, result) "
            "VALUES (?,?,?,?,?,?,?)",
            (RK, f"#{num}", "a2a_event", "coding", "介入完成",
             "completed" if closed else "running",
             json.dumps({"conclusion": "补验通过", "evidence": "https://e/1"})))


def test_diagnosis_is_readonly_and_returns_facts(_mock_db):
    conn = _mock_db
    seqs = _seed(conn, [("failed", "QA 排队超时", "scheduler timeout")], "pull_request_merged")
    fail_seq = seqs[-1]
    diag = _diagnosis()
    assert diag["facts"]["pr_status"] == "merged"
    assert diag["facts"]["event_seq"] == fail_seq
    assert diag["facts"]["failure_rounds"] == 1
    assert diag["facts"]["failure_reason"]
    assert {a["action"] for a in diag["suggestions"]} >= {"verify_merged", "mark_disposed"}
    c = conn.cursor()
    assert c.execute("SELECT COUNT(*) FROM grape_t_pr_failure_disposition").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM grape_t_pr_intervention_ticket").fetchone()[0] == 0


def test_disposition_idempotent_and_moves_card_out(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    fail_seq = seqs[-1]
    u = _user()
    first = _dispose(fail_seq, u)
    assert first["changed"] is True
    assert first["disposed"] is True
    assert first["card_status"] == "disposed"
    c = conn.cursor()
    assert c.execute("SELECT status FROM events WHERE seq=?", (fail_seq,)).fetchone()[0] == "failed"
    second = _dispose(fail_seq, u)
    assert second["changed"] is False
    assert c.execute("SELECT COUNT(*) FROM grape_t_pr_failure_disposition").fetchone()[0] == 1
    assert _card()["status"] == "disposed"


def test_multiple_failures_dispose_one_by_one(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "失败1", "e1"), ("failed", "失败2", "e2")], "pull_request_merged")
    u = _user()
    _dispose(seqs[-2], u)
    assert _card()["status"] == "failed"
    out = _dispose(seqs[-1], u)
    assert out["remaining_undisposed"] == 0
    assert _card()["status"] == "disposed"


def test_disposition_requires_repo_permission(_mock_db):
    conn = _mock_db
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")])
    with pytest.raises(Exception) as ei:
        _dispose(seqs[-1], _user(uid=999, username="outsider"))
    assert getattr(ei.value, "status_code", None) == 403


def test_disposition_rejects_non_failure_event(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("completed", "正常完成", "ok")])
    with pytest.raises(Exception) as ei:
        _dispose(seqs[-1], _user())
    assert getattr(ei.value, "status_code", None) == 404


def test_intervention_placeholder_rejected():
    with pytest.raises(Exception) as ei:
        issues_mod._validate_pr_intervention(
            {"pr_number": 1, "event_seq": 2, "round": 1,
             "failed_version": "aaaa1111", "action": "verify_merged"},
            "PR 链接: https://x/pull/1\n\n请描述需要介入解决的问题:")
    assert getattr(ei.value, "status_code", None) == 400
    out = issues_mod._validate_pr_intervention(
        {"pr_number": 1, "event_seq": 2, "round": 1,
         "failed_version": "aaaa1111", "action": "verify_merged",
         "target": "合入版本", "acceptance": "补验通过"},
        "PR 链接: https://x/pull/1")
    assert out[0] == 1 and out[1] == 2


def test_intervention_requires_round_and_version():
    _base = {"pr_number": 1, "event_seq": 2, "action": "verify_merged",
             "target": "合入版本", "acceptance": "补验通过"}
    with pytest.raises(Exception) as no_round:
        issues_mod._validate_pr_intervention(
            {**_base, "failed_version": "aaaa1111"}, "PR 链接")
    assert getattr(no_round.value, "status_code", None) == 400
    with pytest.raises(Exception) as no_ver:
        issues_mod._validate_pr_intervention({**_base, "round": 1}, "PR 链接")
    assert getattr(no_ver.value, "status_code", None) == 400
    out = issues_mod._validate_pr_intervention(
        {**_base, "round": 2, "failed_version": "aaaa1111",
         "current_version": "bbbb2222"}, "PR 链接")
    assert out[2] == 2 and out[3] == "aaaa1111" and out[4] == "bbbb2222"


def test_disposed_card_kept_for_done_cursor():
    _cursor = {"completed", "disposed"}
    _ss = _cursor & issues_mod._LIST_ALLOWED_STATUSES
    assert "disposed" in _ss
    kept = issues_mod._filter_pr_items([{"status": "disposed"}], "", _ss)
    assert kept and kept[0]["status"] == "disposed"


def test_failure_reason_is_redacted(_mock_db):
    conn = _mock_db
    raw = "failed at /root/deploy/secret-runner.sh from 10.20.30.40 token=abcd1234"
    _seed(conn, [("failed", "QA 超时", raw)], "pull_request_merged")
    reason = _diagnosis()["facts"]["failure_reason"]
    assert reason
    assert "/root/deploy" not in reason
    assert "10.20.30.40" not in reason
    assert "<redacted>" in reason


def test_manual_intervention_link_preview(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    _seed_intervention_issue(conn, 4242)
    diag = issues_mod.get_pr_failure_diagnosis(
        "test", "i6789", PR_NUM, "", 0, intervention_issue="#4242",
        user={"id": 1, "auth_type": "jwt"})
    linked = diag["linked_intervention"]
    assert linked["issue_number"] == "4242"
    assert linked["conclusion"] == "补验通过"
    assert linked["evidence"] == "https://e/1"
    _seed_intervention_issue(conn, 5353, closed=False)
    bad = issues_mod.get_pr_failure_diagnosis(
        "test", "i6789", PR_NUM, "", 0, intervention_issue="#5353",
        user={"id": 1, "auth_type": "jwt"})
    assert bad["linked_intervention"].get("error")


def test_create_intervention_reuses_existing_ticket(monkeypatch, _mock_db):
    conn = _mock_db
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")])
    fail_seq = seqs[-1]
    issues_mod._save_intervention_ticket(
        "gitcode:test/i6789", PR_NUM, fail_seq, SCENE, "verify_merged", "4242", "u")
    called = {"n": 0}

    async def _fake_create(body, user):
        called["n"] += 1
        return {"ok": True, "issue_number": 111, "created": True}

    monkeypatch.setattr(issues_center, "create_task_via_issue", _fake_create)
    body = {
        "repo_key": "gitcode:test/i6789", "title": "补验 PR 合入版本",
        "description": "PR 链接 + 失败原因 + 验收条件",
        "scene_id": SCENE,
        "pr_intervention": {"pr_number": PR_NUM, "event_seq": fail_seq,
                            "round": 1, "failed_version": "aaaa1111",
                            "action": "verify_merged", "target": "合入版本",
                            "acceptance": "补验通过"},
    }
    out = asyncio.run(issues_mod.create_issue("test", "i6789", body, _user()))
    assert out["existing"] is True and out["issue_number"] == "4242"
    assert called["n"] == 0

def test_unknown_pr_state_blocks_dispatch(_mock_db):
    conn = _mock_db
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")])
    assert _diagnosis()["facts"]["pr_status"] == "unknown"
    sug = {a["action"]: a for a in _diagnosis()["suggestions"]}
    assert sug["verify_merged"]["blocked"] is True
    assert sug["investigate_schedule"]["blocked"] is True


def test_version_change_blocks_retry(_mock_db):
    conn = _mock_db
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_opened")
    _set_payload(conn, seqs[-1], {"_review_head_sha": "aaaa1111"})
    _insert_pr_event(conn, "completed", "ok",
                     {"reviewed_head_sha": "bbbb2222"})
    diag = _diagnosis()
    assert diag["facts"]["pr_status"] == "open"
    assert diag["facts"]["failed_version"] == "aaaa1111"
    assert diag["facts"]["current_version"] == "bbbb2222"
    assert diag["facts"]["version_changed"] is True
    sug = {a["action"]: a for a in diag["suggestions"]}
    assert sug["retry"]["blocked"] is True
    assert sug["retry"]["blocked_reason"]


def test_merged_pr_retry_blocked(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    sug = {a["action"]: a for a in _diagnosis()["suggestions"]}
    assert sug["retry"]["blocked"] is True
    assert sug["retry"]["blocked_reason"]


def test_disposition_links_completed_intervention_and_carries_conclusion(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    fail_seq = seqs[-1]
    _seed_intervention_issue(conn, 4242)
    out = _dispose(fail_seq, _user(), reason="补验通过", evidence="https://e/1",
                   intervention_issue="#4242")
    assert out["linked_intervention_issue"] == "4242"
    diag = _diagnosis()
    assert diag["facts"]["existing_intervention_issue"] == "4242"
    assert diag["facts"]["existing_intervention_conclusion"] == "补验通过"
    assert diag["facts"]["existing_intervention_evidence"] == "https://e/1"


def test_link_does_not_overwrite_existing_ticket(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    fail_seq = seqs[-1]
    _seed_intervention_issue(conn, 4242)
    issues_mod._save_intervention_ticket(
        "gitcode:test/i6789", PR_NUM, fail_seq, SCENE, "verify_merged", "1111", "u")
    out = _dispose(fail_seq, _user(), intervention_issue="#4242")
    assert out["linked_intervention_issue"] == "1111"
    c = conn.cursor()
    assert c.execute(
        "SELECT issue_number FROM grape_t_pr_intervention_ticket WHERE pr_number=? AND event_seq=?",
        (PR_NUM, fail_seq)).fetchone()[0] == "1111"


def test_link_rejects_unclosed_intervention(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    _seed_intervention_issue(conn, 4242, closed=False)
    with pytest.raises(Exception) as ei:
        _dispose(seqs[-1], _user(), intervention_issue="#4242")
    assert getattr(ei.value, "status_code", None) == 400
    c = conn.cursor()
    assert c.execute("SELECT COUNT(*) FROM grape_t_pr_failure_disposition").fetchone()[0] == 0


def test_link_rejects_unowned_intervention(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    _seed_intervention_issue(conn, 4242, own_pr=False)
    with pytest.raises(Exception) as ei:
        _dispose(seqs[-1], _user(), intervention_issue="#4242")
    assert getattr(ei.value, "status_code", None) == 400


def test_ticket_write_failure_is_not_silent(monkeypatch, _mock_db):
    monkeypatch.setattr(issues_mod, "_find_intervention_ticket", lambda *a, **k: "")
    with pytest.raises(Exception):
        issues_mod._save_intervention_ticket(
            "gitcode:test/i6789", PR_NUM, 1, SCENE, "verify_merged", "9999", "u")


@pytest.mark.parametrize("pr_status,version_changed", [
    ("merged", False), ("merged", True),
    ("closed", False), ("closed", True),
    ("unknown", False), ("unknown", True),
    ("failed", False), ("failed", True),
    ("open", False), ("open", True),
])
def test_pr_suggestion_action_codes_subset_of_canonical(pr_status, version_changed):
    facts = {"pr_status": pr_status, "scene_id": "s1", "task_started": False,
             "version_changed": version_changed}
    suggestions = issues_mod._pr_diagnosis_suggestions(facts)
    emitted = {s["action"] for s in suggestions}
    assert emitted <= set(issues_mod._PR_ACTION_CODES), \
        f"unregistered PR action codes for status={pr_status}: {emitted - set(issues_mod._PR_ACTION_CODES)}"



def test_a4_narrowed_query_returns_only_requested_pr(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    with conn:
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_9999_scene-6789", "a2a_event", "qa", "other PR", "failed", "x", SCENE))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[PR_NUM])
    numbers = {int(c["number"]) for c in cards}
    assert numbers == {PR_NUM}, f"narrowed query leaked other PRs: {numbers}"
    all_cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"])
    all_numbers = {int(c["number"]) for c in all_cards}
    assert PR_NUM in all_numbers and 9999 in all_numbers


def test_a4_narrowed_query_row_count_le_pr_rounds(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "f1", "e1"), ("completed", "ok", "ok"),
                 ("failed", "f2", "e2")], "pull_request_merged")
    with conn:
        for i in range(5):
            conn.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
                "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                (RK, f"#pr_5555_{SCENE}", "a2a_event", "qa", f"other {i}", "failed", "x", SCENE))
    c = conn.cursor()
    pr_count = c.execute(
        "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id LIKE ?",
        (RK, f"#pr_{PR_NUM}_%")).fetchone()[0]
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[PR_NUM])
    # the narrowed card's events_count must equal the direct count (not 5+more)
    card = next(it for it in cards if int(it["number"]) == PR_NUM)
    assert card["events_count"] == pr_count
    assert card["events_count"] <= pr_count


def test_a4_diagnosis_endpoint_uses_narrowed_scan(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    diag_before = _diagnosis()
    with conn:
        for n in (100, 200, 300):
            conn.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
                "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                (RK, f"#pr_{n}_{SCENE}", "a2a_event", "qa", "noise", "failed", "x", SCENE))
    diag_after = _diagnosis()
    assert diag_after["facts"]["event_seq"] == diag_before["facts"]["event_seq"]
    assert diag_after["facts"]["failure_rounds"] == diag_before["facts"]["failure_rounds"]


def test_a4_disposition_endpoint_uses_narrowed_scan(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    fail_seq = seqs[-1]
    with conn:
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, f"#pr_8888_{SCENE}", "a2a_event", "qa", "noise", "failed", "x", SCENE))
    out = _dispose(fail_seq, _user())
    assert out["disposed"] is True
    assert out["card_status"] == "disposed"
    assert out["remaining_undisposed"] == 0



def test_cs4_03_narrowed_like_does_not_cross_match_pr(_mock_db):
    """CS4-03: _query_pr_subscription_events(pr_numbers=[11]) must NOT return
    events from PR 110/111/etc.  The LIKE pattern must escape `_` so it
    matches literal underscores, not any single character."""
    conn = _mock_db
    with conn:
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_11_scene-x", "a2a_event", "qa", "PR 11 event", "failed", "x", "scene-x"))
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_110_scene-x", "a2a_event", "qa", "PR 110 event", "failed", "x", "scene-x"))
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_111_scene-x", "a2a_event", "qa", "PR 111 event", "failed", "x", "scene-x"))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[11])
    numbers = {int(c["number"]) for c in cards}
    assert numbers == {11}, f"CS4-03 cross-PR leak: {numbers}"
    assert 110 not in numbers and 111 not in numbers


def test_cs4_03_narrowed_like_matches_exact_pr_only(_mock_db):
    conn = _mock_db
    with conn:
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_11_scene-x", "a2a_event", "qa", "PR 11", "failed", "x", "scene-x"))
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_110_scene-x", "a2a_event", "qa", "PR 110", "failed", "x", "scene-x"))
    cards_110 = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[110])
    assert {int(c["number"]) for c in cards_110} == {110}
    cards_11 = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[11])
    assert {int(c["number"]) for c in cards_11} == {11}



def test_cs3_08_narrowed_query_matches_carrier_form(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    with conn:
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, f"pr_{PR_NUM}_{SCENE}", "PR sub card", "pending_review", "synthetic/pr"))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[PR_NUM])
    card = next(it for it in cards if int(it["number"]) == PR_NUM)
    assert card.get("stage") == "synthetic/pr" or card.get("status") == "pending_review" \
        or "review" in str(card), f"CS3-08 carrier row missed: {card}"


def test_cs3_08_narrowed_query_no_cross_pr_carrier_leak(_mock_db):
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    with conn:
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, "pr_11_scene-x", "PR 11 card", "pending_review", "synthetic/pr"))
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, "pr_110_scene-x", "PR 110 card", "pending_review", "synthetic/pr"))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[11])
    numbers = {int(c["number"]) for c in cards}
    assert 110 not in numbers, f"CS3-08 carrier leak: {numbers}"



def test_a4_baseline_narrowed_endpoint_latency_under_200ms(_mock_db):
    import time
    conn = _mock_db
    _grant(conn)
    with conn:
        c = conn.cursor()
        for pr_n in range(1, 201):
            for ev_i in range(100):
                status = "failed" if ev_i == 99 else "completed"
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
                    "title, status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                    (RK, f"#pr_{pr_n}_scene-bench", "a2a_event", "qa",
                     f"PR {pr_n} ev {ev_i}", status, "bench", "scene-bench"))
        conn.commit()
    c = conn.cursor()
    total = c.execute(
        "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'",
        (RK,)).fetchone()[0]
    assert total >= 20000, f"expected >=20k rows, got {total}"
    target_pr = 42
    t0 = time.perf_counter()
    diag = issues_mod.get_pr_failure_diagnosis(
        "test", "i6789", target_pr, "scene-bench", 0,
        user={"id": 1, "auth_type": "jwt"})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[A4 BASELINE] 20k rows, narrowed diagnosis pr={target_pr}: "
          f"{elapsed_ms:.1f}ms (target <200ms)")
    assert diag["facts"]["failure_rounds"] >= 1
    assert elapsed_ms < 200, f"A4 latency {elapsed_ms:.1f}ms >= 200ms target"


def test_a4_baseline_narrowed_vs_full_scan_ratio(_mock_db):
    import time
    conn = _mock_db
    _grant(conn)
    with conn:
        c = conn.cursor()
        for pr_n in range(1, 201):
            for ev_i in range(100):
                status = "failed" if ev_i == 99 else "completed"
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
                    "title, status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                    (RK, f"#pr_{pr_n}_scene-bench2", "a2a_event", "qa",
                     f"PR {pr_n} ev {ev_i}", status, "bench", "scene-bench2"))
        conn.commit()
    target_pr = 99
    t0 = time.perf_counter()
    cards_narrow = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[target_pr])
    narrow_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    cards_full = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"])
    full_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[A4 RATIO] 20k rows: narrowed={narrow_ms:.1f}ms, "
          f"full={full_ms:.1f}ms, ratio={full_ms/max(narrow_ms,0.01):.1f}x")
    narrow_nums = {int(c["number"]) for c in cards_narrow}
    assert narrow_nums == {target_pr}, f"narrowed leaked: {narrow_nums}"
    full_nums = {int(c["number"]) for c in cards_full}
    assert len(full_nums) == 200, f"full scan missing PRs: {len(full_nums)}"
    assert narrow_ms <= full_ms, \
        f"narrowed {narrow_ms:.1f}ms > full {full_ms:.1f}ms"
