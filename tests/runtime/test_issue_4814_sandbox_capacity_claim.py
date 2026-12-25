"""Issue #4814：云沙箱引擎认领准入 provider 容量闸。

覆盖验收：
1. 容量闸：provider max=1 已占一槽 → ``claim_by_tag`` 返回 None，任务保持 ``queued``、
   ``runtime_id=0``、``attempts`` 不增（认领后不再被执行层 throttle 判 failed）；
2. fail-open：provider 配置缺行 / 计数异常 / 非 cloud / 无 provider 锚 → 放行且不抛错；
3. 拒绝原因：``_claim_reject_reason`` 归一为 ``sandbox_capacity`` 且进 ``claim_metrics``；
   同 ``(runtime, reason)`` 每窗口 1 条 WARNING（限频）；
4. C：``runtime_id>0`` 的定向任务容量满超阈值 → 释放回池（清 runtime_id、保留
   pool_agent_type），任务仍 queued、事件仍 pending；
5. B：云引擎 ``max_concurrent`` 由 provider ``max_sandboxes`` 派生（只向下收敛）；
6. 僵尸 creating 行：容量闸复用 ``runtime.public.cloud_sandboxes_active_count`` 的活性
   三态判据（本文件用读取器注入断言「同源判据」，判据本身的 TTL 行为由
   tests/runtime 的 #4453 用例覆盖）。
"""
import json
import threading

import pytest

from src.domains.runtime.engine import sandbox_capacity as sc


# ---------------------------------------------------------------- 纯判定（零 DB）
class TestCapacityPredicate:
    def test_non_cloud_engine_never_blocked(self):
        def _boom(_pid):
            raise AssertionError("非 cloud 引擎不得读 provider 容量")
        blocked, detail = sc.claim_capacity_block(
            1, "local", "{}", max_reader=_boom, active_reader=_boom)
        assert (blocked, detail) == (False, "")

    def test_missing_provider_anchor_fail_open(self):
        blocked, _ = sc.claim_capacity_block(
            1, "cloud", json.dumps({"platform": "cubesandbox"}),
            max_reader=lambda _p: (_ for _ in ()).throw(AssertionError("不应读容量")))
        assert blocked is False

    def test_capacity_full_blocks(self):
        blocked, detail = sc.claim_capacity_block(
            7, "cloud", json.dumps({"provider_id": "p1"}),
            max_reader=lambda _p: 1, active_reader=lambda _p: 1)
        assert blocked is True
        assert "provider_id=p1 active=1/1" in detail

    def test_capacity_room_allows(self):
        blocked, _ = sc.claim_capacity_block(
            7, "cloud", json.dumps({"provider_id": "p1"}),
            max_reader=lambda _p: 2, active_reader=lambda _p: 1)
        assert blocked is False

    def test_fail_open_when_max_unreadable(self):
        def _boom(_pid):
            raise RuntimeError("mgmt down")
        blocked, detail = sc.claim_capacity_block(
            7, "cloud", json.dumps({"provider_id": "p1"}),
            max_reader=_boom, active_reader=lambda _p: 99)
        assert (blocked, detail) == (False, "")

    def test_fail_open_when_active_unreadable(self):
        def _boom(_pid):
            raise RuntimeError("sandbox table down")
        blocked, _ = sc.claim_capacity_block(
            7, "cloud", json.dumps({"provider_id": "p1"}),
            max_reader=lambda _p: 1, active_reader=_boom)
        assert blocked is False

    def test_fail_open_when_provider_config_missing(self):
        # 缺行 / max=0 不能当「恒满」，否则整池永久排不上队
        blocked, _ = sc.claim_capacity_block(
            7, "cloud", json.dumps({"provider_id": "p1"}),
            max_reader=lambda _p: 0, active_reader=lambda _p: 10)
        assert blocked is False

    def test_bad_runtime_info_json_fail_open(self):
        blocked, _ = sc.claim_capacity_block(7, "cloud", "{not json",
                                             max_reader=lambda _p: 1,
                                             active_reader=lambda _p: 5)
        assert blocked is False

    def test_reject_reason_enum(self):
        from src.domains.runtime.engine.service import _claim_reject_reason
        assert _claim_reject_reason("", 0, True, True,
                                    sandbox_capacity_full=True) == "sandbox_capacity"


# ---------------------------------------------------------------- 派生（B）
class TestDerivedMaxConcurrent:
    def test_collapses_to_provider_max(self):
        assert sc.derived_max_concurrent("p1", 20, max_reader=lambda _p: 1) == 1
        assert sc.derived_max_concurrent("p1", 0, max_reader=lambda _p: 3) == 3

    def test_keeps_lower_explicit_value(self):
        assert sc.derived_max_concurrent("p1", 2, max_reader=lambda _p: 10) is None

    def test_fail_open_on_unreadable_config(self):
        def _boom(_pid):
            raise RuntimeError("mgmt down")
        assert sc.derived_max_concurrent("p1", 20, max_reader=_boom) is None
        assert sc.derived_max_concurrent("p1", 20, max_reader=lambda _p: 0) is None


