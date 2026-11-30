"""PR !2367 E2E 验证发现的两缺陷回归看护。

缺陷 1（#4449 竞态）：容量预检回队后 worker 的 metric 消息批触发
/messages auto-fix 把 queued 翻回 running（不写 started_at）→ claim 永不重认领。
现场：<task_id redacted>（2026-11-27 某环境 E2E）。
修复：①cloud_worker 的 metric _log 挪到 requeue 之前（源码顺序断言）；
     ②requeue_task(force) 落 RECENT_FORCE_REQUEUE 短 TTL 标记，
       auto-fix 读到未过期标记跳过翻转。

缺陷 2（#4461 hermes 0 落账）：hermes v0.19.0 PromptResponse usage 为 camelCase
（探针箱实测 2026-11-27），snake_case 别名表全零 → 不 yield → 云路径静默 0 落账。
修复：_TOKEN_FIELDS / hermes_acp 手工兜底补 camelCase 别名；hermes_cumulative
取数改 _prefer_ledger（账本优先、直报兜底，三级取数）。
"""

import inspect
import json

import pytest


def _seed_credential() -> str:
    """种一条 active worker 凭据过 _require_credential（同 3632 集成测试口径）。"""
    import hashlib
    from src.kernel.session_manager import db

    token = "rta_pr2367_defects"
    db.execute(
        "CREATE TABLE IF NOT EXISTS runtime_credentials ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT DEFAULT '',"
        " scope TEXT DEFAULT 'worker', owner_name TEXT DEFAULT '',"
        " owner_id INTEGER DEFAULT 0, repo_key TEXT DEFAULT '',"
        " token_hash TEXT UNIQUE, status TEXT DEFAULT 'active')")
    db.commit()
    cols = {row[1] for row in db.execute("PRAGMA table_info(runtime_credentials)").fetchall()}
    values = {
        "name": "pr2367-defects-test",
        "scope": "worker",
        "owner_name": "",
        "owner_id": 0,
        "repo_key": "",
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "status": "active",
    }
    use = {k: v for k, v in values.items() if k in cols}
    marks = ", ".join("?" for _ in use)
    db.execute(
        f"INSERT OR REPLACE INTO runtime_credentials ({', '.join(use)}) VALUES ({marks})",
        tuple(use.values()))
    db.commit()
    return token


def _mk_task(status: str, with_guard: bool = False) -> str:
    """建一条指定状态的测试任务；with_guard=True 时落未过期回队标记。"""
    from datetime import datetime, timezone, timedelta
    from src.domains.runtime.engine import service
    task_id = "t_pr2367_test_" + ("guarded" if with_guard else "plain")
    errors = json.dumps([]) if not with_guard else json.dumps([{
        "error_code": "RECENT_FORCE_REQUEUE",
        "until": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
        "marked_at": datetime.now(timezone.utc).isoformat(),
    }])
    with service.db_lock:
        c = service._rt_db.cursor()
        # [ghost-running 合并语义] auto-fix 翻转现在还须过归属校验
        # (task_owned_by_credential)：任务须绑定在调用凭据名下的引擎上。
        # unguarded 用例的语义是「无回队标记 → 照常翻转」，因此给它真实绑定
        # 一台调用凭据持有的引擎；guarded 用例保持 runtime_id=0（回队复位态）。
        runtime_id = 0
        if not with_guard:
            row = c.execute(
                "SELECT id FROM runtime_credentials WHERE name='pr2367-defects-test'"
            ).fetchone()
            _cred = int(row[0]) if row else 0
            c.execute(
                "INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, "
                "healthy, installed, busy_slots, max_concurrent) "
                "VALUES (9799, 'pr2367-e2e-a', ?, 'online', 1, 1, 0, 20)", (_cred,))
            runtime_id = 9799
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, started_at, created_at, errors) "
            "VALUES (?, ?, ?, 0, '#0', 'gitcode:x/y', 'issue', 'p', ?, ?, ?, ?)",
            (task_id, "sess-pr2367-" + task_id, runtime_id, status,
             datetime.now(timezone.utc).isoformat() if status == "running" else None,
             datetime.now(timezone.utc).isoformat(), errors))
        service._rt_db.commit()
    return task_id


@pytest.fixture
def app_client():
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from src.domains.runtime.routes.runtime import router

    app = FastAPI()
    app.include_router(router)
    token = _seed_credential()
    client = TestClient(app)
    client._token = token
    yield client


@pytest.fixture
def guarded_task(app_client):
    task_id = _mk_task("queued", with_guard=True)
    yield task_id, None
    from src.domains.runtime.engine import service
    with service.db_lock:
        service._rt_db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        service._rt_db.commit()


@pytest.fixture
def queued_task(app_client):
    task_id = _mk_task("queued", with_guard=False)
    yield task_id, None
    from src.domains.runtime.engine import service
    with service.db_lock:
        service._rt_db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        service._rt_db.commit()


