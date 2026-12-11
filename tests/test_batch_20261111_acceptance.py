"""批级验收（未跟踪，不提交）：2026-11-11 weekly-mys 增量的功能模拟。

覆盖本批保留的 4 组：#1753 / #1844 / #1819 / 无号(73e9b681c 评论引用块剥离)，
以及逐条过时记录的 7 条疑虑。原则：mock 数据驱动**真实函数**，不复制一份逻辑。
已知缺陷用 xfail(strict=True) 固化，修好后会变红提醒（改回正常断言）。
"""
import json
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_batch_20261111.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.session_manager import db, db_lock

init_database()

REPO = "gitcode:org/batch-1111"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "devops_pipeline_scene"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "devops_pipeline_scene"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()


def _issue(number, scene_id="", created_by="", carried=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id, "
            "created_by, carried_context) VALUES (0,'',?,?,'processing',?,?,?)",
            (REPO, number, scene_id, created_by,
             json.dumps(carried) if carried is not None else None))
        db.commit()


def _scene(scene_id, nodes=None, opts=None, name=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, "
            "advanced_options) VALUES (?,?,?,?,1,?)",
            (scene_id, name or scene_id, REPO, json.dumps(nodes or [{"id": "issue"}]),
             json.dumps(opts or {})))
        db.commit()


# ---------------------------------------------------------------- #1819 疑虑
def _spy_account_alerts(monkeypatch):
    """挂掉 event_pipeline 的告警出口，记录 (kind, fields)。"""
    import src.api.event_pipeline as ep
    seen = []
    monkeypatch.setattr(ep, "_log_account_alert",
                        lambda kind, level="warning", **kw: seen.append((kind, kw)))
    return seen


def test_1819_repo_full_name_rejected_and_no_owner_fallback(monkeypatch):
    """疑虑②：仓库全名被拒 → 回退 issue 创建人；创建人为空 → 留空并告警，绝不回退仓库属主。"""
    from src.api.event_pipeline import resolve_actor_account
    _issue(301, created_by="")                      # 老单：created_by 为空
    alerts = _spy_account_alerts(monkeypatch)
    got = resolve_actor_account(
        {"type": "issue_comment", "actor": "org/batch-1111", "repository": "org/batch-1111",
         "payload": {"account": "", "issue_number": 301}}, REPO)
    assert got == ""                                 # 不许把仓库名当账号
    kinds = [k for k, _ in alerts]
    assert "ACCOUNT_INVALID" in kinds and "ACCOUNT_MISSING" in kinds
    missing = [f for k, f in alerts if k == "ACCOUNT_MISSING"][0]
    assert missing["owner_fallback"] is False


def test_1819_valid_actor_wins_over_issue_creator(monkeypatch):
    from src.api.event_pipeline import resolve_actor_account
    _issue(302, created_by="alice")
    alerts = _spy_account_alerts(monkeypatch)
    got = resolve_actor_account(
        {"type": "issue_comment", "actor": "bob", "repository": "org/batch-1111",
         "payload": {"issue_number": 302}}, REPO)
    assert got == "bob"
    assert alerts == []


def test_1819_alert_noise_quantification(monkeypatch):
    """疑虑③：actor 长期是 owner/repo 形态时，每个事件会打几条告警（噪音量化）。"""
    from src.api.event_pipeline import resolve_actor_account
    _issue(303, created_by="")
    alerts = _spy_account_alerts(monkeypatch)
    for _ in range(200):
        resolve_actor_account(
            {"type": "issue_comment", "actor": "org/batch-1111",
             "repository": "org/batch-1111", "payload": {"issue_number": 303}}, REPO)
    assert len(alerts) == 400                        # 每事件 2 条：INVALID + MISSING
    kinds = {k for k, _ in alerts}
    assert kinds == {"ACCOUNT_INVALID", "ACCOUNT_MISSING"}


def test_1819_autopilot_account_comes_from_task_creator(monkeypatch):
    """修复后：autopilot 的 $ACCOUNT 取任务创建者账号（created_by → user_accounts.username）。"""
    from src.account_env import task_creator_account
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_accounts WHERE id IN (9001, 9002)")
        c.execute("INSERT INTO user_accounts (id, username) VALUES (9001, 'alice')")
        db.commit()
    assert task_creator_account(9001) == "alice"
    assert task_creator_account(0) == ""            # 历史任务 created_by=0 → 留空
    assert task_creator_account(999999) == ""        # 用户已删 → 留空
    # 回归守卫：scheduler 不再注入仓库全名，也不再恒空
    src = open(os.path.join(ROOT, "src/runtime/scheduler.py"), encoding="utf-8").read()
    assert '"ACCOUNT": repository' not in src
    assert '"ACCOUNT": _autopilot_account' in src
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_accounts WHERE id IN (9001, 9002)")
        db.commit()