# ---------------------------------------------------------------- 认领路径（真 SQL）
@pytest.fixture()
def claim_db(monkeypatch):
    """独立测试库（同 tests/api/test_issue_1208_claim_selector.py 口径 + 沙箱台账列）。"""
    import sqlite3
    from src.domains.runtime.engine import service as svc
    test_db = sqlite3.connect(":memory:", check_same_thread=False)
    test_db.execute("PRAGMA foreign_keys=OFF")
    test_db.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY, agent_session_id TEXT DEFAULT '', runtime_id INTEGER DEFAULT 0,
        event_seq INTEGER, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        agent_type TEXT DEFAULT '', skill TEXT DEFAULT '', skill_id INTEGER DEFAULT 0,
        prompt TEXT DEFAULT '', cwd TEXT DEFAULT '', runtime_session_id TEXT DEFAULT '',
        event_type TEXT DEFAULT '', account TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
        repo_gitcode_token TEXT DEFAULT '', env_extra TEXT DEFAULT '{}',
        skill_files TEXT DEFAULT '{}', server_url TEXT DEFAULT '',
        issue_session_id TEXT DEFAULT '',
        project_info_files TEXT DEFAULT '{}', project_info_meta TEXT DEFAULT '{}',
        knowledge_files TEXT DEFAULT '{}', project_info_file_urls TEXT DEFAULT '{}',
        knowledge_file_urls TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0,
        pool_agent_type TEXT DEFAULT '', affinity_runtime_id INTEGER DEFAULT 0,
        pool_tag TEXT DEFAULT '', pool_engine_ids TEXT DEFAULT '',
        pool_engine_uids TEXT DEFAULT '', pool_selector TEXT,
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT '', pool_engine_source TEXT DEFAULT '',
        serial_wait_since TEXT, no_session_redispatch_count INTEGER DEFAULT 0,
        skill_allow_user INTEGER DEFAULT 0
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', owner_id TEXT DEFAULT '',
        busy_slots INTEGER DEFAULT 0, max_concurrent INTEGER DEFAULT 4,
        max_concurrent_source TEXT DEFAULT '', max_concurrent_base INTEGER DEFAULT 0,
        probe_status TEXT DEFAULT '', role_tags TEXT DEFAULT '', backend_status TEXT DEFAULT '',
        worker_version TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL,
        provider TEXT DEFAULT '', runtime_type TEXT DEFAULT '', runtime_info TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY, repo_key TEXT, event_type TEXT, source TEXT, issue_id TEXT,
        title TEXT, summary TEXT, actor TEXT, payload TEXT DEFAULT '', agent_type TEXT,
        runtime TEXT, skill TEXT, status TEXT, exit_code INTEGER, duration REAL,
        agent_logs TEXT, result TEXT, structured_output TEXT,
        created_at TEXT, started_at TEXT, completed_at TEXT, entity_type TEXT DEFAULT ''
    );
    CREATE TABLE task_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, content TEXT
    );
    CREATE TABLE grape_t_cloud_sandboxes (
        id TEXT PRIMARY KEY, issue_id TEXT DEFAULT '', repo_key TEXT DEFAULT '',
        sandbox_id TEXT DEFAULT '', provider TEXT DEFAULT '', provider_id TEXT DEFAULT '',
        state TEXT DEFAULT 'creating', sandbox_url TEXT DEFAULT '',
        created_at TEXT, last_refresh_at TEXT, agent_installed INTEGER DEFAULT 0,
        kill_attempts INTEGER DEFAULT 0, task_id TEXT DEFAULT '', stage TEXT DEFAULT '',
        expire_at TEXT DEFAULT '', attempt INTEGER DEFAULT 0, created_by INTEGER DEFAULT 0,
        template_id TEXT DEFAULT '', template_name TEXT DEFAULT '', engine_type TEXT DEFAULT '',
        last_error TEXT DEFAULT ''
    );
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.RLock())
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.RLock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.RLock())
    sc.reset_rejections()
    # QA F2 终裁（2026-12-02）：拒绝窗口无硬默认（仅 GRAPE_SANDBOX_REJECT_WINDOW_S 驱动）。
    # 想断言窗口计数的用例须显式设窗口；monkeypatch.setenv 会话级生效，模块常量
    # 在 import 时已求值 → 直接改模块属性（与 env 语义一致，60s 下限同样生效）。
    monkeypatch.setattr(sc, "_REJECT_WINDOW_S", 3600.0)
    yield test_db
    test_db.close()


class _LogRecorder:
    def __init__(self):
        self.warnings = []
        self.infos = []

    def warning(self, msg, *a, **kw):
        self.warnings.append(str(msg))

    def info(self, msg, *a, **kw):
        self.infos.append(str(msg))

    def debug(self, msg, *a, **kw):
        pass


def _mk_engine(c, rid, name="hermes:cube:p1:1", tag="coding", runtime_type="cloud",
               provider_id="p1", max_concurrent=4, cred=63):
    import datetime as _dt
    _now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c.execute(
        "INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
        "last_seen_at, probe_status, role_tags, worker_version, max_concurrent, "
        "provider, runtime_type, runtime_info) "
        "VALUES (?,?, 'online', 1, 1, ?, ?, 'ok', '', 'v1', ?, 'cubesandbox', ?, ?)",
        (rid, name, cred, _now, max_concurrent, runtime_type,
         json.dumps({"provider_id": provider_id, "engine_type": "hermes"})))
    c.execute("INSERT OR IGNORE INTO runtime_credentials (id, scope, owner_id, owner_name, status) "
              "VALUES (?, 'global', '', '', 'active')", (cred,))
    c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
              (rid, tag))


