"""recover-orphans 回归测试（Issue #271 / PR #385 follow-up）。

QA 审查发现：runtime.py:713 用 `errors=CONCAT(COALESCE(errors,''), ?)` 在 SQLite 后端
抛 `no such function: CONCAT`，导致 recover-orphans force_failed(attempts>=3) 分支
整个事务异常回滚、端点 500、封顶安全网本身失效（PR #385 引入，仅在 MySQL 后端上被
验证通过，SQLite 默认后端爆雷）。

本测试覆盖三种路径（均跑在测试库 SQLite 默认后端，直接拦住 CONCAT 类问题）：
- active 任务（近期有 task_messages）→ 跳过回收（skipped_active）
- 孤儿任务（无新消息）→ attempts+1 回炉回 queued（recovered）
- attempts>=封顶（3）的孤儿 → 置 failed（force_failed），不再 CONCAT
"""
import os
import secrets

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service


def _make_token(name="CI-RecoverOrphans"):
    import hashlib
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), name, "global"))
        db.commit()
    return token


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        db.cursor().execute("DELETE FROM task_messages WHERE task_id LIKE 'test_%' OR task_id LIKE 't_test%' OR task_id IN (SELECT id FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%')")
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR name LIKE 'CI-Recover%' OR id IN (900001)")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR name LIKE 'CI-Recover%') OR id IN (900001, 900002, 999)")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM task_messages WHERE task_id LIKE 'test_%' OR task_id LIKE 't_test%' OR task_id IN (SELECT id FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%')")
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR name LIKE 'CI-Recover%' OR id IN (900001)")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR name LIKE 'CI-Recover%') OR id IN (900001, 900002, 999)")
        db.commit()


