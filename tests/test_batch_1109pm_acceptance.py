"""晚间批次（2026-11-09 18:00 后）验收：PR #1053 审查整改 + #1667 A2A 排队。

差异化职责（不重复特性自带用例的等价断言）——只补行为契约与边界：
#1667
- 上下文键推导的三种形态（idem / ctx 摘要 / 都空回落旧语义）
- 无上下文时保持 #587 旧去重语义（向后兼容）
- 排队行在前序活跃时不被 reconcile 抢跑；前序终态后派发恰好一次
- force 只取代同上下文排队（不同上下文的排队必须保留）
- 跨场景移交（payload.target_scene_id）命中场景级去重时 queue/force 不生效（边界固化）
- status 端点 repo_key 两种写法归一
- 并发排队幂等（8 线程）

PR #1053
- 占位符两基址对齐 + 无残留
- 替换顺序无关性（验证「{{SERVER_URL}} 是子串」的注释说法，实测两序等价）
- 单地址部署：business 与 runtime 同址（向前兼容）
- 显式 business 配置优先于本机回环
- autopilot 列表缺列降级（不 500）

隔离：conftest 强制 sqlite（data/test_sessions.db），只用 mock/种子数据，不连远端。
"""
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.session_manager import db, db_lock

REPO_KEY = "gitcode:owner/repo"
ISSUE = "#5"


# ---------------------------------------------------------------- 脚手架
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
        c.execute(
            "DELETE FROM devops_agent_session WHERE repo_key LIKE 'gitcode:owner/repo%' "
            "OR repo_key LIKE 'owner/repo%' OR id LIKE 'sess-a2a-%'")
        c.execute(
            "DELETE FROM agent_runtimes WHERE credential_id IN "
            "(SELECT id FROM runtime_credentials WHERE name LIKE 'a2a-cred-%')")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'a2a-cred-%'")
        try:
            c.execute("DELETE FROM skill WHERE skill_name='implementation' AND scope='repo'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key='gitcode:owner/repo'")
        except Exception:
            pass
        db.commit()


def _seed():
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES ('gitcode:owner/repo', 'owner', 'repo', 'owner/repo')")
        except Exception:
            pass
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?, 'global', 'tester', 'active')",
            ("h" + uuid.uuid4().hex, "a2a-cred-coding", "a2a-dev-coding"))
        _cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
            "VALUES ('opencode','opencode',?, 'online', datetime('now'), 'global', '', 1, 1)", (_cid,))
        _rid = c.lastrowid
        c.execute(
            "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable) "
            "VALUES (?, 'gitcode:owner/repo', 'coding', ?, 'idle', 1)",
            ("sess-a2a-coding", _rid))
        try:
            c.execute(
                "INSERT INTO skill (skill_name, display_name, description, agent_type, "
                "skill_path, scope, owner_id, is_active) "
                "VALUES ('implementation','implementation','test skill','coding',"
                "'implementation','repo','gitcode:owner/repo',1)")
        except Exception:
            pass
        db.commit()
    from src.config import SKILLS_DIR
    _sdir = os.path.join(SKILLS_DIR, "repo", "owner", "repo", "implementation")
    os.makedirs(_sdir, exist_ok=True)
    with open(os.path.join(_sdir, "SKILL.md"), "w", encoding="utf-8") as _f:
        _f.write("# implementation\n\ntest skill\n")


def _event(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT seq, status, agent_type, issue_id, scene_id, payload FROM events WHERE seq=?",
            (seq,)).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row[5] or "{}")
    except Exception:
        payload = {}
    return {"seq": row[0], "status": row[1], "agent": row[2], "issue_id": row[3],
            "scene_id": row[4], "payload": payload}


def _tasks_for(seq):
    with db_lock:
        c = db.cursor()
        return c.execute("SELECT id, status FROM agent_tasks WHERE event_seq=?", (seq,)).fetchall()


def _client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _body(context="测试 A2A 交办", queue=False, force=False, idem="", extra=None):
    payload = {
        "repository": "owner/repo",
        "account": "owner/repo",
        "issue_number": "5",
        "pr_number": "",
        "context": context,
    }
    if extra:
        payload.update(extra)
    body = {"agent": "coding", "payload": payload, "queue": queue, "force": force}
    if idem:
        body["idempotency_key"] = idem
    return body