def _mk_task(c, tid="t_cap1", tag="coding", runtime_id=0, pool_agent_type="",
             created="2026-11-27T00:00:00+00:00", event_seq=None):
    c.execute(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, pool_tag, pool_agent_type, "
        "repo_key, user_id, status, attempts, created_at, event_seq, agent_type) "
        "VALUES (?,?,?,?,'', 'o/r', 0, 'queued', 0, ?, ?, ?)",
        (tid, "s1", runtime_id, tag, created, event_seq, "coding"))
    if pool_agent_type:
        c.execute("UPDATE agent_tasks SET pool_agent_type=? WHERE id=?", (pool_agent_type, tid))


class TestClaimAdmissionGate:
    def test_claim_refused_when_provider_full(self, claim_db, monkeypatch):
        """验收 1：provider max=1 已占一槽 → claim 空、任务 queued、runtime_id=0、attempts 不增。"""
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        recorded = []
        import src.kernel.claim_metrics as cm
        monkeypatch.setattr(cm, "record_rejected", lambda rid, reason: recorded.append((rid, reason)))
        _mk_engine(claim_db, 15)
        _mk_task(claim_db, "t_cap1")
        claim_db.commit()

        assert svc.claim_by_tag("coding", 15) is None

        row = claim_db.execute(
            "SELECT status, runtime_id, attempts FROM agent_tasks WHERE id='t_cap1'").fetchone()
        assert row == ("queued", 0, 0)
        assert recorded == [(15, "sandbox_capacity")]
        assert sc.recent_rejections("p1")["recent"] >= 1

    def test_claim_succeeds_after_slot_freed(self, claim_db, monkeypatch):
        """验收 1 后半：槽位释放（active<max）→ 一个探活周期内可被认领。"""
        from src.domains.runtime.engine import service as svc
        state = {"active": 1}
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: state["active"])
        _mk_engine(claim_db, 15)
        _mk_task(claim_db, "t_cap1")
        claim_db.commit()

        assert svc.claim_by_tag("coding", 15) is None  # 满
        state["active"] = 0
        got = svc.claim_by_tag("coding", 15)
        assert got and got["id"] == "t_cap1"
        assert claim_db.execute(
            "SELECT runtime_id, status FROM agent_tasks WHERE id='t_cap1'").fetchone() == (15, "running")

    def test_local_engine_not_affected(self, claim_db, monkeypatch):
        """验收 4：非 cloud 引擎认领路径不变（不读 provider 容量）。"""
        from src.domains.runtime.engine import service as svc

        def _boom(_pid):
            raise AssertionError("local 引擎不得读 provider 容量")
        monkeypatch.setattr(sc, "provider_max_sandboxes", _boom)
        monkeypatch.setattr(sc, "provider_active_count", _boom)
        _mk_engine(claim_db, 16, name="hermes-local", runtime_type="local", provider_id="")
        _mk_task(claim_db, "t_local")
        claim_db.commit()
        got = svc.claim_by_tag("coding", 16)
        assert got and got["id"] == "t_local"

    def test_fail_open_when_capacity_unreadable(self, claim_db, monkeypatch):
        """验收 4：计数异常 → fail-open 放行且不抛错。"""
        from src.domains.runtime.engine import service as svc

        def _boom(_pid):
            raise RuntimeError("provider config table missing")
        monkeypatch.setattr(sc, "provider_max_sandboxes", _boom)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 9)
        _mk_engine(claim_db, 17)
        _mk_task(claim_db, "t_open")
        claim_db.commit()
        got = svc.claim_by_tag("coding", 17)
        assert got and got["id"] == "t_open"

    def test_reject_warning_rate_limited(self, claim_db, monkeypatch):
        """验收：同 (runtime, reason) 每窗口 1 条 WARNING（复用 #4219 限频）。"""
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        svc._claim_reject_log_cache.clear()
        recorder = _LogRecorder()
        monkeypatch.setattr(svc, "log", recorder)
        _mk_engine(claim_db, 18)
        _mk_task(claim_db, "t_cap2")
        claim_db.commit()

        assert svc.claim_by_tag("coding", 18) is None
        assert svc.claim_by_tag("coding", 18) is None
        hits = [w for w in recorder.warnings if "sandbox capacity full" in w]
        assert len(hits) == 1, recorder.warnings
        assert "sandbox_capacity" in hits[0]

    def test_active_count_uses_shared_liveness_judgment(self):
        """僵尸 ``creating`` 行不占 active 计数（TTL 兜底与 #4453 同一判据、同一实现）。

        判据本身（last_refresh_at 窗口 + 任务终态）在 ``runtime.public._partition_sandbox_rows``
        单点实现；容量闸只允许调用 ``cloud_sandboxes_active_count``，禁止复制 SQL。
        """
        import datetime as _dt
        import inspect
        from src.domains.runtime import public as rt_public
        _now = _dt.datetime.now(_dt.timezone.utc)
        rows = [
            {"id": "sb_live", "sandbox_id": "s1", "task_id": "", "created_at": _now.isoformat(),
             "last_refresh_at": _now.isoformat()},
            {"id": "sb_zombie", "sandbox_id": "s2", "task_id": "",
             "created_at": (_now - _dt.timedelta(hours=3)).isoformat(),
             "last_refresh_at": (_now - _dt.timedelta(hours=3)).isoformat()},
            {"id": "sb_no_refresh", "sandbox_id": "s3", "task_id": "",
             "created_at": _now.isoformat(), "last_refresh_at": ""},
        ]
        live, stale = rt_public._partition_sandbox_rows(rows, 1800)
        assert [r["id"] for r in live] == ["sb_live"]
        assert len(stale) == 2  # 过期 creating + 无续租 → 僵尸，不占容量

        # 容量闸走的是同一函数（不复制判据）
        src = inspect.getsource(sc.provider_active_count)
        assert "cloud_sandboxes_active_count" in src

    def test_legacy_claim_refused_when_full(self, claim_db, monkeypatch):
        """``claim()``（定向/legacy 路径）同样受容量闸约束（与 claim_by_tag 同口径）。"""
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        _mk_engine(claim_db, 25)
        _mk_task(claim_db, "t_direct", runtime_id=25)
        claim_db.commit()

        assert svc.claim(25) is None
        assert claim_db.execute(
            "SELECT status, runtime_id, attempts FROM agent_tasks WHERE id='t_direct'"
        ).fetchone() == ("queued", 25, 0)

    def test_bound_claim_refused_when_full(self, claim_db, monkeypatch):
        """定向/bound 认领（expected_task_id）同样受容量闸约束（不抢其它任务）。"""
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        _mk_engine(claim_db, 19)
        _mk_task(claim_db, "t_bound", event_seq=901)
        claim_db.commit()
        assert svc.claim_by_tag("coding", 19, expected_task_id="t_bound",
                                expected_event_seq=901) is None
        assert claim_db.execute(
            "SELECT status FROM agent_tasks WHERE id='t_bound'").fetchone()[0] == "queued"