# ---------------------------------------------------------------------------
# 缺陷 1：源码顺序断言——metric _log 必须在 client.requeue 之前
# ---------------------------------------------------------------------------

def test_precheck_metric_logged_before_requeue_source_order():
    """F1-A：`sandbox_setup_precheck_queued` 的 _log 调用必须先于 client.requeue。

    旧序（requeue→_log）下消息批在任务已 queued 时到达 /messages，auto-fix 翻回
    running 且不写 started_at → claim 永不重认领（现场 <task_id redacted>）。
    """
    from src.domains.runtime.engine import cloud_worker

    src = inspect.getsource(cloud_worker)
    anchor = "sandbox_setup_precheck_queued"
    assert anchor in src, "precheck metric anchor missing from cloud_worker"
    # 找到预检块：以 throttle 日志行为起点，扫到 requeue 调用为止
    lines = src.splitlines()
    throttle_idx = next(i for i, l in enumerate(lines)
                        if 'await _log("throttle"' in l)
    requeue_idx = next(i for i, l in enumerate(lines)
                       if i > throttle_idx and "await client.requeue(tid, force=True" in l)
    metric_idx = next(i for i, l in enumerate(lines)
                      if i > throttle_idx and 'await _log("sandbox_setup_metric"' in l)
    assert metric_idx < requeue_idx, (
        "F1-A violated: sandbox_setup_precheck_queued metric is logged AFTER "
        "client.requeue — reintroduces the auto-fix race (see the live-defect field report)"
    )


# ---------------------------------------------------------------------------
# 缺陷 1：RECENT_FORCE_REQUEUE 标记 + auto-fix 守卫（行为级）
# ---------------------------------------------------------------------------

class TestRequeueGuardMarker:
    """F1-B：requeue_task(force=True) 落标记；recently_force_requeued 按 TTL 判定。"""

    def test_requeue_force_marks_and_expires(self, tmp_task_for_guard):
        task_id, svc = tmp_task_for_guard
        from src.domains.runtime.engine import service
        # force 回队成功 → 标记写入且窗口内可见
        assert svc.requeue_task(task_id, force=True) is True
        assert svc.recently_force_requeued(task_id) is True
        # TTL 过期（until 已被改写为过去）→ False
        with service.db_lock:
            c = service._rt_db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        entries = json.loads(row[0])
        from datetime import datetime, timezone, timedelta
        for e in entries:
            if isinstance(e, dict) and e.get("error_code") == "RECENT_FORCE_REQUEUE":
                e["until"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with service.db_lock:
            c = service._rt_db.cursor()
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(entries), task_id))
            service._rt_db.commit()
        assert svc.recently_force_requeued(task_id) is False

    def test_non_force_requeue_does_not_mark(self, tmp_task_for_guard):
        task_id, svc = tmp_task_for_guard
        from src.domains.runtime.engine import service
        assert svc.requeue_task(task_id, force=False) is True
        assert svc.recently_force_requeued(task_id) is False


@pytest.fixture
def tmp_task_for_guard():
    """建一条 running 任务（带 runtime_id 槽），测完清理。"""
    from src.domains.runtime.engine import service
    from datetime import datetime, timezone
    task_id = "t_guard_test_0001"
    with service.db_lock:
        c = service._rt_db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, started_at, created_at) "
            "VALUES (?, ?, 0, 0, '#0', 'gitcode:x/y', 'issue', 'p', 'running', ?, ?)",
            (task_id, "sess-guard-0001",
             datetime.now(timezone.utc).isoformat(),
             datetime.now(timezone.utc).isoformat()))
        service._rt_db.commit()
    try:
        yield task_id, service
    finally:
        with service.db_lock:
            c = service._rt_db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
            service._rt_db.commit()


class TestAutoFixGuard:
    """F1-B：messages 路由 auto-fix 对刚 force 回队的任务跳过翻转。走真实路由。"""

    def _post_messages(self, client, task_id):
        return client.post(
            f"/api/runtime/tasks/{task_id}/messages",
            json={"messages": [{"type": "text", "data": "late batch after requeue"}]},
            headers={"Authorization": f"Bearer {client._token}"},
        )

    def test_guarded_task_stays_queued(self, app_client, guarded_task):
        """queued + 未过期 RECENT_FORCE_REQUEUE 标记 → 收消息仍 queued。"""
        task_id, svc = guarded_task
        from src.domains.runtime.engine import service
        resp = self._post_messages(app_client, task_id)
        assert resp.status_code == 200
        task = service.get_task(task_id)
        assert task["status"] == "queued", (
            "auto-fix flipped a just-force-requeued task back to running "
            "(race regression, see the live-defect field report)"
        )

    def test_unguarded_task_flips_to_running(self, app_client, queued_task):
        """无标记的 queued 任务收消息 → 照常翻转（存量语义不回归）。"""
        task_id, svc = queued_task
        resp = self._post_messages(app_client, task_id)
        assert resp.status_code == 200
        from src.domains.runtime.engine import service
        task = service.get_task(task_id)
        assert task["status"] == "running"


