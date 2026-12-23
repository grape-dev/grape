"""Issue #6299：派发侧 runtime env contract 补齐与分级校验。

覆盖：
1. `_create_direct_task` / `_create_failed_task` 的 agent_tasks 行落真实 event_type，
   快照带 `GRAPE_TASK_ID`（告警可回溯）；
2. `_runtime_contract_scope` 按显式 agent_type / 标签前缀分级：chat / autopilot 不再
   产生 ISSUE 变量告警（不再用 ISSUE_NUMBER 推断 tier）；
3. 契约缺失告警行带 task_id / issue_id / repo / backend / agent_type / event_type；
4. `_inject_issue_pr_env` 卡片 id 解析失败时不再写空 `GRAPE_ISSUE_ID`，改快照标记；
5. `build_task_env` 基线解析失败时 WARNING + 快照标记（不再静默吞异常）；
6. 五后端（opencode/hermes/codearts/atomcode/aishell-dsh）issue 任务契约三变量齐备。
"""
import os
import sys
import uuid
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402
from src.domains.runtime.engine.env_extra_security import decrypt_env_extra  # noqa: E402
from src.domains.runtime.agents import executor as ex  # noqa: E402

REPO = "gitcode:owner/test-6299-envcontract"
REPO_LIKE = REPO + "%"
BACKENDS = ("opencode", "hermes", "codearts", "atomcode", "aishell-dsh")


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE ?", (REPO_LIKE,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key LIKE ?", (REPO_LIKE,))
        c.execute("DELETE FROM issue WHERE repo_key LIKE ?", (REPO_LIKE,))
        # 集成用例（run_pipeline）会写事件/阶段/去重守卫：逐用例清空，避免
        # active_vod 去重吞掉后续用例的派发（快照断言恒空）。
        for _tbl in ("events", "event_skipped", "event_active_guard", "issue_state"):
            c.execute(f"DELETE FROM {_tbl} WHERE repo_key LIKE ?", (REPO_LIKE,))
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _clean()
    ex.reset_runtime_env_contract_streak()
    yield
    _clean()
    ex.reset_runtime_env_contract_streak()


def _seed_session(agent_type="issue"):
    with db_lock:
        c = db.cursor()
        sid = "i6299sess-%s" % uuid.uuid4().hex[:8]
        c.execute(
            "INSERT OR REPLACE INTO devops_agent_session (id, repo_key, agent_type, status, skill) "
            "VALUES (?,?,?,?,?)",
            (sid, REPO, agent_type, "idle", "i6299skill"))
        db.commit()
    return sid


def _env_extra_by_seq(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE repo_key=? AND event_seq=?",
            (REPO, seq)).fetchone()
    return decrypt_env_extra(row[0]) if row and row[0] else {}


# ---------- 1) direct / failed 行落真实 event_type + 快照带 task_id ----------

def test_direct_task_row_carries_real_event_type_and_task_id():
    _seed_session()
    evt = {"type": "issue_opened", "issue_id": "#6299", "actor": "alice",
           "repository": "owner/test-6299-envcontract"}
    tid = ep._create_direct_task(REPO, 96291, "issue", "", "i6299skill", skill_path="",
                                 engine_id=0, evt=evt, skip_event_config=True)
    assert tid
    with db_lock:
        row = db.cursor().execute(
            "SELECT event_type FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    assert row and row[0] == "issue_opened", "direct 行 event_type 不得再为空串（Issue #6299）"
    env = _env_extra_by_seq(96291)
    assert env.get("GRAPE_TASK_ID") == tid, "快照必须带任务 id（告警回溯）"


def test_failed_task_row_carries_real_event_type_and_task_id():
    with patch("src.kernel.prompt_builder.build_devops_agent_prompt", return_value=""):
        ep._create_failed_task(REPO, 96292, "coding", "", "i6299skill", skill_path="",
                               skill_id=0,
                               evt={"type": "a2a_event", "issue_id": "#6299",
                                    "actor": "alice",
                                    "repository": "owner/test-6299-envcontract"},
                               issue_id="#6299", runtime_id=0)
    with db_lock:
        row = db.cursor().execute(
            "SELECT id, event_type FROM agent_tasks WHERE repo_key=? AND event_seq=?",
            (REPO, 96292)).fetchone()
    assert row is not None
    assert row[1] == "a2a_event", "failed 行 event_type 必须落真实事件类型"
    env = _env_extra_by_seq(96292)
    assert env.get("GRAPE_TASK_ID") == row[0]


# ---------- 2) 显式 agent_type 分级：chat / autopilot 不报 ISSUE_ID ----------

def _warnings_for(env, event_type, label, backend="opencode"):
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(str(msg))):
        ex._apply_runtime_env_contract(
            env, event_type=event_type, repo_key=REPO, label=label,
            backend_name=backend)
    return " ".join(warnings)