class TestCapacityPinnedRelease:
    def test_pinned_task_released_to_pool(self, claim_db, monkeypatch):
        """验收 C：定向任务等待超阈值 + 容量满 → 释放回池，事件保持 pending。"""
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        monkeypatch.setattr(svc, "_CAPACITY_PIN_RELEASE_S", 30.0)
        _mk_engine(claim_db, 21)
        _mk_task(claim_db, "t_pinned", runtime_id=21, created="2020-01-01T00:00:00+00:00",
                 event_seq=902)
        claim_db.execute("INSERT INTO events (seq, status, event_type) VALUES (902, 'pending', 'a2a_event')")
        claim_db.commit()

        out = svc._release_capacity_pinned_tasks()
        assert out["released"] == 1
        row = claim_db.execute(
            "SELECT status, runtime_id, pool_agent_type, pool_tag FROM agent_tasks "
            "WHERE id='t_pinned'").fetchone()
        assert row[0] == "queued" and row[1] == 0 and row[2] == "coding"
        assert claim_db.execute("SELECT status FROM events WHERE seq=902").fetchone()[0] == "pending"

    def test_pinned_task_kept_when_capacity_available(self, claim_db, monkeypatch):
        from src.domains.runtime.engine import service as svc
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 4)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        monkeypatch.setattr(svc, "_CAPACITY_PIN_RELEASE_S", 30.0)
        _mk_engine(claim_db, 22)
        _mk_task(claim_db, "t_pinned2", runtime_id=22, created="2020-01-01T00:00:00+00:00")
        claim_db.commit()
        assert svc._release_capacity_pinned_tasks()["released"] == 0
        assert claim_db.execute(
            "SELECT runtime_id FROM agent_tasks WHERE id='t_pinned2'").fetchone()[0] == 22

    def test_recent_pinned_task_not_released(self, claim_db, monkeypatch):
        """等待未到阈值（瞬时容量满）不释放，避免抖动。"""
        from src.domains.runtime.engine import service as svc
        import datetime as _dt
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "provider_active_count", lambda pid: 1)
        monkeypatch.setattr(svc, "_CAPACITY_PIN_RELEASE_S", 300.0)
        _mk_engine(claim_db, 23)
        _mk_task(claim_db, "t_new", runtime_id=23,
                 created=_dt.datetime.now(_dt.timezone.utc).isoformat())
        claim_db.commit()
        assert svc._release_capacity_pinned_tasks()["released"] == 0


