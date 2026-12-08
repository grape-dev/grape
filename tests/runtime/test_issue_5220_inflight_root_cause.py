# -*- coding: utf-8 -*-
"""Issue #5220：A2A 派发 coding 前「同技能 + 同根因」在途复核测试。

覆盖验收标准：
- 命中同技能同根因的在途 open PR / 兄弟 Issue → 归并（skipped，不派发）；
- 边界不明确 → 仅标注潜在关联 Issue，不阻断派发；
- 候选查询失败 → fail-open 放行；
- 时间窗与关键词阈值可配置。
"""
from src.api import a2a_dispatch as dispatch_mod
from src.api import a2a_dispatch_guard as guard


def _reader(open_prs=None, siblings=None, title="", body=""):
    def _read(repo_key, issue_number, window_seconds):
        return {"title": title, "body": body,
                "open_prs": open_prs or [], "siblings": siblings or []}
    return _read


def _feedback_body(skill="grape-skill-coding", category="workflow", n=402,
                   text="coding-cli 注入基址 301/HTML 排障"):
    return (f"## 用户反馈\n\n- 后台 id：{n}\n"
            f"- 提交人：Agent 反馈（source=agent，skill={skill}，category={category}）\n"
            f"- 原文：{text}\n")


def test_extract_and_match_signature():
    a = guard.extract_root_cause_signature(
        "[user feedback][402] coding-cli 注入基址 301/HTML", _feedback_body())
    b = guard.extract_root_cause_signature(
        "[user feedback][410] coding-cli 注入基址 301/HTML 排障", _feedback_body(n=410))
    other = guard.extract_root_cause_signature(
        "[user feedback][900] qa-cli verdict parse",
        _feedback_body(skill="grape-skill-qa", n=900,
                       text="qa-cli verdict parse mismatch"))
    assert a["skill"] == "grape-skill-coding"
    assert a["category"] == "workflow"
    assert guard.match_root_cause(a, b, 2) == "same"
    assert guard.match_root_cause(a, other, 2) == ""


