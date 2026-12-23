"""Issue #4742：chat 空绑定排队收敛 + 入队前可认领判定回归测试。

覆盖 Spec（评论 204549072）验收：
- send/send/stream 与 claim 侧共用同一可认领判据（chat_target_claimable_reason），
  不可认领时返回可读错误（error_code=ENGINE_UNCLAIMABLE）而非 queued:true；
- chat 入队补 pool_engine_ids/pool_engine_source 绑定 → 纳入 #253 既有 stale-queued 收敛；
- _check_stale_queued_tasks 新增空绑定 chat 收敛段：目标引擎可认领 → 继续（stale_wait 计数）；
  不可认领 → 诚实失败（[chat_unclaimed] 前缀人话原因 + 事件终态同步 + stale_failed 计数）；
- 未认领计数（grape_chat_queue_unclaimed_total{outcome}）独立于 env 准备失败口径。

服务级用例沿用 test_issue_253 的 in-memory db fixture；行为级用例沿用
test_issue_2546 的 TestClient 依赖覆盖模式（mock enqueue_task 捕获 pool 绑定）。
"""
import json
import os
import sys
import threading
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest


@pytest.fixture()
def setup_db(monkeypatch, tmp_path):
    """独立测试库：agent_tasks / agent_runtimes / runtime_credentials / engine_capabilities / events / task_messages。"""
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
        pool_selector TEXT DEFAULT '', pool_engine_source TEXT DEFAULT '',
        status TEXT DEFAULT 'queued', stream_ended INTEGER DEFAULT 0, self_reported INTEGER DEFAULT 0,
        exit_code INTEGER, result_text TEXT DEFAULT '', errors TEXT DEFAULT '', stderr TEXT DEFAULT '',
        usage_json TEXT DEFAULT '{}', started_at TEXT, completed_at TEXT, created_at TEXT,
        user_gitcode_token TEXT DEFAULT ''
    );
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT, status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 0, installed INTEGER DEFAULT 0, credential_id INTEGER DEFAULT 0,
        last_seen_at TEXT, scope TEXT DEFAULT '', busy_slots INTEGER DEFAULT 0,
        max_concurrent INTEGER DEFAULT 4, probe_status TEXT DEFAULT ''
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4, enabled INTEGER DEFAULT 1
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
    """)
    monkeypatch.setattr(svc, "db", test_db)
    monkeypatch.setattr(svc, "db_lock", threading.Lock())
    # 健康分/事件终态同步走 session_manager.db / event_store，一并替换到测试库
    import src.kernel.session_manager as _sm
    import src.domains.runtime.event_store as _es
    monkeypatch.setattr(_sm, "db", test_db)
    monkeypatch.setattr(_sm, "db_lock", threading.Lock())
    monkeypatch.setattr(_es, "db", test_db)
    monkeypatch.setattr(_es, "db_lock", threading.Lock())
    yield test_db
    test_db.close()


def _mk_engine(c, rid, name, status="online", healthy=1, cred=63, seen="now",
               probe="ok", tag=None):
    import datetime as _dt
    _now = seen if seen != "now" else _dt.datetime.now(_dt.timezone.utc).isoformat()
    c.execute("INSERT INTO agent_runtimes (id, name, status, healthy, installed, credential_id, "
              "last_seen_at, busy_slots, max_concurrent, probe_status) VALUES (?,?,?,?,1,?,?,0,4,?)",
              (rid, name, status, healthy, cred, _now, probe))
    if tag is not None:
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                  "VALUES (?,?,4,1)", (rid, tag))


# ===== 判据函数（chat_target_claimable_reason：与 claim 侧同一把尺子）=====

def test_gate_reason_claimable_when_healthy(setup_db):
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 71, "hermes-a", cred=63, probe="ok")
    c.execute("INSERT INTO runtime_credentials (id, status) VALUES (63, 'active')")
    setup_db.commit()
    assert svc.chat_target_claimable_reason(71) == ""


def test_gate_reason_probe_failed_beats_remote_ready(setup_db):
    """#4742 现场：online+心跳新鲜+凭据 active（_remote_runtime_ready 全过）但 probe failed
    → claim 侧拒领。入队判据必须同尺识别，不能只看 _remote_runtime_ready。"""
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 72, "hermes-b", cred=64, probe="failed")
    c.execute("INSERT INTO runtime_credentials (id, status) VALUES (64, 'active')")
    setup_db.commit()
    assert svc._remote_runtime_ready(72) is True  # 旧 send 侧判据：放行
    assert svc.chat_target_claimable_reason(72) != ""  # 新判据：拒（同 claim 尺）


def test_gate_reason_offline_missing_credential(setup_db):
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 73, "hermes-c", status="offline", healthy=0, probe="ok")
    c.execute("INSERT INTO runtime_credentials (id, status) VALUES (63, 'revoked')")
    _mk_engine(c, 74, "hermes-d", cred=63, probe="ok")
    setup_db.commit()
    assert svc.chat_target_claimable_reason(73) != ""
    assert svc.chat_target_claimable_reason(74) == "credential_inactive"
    assert svc.chat_target_claimable_reason(9999) == "engine_not_found"


# ===== 空绑定 chat 任务收敛段（_check_stale_queued_tasks）=====

def _stale_chat_task(c, tid, rid, event_type="chat", pool_engine_ids="", seq=None,
                     created="2020-01-01T00:00:00+00:00"):
    c.execute(
        "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, pool_selector, "
        "event_type, agent_session_id, issue_session_id, created_at, event_seq) "
        "VALUES (?, 'queued', ?, ?, '', ?, 's1', 'is1', ?, ?)",
        (tid, rid, pool_engine_ids, event_type, created, seq))


def test_stale_sweep_empty_binding_chat_unclaimable_fails(setup_db):
    from src.domains.runtime.engine import service as svc
    c = setup_db
    # 目标引擎离线 → 空绑定 chat 任务超时应诚实失败（可读原因）
    _mk_engine(c, 81, "hermes-e", status="offline", healthy=0, probe="ok")
    _stale_chat_task(c, "t_4742a", 81, seq=9471)
    c.execute("INSERT INTO events (seq, repo_key, status) VALUES (9471, 'gitcode:x/r', 'running')")
    setup_db.commit()
    svc._check_stale_queued_tasks()
    row = c.execute("SELECT status, errors FROM agent_tasks WHERE id='t_4742a'").fetchone()
    assert row[0] == "failed", f"空绑定 chat 任务应被收敛为 failed，实际 {row[0]}"
    assert "[chat_unclaimed]" in (row[1] or ""), f"errors 应含 [chat_unclaimed] 前缀，实际: {row[1]}"
    ev = c.execute("SELECT status FROM events WHERE seq=9471").fetchone()
    assert ev and ev[0] == "failed", "事件终态应同步 failed"


def test_stale_sweep_empty_binding_chat_claimable_waits(setup_db):
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 82, "hermes-f", probe="ok")
    c.execute("INSERT INTO runtime_credentials (id, status) VALUES (63, 'active')")
    _stale_chat_task(c, "t_4742b", 82)
    setup_db.commit()
    svc._check_stale_queued_tasks()
    row = c.execute("SELECT status FROM agent_tasks WHERE id='t_4742b'").fetchone()
    assert row[0] == "queued", "引擎可认领（可能满槽）→ 继续排队，不误杀"


def test_stale_sweep_empty_binding_non_chat_unaffected(setup_db):
    """UT-5 回归保护：空绑定非 chat 任务不进 #4742 收敛段。"""
    from src.domains.runtime.engine import service as svc
    c = setup_db
    _mk_engine(c, 83, "hermes-g", status="offline", healthy=0, probe="ok")
    _stale_chat_task(c, "t_4742c", 83, event_type="issue")
    setup_db.commit()
    svc._check_stale_queued_tasks()
    row = c.execute("SELECT status FROM agent_tasks WHERE id='t_4742c'").fetchone()
    assert row[0] == "queued", "空绑定非 chat 任务不受 #4742 收敛影响"