# ---------------------------------------------------------------------------
# 缺陷 2：camelCase usage 提取（真实 PromptResponse 原文内联）
# ---------------------------------------------------------------------------

# 探针箱实测 hermes v0.19.0（2026-11-27，某云沙箱 provider + 现网模板（此处脱敏），
# 真实 ACP 握手 session/prompt 抓取），键为 camelCase——PR !2367 E2E 0 落账根因样本。
_REAL_PROMPT_RESPONSE = {
    "jsonrpc": "2.0",
    "id": 3,
    "result": {
        "stopReason": "end_turn",
        "usage": {
            "cachedReadTokens": 768,
            "inputTokens": 10433,
            "outputTokens": 3,
            "thoughtTokens": 0,
            "totalTokens": 10436,
        },
    },
}


class TestCamelUsageExtraction:
    def test_extract_from_real_prompt_response(self):
        from src.domains.runtime.agents.hermes_acp import _extract_prompt_usage
        rec = _extract_prompt_usage(_REAL_PROMPT_RESPONSE["result"])
        assert rec is not None, "camelCase usage failed to extract (key-drift regression)"
        assert rec["input"] == 10433
        assert rec["output"] == 3
        assert rec["cache_read"] == 768
        assert rec["reasoning"] == 0

    def test_snake_aliases_not_regressed(self):
        from src.domains.runtime.agents.hermes_acp import _extract_prompt_usage
        rec = _extract_prompt_usage({
            "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read": 2},
            "model": "m",
        })
        assert rec is not None and rec["input"] == 10 and rec["output"] == 4

    def test_normalize_tokens_camel(self):
        from src.domains.insight.observability.llm_usage import normalize_tokens
        n = normalize_tokens(_REAL_PROMPT_RESPONSE["result"]["usage"])
        assert n["input_tokens"] == 10433
        assert n["output_tokens"] == 3
        assert n["cache_read_tokens"] == 768
        assert n["reasoning_tokens"] == 0

    def test_missing_usage_returns_none_quietly(self):
        from src.domains.runtime.agents.hermes_acp import _extract_prompt_usage
        assert _extract_prompt_usage({"stopReason": "end_turn"}) is None


class TestPreferLedger:
    """F2-C：hermes_cumulative 三级取数——账本优先、直报兜底、互斥防双计。"""

    def _collector(self, engine="hermes"):
        from src.domains.runtime.engine.usage_collect import UsageCollector
        return UsageCollector(engine, cwd="/nonexistent-usage-test")

    def test_ledger_wins_when_present(self):
        col = self._collector()
        led = [{"input": 5, "output": 1, "turn": 1, "_source_suffix": "title_generation"}]
        out = col._prefer_ledger(led)
        assert len(out) == 1 and out[0]["_tier"] == "ledger"

    def test_fed_fallback_when_ledger_empty(self):
        col = self._collector()
        col._fed.append({"input": 7, "output": 2, "turn": 1})
        out = col._prefer_ledger([])
        assert len(out) == 1 and out[0]["_tier"] == "fed" and out[0]["input"] == 7

    def test_no_double_count(self):
        """账本可读 + 直报存在 → 只取账本（互斥）。"""
        col = self._collector()
        col._fed.append({"input": 7, "output": 2, "turn": 1})
        led = [{"input": 5, "output": 1, "turn": 1}]
        out = col._prefer_ledger(led)
        assert len(out) == 1 and out[0]["input"] == 5

    def test_hermes_finish_uses_ledger_priority(self, monkeypatch):
        """finish() hermes_cumulative 分支走 _prefer_ledger（源码级防回退）。"""
        from src.domains.runtime.engine import usage_collect
        src = inspect.getsource(usage_collect.UsageCollector.finish)
        assert "_prefer_ledger(self._hermes_usage())" in src, (
            "hermes_cumulative must use _prefer_ledger (PR !2367 ruling: "
            "ledger-first, fed fallback)"
        )

    def test_tier_marked_into_cost_status(self):
        from src.domains.runtime.engine.agent import _usage_payload
        p = _usage_payload({"input": 1, "output": 1, "_tier": "ledger"}, "hermes")
        assert p["cost_status"] == "tier:ledger"
        p2 = _usage_payload({"input": 1, "output": 1, "_tier": "fed"}, "hermes")
        assert p2["cost_status"] == "tier:fed"
        # 记录自带 cost_status 优先，不被 tier 覆盖
        p3 = _usage_payload({"input": 1, "output": 1, "_tier": "fed",
                             "cost_status": "priced"}, "hermes")
        assert p3["cost_status"] == "priced"