def test_same_root_cause_open_pr_is_merged_and_audited():
    reader = _reader(
        open_prs=[{"number": 1997,
                   "title": "[coding-cli] 注入基址 301/HTML 修复",
                   "body": "source=agent，skill=grape-skill-coding，category=workflow "
                           "coding-cli 注入基址 301"}],
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    info = guard.guard_inflight_root_cause_dispatch(
        "gitcode:owner/repo", "5220", "coding",
        skill_name="implementation", candidate_reader=reader)
    assert info["verdict"] == "merge", info
    assert info["duplicate"]["kind"] == "pr"
    assert info["duplicate"]["number"] == 1997


def test_same_root_cause_sibling_issue_is_merged():
    reader = _reader(
        siblings=[{"number": 4278,
                   "title": "[user feedback][410] coding-cli 注入基址 301/HTML",
                   "body": _feedback_body(n=410)}],
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    info = guard.guard_inflight_root_cause_dispatch(
        "gitcode:owner/repo", "5220", "coding",
        skill_name="implementation", candidate_reader=reader)
    assert info["verdict"] == "merge", info
    assert info["duplicate"]["kind"] == "issue"
    assert info["duplicate"]["number"] == 4278


def test_boundary_unclear_is_annotated_only(monkeypatch):
    annotated = []
    monkeypatch.setattr(guard, "_annotate_potential_related",
                        lambda repo_key, issue_number, related: annotated.append(related))
    reader = _reader(
        siblings=[{"number": 4278,
                   "title": "coding-cli 注入基址排障（另一条反馈）",
                   "body": "source=agent，skill=grape-skill-coding，category=bug"}],
        title="[user feedback][402] coding-cli 注入基址 301/HTML",
        body=_feedback_body())
    info = guard.guard_inflight_root_cause_dispatch(
        "gitcode:owner/repo", "5220", "coding",
        skill_name="implementation", candidate_reader=reader)
    assert info["verdict"] == "related", info
    assert info["related_issues"][0]["number"] == 4278
    assert annotated and annotated[0][0]["number"] == 4278


def test_candidate_query_failure_fails_open():
    def _boom(*_a, **_k):
        raise RuntimeError("vcs timeout")
    info = guard.guard_inflight_root_cause_dispatch(
        "gitcode:owner/repo", "5220", "coding",
        skill_name="implementation", candidate_reader=_boom)
    assert info["verdict"] == "none"
    assert info["degraded"] is True


def test_non_coding_target_skips_review():
    def _boom(*_a, **_k):
        raise AssertionError("reader must not be called for non-coding target")
    info = guard.find_inflight_root_cause_duplicate(
        "gitcode:owner/repo", "5220", "qa", candidate_reader=_boom)
    assert info["verdict"] == "none"
    assert info["skipped_review"] == "not_coding"


def test_time_window_and_threshold_are_configurable(monkeypatch):
    monkeypatch.setenv("A2A_ROOT_CAUSE_WINDOW_SECONDS", "120")
    monkeypatch.setenv("A2A_ROOT_CAUSE_KEYWORD_THRESHOLD", "5")
    assert guard.root_cause_window_seconds() == 120
    assert guard.root_cause_keyword_threshold() == 5

    reader = _reader(
        open_prs=[{"number": 1997, "title": "coding-cli 注入基址 301",
                   "body": _feedback_body()}],
        title="[user feedback][402] coding-cli 注入基址 301",
        body=_feedback_body())
    info = guard.find_inflight_root_cause_duplicate(
        "gitcode:owner/repo", "5220", "coding",
        candidate_reader=reader, threshold=5)
    # 关键词重合不足阈值 → 仅潜在关联，绝不归并。
    assert info["verdict"] == "related", info


def test_open_pr_window_filter(monkeypatch):
    from datetime import datetime, timedelta, timezone

    class _Client:
        def list_prs(self, state="open", max_pages=5):
            now = datetime.now(timezone.utc)
            return [
                {"number": 2, "title": "recent",
                 "created_at": (now - timedelta(seconds=10)).isoformat()},
                {"number": 1, "title": "old",
                 "created_at": (now - timedelta(hours=3)).isoformat()},
            ]

    prs = guard._collect_inflight_open_prs(_Client(), 3600)
    assert [p["number"] for p in prs] == [2]


def test_run_a2a_dispatch_folds_duplicate_root_cause(monkeypatch):
    monkeypatch.setattr(
        guard, "guard_inflight_root_cause_dispatch",
        lambda *a, **k: {"verdict": "merge",
                         "duplicate": {"kind": "pr", "number": 1997, "ref": "PR #1997"}})
    monkeypatch.setattr(
        "src.api.event_store.find_terminal_event_replay", lambda *a, **k: {})
    monkeypatch.setattr("src.api.event_store.is_event_reissue", lambda *a, **k: False)
    resp = dispatch_mod.run_a2a_dispatch(
        "gitcode:owner/repo", 0, "coding", {"payload": {"issue_number": "5220"}},
        skill_name="implementation", issue_number="5220")
    assert resp["status"] == "skipped", resp
    assert resp["skipped"] == "duplicate_root_cause", resp
    assert resp["folded"] is True


def test_run_a2a_dispatch_annotates_potential_related(monkeypatch):
    monkeypatch.setattr(
        guard, "guard_inflight_root_cause_dispatch",
        lambda *a, **k: {"verdict": "related",
                         "related_issues": [{"kind": "issue", "number": 4278,
                                             "ref": "#4278"}]})
    monkeypatch.setattr(
        "src.api.event_store.find_terminal_event_replay", lambda *a, **k: {})
    monkeypatch.setattr("src.api.event_store.is_event_reissue", lambda *a, **k: False)
    monkeypatch.setattr(dispatch_mod, "_maybe_pre_dispatch_hold",
                        lambda *a, **k: {"status": "held"})
    monkeypatch.delenv("A2A_ROOT_CAUSE_REVIEW", raising=False)
    evt = {"payload": {"issue_number": "5220"}}
    resp = dispatch_mod.run_a2a_dispatch(
        "gitcode:owner/repo", 0, "coding", evt,
        skill_name="implementation", issue_number="5220")
    assert resp == {"status": "held"}
    assert evt["payload"]["potential_related_issues"][0]["number"] == 4278