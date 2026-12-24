"""Issue #7413：QA 放行与拦截结论经合入门禁路径的判定。

放行覆盖显式放行/通过、零值、否定式零残留、历史闭环与已闭环计数，以及缺陷名词作
产物修饰语的叙述；拦截覆盖真实未闭环、否定式放行、未达成放行条件、部分闭环差额、
另起主语的限定、独立残余项与英文残余谓语。
"""
import json
import os
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

REPO = "gitcode:org/issue7413"
NUM = 7413
HEAD = "c" * 40


def _pr_detail() -> dict:
    return {"number": 9, "body": f"close #{NUM}", "state": "open",
            "issues": [{"number": NUM}],
            "head": {"ref": f"feat/issue-{NUM}", "sha": HEAD}}


def _seed_qa(result: str, structured: dict | None = None):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
            "status, completed_at, completed_reason, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', NULL, NULL, '')", (REPO, NUM))
        _payload = json.dumps({"delivery_sha": HEAD, "result_sha": HEAD})
        _struct = json.dumps(structured) if structured is not None else None
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
            "result, scene_id, payload, structured_output) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO, f"#{NUM}", "a2a_event", "qa", "completed", result, "", _payload,
             _struct))
        db.commit()
    set_issue_stage(REPO, f"#{NUM}", "sre", "sre")


def _run_pre_merge_gate():
    from src.api.git_repo_api import _pre_merge_qa_gate
    with patch("src.api.merge_gate.record_gate_log"), \
            patch("src.domains.runtime.qa_gate.annotate_qa_failures"):
        _pre_merge_qa_gate("org", "issue7413", 9, "gitcode", "tok", REPO,
                           pr_detail=_pr_detail(), detail_loaded=True)


@pytest.fixture(scope="module", autouse=True)
def _repo_fixture():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, bot_gitcode_token) VALUES (?,?,?,?,?,?)",
            (REPO, "org", "issue7413", "org/issue7413", 1, "bot_issue7413_token"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "event_skipped", "grape_t_gate_logs",
                   "managed_repos"):
            try:
                c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
            except Exception:
                pass
        db.commit()