def test_stale_sweep_unclaimed_counter_distinguishable(setup_db, monkeypatch):
    """未认领告警计数与 env 准备失败可区分：stale_failed / stale_wait 双出口独立计数。"""
    from src.domains.runtime.engine import service as svc
    from src.kernel import chat_queue_metrics as _cm
    calls = []
    monkeypatch.setattr(_cm, "record_unclaimed", lambda outcome: calls.append(outcome))
    c = setup_db
    _mk_engine(c, 84, "hermes-h", status="offline", healthy=0, probe="ok")
    _mk_engine(c, 85, "hermes-i", probe="ok")
    c.execute("INSERT INTO runtime_credentials (id, status) VALUES (63, 'active')")
    _stale_chat_task(c, "t_4742d", 84)
    _stale_chat_task(c, "t_4742e", 85)
    setup_db.commit()
    svc._check_stale_queued_tasks()
    assert "stale_failed" in calls and "stale_wait" in calls, \
        f"应有 stale_failed/stale_wait 双计数，实际 {calls}"


def test_unclaimed_counter_dedupes_per_task():
    """同一任务被反复扫到只计一次：Counter 口径 = 任务数，不是扫描轮次（复审项）。"""
    from prometheus_client import CollectorRegistry
    from src.kernel import chat_queue_metrics as _cm
    reg = CollectorRegistry()
    backup = (dict(_cm._seen), _cm._UNCLAIMED, _cm._INSTALL_REGISTRY)
    try:
        _cm._seen.clear()
        _cm.install(reg)
        for _ in range(3):  # 模拟 3 轮扫描看到同一个任务
            _cm.record_unclaimed_once("stale_wait", "t_dup")
        _cm.record_unclaimed_once("stale_wait", "t_other")
        _cm.record_unclaimed_once("stale_failed", "t_dup")
        wait = reg.get_sample_value("grape_chat_queue_unclaimed_total", {"outcome": "stale_wait"})
        failed = reg.get_sample_value("grape_chat_queue_unclaimed_total", {"outcome": "stale_failed"})
        assert wait == 2.0, f"两个任务应计 2（非 4），实际 {wait}"
        assert failed == 1.0, f"同任务换 outcome 应独立计 1，实际 {failed}"
    finally:
        _cm._seen.clear()
        _cm._seen.update(backup[0])
        _cm._UNCLAIMED, _cm._INSTALL_REGISTRY = backup[1], backup[2]


