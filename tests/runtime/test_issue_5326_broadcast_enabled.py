"""Issue #5326：引擎级「是否参与广播」开关的认领侧过滤单测。

覆盖（Spec 技术路径/验收）：
- agent_runtimes.broadcast_enabled 默认 1（新库 / 存量迁移后参与广播）；
- 关闭后 `service.claim` 池分支（runtime_id=0 + pool_agent_type）不返回池任务，
  定向任务（runtime_id=<id>）不受影响；
- 关闭后显式 bound claim（`expected_task_id`，claim / claim_by_tag 两条路径）仍可认领
  同池任务——许可链对号入座不属于广播抢单（复审 F2）；
- 关闭后 `service.claim_by_tag` 不返回池任务；
- 重新开启后恢复认领。

用真实测试库（schema_ddl 建表，含 broadcast_enabled 列），直接落任务行，
避免 enqueue 的队列饿死闸门/派发租约干扰认领口径。
"""
import datetime
import uuid

import pytest

from src.domains.runtime.engine import service
from src.kernel.session_manager import db, db_lock


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@pytest.fixture
def env():
    """种子两台本机直连引擎（同一测试库），并清理本次用例数据。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:bk5326/%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'bk5326-%'")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                  "(SELECT id FROM agent_runtimes)")
        now = _now()
        ids = []
        for name in ("bk5326-a", "bk5326-b"):
            # credential_id=0 + installed=1 + healthy=1 → claim_by_tag 的可信执行器闸门放行
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, "
                "max_concurrent, last_seen_at, scope, owner_id) "
                "VALUES (0, ?, 'online', 1, 1, 8, ?, 'global', '')",
                (name, now))
            ids.append(c.lastrowid)
        # a 引擎具备 issue 角色能力（claim_by_tag 候选需要 tag 匹配）
        c.execute(
            "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled, "
            "created_at, updated_at) VALUES (?, 'issue', 8, 1, ?, ?)",
            (ids[0], now, now))
        db.commit()
    yield ids[0], ids[1]
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:bk5326/%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'bk5326-%'")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                  "(SELECT id FROM agent_runtimes)")
        db.commit()


def _set_broadcast(rid: int, enabled: bool) -> None:
    with db_lock:
        db.cursor().execute("UPDATE agent_runtimes SET broadcast_enabled=? WHERE id=?",
                            (1 if enabled else 0, rid))
        db.commit()


def _mk_task(*, runtime_id=0, pool_agent_type="issue", pool_tag="", seq=1) -> str:
    """直接落一条 queued 任务（池：runtime_id=0；定向：runtime_id=<id>）。"""
    tid = f"bk5326-{uuid.uuid4().hex[:12]}"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_agent_type, pool_tag, "
            "agent_session_id, issue_session_id, created_at, event_seq, agent_type, "
            "repo_key, skill, prompt) "
            "VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, 'issue', 'gitcode:bk5326/repo', '', 'p')",
            (tid, runtime_id, pool_agent_type, pool_tag,
             f"sess-{tid}", f"issue-{tid}", _now(), seq))
        db.commit()
    return tid


def _task_status(tid: str) -> str:
    with db_lock:
        row = db.cursor().execute("SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    return row[0] if row else ""


def _enable_legacy_claim(monkeypatch):
    """claim 池分支仅在 legacy 模式生效（默认 plugin 模式跳过）；测试显式置 legacy。"""
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: False)


def test_broadcast_enabled_defaults_to_one(env):
    """新库/存量迁移后引擎默认参与广播。"""
    rid_a, _rid_b = env
    with db_lock:
        row = db.cursor().execute(
            "SELECT broadcast_enabled FROM agent_runtimes WHERE id=?", (rid_a,)).fetchone()
    assert int(row[0]) == 1


def test_claim_pool_claimed_when_enabled(env, monkeypatch):
    """默认开启：claim 池分支可认领 runtime_id=0 的池任务。"""
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    tid = _mk_task(pool_agent_type="issue", seq=101)
    got = service.claim(rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_disabled_skips_pool_but_bound_still_works(env, monkeypatch):
    """关闭：claim 不返回池任务；同引擎的定向（runtime_id=<id>）任务照常认领。"""
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    pool_tid = _mk_task(pool_agent_type="issue", seq=201)
    bound_tid = _mk_task(runtime_id=rid_a, pool_agent_type="", seq=202)

    first = service.claim(rid_a)
    assert first and first["id"] == bound_tid, "关闭广播后仍应认领本引擎定向任务"
    assert service.claim(rid_a) is None, "关闭广播后不得认领池任务"
    assert _task_status(pool_tid) == "queued", "池任务应保持排队，不被该引擎认领"

    # 另一台仍参与广播的引擎可以接手该池任务（池任务未被摘除）
    _rid_b = env[1]
    _enable_legacy_claim(monkeypatch)
    got_b = service.claim(env[1])
    assert got_b and got_b["id"] == pool_tid


def test_claim_by_tag_disabled_skips_pool(env):
    """关闭：claim_by_tag（候选全为 runtime_id=0 的池任务）不返回任务。"""
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_agent_type="", pool_tag="issue", seq=301)
    assert service.claim_by_tag("issue", rid_a) is None
    assert _task_status(tid) == "queued"


def test_claim_by_tag_reenabled_recovers(env):
    """重新开启后恢复按标签认领池任务。"""
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_agent_type="", pool_tag="issue", seq=401)
    assert service.claim_by_tag("issue", rid_a) is None
    _set_broadcast(rid_a, True)
    got = service.claim_by_tag("issue", rid_a)
    assert got and got["id"] == tid
    assert _task_status(tid) == "running"


def test_claim_bound_pool_task_works_when_disabled(env, monkeypatch):
    """关闭：显式 bound claim（expected_task_id）仍可认领同池任务（复审 F2）。

    许可链（Issue #520）先 lookup 对号再 bound claim；开关关闭不得改变 bound 语义，
    否则绑定到本引擎的池任务永远领不到、滞留 queued。
    """
    rid_a, _ = env
    _enable_legacy_claim(monkeypatch)
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_agent_type="issue", seq=501)

    got = service.claim(rid_a, expected_task_id=tid, expected_event_seq=501)
    assert got and got["id"] == tid, "bound claim 不应受广播开关限制"
    assert _task_status(tid) == "running"


def test_claim_by_tag_bound_pool_task_works_when_disabled(env):
    """关闭：claim_by_tag 的 bound 分支（同池任务按 expected 对号）放行（复审 F2）。"""
    rid_a, _ = env
    _set_broadcast(rid_a, False)
    tid = _mk_task(pool_agent_type="", pool_tag="issue", seq=601)

    got = service.claim_by_tag("issue", rid_a, expected_task_id=tid, expected_event_seq=601)
    assert got and got["id"] == tid, "bound claim 不应受广播开关限制"
    assert _task_status(tid) == "running"


def test_broadcast_endpoint_invalid_id_returns_400():
    """非法 runtime_id 走 RuntimeIdGuardRoute → 400（与 tags 端点同口径）。"""
    from fastapi.testclient import TestClient

    from src.api.main import app

    r = TestClient(app).put("/api/runtime/runtimes/0/broadcast", json={"enabled": False})
    assert r.status_code == 400, r.text
    assert r.json().get("error") == "invalid runtime_id"


def test_broadcast_endpoint_requires_auth():
    """合法 id 但无凭据 → 401（复用 require_runtime_owner_or_admin 的鉴权链）。"""
    from fastapi.testclient import TestClient

    from src.api.main import app

    r = TestClient(app).put("/api/runtime/runtimes/12345/broadcast", json={"enabled": False})
    assert r.status_code == 401, r.text


# ── 复审回归锁（架构守护 BLOCKED 两项 Critical）──────────────────────────────

def test_migration_version_free_on_active_baselines():
    """Critical 1 回归锁：迁移号不得再落回被活跃基线/活跃 PR 占用的号。

    202611280005 / 202611280006 已被 weekly-13-sandbox 登记；202611280007 已被
    open PR #2470（head feat/issue-4860）登记。同号迁移会被版本台账判「已执行」
    永久跳过 → agent_runtimes 缺 broadcast_enabled 列、开关 fail-open 静默失效。
    取号规则：先 fetch 基线尖端与 open PR head，再顺延到均空闲的号。
    """
    from src.api import db_setup as ds
    from src.domains.runtime.migrations.broadcast_enabled_column import MIGRATION

    assert MIGRATION["version"] == "202611280008", "Migration version must not be occupied (005/006 sandbox, 007 by PR #2470)"
    # 注册处（src/api/db_setup.py 字面量）必须与模块内 MIGRATION 同号同名，防止两处漂移
    registered = {m.version: m.name for m in ds._MIGRATIONS}
    assert registered.get("202611280008") == MIGRATION["name"]
    for occupied in ("202611280005", "202611280006", "202611280007"):
        assert registered.get(occupied) != MIGRATION["name"], (
            f"{occupied} 已被活跃基线/PR 占用，不能再用作本迁移号")

def test_broadcast_endpoint_writes_audit_row(env):
    """Critical 2 回归锁：开关写入必须真正落 audit_logs。

    `_log_audit` 对未登记 EVENT_TYPES 只 warning 后 return（不落库）；此前
    `engine_broadcast_change` 未登记，端点写了等于没写。
    """
    import json

    from fastapi.testclient import TestClient

    from src.api.deps import _resolve_user_or_platform_admin
    from src.api.main import app

    rid, _ = env
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM audit_logs WHERE event_type='engine_broadcast_change'")
        db.commit()

    def _fake_user():
        return {"id": "bk5326-operator", "username": "bk5326-operator"}

    app.dependency_overrides[_resolve_user_or_platform_admin] = _fake_user
    try:
        r = TestClient(app).put(f"/api/runtime/runtimes/{rid}/broadcast",
                                json={"enabled": False})
        assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.pop(_resolve_user_or_platform_admin, None)

    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT detail FROM audit_logs WHERE event_type='engine_broadcast_change' "
            "ORDER BY seq DESC LIMIT 20").fetchall()
    details = []
    for (detail,) in rows:
        try:
            details.append(json.loads(detail or "{}"))
        except Exception:
            continue
    assert any(int(d.get("runtime_id") or 0) == int(rid) and d.get("broadcast_enabled") == 0
               for d in details), (
        f"engine_broadcast_change 未落 audit_logs（EVENT_TYPES 未登记时 log_audit 直接 return）: {details}")