@pytest.fixture()
def a2a_env():
    _clean()
    _seed()
    os.environ["DEVOPS_EXECUTION_MODE"] = "queue_remote"
    try:
        yield _client()
    finally:
        os.environ.pop("DEVOPS_EXECUTION_MODE", None)


# ---------------------------------------------------------------- #1667
def test_context_key_three_forms():
    """上下文键：幂等键优先 > context 摘要 > 空（旧语义）。"""
    from src.api.a2a_context import a2a_context_key
    assert a2a_context_key("task-1:coding", "同一上下文") == "idem:task-1:coding"
    k = a2a_context_key("", "T3 补测")
    assert k.startswith("ctx:") and len(k) == 4 + 16
    assert k == a2a_context_key("", "T3 补测")          # 稳定
    assert k != a2a_context_key("", "PR 交付")          # 区分
    assert a2a_context_key("", "") == ""                # 回落 #587
    # idem 优先：context 相同但 idem 不同 → 不同的键
    assert a2a_context_key("a", "同 ctx") != a2a_context_key("b", "同 ctx")


def test_no_context_keeps_legacy_dedup(a2a_env):
    """无 idem/context 的旧调用方：同 issue+agent 有活跃事件即拦（向后兼容）。"""
    first = a2a_env.post("/api/a2a", json=_body(context=""))
    assert first.status_code == 200, first.text
    dup = a2a_env.post("/api/a2a", json=_body(context=""))
    data = dup.json()
    assert data.get("skipped") == "duplicate_a2a", data
    assert data["existing_seq"] == first.json()["seq"]


def test_queue_waits_for_prior_and_dispatches_once(a2a_env):
    """排队：前序活跃期间不建任务；终态后恰好派发一次，重复终态不再派发。"""
    first_seq = a2a_env.post("/api/a2a", json=_body(context="排队契约")).json()["seq"]
    q = a2a_env.post("/api/a2a", json=_body(context="排队契约", queue=True)).json()
    queue_seq = q["queue_seq"]

    assert _event(queue_seq)["status"] == "queued"
    assert _tasks_for(queue_seq) == [], "queued 状态不应创建任务"

    from src.api.event_store import update_event_complete
    update_event_complete(first_seq, "completed", result="done")
    assert _event(queue_seq)["status"] == "running"
    assert len(_tasks_for(queue_seq)) == 1
    update_event_complete(first_seq, "completed", result="done-again")
    assert len(_tasks_for(queue_seq)) == 1, "重复终态回调不得重复派发"


def test_reconcile_does_not_steal_active_prior(a2a_env):
    """兜底对账：前序仍活跃时必须保持 queued，不能提前派发。"""
    first_seq = a2a_env.post("/api/a2a", json=_body(context="对账边界")).json()["seq"]
    queue_seq = a2a_env.post("/api/a2a", json=_body(context="对账边界", queue=True)).json()["queue_seq"]

    from src.api.event_pipeline import reconcile_queued_a2a
    drained = reconcile_queued_a2a()
    assert queue_seq not in drained
    assert _event(queue_seq)["status"] == "queued"
    assert _tasks_for(queue_seq) == []
    assert _event(first_seq)["status"] in ("running", "dispatched")


def test_force_cancels_only_same_context_queue(a2a_env):
    """force 只取代同上下文排队；另一上下文的排队必须原样保留。"""
    a2a_env.post("/api/a2a", json=_body(context="上下文A"))
    a2a_env.post("/api/a2a", json=_body(context="上下文B"))
    qa = a2a_env.post("/api/a2a", json=_body(context="上下文A", queue=True)).json()
    qb = a2a_env.post("/api/a2a", json=_body(context="上下文B", queue=True)).json()
    assert qa["queued"] is True and qb["queued"] is True

    forced = a2a_env.post("/api/a2a", json=_body(context="上下文A", force=True)).json()
    assert forced["seq"] > 0
    assert _event(qa["queue_seq"])["status"] == "cancelled"
    assert _event(qb["queue_seq"])["status"] == "queued", "不同上下文的排队不应被 force 波及"


