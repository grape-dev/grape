from src.domains.runtime.vcs import release_guard


def test_sample_prefix_identifiers_are_not_subject():
    assert release_guard.first_issue_anchor("复现样例：issue456_* 前缀被误判") is None
    assert release_guard.first_issue_anchor("样例 issue456_knowledge 与 issue190_x") is None
    assert release_guard.first_issue_anchor("issue#2085 链路引用") is None
    assert release_guard.first_issue_anchor("Issue#2085 链路引用") is None


def test_sample_prefix_body_passes_consistency():
    body = (
        "用户反馈：样例前缀 issue456_* 与 issue14088_* 在评论里被当成主语引用其它"
        "编号，导致发布被 409 中止。"
    )
    ok, msg = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329, body=body, operation="issues comments create")
    assert ok, msg


def test_test_filenames_and_paths_are_not_subject():
    assert release_guard.first_issue_anchor(
        "回归 tests/runtime/test_issue190_knowledge_dedup.py") is None
    assert release_guard.first_issue_anchor(
        "新增 tests/runtime/test_issue_4329_release_guard_subject_boundary.py") is None
    assert release_guard.first_issue_anchor(
        "路径 src/domains/runtime/vcs/test_issue2225_release_guard.py 已存在") is None
    assert release_guard.first_issue_anchor("样例 Issue 456_* 不算主语") is None
    assert release_guard.first_issue_anchor("样例 Issue 456abc 不算主语") is None


def test_test_filename_body_passes_consistency():
    body = (
        "请回归 tests/runtime/test_issue_2225_release_guard.py 与"
        " tests/runtime/test_issue_3811_release_guard_domain_routing.py，"
        "以及 tests/runtime/test_issue_4257_release_guard_link_chain.py。"
    )
    ok, msg = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329, body=body, operation="issues comments create")
    assert ok, msg


def test_explicit_cross_issue_subject_still_blocks():
    body = "## 实现 Issue #9999 的需求\n\n与当前任务无关。"
    ok, _ = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329, body=body, operation="issues comments create")
    assert not ok

    ok, _ = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329,
        body="Spec: Issue 9999 — 另一个会话的正文", operation="issues update")
    assert not ok

    ok, msg = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329,
        body="## 概述\n\n实现 Issue #9999 的需求，与当前任务无关。",
        operation="issues comments create")
    assert ok, msg

    assert release_guard.first_issue_anchor(
        "issue456_* 样例外，开头行另有 Issue #8888 显式主语") == 8888
    assert release_guard.first_issue_anchor(
        "issue456_* 样例外\n\n正文段落另有 Issue #8888 显式引用") is None


def test_bare_hash_ref_is_not_body_subject():
    assert release_guard.first_issue_anchor("评审 PR #83，commit #123，参考 #2080") is None
    ok, msg = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329,
        body="评审 PR #83 与 commit #123 的改动", operation="pulls comments create")
    assert ok, msg


def test_existing_subject_semantics_not_regressed():
    assert release_guard.first_issue_anchor(
        "## 实现 Issue #4329：收紧主语边界\n\n参考 Issue #2080 与 #2085") == 4329
    assert release_guard.first_issue_anchor(
        "## 概述\n\n实现 Issue #4329：收紧主语边界。\n\n参考 Issue #2080 与 #2085") is None
    assert release_guard.first_issue_anchor("实现Issue #4329的隔离") == 4329
    assert release_guard.first_issue_anchor("Spec: Issue #2085—正文") == 2085
    assert release_guard.first_issue_anchor("实现 Issue 4329 的修复") == 4329
    assert release_guard.first_issue_anchor("实现 Issue # 4329 的修复") == 4329
    assert release_guard.first_issue_anchor(
        "> Issue #2085 引用行\n\n正文没有其它主语") is None


def test_chain_ref_still_not_regressed():
    chain = "vod#25105 → issue#25107 → coding#25108"
    assert release_guard.first_issue_anchor(chain) is None
    assert release_guard.first_issue_anchor(
        "[Coding Agent] 实现 Issue #25107 已完成\n\n" + chain) == 25107
    assert release_guard.first_issue_anchor(
        chain + "\n\n[Coding Agent] 实现 Issue #25107 已完成") is None
    ok, msg = release_guard.check_issue_consistency(
        task_issue=25107, target_issue=25107, body=chain,
        operation="issues comments create")
    assert ok, msg


def test_matching_subject_body_passes():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=4329, target_issue=4329,
        body="[Coding Agent] 实现 Issue #4329 完成，测试文件"
             " test_issue_4329_release_guard_subject_boundary.py 已新增。",
        operation="issues comments create")
    assert ok, msg