ACQUIT_TEXTS = (
    "第 4 轮复审放行：Standards 0 / Spec 0 / 五维 0（observed）；merge-danger two-way，"
    "blast radius 仅 doctor --json-out 的 has_more 与下游取值口径；"
    "历史打回项全部 head 实测闭环。",
    "结论：放行",
    "可合入",
    "无打回",
    "打回 0 条",
    "上轮打回 2 条已闭环",
    "已修复 2 个问题",
    "2 exceptions have been fixed",
    "2 bugs found, both fixed",
    "2 个问题经核实为误报，结论：通过",
    "2 bugs fixed but 20 tests pass",
    "2 bugs fixed; adds crash reporting, 结论：通过",
    "2 bugs fixed; adds crash and exception handling，结论：通过",
    "2 bugs fixed; adds crash reporting tools，结论：通过",
    "adds regression anomaly detection，结论：通过",
    "adds crash early detection，结论：通过",
    "adds crash friendly handling，结论：通过",
    "去除了 1 个重复项后，结论：通过",
    "发现 2 个问题，两个已修复，结论：通过",
    "2 bugs fixed, none of the crashes remain",
    "未发现缺陷且满足放行条件",
    "未发现问题并满足验收要求",
    "不符合要求的问题均已修复，结论：通过",
    "不满足关闭标准的项已修复，结论：通过",
    "未发现不符合要求的项，结论：通过",
    "不符合要求的功能已移除，结论：通过",
    "未达到标准的用例已删除，结论：通过",
    "不满足要求的接口已下线，结论：通过",
    "不符合要求的配置已清理，结论：通过",
    "introduced new bugs; all have been fixed, 结论：通过",
    "introduced new bugs; none remain",
    "has an open issue, now fixed",
    "未发现拒绝放行的情形",
    "无拒绝放行",
    "没有发现拒绝放行",
    "没有发现拒绝放行的情形",
    "没发现拒绝放行",
    "没有发现任何拒绝放行",
    "没有发现任何拒绝合入",
    "没有发现任何拒绝放行的情形",
    "没有出现任何拒绝放行",
    "没有发现过拒绝放行",
    "没有看到拒绝放行",
    "非必改项通过，结论：通过",
    "非必改项均已通过",
    "非必改项均通过",
    "并非不通过，结论：通过",
    "未见反对放行的记录",
    "introduced new bugs; all of which have been fixed",
    "introduced new bugs; they have all been fixed",
    "introduced new bugs; they've all been fixed",
    "introduced new bugs; that have all been fixed",
    "introduced new bugs; none of which are open",
    "introduced new bugs; none of which are still open",
    "introduced new bugs; none are still open",
    "introduced new bugs; none of them are open",
    "introduced new bugs; all of them are fixed",
    "introduced new bugs; which is now fixed",
    "introduced new bugs; all of which are now fixed",
    "introduced new bugs; they were all resolved",
    "introduced new bugs; none of which remain",
    "2 bugs were introduced; all of which have been fixed",
    "2 bugs were introduced; they have all been fixed",
    "2 bugs were introduced; which is now fixed",
    "introduced new bugs; none of which are outstanding",
    "introduced new bugs; none of which are left",
    "introduced new bugs; they're all fixed",
    "introduced new bugs; they're now all fixed",
    "introduced new bugs; none of which are unresolved",
    "1 open issue remains, now fixed",
    "2 open items remain, now fixed",
    "未发现任何不予放行",
    "未发现任何暂缓放行",
    "未发现任何不批准放行",
    "没有发现到拒绝放行",
    "未出现任何暂缓放行",
    "未发现任何不准予合入",
    "没有发现过不同意合入",
    "未发现未满足的放行条件，结论：通过",
    "不存在未满足的放行条件",
    "没有任何未满足的放行条件",
    "没有发现未满足的放行条件",
    "未满足的放行条件已经闭环，结论：通过",
    "2 open issues were found; both were fixed",
    "has 2 open issues; all have been fixed",
    "had 2 open issues; they have all been fixed",
    "2 open issues were found, both were fixed",
    "2 open issues were found. Both have been fixed.",
    "2 open issues were found and both have been fixed",
    "2 open issues were found, they were all fixed",
    "2 open issues were found; none remain",
    "2 open issues were found; neither remains",
    "2 bugs were found. Both have been fixed.",
    "2 bugs were found; neither remains",
    "2 open issues were found, none remain",
    "2 open issues were found. None remain.",
    "2 open issues were found, neither remains",
    "2 open bugs were found, none remain",
    "2 bugs were found and none remain",
    "2 open issues were found, and both were fixed",
    "未满足的放行条件已闭环，结论：通过。上线后需确认监控告警正常。",
    "未满足的放行条件已闭环，结论：通过。文档待补充示例。",
    "2 open issues were found。none remain",
    "2 bugs were found。all fixed",
    "发现 2 个问题，并已全部修复，结论：通过",
    "发现 2 个问题，现已全部修复，结论：通过",
    "发现 2 个问题，目前已全部修复，结论：通过",
    "发现 2 个问题，当前已全部修复，结论：通过",
    "发现 2 个问题，且已全部修复",
    "发现 2 个问题，昨日已全部修复",
    "发现 2 个问题，随后已全部修复",
    "发现 2 个问题。均已修复，结论：通过",
    "发现 2 个问题。全部修复，结论：通过",
    "发现 2 个问题。都已修复，结论：通过",
    "发现 2 个问题。皆已修复",
    "发现 2 个问题。已全部修复，结论：通过",
    "2 bugs found; fixed them all",
    "2 bugs found; fixed all of them",
    "2 bugs found; fixed both",
    "2 bugs found; fixed every one",
    "2 bugs found. fixed them all",
)