def test_cross_scene_dedup_ignores_queue_and_force(a2a_env):
    """边界（spec 明确 out of scope）：跨场景移交命中场景级去重时 queue/force 不生效。

    固化行为：目标场景已有该 issue 的活跃 a2a 事件 → 直接 duplicate_handoff，
    不会创建排队行（与 /api/a2a 的场景内 queue 语义不同，避免误期待）。
    """
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, agent_type, event_type, status, scene_id, "
            "payload, title, summary, created_at) "
            "VALUES (?, ?, 'vod', 'a2a_event', 'running', 'default', '{}', '跨场景在途', 's', datetime('now'))",
            (REPO_KEY, ISSUE))
        active_seq = c.lastrowid
        db.commit()

    resp = a2a_env.post("/api/a2a", json=_body(
        context="跨场景交办", queue=True,
        extra={"target_scene_id": "default", "target_node": "qa"}))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data.get("skipped") == "duplicate_handoff", data
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT seq FROM events WHERE repo_key=? AND issue_id=? AND status='queued'",
            (REPO_KEY, ISSUE)).fetchall()
    assert rows == [], f"跨场景被拦时不得留下排队行: {rows}"
    assert _event(active_seq)["status"] == "running"


def test_status_endpoint_normalizes_repo_key(a2a_env):
    """status 端点：owner/repo 与 gitcode:owner/repo 两种写法应查到同一排队集合。"""
    a2a_env.post("/api/a2a", json=_body(context="status 归一"))
    queue_seq = a2a_env.post("/api/a2a", json=_body(context="status 归一", queue=True)).json()["queue_seq"]

    bare = a2a_env.get("/api/a2a/status",
                       params={"repository": "owner/repo", "issue_number": "5", "agent": "coding"}).json()
    prefixed = a2a_env.get("/api/a2a/status",
                           params={"repository": "gitcode:owner/repo", "issue_number": "5", "agent": "coding"}).json()
    for data in (bare, prefixed):
        assert any(e["queue_seq"] == queue_seq for e in data["queued"]), data


def test_queue_atomic_under_8_threads(a2a_env):
    """并发：同上下文 8 线程同时入队，只应产生一行排队记录。"""
    first_seq = a2a_env.post("/api/a2a", json=_body(context="并发入队")).json()["seq"]

    from src.api.a2a_context import a2a_context_key
    from src.api.event_store import append_queued_a2a_event

    ctx_key = a2a_context_key("", "并发入队")

    def _enqueue(_i):
        return append_queued_a2a_event(
            REPO_KEY, issue_id=ISSUE, agent_type="coding", title="t", summary="s",
            payload={"issue_number": "5", "context": "并发入队",
                     "_a2a_queue": {"existing_seq": first_seq, "dispatch": {"evt": {}}}},
            context_key=ctx_key)

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_enqueue, range(8)))
    positives = [r for r in results if r > 0]
    assert len(positives) == 1, f"并发同上下文应只插入一行, got {results}"


# ---------------------------------------------------------------- PR #1053
def test_placeholders_use_matching_bases(monkeypatch):
    from src import prompt_builder as pb
    monkeypatch.setattr(pb, "_resolve_server_url", lambda runtime_id=0: "http://rt.example:8080")
    monkeypatch.setattr(pb, "_resolve_business_server_url", lambda runtime_id=0: "http://biz.example")
    text = "A {{SERVER_URL}}/api/issues B {{RUNTIME_SERVER_URL}}/api/a2a C"
    out = pb._apply_server_url_placeholders(text)
    assert out == ("A http://biz.example/api/issues B http://rt.example:8080/api/a2a C")
    assert "{{" not in out
    # 重复执行幂等（worker 端会再替换一次）
    assert pb._apply_server_url_placeholders(out) == out


