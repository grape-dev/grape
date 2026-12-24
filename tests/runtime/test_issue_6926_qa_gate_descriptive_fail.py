"""Issue #6926：QA 合入门禁对描述性「失败」字面误判 verdict=fail。

复现：结论文本「契约写命令内联 --json 解析失败文案」+「审查通过」被判 fail，
干净 PR 被合入门禁 409 拦截；409 回执只写 fail、不含命中词。

覆盖（回归锁，判定单元只补既有用例未覆盖的路径）：
- 描述性失败字面（失败文案/失败原因/失败日志/error message）在叙述句与项数汇总行
  均不参与质量失败判定；
- 真实失败项（不通过/驳回/需整改/禁止合入/失败率/测试失败）不被豁免吞掉；
- hit_terms 覆盖规则 1/4/6 等各失败路径，409 detail 带命中词；
- 结构化 verdict 仍优先于文本分类（回执写入通道见 test_task_complete.py）。

跑法（仓库根目录）：
PYTHONPATH=. python -m pytest -q tests/runtime/test_issue_6926_qa_gate_descriptive_fail.py
"""
import json
import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:org/issue6926"
NUM = 6926
HEAD = "a" * 40
_DESCRIPTIVE_TEXT = "契约写命令内联 --json 解析失败文案；审查通过。"
_FAIL_TEXT = "审查完成：失败（1 项阻塞）"


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, bot_gitcode_token) VALUES (?,?,?,?,?,?)",
            (REPO, "org", "issue6926", "org/issue6926", 1, "bot_issue6926_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "event_skipped", "managed_repos"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()


def _seed_issue():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', NULL, NULL, '')", (REPO, NUM))
        db.commit()


def _seed_qa(status="completed", result="", structured=None, head_sha=""):
    payload = {"delivery_sha": head_sha} if head_sha else None
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, "
            "status, result, scene_id, payload, structured_output) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO, f"#{NUM}", "a2a_event", "qa", status, result, "",
             json.dumps(payload, ensure_ascii=False) if payload else None,
             json.dumps(structured, ensure_ascii=False) if structured else None))
        db.commit()


def _clear_annotation_cache():
    from src.domains.runtime import qa_gate
    qa_gate._annotated.clear()


def test_descriptive_fail_literal_not_blocking():
    """叙述句里的缺陷名「解析失败文案」不得把「审查通过」拦成 fail。"""
    _seed_issue()
    _seed_qa(result=_DESCRIPTIVE_TEXT)
    from src.domains.runtime.qa_gate import qa_gate_check

    info = qa_gate_check(REPO, NUM)
    assert info["blocked"] is False and info["conclusion"] == "pass", info


def test_descriptive_fail_in_summary_line_not_blocking():
    """项数汇总行内的描述性失败字面同口径豁免（覆盖规则 1 早于规则 5 的旁路）。"""
    from src.domains.runtime.qa_gate import _classify_qa_text

    for _text in (
        "Standards: 1 项（解析失败文案）。审查通过。",
        # 通过结论落在汇总行之后（跨段）时同样豁免描述性字面。
        "汇总：Standards 1 项（最差：解析失败文案） | Spec 0 项（最差：无）\n审查通过。",
        "失败原因：命令解析异常；审查通过。",
        "failure log truncated; review passed.",
        "error message unclear; review passed.",
    ):
        assert _classify_qa_text(_text) == "pass", _text


def test_descriptive_exemption_keeps_real_failures():
    """豁免只针对缺陷描述，真实失败语义仍判 fail（防过度剔除）。"""
    from src.domains.runtime.qa_gate import _classify_qa_text

    for _text in ("不通过", "驳回", "需整改 2 项", "禁止合入",
                  "失败率为 30%", "测试失败，需返工", "3 tests failed",
                  "Standards 1 项（最差：违反架构规范）；审查通过。",
                  "Standards 1 项（解析失败文案）。未通过。",
                  "（解析失败文案，驳回），审查通过",
                  "（错误提示，通过率未达 100%），审查通过",
                  "Standards 1 项（解析失败文案，驳回），审查通过。",
                  "Spec 1 项（错误提示，通过率未达 100%），审查通过。"):
        assert _classify_qa_text(_text) == "fail", _text


def test_suggestion_only_unmet_standard_is_fail():
    """Issue #6926 回归（CS8-02）：建议项 + 通过率不足/部分通过/未达标 → fail。

    收尾放行条件过宽会把「通过率不足 100%」「部分用例通过」中的「通过」
    子串读成 pass，实际含未达成事实，须判 fail。
    """
    from src.domains.runtime.qa_gate import classify_qa_conclusion

    for _text in (
        "Standards 1 项（建议项）：通过率不足 100%。",
        "Standards 1 项（建议项）：部分用例通过。",
        "Standards 1 项（建议项）：未达到通过标准。",
        # 建议项只认显式通过结论：同段「审查通过」不得把未达标/部分通过读成 pass。
        "Standards 1 项（建议项）：通过率不足 100%。审查通过。",
        "Standards 1 项（建议项）：部分用例通过，审查通过。",
        # 描述性段不得放行另一段建议项的未达标（豁免按段生效）。
        "Standards 1 项（解析失败文案）。Spec 1 项（建议项）：通过率不足 100%。审查通过。",
    ):
        assert classify_qa_conclusion("completed", _text) == "fail", _text


