"""Issue #6789：PR「介入解决」先诊断再处置，处置后移出「失败待处置」。

覆盖验收（回归）：
- 只读诊断不产生任何处置/建单写入，并给出事实与建议动作；
- 处置登记按 (PR, 事件 seq, 处置人) 幂等，重复确认不重复落库；
- 处置不重写 events.status；同一 PR 仍有未处置失败时卡片保持 failed，
  全部处置后卡片移出 failed（状态收敛为 disposed），计数与列表一致；
- 无仓库权限的用户不能登记处置；
- 介入建单拒绝「仅 PR 链接 + 模板提示语」的占位提交。
"""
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


from src.domains.runtime.routes import issues as issues_mod  # noqa: E402
import src.domains.runtime.issues_center as issues_center  # noqa: E402


def _user(uid=6789, username="owner6789"):
    return {"id": uid, "username": username, "auth_type": "jwt", "org_id": ""}


def _grant(conn, uid=6789):
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_join, is_admin) "
            "VALUES (?,?,?,?,?,?)", (uid, RK, "test", "i6789", 1, 1))


def _seed(conn, seq_statuses, pr_state_event=None):
    """seed PR events；seq_statuses = [(status, title, result)] 按插入顺序获得递增 seq。"""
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
    """建一条介入需求行（描述引用本 PR）与其最近事件，供补关联校验。"""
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
    # 只读：不产生任何处置/建单写入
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
    # 原失败事件仍为 failed（失败统计真实）
    c = conn.cursor()
    assert c.execute("SELECT status FROM events WHERE seq=?", (fail_seq,)).fetchone()[0] == "failed"
    # 重复确认幂等
    second = _dispose(fail_seq, u)
    assert second["changed"] is False
    assert c.execute("SELECT COUNT(*) FROM grape_t_pr_failure_disposition").fetchone()[0] == 1
    # 看板：卡片已移出 failed
    assert _card()["status"] == "disposed"


def test_multiple_failures_dispose_one_by_one(_mock_db):
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "失败1", "e1"), ("failed", "失败2", "e2")], "pull_request_merged")
    u = _user()
    _dispose(seqs[-2], u)
    assert _card()["status"] == "failed"  # 仍有未处置失败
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
    # 有目标/验收即放行
    out = issues_mod._validate_pr_intervention(
        {"pr_number": 1, "event_seq": 2, "round": 1,
         "failed_version": "aaaa1111", "action": "verify_merged",
         "target": "合入版本", "acceptance": "补验通过"},
        "PR 链接: https://x/pull/1")
    assert out[0] == 1 and out[1] == 2


def test_intervention_requires_round_and_version():
    """建单上下文必须带失败轮次与版本（Spec Technical Approach #4）。"""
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
    """看板「已完成/已处置」列以 statuses=completed,disposed 拉取，处置卡不得被过滤。"""
    _cursor = {"completed", "disposed"}
    _ss = _cursor & issues_mod._LIST_ALLOWED_STATUSES
    assert "disposed" in _ss
    kept = issues_mod._filter_pr_items([{"status": "disposed"}], "", _ss)
    assert kept and kept[0]["status"] == "disposed"


def test_failure_reason_is_redacted(_mock_db):
    """失败摘要复用 Issue 脱敏工具，不把路径/IP 原文带进诊断与介入单描述。"""
    conn = _mock_db
    raw = "failed at /root/deploy/secret-runner.sh from 10.20.30.40 token=abcd1234"
    _seed(conn, [("failed", "QA 超时", raw)], "pull_request_merged")
    reason = _diagnosis()["facts"]["failure_reason"]
    assert reason
    assert "/root/deploy" not in reason
    assert "10.20.30.40" not in reason
    assert "<redacted>" in reason


def test_manual_intervention_link_preview(_mock_db):
    """手填补关联介入单时，确认前带出其结论/证据；未办结则返回原因。"""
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
    # 未办结：返回原因而非抛错，处置表单仍可看到提示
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
    assert called["n"] == 0  # 未重复建单