def test_placeholder_order_is_irrelevant(monkeypatch):
    """实测：两个占位符不是子串包含关系（'{{SERVER_URL}}' 不在 '{{RUNTIME_SERVER_URL}}' 里），
    所以「先替换长占位符」的注释说法不成立；两种顺序结果等价，行为无风险。"""
    from src import prompt_builder as pb
    monkeypatch.setattr(pb, "_resolve_server_url", lambda runtime_id=0: "http://rt.example")
    monkeypatch.setattr(pb, "_resolve_business_server_url", lambda runtime_id=0: "http://biz.example")
    text = "{{SERVER_URL}}|{{RUNTIME_SERVER_URL}}"

    long_first = (text.replace("{{RUNTIME_SERVER_URL}}", pb._resolve_server_url(0))
                     .replace("{{SERVER_URL}}", pb._resolve_business_server_url(0)))
    short_first = (text.replace("{{SERVER_URL}}", pb._resolve_business_server_url(0))
                      .replace("{{RUNTIME_SERVER_URL}}", pb._resolve_server_url(0)))
    assert long_first == short_first == "http://biz.example|http://rt.example"
    assert "{{SERVER_URL}}" not in "{{RUNTIME_SERVER_URL}}"


def test_single_address_mode_business_equals_runtime(monkeypatch):
    """单地址部署：未显式配 business 且本机 runtime → business 与 runtime 同址（向前兼容）。"""
    from src import prompt_builder as pb
    import src.user.db as udb
    monkeypatch.setattr(udb, "get_business_api_url_explicit", lambda: "")
    monkeypatch.setattr(udb, "get_business_api_url", lambda: "http://pub.example")
    monkeypatch.setattr(udb, "get_worker_connect_url", lambda: "http://pub.example")
    monkeypatch.setattr(pb, "_runtime_is_local", lambda runtime_id=0: True)
    monkeypatch.setattr(pb, "_local_port", lambda: 8080)
    env = pb.resolve_task_server_env(0)
    assert env["GRAPE_SERVER_URL"] == env["RUNTIME_SERVER_URL"] == "http://127.0.0.1:8080"


def test_explicit_business_api_wins_over_loopback(monkeypatch):
    """显式 task_business_api_url 必须优先，即使 runtime 在本机。"""
    from src import prompt_builder as pb
    import src.user.db as udb
    monkeypatch.setattr(udb, "get_business_api_url_explicit", lambda: "https://biz.example")
    monkeypatch.setattr(udb, "get_business_api_url", lambda: "http://pub.example")
    monkeypatch.setattr(udb, "get_worker_connect_url", lambda: "http://pub.example")
    monkeypatch.setattr(pb, "_runtime_is_local", lambda runtime_id=0: True)
    monkeypatch.setattr(pb, "_local_port", lambda: 8080)
    env = pb.resolve_task_server_env(0)
    assert env["GRAPE_SERVER_URL"] == "https://biz.example"
    assert env["RUNTIME_SERVER_URL"] == "http://127.0.0.1:8080", "业务基址不得覆盖回连基址"


def test_remote_runtime_uses_two_distinct_bases(monkeypatch):
    """远程 worker：两个基址分别来自 business 配置与 worker 回连配置。"""
    from src import prompt_builder as pb
    import src.user.db as udb
    monkeypatch.setattr(udb, "get_business_api_url_explicit", lambda: "")
    monkeypatch.setattr(udb, "get_business_api_url", lambda: "http://biz.example")
    monkeypatch.setattr(udb, "get_worker_connect_url", lambda: "http://rt.example:9000")
    monkeypatch.setattr(pb, "_runtime_is_local", lambda runtime_id=0: False)
    env = pb.resolve_task_server_env(0)
    assert env["GRAPE_SERVER_URL"] == "http://biz.example"
    assert env["RUNTIME_SERVER_URL"] == "http://rt.example:9000"


def test_autopilot_executions_degrades_without_column(monkeypatch):
    """M2 回归：agent_task_id 列缺失时列表降级为空串，不抛 1054。"""
    from src.api.routes import autopilot as ap
    cols = ["id", "task_id", "status", "retry_count", "result", "error",
            "started_at", "completed_at", "created_at", "agent_type", "findings_json"]
    monkeypatch.setattr(ap, "_autopilot_exec_cols", lambda: list(cols))
    out = ap.list_executions(user={}, task_id=None, status=None, limit=5, offset=0)
    assert isinstance(out.get("executions"), list)
    for row in out["executions"][:5]:
        assert row.get("agent_task_id", "") == ""