class TestApplyCloudMaxConcurrent:
    def test_register_style_derivation(self, claim_db, monkeypatch):
        """验收 B：云引擎 max_concurrent 收敛到 provider max_sandboxes。"""
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        _mk_engine(claim_db, 31, max_concurrent=20)
        claim_db.commit()
        c = claim_db.cursor()
        new = sc.apply_cloud_max_concurrent(
            c, 31, "cloud", json.dumps({"provider_id": "p1"}))
        assert new == 1
        claim_db.commit()
        assert claim_db.execute(
            "SELECT max_concurrent FROM agent_runtimes WHERE id=31").fetchone()[0] == 1

    def test_local_engine_untouched(self, claim_db, monkeypatch):
        monkeypatch.setattr(sc, "provider_max_sandboxes",
                            lambda pid: (_ for _ in ()).throw(AssertionError("不该读")))
        _mk_engine(claim_db, 32, runtime_type="local", provider_id="", max_concurrent=20)
        claim_db.commit()
        assert sc.apply_cloud_max_concurrent(claim_db.cursor(), 32, "local", "{}") is None
        assert claim_db.execute(
            "SELECT max_concurrent FROM agent_runtimes WHERE id=32").fetchone()[0] == 20

    def test_reconcile_sweep(self, claim_db, monkeypatch):
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 2)
        _mk_engine(claim_db, 33, max_concurrent=20)
        _mk_engine(claim_db, 34, runtime_type="local", provider_id="", max_concurrent=20)
        claim_db.commit()
        out = sc.reconcile_cloud_max_concurrent(force=True)
        claim_db.commit()
        assert out["scanned"] == 1 and out["updated"] == 1
        assert claim_db.execute(
            "SELECT max_concurrent FROM agent_runtimes WHERE id=33").fetchone()[0] == 2
        assert claim_db.execute(
            "SELECT max_concurrent FROM agent_runtimes WHERE id=34").fetchone()[0] == 20

# ---------------------------------------------------------------- Required-1：在途认领占位
@pytest.fixture()
def public_db(claim_db, monkeypatch):
    """让 runtime public 的域游标落在 claim_db：在途占位/容量计数走**真 SQL**。

    只替换 ``db_registry.cursor_for``（域游标入口），不替换 public 的计数实现——
    要验的正是「agent_tasks 已认领、台账尚无行」这条 SQL 路径本身。

    无占位符翻译垫片：容量链 SQL 一律用 ``?``（见
    ``test_capacity_chain_sql_uses_qmark_placeholders`` 守卫），裸 sqlite3 游标
    原样可执行——生产单库 SQLite 拓扑（本地路由无任何翻译层）与三库 MySQL
    （mysql_compat 翻译）同构，不再靠测试侧 ``%s→?`` 兜底掩盖方言分叉。
    """
    from contextlib import contextmanager

    from src.domains.runtime import public as rt_public

    @contextmanager
    def _cursor_for(domain, write=False):
        cur = claim_db.cursor()
        try:
            yield cur
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001 - 测试游标关闭失败无关紧要
                pass

    monkeypatch.setattr(rt_public.db_registry, "cursor_for", _cursor_for)
    return claim_db


def _mk_ledger(c, sid, provider_id="p1", task_id="", state="creating"):
    """建一条沙箱台账行（last_refresh_at 取当前时刻 = 活）。"""
    import datetime as _dt
    _now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, provider_id, state, task_id, "
        "created_at, last_refresh_at) VALUES (?,?,?,?,?,?,?)",
        (sid, sid, provider_id, state, task_id, _now, _now))


class TestInflightClaimPlaceholder:
    def test_claimed_task_without_ledger_row_occupies_slot(self, public_db):
        """已认领未建箱 → 台账 active=0，但在途占位=1，容量口径=1。"""
        from src.domains.runtime import public as rt_public
        _mk_engine(public_db, 41)
        _mk_task(public_db, "t_inflight")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=41 "
                          "WHERE id='t_inflight'")
        public_db.commit()
        assert rt_public.cloud_sandboxes_active_count(["p1"]) == 0
        assert rt_public.cloud_sandbox_inflight_claims(["p1"]) == 1
        assert rt_public.cloud_sandboxes_capacity_count(["p1"]) == 1

    def test_ledger_row_replaces_placeholder(self, public_db):
        """建箱后台账行出现 → 占位让位给台账活跃（不重复计数）。"""
        from src.domains.runtime import public as rt_public
        _mk_engine(public_db, 42)
        _mk_task(public_db, "t_boxed")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=42 "
                          "WHERE id='t_boxed'")
        _mk_ledger(public_db, "sb_boxed", task_id="t_boxed")
        public_db.commit()
        assert rt_public.cloud_sandbox_inflight_claims(["p1"]) == 0
        assert rt_public.cloud_sandboxes_capacity_count(["p1"]) == 1

    def test_queued_and_foreign_provider_tasks_not_counted(self, public_db):
        """queued 未认领、以及别的 provider 引擎上的任务都不占本 provider 容量。"""
        from src.domains.runtime import public as rt_public
        _mk_engine(public_db, 43, provider_id="p1")
        _mk_engine(public_db, 44, provider_id="p2")
        _mk_task(public_db, "t_queued")                              # 未认领
        _mk_task(public_db, "t_other")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=44 "
                          "WHERE id='t_other'")                      # 别家 provider
        public_db.commit()
        assert rt_public.cloud_sandbox_inflight_claims(["p1"]) == 0
        assert rt_public.cloud_sandbox_inflight_claims(["p2"]) == 1

    def test_exclude_task_ids_skips_self(self, public_db):
        """执行层预检排除自身任务（否则会把自己 throttle 回队）。"""
        from src.domains.runtime import public as rt_public
        _mk_engine(public_db, 45)
        _mk_task(public_db, "t_self")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=45 "
                          "WHERE id='t_self'")
        public_db.commit()
        assert rt_public.cloud_sandboxes_capacity_count(["p1"]) == 1
        assert rt_public.cloud_sandboxes_capacity_count(["p1"], exclude_task_ids=["t_self"]) == 0

    def test_two_engines_same_provider_cannot_both_claim(self, public_db, monkeypatch):
        """Required-1 并发窗口：provider max=1、双云引擎同 provider。

        引擎 A 认领后任务在 running、台账尚无行；引擎 B 下一轮必须读不到空位，
        不得再认领第二个任务（否则后到者被执行层 throttle 判 failed）。
        """
        from src.domains.runtime.engine import service as svc
        from src.domains.runtime import public as rt_public
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        _mk_engine(public_db, 51, provider_id="p1")
        _mk_engine(public_db, 52, provider_id="p1")
        _mk_task(public_db, "t_first")
        _mk_task(public_db, "t_second")
        public_db.commit()

        claimed = svc.claim_by_tag("coding", 51)
        assert claimed and claimed.get("id") in ("t_first", "t_second")
        public_db.commit()
        # A 认领后在途占位已生效（台账仍无行）
        assert rt_public.cloud_sandboxes_active_count(["p1"]) == 0
        assert rt_public.cloud_sandboxes_capacity_count(["p1"]) == 1

        assert svc.claim_by_tag("coding", 52) is None
        left = public_db.execute(
            "SELECT status, runtime_id, attempts FROM agent_tasks WHERE id='%s'"
            % ("t_second" if claimed.get("id") == "t_first" else "t_first")).fetchone()
        assert left == ("queued", 0, 0)