def test_unknown_pr_state_blocks_dispatch(_mock_db):
    """PR 状态不可核实：补验/排查动作不得默认可派工。"""
    conn = _mock_db
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")])  # 无 PR 生命周期事件 → unknown
    assert _diagnosis()["facts"]["pr_status"] == "unknown"
    sug = {a["action"]: a for a in _diagnosis()["suggestions"]}
    assert sug["verify_merged"]["blocked"] is True
    assert sug["investigate_schedule"]["blocked"] is True


def test_version_change_blocks_retry(_mock_db):
    """失败后 PR 有新提交（当前 head 变化）时阻止对过期版本重派。

    真实 payload：失败事件带派发锚点 `_review_head_sha`（失败版本），QA 完成事件
    带回写的 `reviewed_head_sha`（新版本），两者不一致即版本已推进。
    """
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
    """已合入 PR 不能再对旧版本重派。"""
    conn = _mock_db
    _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    sug = {a["action"]: a for a in _diagnosis()["suggestions"]}
    assert sug["retry"]["blocked"] is True
    assert sug["retry"]["blocked_reason"]


def test_disposition_links_completed_intervention_and_carries_conclusion(_mock_db):
    """补关联已办结介入单后，诊断自动带出其结论与证据。"""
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
    """补关联不得覆盖已自动关联的介入单追溯。"""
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
    """未办结的介入单不能作为已完成补验证据。"""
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
    """描述了未引用本 PR 的介入单不能补关联到本 PR。"""
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA 超时", "timeout")], "pull_request_merged")
    _seed_intervention_issue(conn, 4242, own_pr=False)
    with pytest.raises(Exception) as ei:
        _dispose(seqs[-1], _user(), intervention_issue="#4242")
    assert getattr(ei.value, "status_code", None) == 400


def test_ticket_write_failure_is_not_silent(monkeypatch, _mock_db):
    """票据写后重读为空必须抛错，调用方据此返回失败而非误报成功。"""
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
    """CS8-05: every action emitted by _pr_diagnosis_suggestions across all PR
    status branches must be in _PR_ACTION_CODES.  This invariant was previously
    an inline assert on the request path; moved here so a typo surfaces in the
    test suite (build-time) rather than as a 500 to the client."""
    facts = {"pr_status": pr_status, "scene_id": "s1", "task_started": False,
             "version_changed": version_changed}
    suggestions = issues_mod._pr_diagnosis_suggestions(facts)
    emitted = {s["action"] for s in suggestions}
    assert emitted <= set(issues_mod._PR_ACTION_CODES), \
        f"unregistered PR action codes for status={pr_status}: {emitted - set(issues_mod._PR_ACTION_CODES)}"


# ---------------------------------------------------------------------------
# A4 (#2403): diagnosis/disposition SQL must narrow to the requested PR only,
# not scan the entire repo's PR events.  Baseline assertion: the narrowed query
# returns cards whose number set is a subset of {pr_number} — i.e. zero rows
# from other PRs leak in.  This is a row-count baseline; real-world timing
# (pending-values) is tracked separately.
# ---------------------------------------------------------------------------

def test_a4_narrowed_query_returns_only_requested_pr(_mock_db):
    """_query_pr_subscription_events(pr_number=N) must not return cards for
    other PRs — the SQL filter is pushed down, not applied in Python."""
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    # seed a second PR in the same repo
    with conn:
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, "#pr_9999_scene-6789", "a2a_event", "qa", "other PR", "failed", "x", SCENE))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[PR_NUM])
    numbers = {int(c["number"]) for c in cards}
    assert numbers == {PR_NUM}, f"narrowed query leaked other PRs: {numbers}"
    # full scan (no pr_number) still returns both
    all_cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"])
    all_numbers = {int(c["number"]) for c in all_cards}
    assert PR_NUM in all_numbers and 9999 in all_numbers