def test_chat_agent_type_does_not_warn_issue_vars():
    text = _warnings_for({"ACCOUNT": "alice", "DEVOPS_EVENT_TYPE": "chat"},
                         "chat", "[Agent:chat|user:alice] ")
    assert "GRAPE_ISSUE_ID" not in text
    assert "GRAPE_WORK_BRANCH" not in text


def test_autopilot_label_does_not_warn_issue_vars_even_with_issue_agent_type():
    text = _warnings_for({"ACCOUNT": "owner", "DEVOPS_EVENT_TYPE": "autopilot_event"},
                         "autopilot_event", "[Autopilot:issue|repo:owner/test] ")
    assert "GRAPE_ISSUE_ID" not in text
    assert "GRAPE_WORK_BRANCH" not in text


def test_issue_agent_type_still_warns_all_issue_vars():
    text = _warnings_for({"DEVOPS_EVENT_TYPE": "issue_opened"},
                         "issue_opened", "[Agent:issue|repo:owner/test] ")
    for name in ("ACCOUNT", "GRAPE_ISSUE_ID", "GRAPE_WORK_BRANCH"):
        assert name in text, f"issue 域任务缺 {name} 仍须可观测（不得因分级收窄）"


def test_scope_does_not_downgrade_issue_task_without_issue_number():
    """回归：派发侧丢号时不得把 issue 任务误当 chat 域（旧实现按 ISSUE_NUMBER 推断）。"""
    scope = ex._runtime_contract_scope({}, "issue_opened", agent_type="coding")
    assert "GRAPE_ISSUE_ID" in scope and "GRAPE_WORK_BRANCH" in scope


# ---------- 3) 告警行结构化字段 ----------

def test_contract_missing_warning_carries_structured_fields():
    text = _warnings_for(
        {"GRAPE_TASK_ID": "t_abc", "GRAPE_ISSUE_ID": "43601",
         "REPO_FULL_NAME": "owner/test-6299-envcontract", "DEVOPS_EVENT_TYPE": "issue_opened"},
        "issue_opened", "[Agent:issue|repo:owner/test-6299-envcontract] ", backend="hermes")
    for token in ("task_id=t_abc", "issue_id=43601",
                  "repo=owner/test-6299-envcontract", "backend=hermes",
                  "agent_type=issue", "event_type=issue_opened", "missing="):
        assert token in text, f"告警行缺少结构化字段 {token}"


# ---------- 4) _inject_issue_pr_env 不写空 GRAPE_ISSUE_ID ----------

def test_inject_issue_pr_env_skips_empty_card_id():
    env = {}
    with patch.object(ep, "resolve_issue_card_id", return_value=""), \
            patch("src.domains.runtime.issues_center.ensure_issue_task", side_effect=RuntimeError("no row")):
        ep._inject_issue_pr_env(env, {"type": "issue_opened", "issue_id": "#6299"},
                                REPO, "issue")
    assert "GRAPE_ISSUE_ID" not in env, "卡片 id 解析失败不得写空值（会阻断回退）"
    assert env.get("GRAPE_ISSUE_ID_RESOLVE_FAILED") == "1"
    assert env.get("ISSUE_NUMBER") == "6299"


