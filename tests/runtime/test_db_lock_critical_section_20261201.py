"""db_lock 临界区瘦身（2026-12-01 排队事故）回归守卫。

覆盖三件互不相关但同源的事：
1. claim 阶段读「有没有 event_type 列」在列缓存命中时不再进锁；
2. claim 成功后的 busy_slots 快照 = 认领前真实 active + 1，且锁内只出现一次
   agent_runtimes 全文单行读、只出现一次真实 active COUNT；
3. report_messages(task=...) 复用调用方已读到的任务行，不再二次读。

前两件是「进锁次数 / 往返次数」的形状约束，用源码契约（AST/字符串）守；
第三件是调用协议，用替身守。
"""
import inspect

from src.domains.runtime.engine import service


def test_table_columns_if_cached_returns_none_on_cold_cache(monkeypatch):
    """缓存未命中的信号必须是 None——调用方据此才知道需要进锁查一次。"""
    monkeypatch.setattr(service, "_TABLE_COLS_CACHE_DB_ID", None, raising=False)
    with service.db_lock if hasattr(service, "db_lock") else _nullctx():
        assert service._table_columns_if_cached("agent_tasks") is None


def test_table_columns_if_cached_returns_set_when_db_identity_matches(monkeypatch):
    """缓存键（db 身份, 是否独立 DSN）一致时直接返回列集，不触发查询。"""
    from src.kernel import db_registry as dbr

    monkeypatch.setattr(service, "_TABLE_COLS_CACHE_DB_ID",
                        (id(service.db), dbr.uses_own_dsn("runtime")), raising=False)
    monkeypatch.setitem(service._TABLE_COLS_CACHE, "agent_tasks", {"id", "event_type"})
    got = service._table_columns_if_cached("agent_tasks")
    assert got is not None and "event_type" in got


def test_report_messages_reuses_task_without_second_fetch(monkeypatch):
    """传了 task= 就不得再 get_task：这是「一次上报只进一次锁」的关键一跳。"""
    calls = []
    monkeypatch.setattr(service, "get_task", lambda tid: calls.append(tid) or {"id": tid})

    out = service.report_messages("t_demo", [], seq_start=1,
                                  task={"id": "t_demo", "event_seq": 0, "repo_key": "",
                                        "issue_id": "", "agent_type": ""})
    assert out is None                # 没有可落库消息 → None（与旧行为一致）
    assert calls == []                # 关键点：没再读一次任务行


def test_enqueue_async_report_forwards_task_to_sync_fallback(monkeypatch):
    """队列未启动时走同步兜底，必须把 task 透传给 report_messages。"""
    seen = {}
    monkeypatch.setattr(service, "_ASYNC_REPORT_QUEUE", None, raising=False)

    def _fake_report(task_id, payload, seq_start=None, task=None):
        seen.update(task_id=task_id, seq_start=seq_start, task=task)
        return {"count": 0}

    monkeypatch.setattr(service, "report_messages", _fake_report)
    task = {"id": "t_demo", "status": "running"}
    service.enqueue_async_report("messages", "t_demo", [], seq_start=7, task=task)
    assert seen["task"] is task and seen["seq_start"] == 7


def test_claim_path_has_single_agent_runtimes_row_read_and_single_active_count():
    """claim_by_tag 锁内形状：agent_runtimes 单行读只剩一条、真实 active 只算一次、
    busy_slots 快照由「认领前计数 + 1」直接写（不再调 refresh_busy_snapshot 重算）。

    这条守的是 2026-12-01 事故的根因形状：锁内往返次数随实现漂移而反弹。
    """
    src = inspect.getsource(service.claim_by_tag)
    body = src.split('with lock_owner("claim_by_tag"), db_lock:', 1)[-1]

    assert body.count("SELECT probe_status, credential_id, installed, healthy, ") == 1, \
        "锁内对 agent_runtimes 的 4 项闸门字段应合并成 1 条宽查询"
    assert body.count("SELECT worker_version FROM agent_runtimes") == 0, \
        "worker_version 不得再单独发一条单行读"
    assert body.count("SELECT COALESCE(backend_status") == 0, \
        "backend_status 不得再单独发一条单行读（已并入宽查询）"
    assert body.count("_real_active_count(c, runtime_id)") == 1, \
        "真实 active 在锁内只应计算一次（满载闸用同一个值）"
    assert "refresh_busy_snapshot(runtime_id, cursor=c)" not in body, \
        "claim 成功路径不得再调 refresh_busy_snapshot（会重复一次 COUNT）"
    assert "SET busy_slots=?" in body, "busy_slots 快照应直接写 _active_before + 1"


def _nullctx():
    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return _C()