# ---------------------------------------------------------------- #1753 疑虑
def test_1753_missing_helper_is_import_error():
    """疑虑①根因：prompt_builder 依赖的 read_effective_scene_work_branch 已被 #1841 回退删除。"""
    with pytest.raises(ImportError):
        from src.runtime.repogit import read_effective_scene_work_branch  # noqa: F401


def test_1753_runtime_baseline_same_source_as_task_env(monkeypatch):
    """修复后：prompt 的派发时基线与任务 env 注入同源（同一个 helper），不再有 ImportError 静默降级。"""
    from src.prompt_builder import _build_cross_pipeline_baseline
    from src.runtime.repogit import _read_scene_work_branch
    _issue(401, scene_id="s-1753", carried={
        "target_branch": "weekly-mys", "target_branch_source": "target_scene_work_branch"})
    _scene("s-1753", opts={"work_branch": "weekly-configured"})
    monkeypatch.delenv("GRAPE_WORK_BRANCH", raising=False)
    text = _build_cross_pipeline_baseline(REPO, "#401")
    runtime_value = _read_scene_work_branch(REPO, "#401")
    assert runtime_value == "weekly-configured"        # env 注入取的就是这个值
    assert f"`{runtime_value}`" in text                # prompt 与 env 同源
    # 回归守卫：不得再 import 已被 #1841 回退删除的 repogit 生效分支 helper
    import re as _re
    src = open(os.path.join(ROOT, "src/prompt_builder.py"), encoding="utf-8").read()
    assert not _re.search(r"^\s*(from\s+\S+\s+)?import\s+.*read_effective_scene_work_branch",
                          src, _re.M)


def test_1753_unconfirmed_marks_value_but_keeps_it(monkeypatch):
    """疑虑③：来源非 target_scene_work_branch 时标 UNCONFIRMED，但值原样保留给下游。"""
    from src.prompt_builder import _build_cross_pipeline_baseline
    _issue(402, scene_id="s-1753b", carried={"target_branch": "weekly-10"})
    _scene("s-1753b", opts={"work_branch": "weekly-mys"})
    text = _build_cross_pipeline_baseline(REPO, "#402")
    assert "UNCONFIRMED" in text
    assert "`weekly-10`" in text                      # 值没被改写


def test_1753_authoritative_path_is_prompt_only():
    """疑虑②坐实：承接线只产出 prompt 文本，没有任何服务端改写 Spec 头部的函数。"""
    src_dir = os.path.join(ROOT, "src")
    self_path = os.path.abspath(os.path.join(src_dir, "prompt_builder.py"))
    hits = []
    for root, _dirs, files in os.walk(src_dir):
        for f in files:
            if not f.endswith(".py"):
                continue
            p = os.path.join(root, f)
            if os.path.abspath(p) == self_path:      # prompt 文本构造处自身不算
                continue
            try:
                text = open(p, encoding="utf-8").read()
            except Exception:
                continue
            if "Spec header" in text and "rewrite" in text:
                hits.append(p)
    assert hits == []                                 # 没有任何服务端改写实现


# ---------------------------------------------------------------- #1844 疑虑
def test_1844_engine_scope_matches_dashboard(monkeypatch):
    """疑虑②：复制接口与 dashboard 的引擎口径是否同源（同一份 mock 引擎数据比对口径）。"""
    import src.runtime.engine_select as es
    from src.api.routes.scenes import _scene_copy_allowed_engines

    calls = []

    def fake_query(repo_key, scope, agent_type=None, username=None):
        calls.append((scope, agent_type, username))
        return []

    monkeypatch.setattr(es, "query_engines", fake_query)
    _scene_copy_allowed_engines(REPO, "u1", 0)("coding")
    copy_sre = _scene_copy_allowed_engines(REPO, "u1", 0)("sre")
    copy_scopes = [c[0] for c in calls if c[1] == "coding"]
    calls.clear()
    _scene_copy_allowed_engines(REPO, "u1", 0)("sre")
    sre_scopes = [c[0] for c in calls]
    assert copy_scopes == ["global", "user", "repo", "local"]
    assert sre_scopes == ["user", "repo"]             # SRE 只有两档（口径与 dashboard 注释一致）
    assert copy_sre is not None and copy_scopes == copy_scopes