# ---------------------------------------------------------------- Required-2：来源标记与回弹
class TestDerivedMaxConcurrentSource:
    def test_resolve_marks_derived_and_keeps_base(self):
        """首次派生：min(现值, provider_max) + 记 base + 标 derived。"""
        res = sc.resolve_max_concurrent("p1", 20, source="", base_max=0,
                                        max_reader=lambda _p: 1)
        assert res == (1, sc.SOURCE_DERIVED, 20)

    def test_provider_growth_restores_derived_value(self):
        """provider 1→5：派生值按基线回弹到 5（原实现永久锁 1）。"""
        res = sc.resolve_max_concurrent("p1", 1, source=sc.SOURCE_DERIVED, base_max=20,
                                        max_reader=lambda _p: 5)
        assert res == (5, sc.SOURCE_DERIVED, 20)

    def test_provider_growth_never_exceeds_user_base(self):
        """provider 容量超过用户基线 → 仍以 base 为上限（不放大既有配置）。"""
        res = sc.resolve_max_concurrent("p1", 1, source=sc.SOURCE_DERIVED, base_max=20,
                                        max_reader=lambda _p: 50)
        assert res == (20, sc.SOURCE_DERIVED, 20)

    def test_manual_value_never_auto_overwritten(self):
        """人工设置（manual）永不被容量闸改写。"""
        assert sc.resolve_max_concurrent("p1", 2, source=sc.SOURCE_MANUAL, base_max=0,
                                         max_reader=lambda _p: 1) is None

    def test_no_change_returns_none(self):
        assert sc.resolve_max_concurrent("p1", 1, source=sc.SOURCE_DERIVED, base_max=20,
                                         max_reader=lambda _p: 1) is None

    def test_missing_provider_config_is_fail_open(self):
        assert sc.resolve_max_concurrent("p1", 4, source="", base_max=0,
                                         max_reader=lambda _p: 0) is None

    def test_legacy_row_converges_without_source_column(self, claim_db, monkeypatch):
        """老库未补列：沿用只向下收敛语义，且 UPDATE 不撞未知列。"""
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        monkeypatch.setattr(sc, "_max_concurrent_columns", lambda cursor: (False, False))
        _mk_engine(claim_db, 61, max_concurrent=20)
        claim_db.commit()
        cur = claim_db.cursor()
        assert sc.apply_cloud_max_concurrent(cur, 61, "cloud", '{"provider_id": "p1"}') == 1
        assert claim_db.execute(
            "SELECT max_concurrent FROM agent_runtimes WHERE id=61").fetchone()[0] == 1

    def test_apply_writes_source_and_base_then_recovers(self, claim_db, monkeypatch):
        """真 SQL：写 derived/base，provider 扩容后回弹。"""
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        _mk_engine(claim_db, 62, max_concurrent=20)
        claim_db.commit()
        cur = claim_db.cursor()
        assert sc.apply_cloud_max_concurrent(cur, 62, "cloud", '{"provider_id": "p1"}') == 1
        row = claim_db.execute(
            "SELECT max_concurrent, max_concurrent_source, max_concurrent_base "
            "FROM agent_runtimes WHERE id=62").fetchone()
        assert row == (1, sc.SOURCE_DERIVED, 20)

        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 5)
        assert sc.apply_cloud_max_concurrent(cur, 62, "cloud", '{"provider_id": "p1"}') == 5
        assert claim_db.execute(
            "SELECT max_concurrent FROM agent_runtimes WHERE id=62").fetchone()[0] == 5

    def test_apply_skips_manual_engine(self, claim_db, monkeypatch):
        """来源=manual 的引擎行不被派生改写。"""
        monkeypatch.setattr(sc, "provider_max_sandboxes", lambda pid: 1)
        _mk_engine(claim_db, 63, max_concurrent=2)
        claim_db.execute("UPDATE agent_runtimes SET max_concurrent_source='manual' WHERE id=63")
        claim_db.commit()
        cur = claim_db.cursor()
        assert sc.apply_cloud_max_concurrent(cur, 63, "cloud", '{"provider_id": "p1"}') is None
        assert claim_db.execute(
            "SELECT max_concurrent, max_concurrent_source FROM agent_runtimes WHERE id=63"
        ).fetchone() == (2, "manual")