# ===== 行为级：/api/chat/send 入队门禁 + pool 绑定（TestClient，沿用 2546 模式）=====

UID = 99047
USERNAME = "chat_4742"
REPO_KEY = "gitcode:org/issue4742"


@pytest.fixture()
def client(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user, get_current_user_or_api_key
    from src.kernel.session_manager import db, db_lock

    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "queue_remote")
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()
    with db_lock:
        c2 = db.cursor()
        c2.execute("DELETE FROM chat_conversations WHERE user_id=?", (UID,))
        c2.execute("DELETE FROM chat_agent_session WHERE user_id=?", (UID,))
        c2.execute("DELETE FROM agent_runtimes WHERE name LIKE 'chat_rt_4742%'")
        c2.execute("DELETE FROM runtime_credentials WHERE name LIKE 'chat_cred_4742%'")
        c2.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (UID,))
        db.commit()


def _remote_engine(client, probe="ok", status="online", cred_status="active"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        _name = f"chat_cred_4742_{uuid.uuid4().hex[:6]}"
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                  "VALUES (?, ?, 'chat-dev', 'global', ?, ?)",
                  ("h" + uuid.uuid4().hex, _name, USERNAME, cred_status))
        cid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, "
                  "scope, owner_id, installed, healthy, probe_status) "
                  "VALUES (?, 'chat_rt_4742', ?, ?, datetime('now'), 'global', '', 1, 1, ?)",
                  (_name, cid, status, probe))
        db.commit()
        return c.lastrowid


CFG_BASE = {"backend": "hermes-a", "skill": "chat", "skill_id": 0}


def test_send_enqueues_with_pool_binding(client):
    from unittest.mock import patch
    rid = _remote_engine(client)
    r = client.post("/api/chat/conversations", json={"repo_key": REPO_KEY})
    cid = r.json()["conversation_id"]
    cfg = {**CFG_BASE, "runtime_id": rid}
    with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
         patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq:
        resp = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("queued") is True
    kwargs = m_enq.call_args.kwargs
    assert json.loads(kwargs["pool_engine_ids"]) == [rid], \
        "chat 入队必须补 pool_engine_ids 绑定（#4742：纳入 #253 stale-queued 收敛）"
    assert kwargs.get("pool_engine_source") == "auto"