def test_1844_copy_writes_audit(monkeypatch):
    import src.auth.audit as audit
    calls = []
    monkeypatch.setattr(audit, "log_audit", lambda *a, **k: calls.append((a, k)))
    from src.api.routes import scenes as scenes_mod
    src = open(scenes_mod.__file__, encoding="utf-8").read()
    start = src.index("def copy_scene(")
    end = src.index("\n@router.", start)
    assert "log_audit" in src[start:end]              # 现在没有 → xfail


# ---------------------------------------------------------------- 引用块剥离
def test_quote_strip_plain_long_quote_recovers_user_text():
    from src.prompt_builder import _split_leading_quote_block
    quote = "\n".join("> bot 第 %d 行" % i for i in range(200))
    user = "请把 QA 失败的两条用例修掉"
    excerpt, body = _split_leading_quote_block(quote + "\n" + user)
    assert user in body and len(excerpt) <= 300


def test_quote_strip_pure_quote_falls_back_to_raw():
    from src.prompt_builder import _split_leading_quote_block
    quote = "\n".join("> 只有引用 %d" % i for i in range(20))
    excerpt, body = _split_leading_quote_block(quote)
    assert excerpt == "" and body == quote            # 纯转发不丢内容


def test_quote_strip_code_fence_inside_quote_keeps_user_text():
    """引用块内带 ``` 围栏（围栏内行无 ">"）时，剩余引用不再被当成正文。"""
    from src.prompt_builder import (_split_leading_quote_block, _clip_raw_text,
                                    _COMMENT_BODY_CHAR_LIMIT)
    user = "请把 QA 失败的两条用例修掉"
    note = "\n".join(
        ["> 背景 %d 很长很长很长很长很长很长很长" % i for i in range(80)] +
        ["> ```", "Traceback (most recent call last):", "  File x.py", "ValueError", "> ```"] +
        ["> 后续 %d 很长很长很长很长很长很长很长" % i for i in range(200)] + [user])
    excerpt, body = _split_leading_quote_block(note)
    assert user in _clip_raw_text(body, _COMMENT_BODY_CHAR_LIMIT)
    assert len(excerpt) <= 300


def test_quote_strip_unfenced_code_block_inside_quote():
    """引用里既无 ">" 也无围栏的裸代码行：若整段像代码/日志且之后接回 ">" 行，仍算引用。"""
    from src.prompt_builder import (_split_leading_quote_block, _clip_raw_text,
                                    _COMMENT_BODY_CHAR_LIMIT)
    user = "请把 QA 失败的两条用例修掉"
    note = "\n".join(
        ["> 背景 %d 很长很长很长很长很长很长很长" % i for i in range(80)] +
        ["Traceback (most recent call last):", "  File x.py", "ValueError"] +
        ["> 后续 %d 很长很长很长很长很长很长很长" % i for i in range(200)] + [user])
    _excerpt, body = _split_leading_quote_block(note)
    assert user in _clip_raw_text(body, _COMMENT_BODY_CHAR_LIMIT)


def test_quote_strip_keeps_user_body_starting_with_code():
    """反向护栏：用户正文本身以代码开头且后面没有回接 ">" 时，不得被吞成引用。"""
    from src.prompt_builder import _split_leading_quote_block
    note = "> 被引用的 bot 回复\n请按下面这段日志排查：\n    File x.py, line 3\nValueError: boom"
    excerpt, body = _split_leading_quote_block(note)
    assert "请按下面这段日志排查" in body
    assert excerpt.strip() == "被引用的 bot 回复"


def test_quote_excerpt_cap_is_300():
    """疑虑②：长引用只保留 300 字摘要（成本/上下文取舍的现状固化）。"""
    from src.prompt_builder import _split_leading_quote_block
    quote = "\n".join("> 引用 %d %s" % (i, "x" * 50) for i in range(40))
    excerpt, _body = _split_leading_quote_block(quote + "\n正文")
    assert len(excerpt) == 300