def test_suggestion_only_explicit_pass_still_passes():
    """建议项 + 显式「结论：通过」→ pass（CS8-02 收紧不误杀正常放行）。"""
    from src.domains.runtime.qa_gate import classify_qa_conclusion

    for _text in (
        "结论：通过。Standards 1 项（建议项）。",
        "Standards 1 项（建议项）。结论：pass",
    ):
        assert classify_qa_conclusion("completed", _text) == "pass", _text


def test_hit_terms_cover_every_fail_path():
    """规则 1/4/6/7 任一失败路径都要给出命中明细，供 409 回执定位。"""
    from src.domains.runtime.qa_gate import _classify_qa_text_detail

    for _text, _expect in (
        ("Spec: 4 项需修复", "需修复"),
        ("未达到 100% 通过率", "未达到"),
        ("发现违反项", "违反"),
        (_FAIL_TEXT, "失败"),
    ):
        _verdict, _hits = _classify_qa_text_detail(_text)
        assert _verdict == "fail", _text
        assert any(_expect in _h for _h in _hits), (_text, _hits)


def test_failed_status_path_has_hit_terms():
    """终态失败（status=failed）由状态判 fail，hit_terms 仍须非空（spec:35）。"""
    from src.domains.runtime.qa_gate import evaluate_qa_conclusion

    _verdict = evaluate_qa_conclusion("failed", "测试失败 3 项")
    assert _verdict["verdict"] == "fail", _verdict
    assert _verdict["hit_terms"], _verdict
    _empty = evaluate_qa_conclusion("failed", "")
    assert _empty["verdict"] == "fail" and _empty["hit_terms"], _empty


def test_qa_gate_check_exposes_hit_terms():
    _seed_issue()
    _seed_qa(result=_FAIL_TEXT)
    from src.domains.runtime.qa_gate import qa_gate_check

    info = qa_gate_check(REPO, NUM)
    assert info["blocked"] is True and info["conclusion"] == "fail", info
    assert "失败" in info["hit_terms"], info


def test_pre_merge_409_detail_contains_hit_terms():
    from fastapi import HTTPException

    _seed_issue()
    _seed_qa(result=_FAIL_TEXT, head_sha=HEAD)
    _clear_annotation_cache()
    from src.api import git_repo_api

    _detail = {"number": 9, "body": f"close #{NUM}", "state": "open",
               "issues": [{"number": NUM}],
               "head": {"ref": f"feat/issue-{NUM}", "sha": HEAD},
               "base": {"ref": "weekly-mys", "sha": "c" * 40}}
    with patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.vcs.api_client.VcsApiClient") as _cli:
        _cli.return_value.list_issue_comments.return_value = []
        _cli.return_value.post_issue_comment.return_value = {"id": 1}
        try:
            git_repo_api._pre_merge_qa_gate(
                "org", "issue6926", 9, "gitcode", "tok", REPO,
                pr_detail=_detail, detail_loaded=True)
        except HTTPException as _exc:
            _body = _exc.detail
        else:
            raise AssertionError("expected QA gate 409")
    assert "失败" in _body["hit_terms"], _body
    assert "hit:" in _body["message"], _body


def test_structured_verdict_overrides_text():
    """结构化 verdict 为权威值，优先于会把「不通过」字面读成 fail 的文本分类。"""
    _seed_issue()
    _seed_qa(result="不通过（文本误判）", structured={"verdict": "pass",
                                                "conclusion": "审查通过"})
    from src.domains.runtime.qa_gate import qa_gate_check

    info = qa_gate_check(REPO, NUM)
    assert info["blocked"] is False and info["conclusion"] == "pass", info
    assert info["verdict_source"] == "structured", info

def test_structured_and_next_step_fail_paths_have_hit_terms():
    """结构化 verdict=fail 与 next_step=a2a_coding 两条失败路径也要给出命中明细。"""
    from src.domains.runtime.qa_gate import evaluate_qa_conclusion

    _structured = evaluate_qa_conclusion(
        "completed", "review done", structured={"verdict": "fail"})
    assert _structured["verdict"] == "fail", _structured
    assert _structured["hit_terms"], _structured
    _next_step = evaluate_qa_conclusion(
        "completed", "need fix", structured={"next_step": "a2a_coding"})
    assert _next_step["verdict"] == "fail", _next_step
    assert _next_step["hit_terms"], _next_step


def test_explicit_text_verdict_fail_has_hit_terms():
    """显式 verdict=FAIL 的失败路径同样给出 hit_terms（spec:35 任一失败路径非空）。"""
    from src.domains.runtime.qa_gate import evaluate_qa_conclusion

    _r = evaluate_qa_conclusion("completed", "审查完成，verdict=FAIL，需返工")
    assert _r["verdict"] == "fail", _r
    assert _r["hit_terms"], _r
