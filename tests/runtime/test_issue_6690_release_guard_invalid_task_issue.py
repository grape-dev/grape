"""Issue #6690：无效任务 Issue 号解析阶段 fail-fast + 拦截日志归属 originating task。

锁定三件事：
1. `agent_tasks.issue_id` 形态非法（re.search 抠数字的历史缺陷）→ 判「无任务上下文」，
   并按 originating task（session_key）落 reason=invalid_task_issue 结构化告警；
2. 形态合法但本地无卡片（如路由串号落到的 #999999）→ 同样 fail-fast；
3. 探测通道不可用时维持旧口径（fail-open），既有放行/拦截行为不回归。
"""
import logging

from fastapi import HTTPException

from src.domains.runtime.vcs import release_guard
import src.api.git_repo_api as git_repo_api
import src.kernel.release_guard_metrics as rgm


def _user(**kw):
    base = {"id": 1, "username": "bot", "auth_type": "session_token",
            "agent_type": "coding", "session_key": "t_6690", "repo_key": "gitcode:o/hello"}
    base.update(kw)
    return base


def test_invalid_form_fail_fast_with_originating_task(monkeypatch, caplog):
    # 历史缺陷：re.search 抠数字把 `issue 9999 任务` 这类暂存脏值当任务 Issue。
    for raw in ("issue 9999 任务", "task-1234", "#task_9999abc"):
        monkeypatch.setattr(release_guard, "_read_task_issue_id",
                            lambda key, _r=raw: _r)
        with caplog.at_level(logging.WARNING):
            assert release_guard.resolve_session_task_issue(_user()) is None
        msgs = [r.getMessage() for r in caplog.records
                if "invalid_task_issue" in r.getMessage()]
        assert msgs, raw
        assert "session_key=t_6690" in msgs[0] and f"target_ident={raw.strip()}" in msgs[0]
        caplog.clear()


def test_nonexistent_number_keeps_asserting(monkeypatch, caplog):
    # 评审 CS3-08：#999999 形态合法但本地无卡片——保留数字号继续参与一致性断言
    # （串号写入被 target≠expected 的 409 拦下），不再整体跳过断言（fail-open）。
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#999999")
    monkeypatch.setattr(release_guard, "_task_issue_card_exists",
                        lambda key, rk, n: False)
    with caplog.at_level(logging.WARNING):
        assert release_guard.resolve_session_task_issue(_user()) == 999999
    msgs = [r.getMessage() for r in caplog.records if "keep asserting" in r.getMessage()]
    assert msgs and "session_key=t_6690" in msgs[0] and "999999" in msgs[0]


def test_probe_unavailable_keeps_legacy_fail_open(monkeypatch):
    # 探测通道不可用（表缺失/库不可达）→ 维持旧口径：任务 Issue 仍可解析。
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#3800")
    monkeypatch.setattr(release_guard, "_task_issue_card_exists",
                        lambda key, rk, n: None)
    assert release_guard.resolve_session_task_issue(_user()) == 3800


def test_blocked_log_carries_originating_task_and_target(monkeypatch, caplog):
    # 拦截日志（pulls update 跨单分支同源）补 originating task 与目标号，来源可复盘。
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda u: 3800)
    monkeypatch.setattr(release_guard, "check_issue_consistency",
                        lambda **kw: (False, "关联 Issue 未包含当前任务 Issue", "related"))
    observed = {}
    monkeypatch.setattr(rgm, "observe_blocked",
                        lambda branch, **kw: observed.update(kw) or {})
    with caplog.at_level(logging.WARNING):
        try:
            git_repo_api._release_guard_reject(
                _user(), operation="pulls update #1053", target_issue=1053,
                title="feat: x", body="b", related_issue_nums=[1018],
                operation_kind="pulls_update", target_ident="1053",
                owner="o", repo="hello", provider="gitcode")
        except HTTPException as e:
            assert e.status_code == 409
        else:
            raise AssertionError("不一致写入必须被 409 拦截")
    msgs = [r.getMessage() for r in caplog.records if "release guard blocked" in r.getMessage()]
    assert msgs and "session_key=t_6690" in msgs[0] \
        and "task_issue=3800" in msgs[0] and "target_ident=1053" in msgs[0]
    assert observed.get("operation_kind") == "pulls_update"
    assert observed.get("target_ident") == "1053"


def test_cross_issue_allow_path_not_regressed(monkeypatch):
    # 正常 cross-issue allow（同仓跨单显式授权）口径不回归。
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda u: 3800)
    monkeypatch.setattr(release_guard, "_read_task_issue_id", lambda key: "#3800")
    ok, msg = release_guard.check_issue_consistency(
        task_issue=3800, target_issue=3557, body="跨单协同正文", operation="issues comment",
        allow_cross_issue=True)
    assert ok, msg