def _register_runtime(client, token):
    """注册一个 runtime 返回其 id。

    cli_version 会落库为 agent_runtimes.worker_version：claim_by_tag 的
    「幽灵引擎闸门」（event seq=9491）要求远端凭据注册的引擎带 worker_version
    或 probe_status=ok，否则拒绝认领（本用例的「回炉后可再次认领」断言会拿到
    None）。真实 worker 每次注册都会带 cli_version，这里对齐真实注册报文。
    """
    r = client.post("/api/runtime/register",
                    json={"device_name": "ci-orphans", "cli_version": "ci-test-1.0",
                          "runtimes": [{"name": "opencode"}]},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    return r.json()["runtimes"][0]["id"]


def _enqueue(runtime_id, session_id="sess-o", seq=1, prompt="p"):
    return service.enqueue_task(
        agent_session_id=session_id, runtime_id=runtime_id, prompt=prompt,
        event_seq=seq, issue_id="#271", repo_key="gitcode:test/repo",
        agent_type="issue", skill="issue")


def _mark_running(tid, *, started_seconds_ago=None, session_id="ses-orphan"):
    """直接置 running（绕开 claim 的 600s stale 回收分支，保证路径确定性）。

    started_seconds_ago：可把 started_at 回拨（默认不回拨=now）。
    Issue #370 年龄闸门按 started_at（NULL 兜底 created_at）判 skipped_young 且先于
    活跃度检查——要测活跃度检查的用例必须把 started_at 回拨到宽限期（300s）之外。
    session_id：默认写会话值表示「会话曾建立」；传空串走引擎启动失败分支（Issue #6507）。
    """
    from datetime import datetime, timezone, timedelta
    with db_lock:
        if started_seconds_ago is not None:
            db.cursor().execute(
                "UPDATE agent_tasks SET status='running', started_at=?, runtime_session_id=? "
                "WHERE id=?",
                ((datetime.now(timezone.utc) - timedelta(seconds=started_seconds_ago)).isoformat(),
                 session_id, tid))
        else:
            db.cursor().execute(
                "UPDATE agent_tasks SET status='running', runtime_session_id=? WHERE id=?",
                (session_id, tid))
        db.commit()


def _set_attempts(tid, attempts):
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET attempts=? WHERE id=?", (attempts, tid))
        db.commit()


class TestRecoverOrphans:
    def test_active_task_skipped(self):
        """近期有 task_messages → 活跃任务，不回收（skipped_active）。"""
        from fastapi.testclient import TestClient
        from src.api.main import app
        token = _make_token()
        client = TestClient(app)
        rid = _register_runtime(client, token)

        tid = _enqueue(rid)
        _mark_running(tid, started_seconds_ago=400)  # 超过 #370 宽限 300s，闸门放行到活跃度检查
        # 活跃信号：最近一条 task_messages（created_at 用与生产一致的 ISO 格式，
        # SQLite datetime('now') 的 'YYYY-MM-DD HH:MM:SS' 与 ISO 'T'+offset 字符串
        # 比较会失真，导致活跃度检查误判为孤儿）
        from datetime import datetime, timezone
        from src.kernel.time_utils import normalize_event_time
        active_ts = normalize_event_time(datetime.now(timezone.utc).isoformat())
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, content, created_at) "
                "VALUES (?,?,?,?, ?)",
                (tid, 1, "text", "agent active", active_ts))
            db.commit()

        r = client.post(f"/api/runtime/runtimes/{rid}/recover-orphans",
                        headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert tid in body["skipped_active"], f"活跃任务应跳过: {body}"
        assert tid not in body["recovered"]
        assert tid not in body["force_failed"]
        # 状态保持 running（不被回炉）
        assert service.get_task(tid)["status"] == "running"

    def test_orphan_requeued_with_attempts_plus1(self):
        """无新消息的孤儿任务 → attempts+1 回炉回 queued（recovered）。"""
        from fastapi.testclient import TestClient
        from src.api.main import app
        token = _make_token()
        client = TestClient(app)
        rid = _register_runtime(client, token)

        tid = _enqueue(rid)
        _mark_running(tid, started_seconds_ago=400)  # 超过 #370 宽限 300s，闸门放行到活跃度检查
        _set_attempts(tid, 1)

        r = client.post(f"/api/runtime/runtimes/{rid}/recover-orphans",
                        headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert tid in body["recovered"], f"孤儿任务应回炉: {body}"
        t = service.get_task(tid)
        assert t["status"] == "queued"
        assert t["attempts"] == 2, f"attempts 应 +1: {t['attempts']}"

    def test_orphan_at_cap_force_failed_no_concat(self):
        """孤儿任务 attempts>=封顶(3) → 置 failed（force_failed），SQLite 下不抛 CONCAT）。"""
        from fastapi.testclient import TestClient
        from src.api.main import app
        token = _make_token()
        client = TestClient(app)
        rid = _register_runtime(client, token)

        tid = _enqueue(rid)
        _mark_running(tid, started_seconds_ago=400)  # 超过 #370 宽限 300s，闸门放行到活跃度检查
        _set_attempts(tid, 2)

        r = client.post(f"/api/runtime/runtimes/{rid}/recover-orphans",
                        headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, f"SQLite 下 force_failed 分支不应 500: {r.text}"
        body = r.json()
        assert tid in body["force_failed"], f"attempts>=封顶应 force_failed: {body}"
        t = service.get_task(tid)
        assert t["status"] == "failed"
        assert t["attempts"] == 3
        # 说明写 result_text（非 errors），不依赖 CONCAT
        assert "recover-orphans attempts cap reached" in (t.get("result_text") or "")

    def test_no_session_over_threshold_force_failed_engine_start_failure(self):
        """Issue #6507：无会话超阈值 → 首轮即引擎启动失败终态，事件归因专用 error_type。"""
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.domains.runtime.agents.failure_info import ENGINE_START_FAILURE_ERROR_TYPE

        token = _make_token()
        client = TestClient(app)
        rid = _register_runtime(client, token)

        tid = _enqueue(rid, seq=9607)
        # 会话为空：worker 认领后引擎进程从未拉起
        _mark_running(tid, started_seconds_ago=400, session_id="")
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=9607")
            c.execute("INSERT OR REPLACE INTO events (seq, repo_key, event_type, status) "
                      "VALUES (9607, 'gitcode:test/repo', 'issue_opened', 'running')")
            db.commit()

        r = client.post(f"/api/runtime/runtimes/{rid}/recover-orphans",
                        headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert tid in r.json()["force_failed"], f"无会话超阈值应判死: {r.json()}"
        assert tid not in r.json()["recovered"], "不得再回炉重派"

        t = service.get_task(tid)
        assert t["status"] == "failed"
        assert "runtime_session_id empty" in (t.get("result_text") or "")

        with db_lock:
            row = db.cursor().execute(
                "SELECT status, failure_info FROM events WHERE seq=9607").fetchone()
        assert row and row[0] == "failed"
        import json as _json
        info = _json.loads(row[1] or "{}")
        assert info.get("error_type") == ENGINE_START_FAILURE_ERROR_TYPE
        assert "runtime_session_id empty" in (info.get("message") or "")

    def test_full_pipeline_through_claim(self):
        """端到端：claim 置 dispatched → recover-orphans 回 queued 后可再次 claim。"""
        from fastapi.testclient import TestClient
        from src.api.main import app
        token = _make_token()
        client = TestClient(app)
        rid = _register_runtime(client, token)

        tid = _enqueue(rid)
        got = service.claim(rid)
        assert got and got["id"] == tid
        # #370 年龄闸门：claim 刚写的 started_at 是新鲜值，回炉断言前回拨到宽限期外
        with db_lock:
            from datetime import datetime, timezone, timedelta
            # Issue #6507：本用例测通用孤儿回炉，需带会话值——无会话超阈值走引擎启动失败。
            db.cursor().execute(
                "UPDATE agent_tasks SET started_at=?, runtime_session_id='ses-claim' WHERE id=?",
                ((datetime.now(timezone.utc) - timedelta(seconds=400)).isoformat(), tid))
            db.commit()

        r = client.post(f"/api/runtime/runtimes/{rid}/recover-orphans",
                        headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        assert tid in r.json()["recovered"]
        assert service.get_task(tid)["status"] == "queued"
        # 2026-10-09 #253 归零语义调整：回炉任务 runtime_id 归零 + pool_agent_type 回填
        # （对齐 master 侧回收；引擎删重建后防死定向）→ 定向 claim(rid) 不再命中，
        # 改为广播认领：注册引擎默认 'all' 标签，claim_by_tag 可再领。
        _t = service.get_task(tid)
        assert _t["runtime_id"] == 0, f"回炉应归零 runtime_id: {_t['runtime_id']}"
        assert _t["pool_agent_type"] == "issue", f"pool_agent_type 应回填 issue: {_t['pool_agent_type']}"
        assert _t["pool_tag"] == "issue", f"pool_tag 应回填 issue（claim_by_tag 查此字段）: {_t['pool_tag']}"
        again = service.claim_by_tag("issue", rid)
        assert again and again["id"] == tid, "recover 后广播可再次认领"