# ---------------------------------------------------------------- provider_id 归一（int 配置）
class TestProviderIdNormalization:
    def test_int_provider_id_becomes_str(self):
        assert sc.provider_id_of(json.dumps({"provider_id": 7})) == "7"

    def test_int_provider_id_enters_capacity_gate(self):
        seen = []

        def _max_reader(pid):
            seen.append(pid)
            return 1

        blocked, detail = sc.claim_capacity_block(
            1, "cloud", json.dumps({"provider_id": 7}),
            max_reader=_max_reader, active_reader=lambda pid: 1)
        assert blocked is True and "provider_id=7" in detail
        assert seen == ["7"]

    def test_missing_provider_id_fail_open(self):
        assert sc.provider_id_of("{}") == ""
        assert sc.claim_capacity_block(1, "cloud", "{}") == (False, "")


# ---------------------------------------------------------------- 方言契约（容量链可用性）
class TestCapacityChainSqlDialect:
    def test_capacity_chain_sql_uses_qmark_placeholders(self):
        """容量链 SQL 一律 ``?``：SQLite 本地路由是裸 sqlite3 游标（无翻译层），
        ``%s`` 直接 OperationalError → 单库拓扑下认领闸/预检/看板整链静默
        fail-open。getsource 守卫锁住该契约（源级，防回归）。"""
        import inspect
        from src.domains.runtime import public as rt_public
        from src.domains.mgmt import public as mgmt_public
        for fn in (rt_public._cloud_sandbox_open_rows,
                   rt_public._task_status_map,
                   rt_public._cloud_engine_ids_of,
                   rt_public._ledger_task_ids,
                   rt_public.cloud_sandbox_inflight_claims,
                   mgmt_public.sandbox_provider_capacity_config,
                   mgmt_public.sandbox_provider_capacity_rows):
            assert '"%s"' not in inspect.getsource(fn), (
                f"{fn.__name__} 使用了 %s 占位符——容量链在 SQLite 单库拓扑会 "
                "OperationalError 并整体 fail-open，请改用 ?（MySQL 侧由 "
                "mysql_compat / _CompatCursor 统一翻译）")

    def test_capacity_count_runs_on_raw_sqlite_cursor(self, public_db):
        """真 SQL 在**裸 sqlite3 游标**上原样可执行（生产单库 SQLite 拓扑同构）——
        无 %s→? 翻译垫片，若方言回退为 %s 本用例与上方守卫同时红。"""
        from src.domains.runtime import public as rt_public
        _mk_engine(public_db, 71)
        _mk_task(public_db, "t_dialect")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=71 "
                          "WHERE id='t_dialect'")
        public_db.commit()
        assert rt_public.cloud_sandboxes_active_count(["p1"]) == 0
        assert rt_public.cloud_sandboxes_capacity_count(["p1"]) == 1