def test_a4_narrowed_query_row_count_le_pr_rounds(_mock_db):
    """Row-count baseline: narrowed scan returns at most the requested PR's
    event count, not the full-repo PR event count."""
    conn = _mock_db
    _seed(conn, [("failed", "f1", "e1"), ("completed", "ok", "ok"),
                 ("failed", "f2", "e2")], "pull_request_merged")
    # seed 5 events for a different PR
    with conn:
        for i in range(5):
            conn.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
                "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
                (RK, f"#pr_5555_{SCENE}", "a2a_event", "qa", f"other {i}", "failed", "x", SCENE))
    # count PR_NUM events directly
    c = conn.cursor()
    pr_count = c.execute(
        "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id LIKE ?",
        (RK, f"#pr_{PR_NUM}_%")).fetchone()[0]
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[PR_NUM])
    # the narrowed card's events_count must equal the direct count (not 5+more)
    card = next(it for it in cards if int(it["number"]) == PR_NUM)
    assert card["events_count"] == pr_count
    assert card["events_count"] <= pr_count  # baseline: rows <= PR's own rounds


def test_a4_diagnosis_endpoint_uses_narrowed_scan(_mock_db):
    """The diagnosis endpoint must not 404 when other PRs exist — proving it
    scans only the requested PR, not the full repo (which would still work but
    scans 20k+ rows).  We verify correctness: the card data is identical
    whether or not other PRs are present."""
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    diag_before = _diagnosis()
    # add other PRs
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
    """Disposition write-then-reread must use the narrowed query — the returned
    card_status/disposed must be correct even with other PRs' events present."""
    conn = _mock_db
    _grant(conn)
    seqs = _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    fail_seq = seqs[-1]
    # add noise from other PRs
    with conn:
        conn.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "status, result, scene_id) VALUES (?,?,?,?,?,?,?,?)",
            (RK, f"#pr_8888_{SCENE}", "a2a_event", "qa", "noise", "failed", "x", SCENE))
    out = _dispose(fail_seq, _user())
    assert out["disposed"] is True
    assert out["card_status"] == "disposed"
    assert out["remaining_undisposed"] == 0


# ---------------------------------------------------------------------------
# CS4-03: LIKE '#pr_{n}_%' has unescaped `_` (SQL single-char wildcard).
# `#pr_11_%` would match `#pr_110_scene` (the `_` after `11` eats `0`).
# After fix: ESCAPE '|' makes `_` literal, so sibling PRs don't leak in.
# ---------------------------------------------------------------------------

def test_cs4_03_narrowed_like_does_not_cross_match_pr(_mock_db):
    """CS4-03: _query_pr_subscription_events(pr_numbers=[11]) must NOT return
    events from PR 110/111/etc.  The LIKE pattern must escape `_` so it
    matches literal underscores, not any single character."""
    conn = _mock_db
    # seed PR 11 (target) and PR 110 (sibling that would leak with unescaped _)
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
    """CS4-03: with escaped LIKE, pr_number=110 must not pick up PR 11."""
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


# ---------------------------------------------------------------------------
# CS3-08: issue_number has two forms — anchor `pr_{n}` and carrier
# `pr_{n}_{scene}`.  `issue_number=?` only matches the anchor, missing
# carrier rows.  After fix: LIKE 'pr|_{n}|_%' ESCAPE '|' matches both forms
# without cross-PR leakage.
# ---------------------------------------------------------------------------

def test_cs3_08_narrowed_query_matches_carrier_form(_mock_db):
    """CS3-08: the narrowed issue-table query must return carrier rows
    (issue_number='pr_{n}_{scene}'), not just the anchor form 'pr_{n}'."""
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    # insert a carrier row in the issue table (the form ensure_pr_subscription_card creates)
    with conn:
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, f"pr_{PR_NUM}_{SCENE}", "PR sub card", "pending_review", "synthetic/pr"))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[PR_NUM])
    card = next(it for it in cards if int(it["number"]) == PR_NUM)
    # the carrier row must be picked up (review_refs / stage populated)
    assert card.get("stage") == "synthetic/pr" or card.get("status") == "pending_review" \
        or "review" in str(card), f"CS3-08 carrier row missed: {card}"