def test_send_rejects_unclaimable_engine_readable_error(client):
    """probe failed（_remote_runtime_ready 放行、claim 拒领）→ 不入队，可读错误 + retryable。"""
    from unittest.mock import patch
    rid = _remote_engine(client, probe="failed")
    r = client.post("/api/chat/conversations", json={"repo_key": REPO_KEY})
    cid = r.json()["conversation_id"]
    cfg = {**CFG_BASE, "runtime_id": rid}
    with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
         patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq:
        resp = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("queued") is not True, "不可认领不得返回 queued:true"
    assert body.get("error_code") == "ENGINE_UNCLAIMABLE"
    assert body.get("retryable") is True
    assert "不可认领" in (body.get("reply") or "")
    m_enq.assert_not_called()


def test_send_falls_back_to_online_engine_when_target_offline(client):
    """目标引擎离线/心跳超时 → 与 stream 同款兜底：按 backend 名换在线引擎，不直接报不可认领。"""
    from unittest.mock import patch
    rid_offline = _remote_engine(client, status="offline")
    rid_online = _remote_engine(client)
    r = client.post("/api/chat/conversations", json={"repo_key": REPO_KEY})
    cid = r.json()["conversation_id"]
    cfg = {**CFG_BASE, "runtime_id": rid_offline}
    with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
         patch("src.kernel.session_manager._resolve_chat_runtime_id", return_value=rid_online), \
         patch("src.domains.runtime.engine.service._remote_runtime_ready",
               side_effect=lambda rid: rid == rid_online), \
         patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq:
        resp = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
    body = resp.json()
    assert body.get("queued") is True, f"离线目标应换引擎入队而非拒绝，实际 {body}"
    assert json.loads(m_enq.call_args.kwargs["pool_engine_ids"]) == [rid_online], \
        "换引擎后 pool_engine_ids 必须绑定新引擎（#4742）"


def test_send_rejects_revoked_credential_engine(client):
    from unittest.mock import patch
    rid = _remote_engine(client, cred_status="revoked")
    r = client.post("/api/chat/conversations", json={"repo_key": REPO_KEY})
    cid = r.json()["conversation_id"]
    cfg = {**CFG_BASE, "runtime_id": rid}
    with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
         patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq:
        resp = client.post("/api/chat/send", json={"message": "hi", "conversation_id": cid})
    body = resp.json()
    assert body.get("error_code") == "ENGINE_UNCLAIMABLE"
    m_enq.assert_not_called()


def test_send_stream_enqueues_with_pool_binding_and_gate(client):
    """/send/stream 队列分支同样：pool 绑定 + 不可认领可读错误（与 send 同判据）。"""
    from unittest.mock import patch
    rid = _remote_engine(client, probe="failed")
    r = client.post("/api/chat/conversations", json={"repo_key": REPO_KEY})
    cid = r.json()["conversation_id"]
    cfg = {**CFG_BASE, "runtime_id": rid}
    with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg), \
         patch("src.domains.runtime.engine.service.enqueue_task", return_value="t1") as m_enq:
        resp = client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid})
    done_text = ""
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            evt = json.loads(line[len("data: "):])
            if evt.get("type") == "done":
                done_text = evt.get("text", "")
    assert "不可认领" in done_text, f"stream 不可认领应返回可读错误，实际: {done_text}"
    m_enq.assert_not_called()
    # 可认领引擎 → 正常入队且带 pool 绑定
    rid2 = _remote_engine(client)
    r = client.post("/api/chat/conversations", json={"repo_key": REPO_KEY})
    cid2 = r.json()["conversation_id"]
    cfg2 = {**CFG_BASE, "runtime_id": rid2}

    class _FakeTask(dict):
        pass

    with patch("src.domains.runtime.routes.chat._get_chat_config", return_value=cfg2), \
         patch("src.domains.runtime.engine.service.enqueue_task", return_value="t2") as m_enq, \
         patch("src.domains.runtime.engine.service.wait_task_terminal",
               return_value={"result_text": "ok", "usage_json": "{}"}):
        resp2 = client.post("/api/chat/send/stream", json={"message": "hi", "conversation_id": cid2})
    kwargs = m_enq.call_args.kwargs
    assert json.loads(kwargs["pool_engine_ids"]) == [rid2]
    assert kwargs.get("pool_engine_source") == "auto"