FAILURE_TEXTS = (
    "需修复 3 项",
    "3 项 Required 未闭环",
    "结论：打回",
    "打回 2 条，已修复 1 条",
    "不予放行",
    "不放行",
    "拒绝放行",
    "部分放行",
    "不适合放行",
    "不适宜合入",
    "未获批准即放行",
    "没有批准就放行",
    "未获正式批准后放行",
    "不得放行",
    "未经批准不得放行",
    "放行条件未满足",
    "合入条件尚不满足",
    "尚不符合放行条件",
    "放行条件远未成熟",
    "尚不具备放行条件",
    "放行条件待确认",
    "放行条件尚未评估",
    "放行条件离成熟还差得远",
    "驳回 0 项，但仍有 2 个 bug",
    "2 个问题，已修复 1 个",
    "2 bugs have not been fixed",
    "2 failures fixed, 1 remains",
    "2 bugs found; all fixed except 1",
    "2 bugs fixed but 1 new bug found",
    "修复引入了 1 个新 bug，结论：通过",
    "2 failures fixed, but the build is broken",
    "introduced new bugs yesterday，结论：通过",
    "introduced new bugs time and again，结论：通过",
    "introduced new bugs severely affecting production，结论：通过",
    "introduced new bugs countless times",
    "introduced new bugs dozens of times",
    "introduced new bugs right away",
    "introduced new bugs affecting production",
    "has an open issue，结论：通过",
    "仍有 2 个严重 bug",
    "未全部满足验收要求，结论：通过",
    "未全部符合放行条件，结论：通过",
    "未全部满足关闭标准，结论：通过",
    "部分满足验收要求，结论：通过",
    "部分符合放行条件，结论：通过",
    "大部分满足放行条件，结论：通过",
    "基本满足验收要求，结论：通过",
    "introduced new bugs; all have not been fixed",
    "introduced new bugs; all will be fixed",
    "并非全部满足放行条件，结论：通过",
    "并非完全满足验收要求",
    "放行条件并非全部满足，结论：通过",
    "不是所有验收要求都满足，结论：通过",
    "未满足全部验收要求",
    "并非所有验收要求都满足",
    "验收要求并非全部满足",
    "非全部满足放行条件",
    "并非每一项验收要求都满足",
    "不是所有测试都通过",
    "不是所有测试均已通过",
    "不是所有测试都已通过",
    "不是所有检查项均已通过",
    "并非所有检查项均已通过，结论：通过",
    "非全部验收项均得到满足",
    "并非所有验收要求都可以满足",
    "并非所有验收要求均可满足",
    "并非所有验收要求能被满足",
    "不是所有验收要求都可以满足",
    "不是所有验收要求都能被满足",
    "没有完全满足验收要求",
    "验收要求均未满足",
    "放行条件没有全部满足",
    "未满足所有放行条件",
    "不满足全部验收要求",
    "发现拒绝放行",
    "introduced new bugs; all of which have not been fixed",
    "introduced new bugs; they have not all been fixed",
    "introduced new bugs; they will all be fixed",
    "2 bugs were introduced; all of which have not been fixed",
    "2 bugs were introduced; they have not all been fixed",
    "并非所有测试能够通过",
    "不是所有测试能够通过",
    "不是所有的测试都通过了",
    "并非所有测试都满足要求",
    "并非所有检查项都能通过",
    "不是所有用例都已经通过",
    "并非所有验收项都会满足",
    "不是所有必改项均已修复",
    "并非所有必改项都已闭环",
    "并非所有必改项都得到了修复",
    "并非所有整改项均闭环",
    "不是所有验收要求都已经满足",
    "不是所有验收项都得到了满足",
    "并非所有验收要求都得到了满足",
    "has 2 open issues",
    "has two open issues",
    "2 outstanding issues",
    "未满足的放行条件仍然存在",
    "2 open issues were found; one remains",
    "2 open issues were found, none were fixed",
    "2 open issues were found, only 1 was fixed",
    "2 open issues were found. Fixed the build.",
    "发现 2 个问题。修复了构建",
    "发现 2 个问题。修复了文档",
    "发现 2 个问题。已完成文档更新",
    "发现 2 个问题。解决了日志格式",
    "发现 2 个问题。修复了 CI 配置",
    "2 bugs found. fixed tests",
    "2 bugs found. resolved dependencies",
    "2 bugs found. fixed CI configuration",
    "2 bugs were found. None were fixed.",
    "未满足的放行条件已闭环但尚未验证，结论：通过",
    "未满足的放行条件已闭环但未经确认，结论：通过",
    "未满足的放行条件已闭环，待验证，结论：通过",
    "未满足的放行条件已闭环，仍需验证，结论：通过",
    "未满足的放行条件已闭环，报告已出，结果待验证，结论：通过",
    "未满足的放行条件已闭环。报告已出。待验证。",
    "未满足的放行条件已闭环，报告已出，待复核，结论：通过",
    "未满足的放行条件已闭环，报告已出，结果待复核，结论：通过",
    "未满足的放行条件已闭环，报告已出，需再次验证，结论：通过",
    "未满足的放行条件已闭环，报告已出，结果须验证，结论：通过",
    "2 open issues were found and none were fixed",
    "2 open issues were found and none fixed",
    "2 bugs were found and fixed the build",
    "2 bugs found; fixed them all except 1",
    "放行条件目前尚不成熟",
    "放行条件当前尚不成熟",
    "放行条件现在还不成熟",
    "放行条件目前仍不满足",
    "放行条件目前尚未满足",
    "可合入条件目前不具备",
)


@pytest.mark.parametrize("text", ACQUIT_TEXTS)
def test_pre_merge_gate_allows_acquit_text(text):
    _seed_qa(text)
    _run_pre_merge_gate()


@pytest.mark.parametrize("text", FAILURE_TEXTS)
def test_pre_merge_gate_blocks_failure_text(text):
    from fastapi import HTTPException
    _seed_qa(text)
    with pytest.raises(HTTPException) as _exc:
        _run_pre_merge_gate()
    assert _exc.value.status_code == 409
    assert _exc.value.detail["reason"] == "qa_gate_fail"


def test_negated_absence_forms_do_not_block():
    for _text in ("no exceptions", "2 open source libraries", "2 bugs fixed, none remain"):
        _seed_qa(_text)
        _run_pre_merge_gate()


def test_explicit_verdict_is_wording_independent():
    from src.domains.runtime.qa_gate import evaluate_qa_conclusion
    _pass = evaluate_qa_conclusion("completed", "结论正文含失败/不兼容描述，verdict=PASS")
    assert _pass["verdict"] == "pass"
    assert _pass["source"] == "explicit"
    _structured = evaluate_qa_conclusion(
        "completed", "结论正文含失败/不兼容描述", structured={"verdict": "pass"})
    assert _structured["verdict"] == "pass"
    assert _structured["source"] == "structured"
    _fail_text = evaluate_qa_conclusion("completed", "verdict=FAIL")
    assert _fail_text["verdict"] == "fail"