# ------------------------- 2026-12-02 兼容回归：旧 worker 预检不带 task_id（8070 真机热循环）
class TestLegacyWorkerNoTaskIdFallback:
    """旧 worker 包的预检不带 ``?task_id=`` 自身排除参数（8070 真机实测自锁热循环：
    无 task_id 时旧 worker 自己的在途认领被计入容量，max=1 provider 判满 → 预检
    回队 → 再认领，531 条 task_messages 热循环永不建箱）。

    契约（双形态）：
    - 无 ``task_id``（旧 worker）：端点回落「只数台账活性」旧口径——旧 worker 自己的
      在途认领不计入容量，预检不回队（行为不劣于 #4814 之前）；
    - 带 ``task_id``（新 worker）：精确口径「台账活性 + 在途占位」+ 排除自身，
      其余任务在途仍计满（与认领准入容量闸同源，#4814 语义不回退）。
    """

    def _endpoint(self, public_db, monkeypatch, task_id):
        import types as _types

        import src.domains.mgmt.public as mgmt_public
        from src.domains.runtime.routes import runtime as rt

        monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by", lambda *a, **k: True)
        monkeypatch.setattr(mgmt_public, "sandbox_provider_capacity_config",
                            lambda pid: {"max": 1, "enabled": True, "configured": True})
        return rt.runtime_provider_active_sandboxes(
            "p1", task_id=task_id, cred=_types.SimpleNamespace(id=63))

    def test_no_task_id_does_not_count_own_inflight_claim(self, public_db, monkeypatch):
        """旧 worker 自己已认领未建箱（台账 active=0、在途占位=1）→ 不得判满自锁。"""
        _mk_engine(public_db, 61)
        _mk_task(public_db, "t_legacy")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=61 "
                          "WHERE id='t_legacy'")
        public_db.commit()
        out = self._endpoint(public_db, monkeypatch, "")
        assert out["active_count"] == 0, (
            "无 task_id 时必须回落台账活性口径：旧 worker 无法自排除，"
            "把自己在途认领计成容量会把 max=1 provider 判满 → 预检回队热循环")
        assert out["at_capacity"] is False
        assert out["inflight_claims"] == 1, "观测字段照报真实占位（口径分离，数据不丢）"

    def test_with_task_id_excludes_self_but_counts_others(self, public_db, monkeypatch):
        """新 worker 带 task_id：排除自身后余量正确；他任务在途时仍计满。"""
        _mk_engine(public_db, 62)
        _mk_task(public_db, "t_new")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=62 "
                          "WHERE id='t_new'")
        public_db.commit()
        out = self._endpoint(public_db, monkeypatch, "t_new")
        assert out["active_count"] == 0 and out["excluded_task_id"] == "t_new"
        assert out["at_capacity"] is False

        _mk_task(public_db, "t_other")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=62 "
                          "WHERE id='t_other'")
        public_db.commit()
        out = self._endpoint(public_db, monkeypatch, "t_new")
        assert out["active_count"] == 1, "他任务在途仍占位（#4814 精确口径不回退）"
        assert out["at_capacity"] is True

    def test_no_task_id_still_counts_live_ledger_row(self, public_db, monkeypatch):
        """回落口径数的是台账活性三态：真实活跃行照常计满（不被兼容分支放水）。"""
        _mk_engine(public_db, 63)
        _mk_ledger(public_db, "sb_live_p1", task_id="t_boxed_legacy")
        _mk_task(public_db, "t_boxed_legacy")
        public_db.execute("UPDATE agent_tasks SET status='running', runtime_id=63 "
                          "WHERE id='t_boxed_legacy'")
        public_db.commit()
        out = self._endpoint(public_db, monkeypatch, "")
        assert out["active_count"] == 1 and out["at_capacity"] is True


# ------------------------- QA 第 3 轮 F2：数值出处终裁（无硬默认/无全局帽子）
class TestProvenanceFreeConstants:
    """QA F2（B2）终裁用例：无测量出处的数值不得作为硬默认/全局上限。

    - `_REJECT_WINDOW_S`：env 未设 → 0（窗口未配置），读侧带 window_sec=0 且
      recent/by_provider 恒 0；total/last_* 仍如实累计（持久口径看 Prometheus）。
    - `_clamp`（derived_max_concurrent）：上限=provider max_sandboxes 配置，
      provider 配置 >100 时不得被静默截到 100（QA 指出的容量闸分叉场景）。
    """

    def test_reject_window_zero_when_env_unset(self, monkeypatch):
        import importlib

        monkeypatch.delenv("GRAPE_SANDBOX_REJECT_WINDOW_S", raising=False)
        mod = importlib.reload(sc)
        try:
            assert mod._REJECT_WINDOW_S == 0.0, "env 未设时不得有硬默认窗口"
            mod.note_capacity_rejection("p1", runtime_id=1, detail="x")
            out = mod.recent_rejections("p1")
            assert out["window_sec"] == 0 and out["recent"] == 0
            agg = mod.recent_rejections()
            assert agg["window_sec"] == 0 and agg["by_provider"] == {}
            assert agg["total"] >= 1, "累计 total 仍如实上报（非窗口口径）"
        finally:
            importlib.reload(sc)  # 还原 import 时求值

    def test_reject_window_env_floor_60s(self, monkeypatch):
        import importlib

        monkeypatch.setenv("GRAPE_SANDBOX_REJECT_WINDOW_S", "10")
        mod = importlib.reload(sc)
        try:
            assert mod._REJECT_WINDOW_S == 60.0, "误配小于 60s 时按下限收口"
        finally:
            monkeypatch.delenv("GRAPE_SANDBOX_REJECT_WINDOW_S", raising=False)
            importlib.reload(sc)

    def test_derived_cap_follows_provider_max_above_100(self):
        """现值 300（历史脏值）、provider max_sandboxes=200 → 收敛到 200，
        不得被无出处的全局帽子截到 100（QA 指出的容量闸与配置分叉场景）。"""
        assert sc.derived_max_concurrent("p1", 300, max_reader=lambda _p: 200) == 200

    def test_derived_cap_never_amplifies_below_provider_max(self):
        """现值 20 低于 provider 200 → 不放大（min(现值, provider_max) 语义保持）。"""
        assert sc.derived_max_concurrent("p1", 20, max_reader=lambda _p: 200) is None

    def test_derived_cap_still_bounded_by_provider_max(self):
        """provider max_sandboxes=3、现值 20 → 派生收敛到 3（容量语义不变）。"""
        assert sc.derived_max_concurrent("p1", 20, max_reader=lambda _p: 3) == 3