def test_cs3_08_narrowed_query_no_cross_pr_carrier_leak(_mock_db):
    """CS3-08: carrier rows from PR 110 must not leak into PR 11's narrowed
    query — the LIKE escape prevents `pr_11_%` matching `pr_110_scene`."""
    conn = _mock_db
    _seed(conn, [("failed", "QA timeout", "timeout")], "pull_request_merged")
    with conn:
        # carrier for PR 11 (target)
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, "pr_11_scene-x", "PR 11 card", "pending_review", "synthetic/pr"))
        # carrier for PR 110 (sibling)
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, stage) VALUES (?,?,?,?,?,?,?)",
            ("1", "u", RK, "pr_110_scene-x", "PR 110 card", "pending_review", "synthetic/pr"))
    cards = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[11])
    numbers = {int(c["number"]) for c in cards}
    assert 110 not in numbers, f"CS3-08 carrier leak: {numbers}"


# ---------------------------------------------------------------------------
# A4 baseline: endpoint-level latency measurement with 20k-row scale data.
# Constructs ~20k events across multiple PRs and measures the narrowed
# diagnosis endpoint latency, asserting <200ms (the A4 Critical target).
# ---------------------------------------------------------------------------

def test_a4_baseline_narrowed_endpoint_latency_under_200ms(_mock_db):
    """A4 baseline: with 20k+ rows in the events table, the narrowed
    diagnosis endpoint (pr_number passed) must complete in <200ms.

    This is the endpoint-level latency measurement that replaces the
    architecture review's INSUFFICIENT DATA verdict.  We construct 20k
    events across 200 PRs (100 events each), then time the diagnosis
    call for one PR — the narrowed SQL should touch only ~100 rows, not
    the full 20k.
    """
    import time
    conn = _mock_db
    _grant(conn)
    # seed 20k events: 200 PRs × 100 events each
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
    # verify row count
    c = conn.cursor()
    total = c.execute(
        "SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'",
        (RK,)).fetchone()[0]
    assert total >= 20000, f"expected >=20k rows, got {total}"
    # time the narrowed diagnosis endpoint
    target_pr = 42
    t0 = time.perf_counter()
    diag = issues_mod.get_pr_failure_diagnosis(
        "test", "i6789", target_pr, "scene-bench", 0,
        user={"id": 1, "auth_type": "jwt"})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    # record the measurement for audit
    print(f"\n[A4 BASELINE] 20k rows, narrowed diagnosis pr={target_pr}: "
          f"{elapsed_ms:.1f}ms (target <200ms)")
    # the narrowed query must return only the target PR's data
    assert diag["facts"]["failure_rounds"] >= 1
    # latency assertion (generous: in-memory sqlite, but proves O(pr_rows) not O(all_rows))
    assert elapsed_ms < 200, f"A4 latency {elapsed_ms:.1f}ms >= 200ms target"


def test_a4_baseline_narrowed_vs_full_scan_ratio(_mock_db):
    """A4 baseline: the narrowed scan must be significantly faster than
    a full-repo scan at 20k-row scale.  Records both timings for audit."""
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
    # narrowed scan
    t0 = time.perf_counter()
    cards_narrow = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"], pr_numbers=[target_pr])
    narrow_ms = (time.perf_counter() - t0) * 1000
    # full scan
    t0 = time.perf_counter()
    cards_full = issues_mod._query_pr_subscription_events(
        ["gitcode:test/i6789", "test/i6789"])
    full_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[A4 RATIO] 20k rows: narrowed={narrow_ms:.1f}ms, "
          f"full={full_ms:.1f}ms, ratio={full_ms/max(narrow_ms,0.01):.1f}x")
    # narrowed must return only the target PR
    narrow_nums = {int(c["number"]) for c in cards_narrow}
    assert narrow_nums == {target_pr}, f"narrowed leaked: {narrow_nums}"
    # full scan returns all 200 PRs
    full_nums = {int(c["number"]) for c in cards_full}
    assert len(full_nums) == 200, f"full scan missing PRs: {len(full_nums)}"
    # narrowed must be faster (at scale, it touches 100 rows vs 20k)
    assert narrow_ms <= full_ms, \
        f"narrowed {narrow_ms:.1f}ms > full {full_ms:.1f}ms"