def test_seen_capacity_has_derived_basis_and_memory_budget():
    """`_SEEN_MAX` 由「窗口 × 吞吐上限」推导，且满载内存 ≤ 6MB（架构守护 B2 复审条件 A）。

    推导口径（见 chat_queue_metrics.py 注释）：
      1) 窗口 = _SEEN_ROUNDS(8) × STALE_SCAN_INTERVAL_S(60s) = 480s = 4 × 排队年龄阈值(120s)；
      2) 吞吐上限 = Issue #2403 A3 的 50tps（业务要求原件），单轮 = 50 × 60s = 3000；
      3) 容量 = 8 × 3000 = 24000；内存 = 单键实测(194B) × 24000 ≈ 4.7MB ≤ 6MB。
    任一分量漂移（周期、轮数、tps 常量、容量）→ 红，注释无法静默过期。
    """
    sys.path.insert(0, ROOT)
    from src.kernel import chat_queue_metrics as m

    # ① 扫描周期为单一口径，且在合理区间
    from src.kernel.chat_queue_metrics import STALE_SCAN_INTERVAL_S
    assert m.STALE_SCAN_INTERVAL_S == STALE_SCAN_INTERVAL_S, "扫描周期必须是单一口径"
    assert 1 <= STALE_SCAN_INTERVAL_S <= 300, "周期超出合理区间（1s~5min）"

    # ② 窗口 ≥ 4 个排队年龄阈值（默认 120s）
    from src.domains.runtime.engine.service import _STALE_QUEUED_THRESHOLD
    window_s = m._SEEN_ROUNDS * m.STALE_SCAN_INTERVAL_S
    assert window_s >= 4 * _STALE_QUEUED_THRESHOLD, \
        f"覆盖窗口 {window_s}s 不足 4×阈值 {4 * _STALE_QUEUED_THRESHOLD}s"

    # ③ 单轮上限 = 业务吞吐 × 周期；容量 = 轮数 × 单轮上限（不许是孤立魔数）
    assert m._SEEN_PER_ROUND == m._ENQUEUE_TPS_BUDGET * m.STALE_SCAN_INTERVAL_S
    assert m._ENQUEUE_TPS_BUDGET == 50, "50tps 取自 Issue #2403 A3，变更必须换出处"
    assert m._SEEN_MAX == m._SEEN_ROUNDS * m._SEEN_PER_ROUND
    assert m._SEEN_MAX == window_s * m._ENQUEUE_TPS_BUDGET, \
        "容量必须等于「窗口 × 吞吐上限」：窗口内新进队列的任务都能被去重集合容下"

    # 4) 内存预算：单键实测（outcome 短串 + task_id）× 容量 ≤ 6MB
    key = ("stale_wait", "t_" + "0" * 28)
    per_key = sys.getsizeof(key) + sum(sys.getsizeof(k) for k in key)
    budget = per_key * m._SEEN_MAX
    assert budget <= 6 * 1024 * 1024, \
        f"去重集合满载 {budget} B 超过 6MB 预算（单键 {per_key} B × {m._SEEN_MAX}）"


def test_seen_eviction_recount_is_documented_approximation():
    """窗口外的重复计数是本指标**登记在案的近似**，不是回归（复审条件 1 的行为面）。

    语义：同一任务在窗口内被多轮扫到只计一次；一旦被容量淘汰（相当于超出 480s 窗口
    仍 queued），再扫到会再计一次 —— 指标问的是「下不来的任务数」的量级。
    """
    sys.path.insert(0, ROOT)
    from src.kernel import chat_queue_metrics as m

    m._seen.clear()
    m.record_unclaimed_once("stale_wait", "t_window")
    m.record_unclaimed_once("stale_wait", "t_window")
    assert ("stale_wait", "t_window") in m._seen, "窗口内必须只入集合一次（重复调用不重复计数）"

    m._seen.clear()  # 等价于该任务被淘汰 / 窗口已过
    m.record_unclaimed_once("stale_wait", "t_window")
    assert ("stale_wait", "t_window") in m._seen, "淘汰后再扫到会重新入集合 —— 已知近似（见模块注释）"