def test_inject_issue_pr_env_writes_resolved_card_id():
    env = {}
    with patch.object(ep, "resolve_issue_card_id", return_value="43601"):
        ep._inject_issue_pr_env(env, {"type": "issue_opened", "issue_id": "#6299"},
                                REPO, "issue")
    assert env.get("GRAPE_ISSUE_ID") == "43601"


# ---------- 5) build_task_env 基线解析失败：WARNING + 快照标记 ----------

def test_build_task_env_marks_work_branch_resolve_failure(caplog):
    with patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
               side_effect=RuntimeError("scene table unavailable")):
        with caplog.at_level("WARNING"):
            env = ep.build_task_env(REPO, "issue", "6299", account="alice")
    assert env.get("GRAPE_WORK_BRANCH_RESOLVE_FAILED") == "1"
    assert "GRAPE_WORK_BRANCH" not in env, "解析失败不得写入空值"
    assert any("GRAPE_WORK_BRANCH resolve failed" in r.getMessage()
               for r in caplog.records), "异常必须留 WARNING（不再静默吞掉）"


def test_build_task_env_empty_work_branch_is_missing_not_failed():
    """空返回 = 无基线配置（正常缺失），不得冒充 RESOLVE_FAILED（QA 复审判断项）。"""
    with patch("src.domains.runtime.engine.repogit._read_scene_work_branch", return_value=""):
        env = ep.build_task_env(REPO, "issue", "6299", account="alice")
    assert env.get("GRAPE_WORK_BRANCH_MISSING") == "1"
    assert "GRAPE_WORK_BRANCH_RESOLVE_FAILED" not in env, "空返回不是解析故障"
    assert "GRAPE_WORK_BRANCH" not in env


# ---------- 6) 五后端 issue 任务契约三变量齐备 ----------

@pytest.mark.parametrize("backend", BACKENDS)
def test_five_backends_issue_task_contract_complete(backend):
    env = {"ISSUE_NUMBER": "6299", "ACCOUNT": "alice",
           "DEVOPS_EVENT_TYPE": "issue_opened"}
    warnings = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(str(msg))), \
            patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                  return_value="43601"), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="weekly-mys"):
        out = ex._apply_runtime_env_contract(
            env, event_type="issue_opened", account="alice", repo_key=REPO,
            label="[Agent:issue|repo:owner/test-6299-envcontract] ",
            backend_name=backend)
    for name in ("GRAPE_ISSUE_ID", "GRAPE_WORK_BRANCH", "DEVOPS_EVENT_TYPE"):
        assert (out.get(name) or "").strip(), f"{backend} 后端缺少契约变量 {name}"
    assert "GRAPE_ISSUE_ID" not in " ".join(warnings), f"{backend} 不应报 ISSUE_ID 缺失"


# ---------- 7) enqueue 主路径快照 + 五后端子进程 env（QA 复审缺口） ----------

def _run_issue_hook(work_branch="weekly-mys", work_branch_error=None):
    """走 run_pipeline（Issue Hook）→ _enqueue_pipeline_task，捕获 enqueue_task 实参。

    与 Spec Approach #1 对齐：断言的是派发主路径真正落 enqueue 的 env 快照
    （而非手工构造 env），并用于模拟 worker 子进程 env 的契约补齐。
    """
    import json as _json
    from contextlib import ExitStack

    captured = []

    def _fake_enqueue(**kw):
        captured.append(kw)
        return "t_" + uuid.uuid4().hex[:8]

    raw = _json.dumps({
        "object_kind": "issue",
        "project": {"path_with_namespace": "owner/test-6299-envcontract"},
        "repository": {"full_name": "owner/test-6299-envcontract"},
        "object_attributes": {"action": "open", "iid": 6299, "number": 6299,
                              "title": "runtime env contract", "state": "opened"},
        "user": {"username": "alice"},
        "user_name": "alice",
    }).encode()
    _wb_patch = (patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                       side_effect=work_branch_error)
                 if work_branch_error is not None
                 else patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                            return_value=work_branch))
    _patches = [
        patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", return_value=True),
        patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=0),
        patch("src.domains.runtime.engine.service.get_execution_mode", return_value="queue_remote"),
        patch("src.domains.runtime.engine.service.enqueue_task", side_effect=_fake_enqueue),
        patch("src.domains.runtime.engine.service.verify_skill_materializable",
              return_value=(True, "", 0)),
        patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""),
        patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]),
        patch.object(ep, "resolve_issue_card_id", return_value="43601"),
        patch("src.domains.runtime.pipeline.event_pipeline._evaluate_skill_scope",
              return_value={"ok": True, "source": "scene", "reason": "", "actual_scope": "repo"}),
        _wb_patch,
    ]
    with ExitStack() as stack:
        for p in _patches:
            stack.enter_context(p)
        ep.run_pipeline(raw, {"X-GitCode-Event": "Issue Hook"},
                        account="owner/test-6299-envcontract",
                        repo_key_override="owner/test-6299-envcontract")
    return captured


def test_enqueue_snapshot_carries_issue_contract_vars():
    captured = _run_issue_hook()
    assert captured, "issue 事件应经 _enqueue_pipeline_task 入队"
    env = captured[-1].get("env_extra") or {}
    assert env.get("GRAPE_ISSUE_ID") == "43601", "enqueue 快照缺卡片 id"
    assert env.get("GRAPE_WORK_BRANCH") == "weekly-mys", "enqueue 快照缺场景基线"
    assert env.get("ISSUE_NUMBER") == "6299"
    assert "GRAPE_WORK_BRANCH_RESOLVE_FAILED" not in env


def test_enqueue_snapshot_marks_work_branch_resolve_failure(caplog):
    with caplog.at_level("WARNING"):
        captured = _run_issue_hook(work_branch_error=RuntimeError("scene table unavailable"))
    assert captured, "issue 事件应经 _enqueue_pipeline_task 入队"
    env = captured[-1].get("env_extra") or {}
    assert env.get("GRAPE_WORK_BRANCH_RESOLVE_FAILED") == "1"
    assert "GRAPE_WORK_BRANCH" not in env, "解析失败不得写空值"
    assert "GRAPE_WORK_BRANCH_MISSING" not in env
    assert any("GRAPE_WORK_BRANCH resolve failed" in r.getMessage()
               for r in caplog.records), "enqueue 主路径异常必须留 WARNING"


def test_enqueue_snapshot_empty_work_branch_is_missing_not_failed():
    captured = _run_issue_hook(work_branch="")
    assert captured
    env = captured[-1].get("env_extra") or {}
    assert env.get("GRAPE_WORK_BRANCH_MISSING") == "1"
    assert "GRAPE_WORK_BRANCH_RESOLVE_FAILED" not in env
    assert "GRAPE_WORK_BRANCH" not in env


def test_five_backends_snapshot_feeds_subprocess_contract_three_vars():
    """验收：五后端 issue 任务 —— enqueue 快照 + worker 子进程 env 均含三变量。

    快照取自 `_enqueue_pipeline_task` 真实入队实参；子进程 env 由 worker 同源的
    `_apply_runtime_env_contract`（event_type 取任务行）补齐后断言。
    """
    captured = _run_issue_hook()
    assert captured, "issue 事件应经 _enqueue_pipeline_task 入队"
    task = captured[-1]
    task_event_type = str(task.get("event_type") or "")
    task_agent_type = str(task.get("agent_type") or "issue")
    snapshot = dict(task.get("env_extra") or {})
    assert task_event_type, "任务行 event_type 必须落真实值（DEVOPS_EVENT_TYPE 来源）"
    for backend in BACKENDS:
        out = ex._apply_runtime_env_contract(
            dict(snapshot), event_type=task_event_type, account="alice", repo_key=REPO,
            label="[Agent:%s|repo:owner/test-6299-envcontract] " % task_agent_type,
            backend_name=backend)
        for name in ("GRAPE_ISSUE_ID", "GRAPE_WORK_BRANCH", "DEVOPS_EVENT_TYPE"):
            assert (out.get(name) or "").strip(), f"{backend} 快照/子进程 env 缺 {name}"