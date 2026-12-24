"""服务端 RuntimeService：任务队列（确定路由 + 串行槽）与远端 worker 执行。

见 agent-runtime-event-tech-impl.md §1.3 / concurrency-design.md §2.2-2.4 / engine-selection-design.md v2。
执行路径：业务层 enqueue_task → agent_tasks(status=queued) → 远端 RuntimeAgent claim（原子抢单+D9）
→ stream_runtime → report/complete/fail。本机引擎走 direct（`_execute_agent`），不走队列。
"""
from src.kernel.user_ids import has_user_id, norm_uid
from src.kernel.db_errors import DB_ERRORS
import contextlib, hashlib, json, os, re, threading, time, uuid
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from src.kernel.session_manager import db, db_lock
from src.kernel.config import log, env_int as _env_int
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.log_dedupe import alert_once, alert_state
from src.kernel.lock import (
    acquire_lock_with_retry,
    release_lock,
    repo_dispatch_lease_key,
)
from src.kernel.time_utils import normalize_event_time
from src.kernel.token_service import is_auth_401_error
from src.kernel.issue_ident import native_issue_number, is_native_issue_ident
from src.domains.runtime.event_store import bounded_lock_wait
from src.domains.runtime.slotted_state import build_annotations, init_slotted


class _OwnedCursor:
    """自带连接的游标：close 时把连接一并关掉。"""

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _DomainDbProxy:
    """把 `db.cursor()` / `db.commit()` / `db.rollback()` 代理到 runtime 域连接。

    agent_tasks / agent_runtimes / devops_agent_session 都在 runtime 域，但本模块也被 mgmt
    进程调用（建单触发流水线、入队任务）。三库模式下 mgmt 主库是本域库，直连会撞「表不存在」，
    任务入不了队、需求看起来「创建了但没跑」。单库/测试拓扑回落进程库并保留显式提交语义。
    """

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("runtime"):
            _conn = db_registry.new_connection("runtime")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("runtime"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
        if db_registry.uses_own_dsn("runtime"):
            try:
                db_registry.domain_db("runtime").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_rt_db = _DomainDbProxy()
_DEFAULT_RT_DB = _rt_db


@contextlib.contextmanager
def _messages_write_db():
    """messages 落库连接（Issue #4366）：不持进程级全局 db_lock。

    - 测试/调用方替换 `_rt_db`：沿用替换对象（Issue #2524 回归契约：commit/rollback 可断言）；
    - 生产单库 SQLite：每次一次性独立连接（不跨线程共用主连接，避免事务交织）；
    - 三库/MySQL：`_rt_db` 走域连接/连接池，每条 cursor 独立连接（等价 autocommit 短事务）。
    """
    if _rt_db is not _DEFAULT_RT_DB:
        yield _rt_db
        return
    conn = None
    try:
        from src.kernel import db_registry
        if not db_registry.uses_own_dsn("runtime"):
            from src.kernel import session_manager
            conn = session_manager.new_sqlite_connection()
    except Exception as _e:  # noqa: BLE001 - 连接探测失败回落 _rt_db（旧语义零回归）
        log.debug(f"messages write conn probe failed: {_e}")
        conn = None
    if conn is None:
        yield _rt_db
        return
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception as _e:  # noqa: BLE001
            log.debug(f"messages write conn close failed: {_e}")


def _cursor_for(domain: str, write: bool = False):
    """Issue #3865：按域取游标（读路径统一原语，延迟导入便于测试替换 db_registry）。

    为什么不用 `_rt_db` 读：`_DomainDbProxy.cursor()` 在单库/本域回落分支不持
    `db_lock`，而 `collect_knowledge_files` 会被线程池（`warm_knowledge_cache`）并发调用；
    `cursor_for` 的两条路由都安全——local 分支持进程锁，domain 分支独立连接由上下文
    管理器在退出时关闭（不泄漏）。
    """
    from src.kernel import db_registry as _dbreg

    return _dbreg.cursor_for(domain, write=write)


def _domain_route_label(domain: str) -> str:
    """Issue #3865：降级日志用的路由标签（标签本身失败绝不能影响主流程）。"""
    from src.kernel import db_registry as _dbreg

    try:
        return _dbreg.route_of(domain)
    except Exception as _e:  # noqa: BLE001 - 仅日志字段，吞掉并显式给出原因
        return f"unavailable:{type(_e).__name__}"


from src.kernel.db_registry import host_label as _host_label


from src.domains.mgmt import public as _mgmt_token


def _get_task_token(task: dict) -> str:
    return _mgmt_token.task_token(task)

from src.domains.runtime.engine import cascade as _cascade
from src.kernel import cascade_converge_metrics as _cascade_metrics

try:
    from src.domains.mgmt.pipeline_config import ENGINE_PRIORITY_DEFAULT
except Exception as _prio_const_err:  # pragma: no cover - 防御性兜底，须留痕
    log.warning(f"engine service: import ENGINE_PRIORITY_DEFAULT failed: {_prio_const_err}, "
                f"fallback to literal 9")
    ENGINE_PRIORITY_DEFAULT = 9

_R16_ERROR_MESSAGES = {
    "TOKEN_EXPIRED": "user token expired or revoked",
    "GLOBAL_TOKEN_EXPIRED": "global bot token expired or revoked",
    "REPO_TOKEN_EXPIRED": "repo bot token expired or revoked",
    "SESSION_TOKEN_EXPIRED": "devops agent session token expired or revoked",
    "NO_TOKEN_AVAILABLE": "no token available for this repo",
}

SESSION_TOKEN_ISSUE_FAILED = "SESSION_TOKEN_ISSUE_FAILED"
SESSION_TOKEN_CONTEXT_MISSING = "SESSION_TOKEN_CONTEXT_MISSING"
SESSION_TOKEN_REISSUE_FAILED = "SESSION_TOKEN_REISSUE_FAILED"
_TOKEN_DIAG_MESSAGES = {
    SESSION_TOKEN_REISSUE_FAILED: (
        "session token reissue failed after requeue; a revoked snapshot token is "
        "removed when possible and the next execution reissues one via sync or runs "
        "without GRAPE_SESSION_TOKEN"),
    SESSION_TOKEN_ISSUE_FAILED: (
        "session token issue failed; task continues without GRAPE_SESSION_TOKEN "
        "(CLI falls back to GRAPE_AUTH_FILE/config)"),
    SESSION_TOKEN_CONTEXT_MISSING: (
        "session token not issued: missing dispatch context; task continues without "
        "GRAPE_SESSION_TOKEN (CLI falls back to GRAPE_AUTH_FILE/config)"),
}


def _token_diag_entry(error_code, reason):
    """构造任务诊断条目：带 message（events_view 不再显示裸 code）与 diagnostic 标记
    （friendly_failure_hint 不把它当真实失败原因）。"""
    _reason = str(reason)[:500]
    return {
        "error_code": error_code,
        "reason": _reason,
        "message": _TOKEN_DIAG_MESSAGES.get(error_code, _reason),
        "diagnostic": True,
        "ts": datetime.now(timezone.utc).isoformat(),
    }


def _persist_task_diagnostic(task_id, entry):
    """把诊断追加进 agent_tasks.errors（同 error_code 幂等覆盖，最多保留 5 条）。"""
    if not task_id:
        return
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                return
            _existing = []
            if row[0]:
                try:
                    _parsed = json.loads(row[0])
                    _existing = _parsed if isinstance(_parsed, list) else [row[0]]
                except Exception:
                    _existing = [row[0]]
            _existing = [e for e in _existing
                         if not (isinstance(e, dict)
                                 and e.get("error_code") == entry["error_code"])]
            _existing = (_existing + [entry])[-5:]
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(_existing, ensure_ascii=False), task_id))
            _rt_db.commit()
    except Exception as e:
        log.warning(f"record session token diagnostic failed for {task_id}: {e}")


def issue_and_inject_session_token(env, *, session_key, repo_key, agent_type,
                                   user_id=0, task_id="", scope="dispatch",
                                   context_log_level="warning"):
    """签发 tk_ 会话 token 注入 env（enqueue/direct/chat 三条派发链统一口径）。

    #2790：签发失败记 SESSION_TOKEN_ISSUE_FAILED + log.error；派发上下文缺失
    （repo_key/agent_type 为空，根本没尝试签发）记 SESSION_TOKEN_CONTEXT_MISSING +
    log.warning——正常任务（旧事件透传空值）不冒充错误。不抛异常，任务继续。
    `context_log_level` 只作用于「上下文缺失」这一档：默认 warning（enqueue/chat 的
    空上下文是常态），direct 派发链传 "error"（direct 一定有 task_id，空上下文属异常）。
    返回 None（成功）或诊断条目（失败/未签发）。
    """
    if not (repo_key and agent_type):
        _reason = (f"session token not issued: missing dispatch context "
                   f"(repo_key={'set' if repo_key else 'empty'}, "
                   f"agent_type={'set' if agent_type else 'empty'})")
        _entry = _token_diag_entry(SESSION_TOKEN_CONTEXT_MISSING, _reason)
        _persist_task_diagnostic(task_id, _entry)
        _log = log.error if context_log_level == "error" else log.warning
        _log(f"{scope}: {_reason} (task={task_id or '-'}); "
             "continuing without GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry
    try:
        from src.kernel.auth_sdk.auth_token import issue_session_token
        env["GRAPE_SESSION_TOKEN"] = issue_session_token(
            session_key=session_key, repo_key=repo_key,
            agent_type=agent_type, user_id=user_id or 0)
        env["GRAPE_CLI_MODE"] = "WORKER"
        return None
    except Exception as e:
        _reason = f"session token issue failed: {type(e).__name__}: {e}"
        _entry = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, _reason)
        _persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason} (task={task_id or '-'} repo={repo_key} agent={agent_type}); "
                  "continuing without GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry


def issue_and_inject_session_token_safe(env, *, log_scope, **kwargs):
    """派发链兜底封装：诊断钩子自身异常不得阻断派发（#2790）。

    三条派发链（event_pipeline / direct_executor / chat_session_env）原先各自复制
    `try: issue_and_inject_session_token(...) except Exception: log.error(...)`；
    统一收在这里，调用方只关心「注入 + 留痕」，钩子炸了按 error 记一行并继续。
    返回 None（成功/钩子异常）或诊断条目（签发失败/上下文缺失）。
    """
    try:
        return issue_and_inject_session_token(env, **kwargs)
    except Exception as e:
        log.error(f"{log_scope}: session token diagnostic hook failed: {e}")
        return None

EXEC_MODE_AUTO = "auto"
EXEC_MODE_DIRECT = "direct"
EXEC_MODE_REMOTE = "queue_remote"

_DEFAULT_MODE = EXEC_MODE_AUTO


def _session_serial_conds_split(task_alias: str, holder_alias: str) -> tuple:
    """同会话判定条件的两个互斥分支（Issue #3635 单一来源）。

    task 的 issue_session_id 非空时只比 issue_session_id，为空时只比 agent_session_id，
    两支互斥 → 拆成两条独立条件与原来的 OR 合并完全等价，但每条都能单独命中索引。
    """
    return (
        f"({task_alias}.issue_session_id != '' AND {holder_alias}.issue_session_id = {task_alias}.issue_session_id)",
        f"({task_alias}.issue_session_id = '' AND {holder_alias}.agent_session_id = {task_alias}.agent_session_id)",
    )


def _session_serial_conds(task_alias: str, holder_alias: str) -> str:
    """同会话判定条件（issue_session_id 优先，空则回退 agent_session_id）。

    调用方负责把 ``task_alias`` 指向被判定任务、``holder_alias`` 指向占槽兄弟。
    """
    _by_issue, _by_agent = _session_serial_conds_split(task_alias, holder_alias)
    return f"{_by_issue} OR {_by_agent}"


def _session_serial_guard_sql(task_alias: str = "agent_tasks", holder_alias: str = "a2") -> str:
    """claim 侧 SQL 片段：同会话已有 dispatched/running 兄弟 → NOT EXISTS 不成立。

    2026-11-30：原来是一个 OR 合并条件的单条 NOT EXISTS，优化器只能走 status 索引，
    每条候选要扫 ~11 万行（实测 3.3~4.4s，认领持锁被拉到 20s+，把全进程 db_lock 排满）。
    拆成两条各自命中 idx_agent_tasks_issue_session / idx_agent_tasks_session 后 0.30s，
    语义与 _session_serial_conds 完全一致（两支互斥）。
    """
    _by_issue, _by_agent = _session_serial_conds_split(task_alias, holder_alias)
    return (
        f"NOT EXISTS (SELECT 1 FROM agent_tasks {holder_alias} "
        f"WHERE {holder_alias}.status IN ('dispatched','running') AND {_by_issue}) "
        f"AND NOT EXISTS (SELECT 1 FROM agent_tasks {holder_alias} "
        f"WHERE {holder_alias}.status IN ('dispatched','running') AND {_by_agent})"
    )


def _session_serial_holder(c, task_id: str) -> str:
    """Issue #3635：返回占用 ``task_id`` 同会话串行槽的 running/dispatched 兄弟 id。

    与 claim SQL 共用 ``_session_serial_conds``，保证「判死前核查」与「能否认领」
    是同一把尺子。无兄弟/任务不存在/无会话标识 → 返回空串；查询异常 → 返回 None
    （调用方本轮跳过判死：瞬时 DB 错误不能把合法串行任务误杀，fail-closed 于误杀）。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        row = c.execute(
            "SELECT issue_session_id, agent_session_id FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
        if not row:
            return ""
        _isid, _asid = row[0] or "", row[1] or ""
        if not _isid and not _asid:
            return ""
        c.execute(
            f"SELECT h.id FROM agent_tasks h "
            f"WHERE h.status IN ('dispatched','running') AND h.id<>? "
            f"AND EXISTS (SELECT 1 FROM agent_tasks t WHERE t.id=? AND ("
            f"{_session_serial_conds('t', 'h')})) "
            f"ORDER BY h.created_at ASC LIMIT 1",
            (task_id, task_id))
        _r = c.fetchone()
        return (_r[0] or "") if _r else ""
    except Exception as _e:
        log.warning(f"_session_serial_holder failed for task {task_id}: {_e}")
        return None
def _credential_repo_keys_locked(c, credential_id: int) -> list:
    """凭据的多仓绑定集合（与 ``public.credential_repo_keys`` 同源，复用调用方游标）。

    只读绑定表；主仓库 ``repo_key``/``owner_id`` 由调用方另行并入。缺表/读失败返回
    空集合，不阻断 scope 判定。Lock contract：调用方已持有 db_lock。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return []
    try:
        c.execute(
            "SELECT repo_key FROM grape_t_runtime_credential_repos "
            "WHERE credential_id=? ORDER BY seq, id", (cid,))
        return [str(r[0] or "") for r in (c.fetchall() or [])]
    except DB_ERRORS as _e:
        log.warning(f"credential repo list failed cid={cid}: {_e}")
        return []


_ENGINE_SCOPE_MISMATCH_ALERTED: dict[str, float] = alert_state("engine_scope_mismatch")
_ENGINE_SCOPE_MISMATCH_ALERT_TTL = _env_int(
    "GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_TTL", 0, minimum=0,
    why="engine scope 不匹配告警去重窗口")
_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS = _env_int(
    "GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS", 512, minimum=1,
    why="engine scope 不匹配告警去重表容量上限")


def _alert_engine_scope_mismatch_once(eid, owner_name, engine_uid,
                                      task_user_id, repo_key: str = "") -> bool:
    """user scope 不匹配一次性告警（同 _alert_skill_scope_mismatch_once 先例形态）。

    进程内按 (eid, uid, repo_key) 去重（TTL + 容量回收），逐任务×逐引擎的重复判定
    直接跳过日志，避免同一不匹配随队列深度×池内引擎数刷屏。返回是否首次告警。
    """
    key = "|".join((str(eid or ""), str(engine_uid or ""),
                    str(norm_uid(task_user_id) or ""), repo_key or ""))
    if not alert_once("engine_scope_mismatch", key,
                      _ENGINE_SCOPE_MISMATCH_ALERT_TTL,
                      _ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS):
        return False
    log.warning(
        "engine_scope_mismatch eid=%s owner_name=%r engine_uid=%r task_user_id=%r(%s) "
        "repo=%s", eid, owner_name, engine_uid, task_user_id,
        type(task_user_id).__name__, repo_key)
    return True


def _engine_scope_ok(c, eid, repo_key: str = "", task_user_id=0,
                     broadcast: bool = False,
                     repo_set_cache: dict | None = None) -> bool:
    """Issue #3635：repo/user scope 单一尺子（D105：user_id 走 has_user_id，禁止数值比较）。

    user scope 只认「任务承接人 == 引擎属主」，且不参与广播池（广播只用全局/仓库机器）；
    个人机只能通过场景显式选中它来使用。

    读不到凭据行 / 元数据查询异常 → 放行（与历史口径一致，不因凭据缺失误杀引擎）。
    ``repo_set_cache`` 由调用方在一轮引擎遍历内共享（credential_id → 归属集合），
    避免全引擎循环里同一凭据的绑定表被逐个引擎重读。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        from src.kernel.repo_key import from_repo_key as _frk
        c.execute(
            "SELECT rc.scope, rc.owner_id, rc.owner_name, COALESCE(rc.repo_key,''), "
            "COALESCE(rc.id,0) FROM agent_runtimes r "
            "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
            (int(eid),))
        sr = c.fetchone()
        if not sr:
            return True
        _scope = sr[0] or "global"
        _owner = sr[1] or ""
        _owner_name = sr[2] or ""
        _cred_repo_key = sr[3] or ""
        _cred_id = int(sr[4] or 0)
        if _scope == "repo":
            from src.kernel.repo_key import repo_key_claim_fold as _fold
            _repo_norm = _fold(_frk(repo_key) or repo_key or "")
            if not _repo_norm:
                return False
            _cached = (repo_set_cache.get(_cred_id)
                       if repo_set_cache is not None else None)
            if _cached is not None:
                _cands = set(_cached)
            else:
                _cands = _claim_repo_set(
                    _owner, tuple([_cred_repo_key]
                                  + _credential_repo_keys_locked(c, _cred_id)))
                if repo_set_cache is not None:
                    repo_set_cache[_cred_id] = {_fold(_frk(_x) or _x or "")
                                                for _x in _cands}
            _cand_norms = {_fold(_frk(_x) or _x or "") for _x in _cands}
            _cand_norms.discard("")
            if _repo_norm not in _cand_norms:
                return False
        elif _scope == "user" and has_user_id(task_user_id) and _owner_name:
            if broadcast:
                # 广播池只用全局/仓库机器：个人机必须在场景里被显式选中才会被派发。
                return False
            from src.domains.mgmt import public as _mgmt_public_acc
            _engine_uid = norm_uid(_mgmt_public_acc.account_id_by_username_valid_any(
                _owner_name, cursor=c) or 0)
            _deny = _engine_uid != norm_uid(task_user_id)
            if _deny:
                try:
                    _alert_engine_scope_mismatch_once(
                        eid, _owner_name, _engine_uid, task_user_id, repo_key)
                except Exception as _e:
                    log.debug(f"engine_scope_mismatch alert failed: {_e}")
                return False
    except Exception:
        return True
    return True


def _broadcast_enabled_value(raw) -> bool:
    """Issue #5935：广播开关的**唯一 Python 真源**（与认领/归因/探测三处互指）。

    认领侧 ``_runtime_broadcast_enabled`` 与判死归因侧 ``_engine_facts`` 都走这里；
    ``queue_starve.probe_claim_candidates`` 的 SQL 用
    ``COALESCE(NULLIF(ar.broadcast_enabled, ''), 1)`` 对齐本函数的空串语义，
    避免 #1487「同一口径分叉成多把尺子」。None/空串/非法值 fail-open 为 True。
    """
    if raw is None or raw == "":
        return True
    try:
        return int(raw) != 0
    except Exception:
        return True


_engine_facts_cache = threading.local()


@contextlib.contextmanager
def _stale_sweep_facts_cache():
    _prev = getattr(_engine_facts_cache, "store", None)
    _engine_facts_cache.store = {}
    try:
        yield
    finally:
        _engine_facts_cache.store = _prev


def _engine_facts(c, eid, pool_tag: str = "", repo_key: str = "", task_user_id=0,
                  *, require_broadcast: bool = True):
    """``_engine_facts_uncached`` 的轮内缓存入口；不在扫描上下文里的调用方原样直算。"""
    _cache = getattr(_engine_facts_cache, "store", None)
    if _cache is None:
        return _engine_facts_uncached(c, eid, pool_tag, repo_key, task_user_id,
                                      require_broadcast=require_broadcast)
    try:
        _key = (int(eid), pool_tag or "", repo_key or "", int(task_user_id or 0),
                bool(require_broadcast))
    except (TypeError, ValueError):
        return _engine_facts_uncached(c, eid, pool_tag, repo_key, task_user_id,
                                      require_broadcast=require_broadcast)
    if _key in _cache:
        _hit = _cache[_key]
        return dict(_hit) if _hit is not None else None
    _facts = _engine_facts_uncached(c, eid, pool_tag, repo_key, task_user_id,
                                    require_broadcast=require_broadcast)
    _cache[_key] = dict(_facts) if _facts is not None else None
    return _facts


def _engine_facts_uncached(c, eid, pool_tag: str = "", repo_key: str = "", task_user_id=0,
                           *, require_broadcast: bool = True):
    """Issue #3635：引擎判定的单一真源（健康 / probe / 后端 / tag / scope / 广播）。

    原先可达性、不可达归因、无人认领归因各复制一份判定，scope 口径已漂移成
    ``>0`` vs ``has_user_id``。这里统一算一次，三个消费方只读同一份 facts。

    Issue #5935：`broadcast_enabled` 纳入同一把尺子，与认领侧
    ``_runtime_broadcast_enabled`` 同口径。该列只在**池/非定向**语境影响 ``usable``
    （``require_broadcast=True``）；定向 claim（``expected_task_id`` 非空）必须传
    ``False``，否则会把可被定向认领的引擎误判为不可用。

    Returns None when the engine row is missing/unreadable, otherwise a dict:
    - raw：name/status/healthy/probe/last_seen_at/cred/installed
    - health_ok：健康可达唯一真源 engine_health_ok（Issue #592/#259/#1487）
    - probe_ok：远端 probe 附加关；本机直连（cred=0）豁免
    - backend_ok：后端健康态 claim_allowed（Issue #3928 R2）
    - tag_ok / scope_ok：tag 能力与 repo/user scope
    - broadcast_ok：是否参与广播池认领（缺列/异常/空值 fail-open 为 True）
    - physical（健康 + probe）、usable（physical + 后端 + tag + scope + 广播）

    旧 schema 缺 ``broadcast_enabled`` 列时回退到不含该列的 SELECT 并置
    ``broadcast_ok=True``（fail-open，不判死）。Lock contract：调用方已持有 db_lock。
    """
    from src.domains.runtime.engine.health import engine_health_ok as _health_ok_fn
    _has_broadcast_col = True
    try:
        c.execute(
            "SELECT name, status, healthy, probe_status, last_seen_at, credential_id, installed, "
            "broadcast_enabled FROM agent_runtimes WHERE id=?", (int(eid),))
        r = c.fetchone()
    except Exception:
        _has_broadcast_col = False
        try:
            c.execute(
                "SELECT name, status, healthy, probe_status, last_seen_at, credential_id, installed "
                "FROM agent_runtimes WHERE id=?", (int(eid),))
            r = c.fetchone()
        except Exception:
            return None
    if not r:
        return None
    _facts = {
        "id": int(eid), "name": r[0] or str(eid), "status": r[1] or "",
        "healthy": r[2], "probe": r[3] or "", "last_seen_at": r[4],
        "cred": r[5] or 0, "installed": r[6],
    }
    _broadcast_ok = True
    if _has_broadcast_col:
        _broadcast_ok = _broadcast_enabled_value(r[7])
    _facts["broadcast_ok"] = _broadcast_ok
    _facts["require_broadcast"] = bool(require_broadcast)
    _facts["health_ok"] = bool(_health_ok_fn(
        _facts["cred"], _facts["status"], _facts["healthy"], _facts["installed"],
        _facts["last_seen_at"], stale_seconds=_RUNTIME_STALE_SECONDS))
    from src.domains.runtime.engine.health import probe_status_allows_claim as _allows_claim
    _facts["probe_ok"] = not (
        _facts["cred"] and not _allows_claim(_facts["probe"]))
    _facts["physical"] = _facts["health_ok"] and _facts["probe_ok"]
    if _facts["physical"]:
        try:
            c.execute(
                "SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                "AND (tag=? OR tag='all') LIMIT 1", (_facts["id"], pool_tag))
            _facts["tag_ok"] = bool(c.fetchone())
        except Exception:
            return None
        _facts["scope_ok"] = _engine_scope_ok(
            c, _facts["id"], repo_key=repo_key, task_user_id=task_user_id,
            broadcast=require_broadcast)
    else:
        _facts["tag_ok"] = False
        _facts["scope_ok"] = False
    try:
        from src.domains.runtime.engine import backend_health as _bh_reach
        _facts["backend_ok"] = bool(_bh_reach.claim_allowed(_facts["id"], cursor=c))
    except Exception:
        _facts["backend_ok"] = True
    _facts["usable"] = (_facts["physical"] and _facts["backend_ok"]
                        and _facts["tag_ok"] and _facts["scope_ok"]
                        and (_facts["broadcast_ok"] if require_broadcast else True))
    return _facts


def _check_pool_engines_reachable(engine_ids: list, tag: str, repo_key: str = "", task_user_id=0,
                                  *, require_broadcast: bool = True,
                                  probe_errors: list | None = None) -> bool:
    """检查 pool_engine_ids 中的引擎是否有任何一个能真正认领该 tag 的任务。

    检查维度：在线 + healthy + probe_status + 心跳新鲜（Issue #259）+ 后端健康态
    （Issue #3928 R2）+ 有 tag 能力 + scope 匹配 + 广播开关（Issue #5935，仅池/非定向）。
    判定全部收敛到 ``_engine_facts``，禁止在此复制——#1487 的根因就是派发侧与认领侧
    各拿一把尺子。
    返回 True = 池里有物理可达的引擎，应保留绑定并排队等待容量。
    返回 False = 池里全不可达，由调用方诚实失败，不能放行池外引擎。
    并发容量由实际认领检查；满槽是暂时忙碌，不是不可达（Issue #306）。

    Issue #134 扩展：健康分维度不在此函数判定——健康分低但物理可达的引擎
    仍然算 reachable（不清空 pool），claim_by_tag 中的健康分检查会阻止它们认领。
    防饿死由 _check_stale_queued_tasks 超时判死处理。

    Issue #5935：``require_broadcast`` 仅池/非定向语境为 True；定向 claim 传 False，
    避免把可被定向认领但关闭广播的引擎误判为不可达。

    Issue #6564 W2：``probe_errors`` 非空时，逐引擎事实探测抛异常的元素记入；调用方据
    此区分「确认全不可达」与「探测故障」——后者不可当成不可达处理（fail-open）。

    Lock contract（Issue #259 Optional）：调用方必须已持有 db_lock。
    所有调用点（claim / claim_by_tag / _check_stale_queued_tasks）均在 with db_lock 块内调用。
    """
    c = _rt_db.cursor()
    for eid in engine_ids:
        try:
            _facts = _engine_facts(c, eid, tag, repo_key, task_user_id,
                                   require_broadcast=require_broadcast)
        except Exception as e:  # noqa: BLE001 - 单引擎事实探测失败跳过该引擎
            log.debug(f"service: engine facts probe failed engine={eid} tag={tag}: {e}")
            if probe_errors is not None:
                probe_errors.append(eid)
            continue
        if _facts is None:
            _row_exists = True
            try:
                c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (int(eid),))
                _row_exists = bool(c.fetchone())
            except Exception:  # noqa: BLE001 - 无法判定按行存在 fail-open
                _row_exists = True
            if _row_exists:
                log.debug(f"service: engine facts unreadable engine={eid} tag={tag}")
                if probe_errors is not None:
                    probe_errors.append(eid)
            continue
        if _facts["usable"]:
            return True
    return False


def _sync_event_failed(seq, reason: str, exit_code: int = 1, completed_at: str = "",
                       failure_info: dict | None = None):
    """任务判死 → 回写关联事件完整终态（Issue #369）。

    对齐 event_pipeline._fail_event 语义：status=failed + result=reason + exit_code +
    completed_at，事件侧具备完整诊断信息（此前判死路径只调 update_event_status，
    事件 result/exit_code/completed_at 全空，排障零信息）。
    幂等：update_event_complete 自带终态保护（terminal→terminal 跳过），
    双主 scp 同步场景下两侧重复回写不冲突、不覆盖。
    Issue #5098：可选 failure_info（error_class/retryable/suggested_action）显式透传，
    保证派发期瞬时不可达耗尽判死时失败体可机器分流。
    """
    if not seq:
        return
    try:
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(
            seq, "failed", exit_code=exit_code,
            completed_at=completed_at or datetime.now(timezone.utc).isoformat(),
            result=(reason or "")[:200], failure_info=failure_info)
    except Exception as _e:
        log.warning(f"_sync_event_failed failed for seq={seq}: {_e}")


def _engine_failure_detail(c, eid, name: str, bucket: str, facts: dict | None) -> dict:
    """单引擎失败诊断体：引擎 id/名、归类桶、设备与实例名（供 failure_info 结构化）。

    设备名取自 ``agent_runtimes.credential_id → runtime_credentials.device_name``；
    实例名由引擎名、设备名与凭据 id 派生。查询异常时留空，不阻断判死。
    Lock contract：调用方已持有 db_lock。
    """
    _device = ""
    _cid = int((facts or {}).get("cred") or 0)
    if _cid:
        try:
            c.execute("SELECT COALESCE(device_name,'') FROM runtime_credentials WHERE id=?",
                      (_cid,))
            _row = c.fetchone()
            if _row:
                _device = _row[0] or ""
        except Exception:  # noqa: BLE001 - 诊断字段缺失不阻断判死
            _device = ""
    _instance = ""
    try:
        from src.domains.runtime.engine.instances import instance_name
        _instance = instance_name(name or "engine", _device, _cid)
    except Exception:  # noqa: BLE001 - 同上
        _instance = ""
    return {"engine_id": int(eid), "engine_name": name, "bucket": bucket,
            "engine_device": _device, "engine_instance": _instance}


def _classify_pool_unreachable_reasons(c, engine_ids: list, pool_tag: str = "",
                                       repo_key: str = "", task_user_id=0,
                                       *, collect: list | None = None) -> dict:
    """Issue #1487 / #3635：逐引擎归类不可达原因，供失败文案分类展示。

    判定与 ``_engine_facts`` 同源，分类（互斥，取首个命中）：
    - offline：status!=online / healthy!=1 / probe 异常 / cred0 installed=0 或 healthy=0
    - stale_heartbeat：仅 last_seen_at 过期（cred0 豁免心跳，不会落此桶）
    - backend_degraded：后端健康态 claim_allowed 拒绝（Issue #3928 R2）
    - no_tag：无 pool_tag 对应能力
    - scope_mismatch：repo/user scope 不匹配
    - engine_missing：绑定的引擎行在 agent_runtimes 已不存在（Issue #5098，永久错误）
    - unclassified：所有尺子都通过却仍被判不可达（防御分类漏网，绝不归 offline）
    ``collect``：传入 list 时逐引擎追加结构诊断体（见 ``_engine_failure_detail``），
    供 failure_info 机器可读，不改返回结构。
    Lock contract：调用方已持有 db_lock。
    """
    _buckets = {"offline": [], "stale_heartbeat": [], "backend_degraded": [],
                "no_tag": [], "scope_mismatch": [], "engine_missing": [],
                "unclassified": []}

    def _place(bucket: str, name: str, eid, facts: dict | None):
        _buckets[bucket].append(name)
        if collect is not None:
            collect.append(_engine_failure_detail(c, eid, name, bucket, facts))

    for _eid in engine_ids:
        try:
            _f = _engine_facts(c, _eid, pool_tag, repo_key, task_user_id)
        except Exception:
            _f = None
        if not _f:
            _row_exists = True
            try:
                c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (int(_eid),))
                _row_exists = bool(c.fetchone())
            except Exception:
                _row_exists = True
            _place("engine_missing" if not _row_exists else "offline", str(_eid), _eid, None)
            continue
        from src.domains.runtime.engine.health import probe_status_allows_claim as _allows_claim
        _name = _f["name"]
        if not _f["physical"]:
            if not _f["health_ok"]:
                if _f["cred"] == 0 or _f["status"] not in ("online", "active"):
                    _place("offline", _name, _eid, _f)
                elif (_f["healthy"] if _f["healthy"] is not None else 0) != 1 \
                        or not _allows_claim(_f["probe"]):
                    _place("offline", _name, _eid, _f)
                else:
                    _place("stale_heartbeat", _name, _eid, _f)
            else:
                _place("offline", _name, _eid, _f)
            continue
        if not _f["backend_ok"]:
            _place("backend_degraded", _name, _eid, _f)
            continue
        if not _f["tag_ok"]:
            _place("no_tag", _name, _eid, _f)
            continue
        if not _f["scope_ok"]:
            _place("scope_mismatch", _name, _eid, _f)
            continue
        _place("unclassified", _name, _eid, _f)
    return _buckets


def _fail_task_with_reason(c, task_id: str, reason: str, now_iso: str = "", log_msg: str = "",
                           failure_info: dict | None = None, errors_value: str | None = None):
    """把 queued 任务写成 failed + 同步事件终态（Issue #253/#1487 共用内核）。

    ``errors_value``：可选，显式指定落库的 errors 列内容（Issue #5098 派发期瞬时
    重试耗尽时保留结构化重试记录；缺省沿用历史行为写人类可读 reason）。
    Lock contract：调用方已持有 db_lock。
    """
    from datetime import datetime, timezone
    _now = now_iso or datetime.now(timezone.utc).isoformat()
    try:
        c.execute(
            "UPDATE agent_tasks SET status='failed', result_text='', errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status='queued'",
            (errors_value if errors_value is not None else reason, _now, task_id))
        if c.rowcount:
            _rt_db.commit()
            log.warning(log_msg or f"task {task_id} failed: {reason[:120]}")
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
            _es = c.fetchone()
            if _es and _es[0]:
                _sync_event_failed(_es[0], reason, completed_at=_now,
                                   failure_info=failure_info)
    except Exception as _e:
        log.warning(f"_fail_task_with_reason failed for task {task_id}: {_e}")
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_fail_task_with_reason: swallowed exception: {_swallow_e}")
            _record_swallowed("service._fail_task_with_reason")


def _fail_task_chat_unclaimed(c, task_id: str, runtime_id: int, reason: str,
                              waited_seconds: int):
    """Issue #4742：空绑定 chat 任务超时未认领且目标引擎不可认领 → 诚实失败（人话原因）。

    与「环境准备失败（凭据注入）」可区分：errors 前缀固定 `[chat_unclaimed]`，
    并计入 grape_chat_queue_unclaimed_total{outcome=stale_failed}（独立计数器，
    env/凭据注入失败不在此计数）。

    Lock contract：同 _fail_task_pool_unreachable，调用方已持有 db_lock。
    """
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    _reason = (f"[chat_unclaimed] chat 任务排队超过 {waited_seconds}s 未被认领，"
               f"目标引擎（id={runtime_id}）当前不可认领（reason={reason}），"
               f"任务停止排队（Issue #4742）")
    try:
        c.execute(
            "UPDATE agent_tasks SET status='failed', result_text='', errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status='queued'",
            (_reason, _now, task_id))
        if c.rowcount:
            _rt_db.commit()
            log.warning(f"_check_stale_queued_tasks: chat task {task_id} unclaimed "
                        f"past {waited_seconds}s, engine {runtime_id} unclaimable "
                        f"(reason={reason}) -> failed (Issue #4742)")
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
            _es = c.fetchone()
            if _es and _es[0]:
                _sync_event_failed(_es[0], _reason, completed_at=_now)
    except Exception as _e:
        log.warning(f"_fail_task_chat_unclaimed failed for task {task_id}: {_e}")
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_fail_task_chat_unclaimed: swallowed exception: {_swallow_e}")
            _record_swallowed("service._fail_task_chat_unclaimed")
_DISPATCH_TRANSIENT_BUCKETS = ("offline", "stale_heartbeat", "backend_degraded")
_DISPATCH_RETRY_CODE = "DISPATCH_TRANSIENT_RETRY"
_DISPATCH_RETRY_EXHAUSTED_CODE = "DISPATCH_TRANSIENT_RETRY_EXHAUSTED"
_DISPATCH_RETRY_LOG_TAG = "[DISPATCH_TRANSIENT_RETRY]"


def _dispatch_retry_state(c, task_id: str):
    """读取派发期重试状态：{status, errors_text, event_seq, parked_until}；无行 → None。

    只在列存在时读 ``queue_parked_until``（旧库/精简测试 schema 缺列时退化为
    「仅记 attempt、下轮直接重试」，不隐式改 schema）。Lock contract：调用方持有 db_lock。
    """
    try:
        _cols = _table_columns("agent_tasks") or set()
    except Exception:
        _cols = set()
    _has_park = "queue_parked_until" in _cols
    _sel = ("status, errors, event_seq, issue_id, agent_type"
            + (", queue_parked_until" if _has_park else ""))
    try:
        c.execute(f"SELECT {_sel} FROM agent_tasks WHERE id=?", (task_id,))
        _row = c.fetchone()
    except Exception:
        return None
    if not _row:
        return None
    return {
        "status": _row[0] or "",
        "errors_text": _row[1] or "",
        "event_seq": _row[2],
        "issue_id": _row[3] or "",
        "agent_type": _row[4] or "",
        "parked_until": ((_row[5] or "") if _has_park and len(_row) > 5 else ""),
        "has_park": _has_park,
    }


def _dispatch_retry_attempt(entries: list) -> int:
    """errors 中已有的派发期重试最大 attempt（无记录 → 0）。"""
    _attempts = []
    for _e in (entries or []):
        if isinstance(_e, dict) and _e.get("error_code") == _DISPATCH_RETRY_CODE:
            try:
                _attempts.append(int(_e.get("attempt") or 0))
            except (TypeError, ValueError):
                continue
    return max(_attempts) if _attempts else 0


def _dispatch_park_seconds(attempt: int) -> tuple[str, int]:
    """按派发有界重试策略取第 attempt 次停放时长（Issue #6583）。

    退避梯度与重试上限的唯一来源是 ``dispatch_closure`` 的常量，事件回执、停放列
    与重试记录共用同一份数值，不再各存一套。
    """
    from src.domains.runtime.pipeline.dispatch_closure import (
        DEFAULT_RETRY_DELAYS, retry_delay_seconds)
    try:
        _secs = int(retry_delay_seconds(attempt, DEFAULT_RETRY_DELAYS))
    except Exception:
        _secs = DEFAULT_RETRY_DELAYS[0]
    _until = (datetime.now(timezone.utc) + timedelta(seconds=_secs)).isoformat()
    return _until, _secs


def _dispatch_record(code: str, attempt: int, max_retries: int,
                     reason_detail: str, parked_until: str = "",
                     park_secs: int = 0) -> dict:
    """构造结构化重试/耗尽记录（Issues #5098）。

    重试记录带 ``attempt/next_retry_at``，耗尽记录带 ``attempts``；两者都附机器
    可读失败提示，供事件详情与再派发判断共用。
    """
    from src.domains.runtime.engine.transient_retry import (
        DISPATCH_UNREACHABLE, failure_hints)
    _rec = {
        "error_code": code,
        "error_class": DISPATCH_UNREACHABLE,
        "max": max_retries,
        "reason": reason_detail[:200],
        **failure_hints(DISPATCH_UNREACHABLE),
    }
    if code == _DISPATCH_RETRY_EXHAUSTED_CODE:
        _rec["attempts"] = attempt
    else:
        _rec.update({"attempt": attempt, "next_retry_at": parked_until,
                     "park_seconds": park_secs})
    return _rec


def _without_dispatch_retry(entries: list) -> list:
    """剔除上一轮的重试/耗尽记录，避免同一条 errors 累积多条重试噪声。"""
    return [e for e in entries
            if not (isinstance(e, dict)
                    and e.get("error_code") in (_DISPATCH_RETRY_CODE,
                                                _DISPATCH_RETRY_EXHAUSTED_CODE))]


def _write_dispatch_exhausted(c, task_id: str, reason: str, reason_detail: str,
                              entries: list, prior: int, max_retries: int,
                              engine_details: list | None = None) -> str:
    """耗尽：落 exhausted 结构化记录 + 判死（failure_info 机器可读）。"""
    from src.domains.runtime.engine.transient_retry import DISPATCH_UNREACHABLE
    _exhausted = _dispatch_record(_DISPATCH_RETRY_EXHAUSTED_CODE, prior,
                                  max_retries, reason_detail)
    _records = _without_dispatch_retry(entries)
    _records.append(_exhausted)
    _attempts = int(_exhausted["attempts"] or 0)
    _final_reason = f"{reason}；自动重试 {_attempts}/{max_retries} 次耗尽"
    try:
        log.error(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} transient dispatch "
                  f"unreachable exhausted after {_attempts}/{max_retries} retries: "
                  f"{reason_detail[:200]}")
    except Exception as _swallow_e:
        log.warning(f"_write_dispatch_exhausted: swallowed exception: {_swallow_e}")
        _record_swallowed("service._write_dispatch_exhausted")
    _failure_info = {
        "error_type": "DispatchError", "phase": "dispatch",
        "message": _final_reason, "error_class": DISPATCH_UNREACHABLE,
        "retryable": True, "suggested_action": "redispatch",
        "attempts": _attempts, "max": max_retries,
    }
    if engine_details:
        _failure_info["engines"] = engine_details
    _fail_task_with_reason(
        c, task_id, _final_reason, datetime.now(timezone.utc).isoformat(),
        log_msg=f"task {task_id} failed: transient dispatch unreachable exhausted "
                f"({_attempts}/{max_retries}, Issue #5098)",
        failure_info=_failure_info,
        errors_value=json.dumps(_records, ensure_ascii=False))
    return "exhausted"


def _write_dispatch_park(c, task_id: str, state: dict, records: list, *,
                         attempt: int, max_retries: int, parked_until: str,
                         park_secs: int) -> str:
    """未耗尽：写 attempt/next_retry_at 到 errors，设停放列，保持 queued + 事件 pending。"""
    try:
        from src.domains.runtime.engine.transient_retry import (
            TASK_ERROR_SLOTS as _slots, _prune_task_errors as _prune)
        records = _prune(records, _slots)
    except Exception:
        records = records[-5:]
    _sets = ["errors=?"]
    _params = [json.dumps(records, ensure_ascii=False)]
    if state["has_park"]:
        _sets.append("queue_parked_until=?")
        _params.append(parked_until)
    try:
        from src.domains.runtime.engine.queued_baseline import (
            queued_baseline_set_fragment as _qset)
        _qsql, _qparam = _qset()
    except Exception:
        _qsql, _qparam = "", ()
    _params.append(task_id)
    try:
        c.execute(
            f"UPDATE agent_tasks SET {', '.join(_sets)}{_qsql} "
            "WHERE id=? AND status='queued'",
            tuple(_params[:-1]) + tuple(_qparam) + (_params[-1],))
        if c.rowcount <= 0:
            return "skipped"
        _evt = state.get("event_seq")
        if _evt:
            try:
                c.execute(
                    "UPDATE events SET status='pending', result=? "
                    "WHERE seq=? AND status IN ('running','pending','dispatched','queued')",
                    (f"引擎瞬时不可达，已安排自动重试（{attempt}/{max_retries}，"
                     f"下次约 {park_secs}s 后，Issue #5098）", _evt))
            except Exception as _ee:
                log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} sync event pending "
                            f"failed: {_ee}")
        _rt_db.commit()
    except Exception as _we:
        log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} park write failed: {_we}")
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_write_dispatch_park: swallowed exception: {_swallow_e}")
            _record_swallowed("service._write_dispatch_park")
        return "skipped"
    log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} transient dispatch unreachable "
                f"-> retry {attempt}/{max_retries} parked {park_secs}s until {parked_until}")
    return "parked"


def _has_active_target_event(c, issue_id, agent_type, exclude_seq) -> bool:
    """目标节点是否已有活跃 A2A 事件（排除本任务事件），重试会双跑。

    活跃口径含 queued：排队在链上的事件同样会启动目标节点，与
    ``event_pipeline.check_running_task`` 对 agent_tasks 的 running/dispatched/queued
    判定保持一致。
    """
    if not issue_id or not agent_type:
        return False
    try:
        c.execute(
            "SELECT 1 FROM events WHERE issue_id=? AND agent_type=? "
            "AND event_type='a2a_event' AND status IN ('running','dispatched','queued') "
            "AND seq!=? LIMIT 1",
            (str(issue_id), str(agent_type), int(exclude_seq or 0)))
        return c.fetchone() is not None
    except Exception as _e:
        log.warning(f"dispatch retry: active event guard failed "
                    f"issue={issue_id} agent={agent_type}: {_e}")
        return False


def _handle_dispatch_transient_unreachable(c, task_id: str, reason: str,
                                           reason_detail: str,
                                           engine_details: list | None = None) -> str:
    """瞬时不可达 → 回队列 + 停放退避；耗尽 → 判死并写结构化失败体。

    返回 ``parked``（已停放，事件保持 pending）/ ``skipped``（非 queued 或已在停
    放窗口内，本轮不动）/ ``exhausted``（已判死）/ ``immediate``（重试关闭或状态
    不可读，调用方按瞬时类直接判死）。Lock contract：调用方持有 db_lock。
    """
    from src.domains.runtime.engine.transient_retry import parse_task_errors
    try:
        from src.kernel.config import dispatch_transient_retry_max
        _max = int(dispatch_transient_retry_max())
    except Exception:
        _max = 2
    if _max <= 0:
        return "immediate"
    _state = _dispatch_retry_state(c, task_id)
    if not _state or _state["status"] != "queued":
        return "skipped"
    _parked = _state.get("parked_until") or ""
    if _parked:
        try:
            from src.domains.runtime.engine.health import parse_dt as _parse_dt
            _ts = _parse_dt(_parked)
            if _ts is not None and _ts > datetime.now(timezone.utc).timestamp():
                return "skipped"
        except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
            pass
    _entries = parse_task_errors(_state["errors_text"])
    _prior = _dispatch_retry_attempt(_entries)
    from src.domains.runtime.pipeline.dispatch_closure import plan_dispatch_retry
    _plan = plan_dispatch_retry(
        _prior, has_active_event=_has_active_target_event(
            c, _state.get("issue_id"), _state.get("agent_type"),
            _state.get("event_seq")), max_retries=_max)
    if not _plan.get("retry"):
        if _plan.get("reason") == "target_active_event":
            log.warning(f"{_DISPATCH_RETRY_LOG_TAG} task {task_id} retry rejected: "
                        f"target has active event for "
                        f"{_state.get('issue_id')}/{_state.get('agent_type')}")
            return "skipped"
        return _write_dispatch_exhausted(c, task_id, reason, reason_detail,
                                         _entries, _prior, _max,
                                         engine_details=engine_details)
    _attempt = int(_plan.get("attempt") or (_prior + 1))
    _parked_until, _park_secs = _dispatch_park_seconds(_attempt)
    _records = _without_dispatch_retry(_entries)
    _records.append(_dispatch_record(_DISPATCH_RETRY_CODE, _attempt, _max,
                                     reason_detail, _parked_until, _park_secs))
    return _write_dispatch_park(c, task_id, _state, _records, attempt=_attempt,
                                max_retries=_max, parked_until=_parked_until,
                                park_secs=_park_secs)


def _fail_task_pool_unreachable(c, task_id: str, engine_ids: list, pool_tag: str = "",
                                repo_key: str = "", task_user_id: int = 0, note: str = "",
                                explicit: bool = False):
    """Issue #253 改动2：绑定引擎全部物理不可达 → 任务诚实失败（宁失败，不跑飞）。

    claim / claim_by_tag 认领时发现 pool_engine_ids 内引擎全部不可达（离线/心跳过期/
    无 tag/scope 不符）时调用。满槽继续排队。替代原"清空 pool_engine_ids 放行全站"的降级。

    Issue #1487 改动D：文案按引擎归类原因（离线/心跳过期/无对应标签能力/scope 不匹配）。
    Issue #5098：判死前先二分——
    - 任一瞬时桶（offline/stale_heartbeat/backend_degraded）→ 回队列 + 停放退避，
      事件保持 pending，attempt/max/next_retry_at 记入 task errors；耗尽才判死 + 告警；
    - 仅永久桶（no_tag/scope_mismatch/engine_missing/unclassified）→ 立即判死并给
      逐引擎原因码与可操作建议。混合原因按「任一瞬时即可重试」规则（验收 AC4）。

    Lock contract：调用方必须已持有 db_lock（与 _check_pool_engines_reachable 相同）。
    c 为调用方传入的已持有锁事务的 cursor；本函数内部 commit 并同步事件终态。
    """
    from datetime import datetime, timezone
    _engine_details: list = []
    _buckets = _classify_pool_unreachable_reasons(
        c, engine_ids, pool_tag, repo_key, task_user_id, collect=_engine_details)
    _parts = []
    if _buckets["offline"]:
        _parts.append(f"离线（{', '.join(_buckets['offline'])}）")
    if _buckets["stale_heartbeat"]:
        _parts.append(f"心跳过期（{', '.join(_buckets['stale_heartbeat'])}）")
    if _buckets["no_tag"]:
        _parts.append(f"无对应标签能力（{', '.join(_buckets['no_tag'])}）")
    if _buckets["scope_mismatch"]:
        _parts.append(f"scope 不匹配（{', '.join(_buckets['scope_mismatch'])}）")
    if _buckets["backend_degraded"]:
        _parts.append(f"后端健康降级（{', '.join(_buckets['backend_degraded'])}）")
    if _buckets["engine_missing"]:
        _parts.append(f"引擎行缺失（{', '.join(_buckets['engine_missing'])}）")
    if _buckets["unclassified"]:
        _parts.append(f"未归类（{', '.join(_buckets['unclassified'])}）")
    try:
        _tag_bucket = _classify_unclaimed_reason(
            c, engine_ids, pool_tag, repo_key=repo_key, task_user_id=task_user_id)
    except Exception:
        _tag_bucket = ""
    if _tag_bucket == "tag_map_empty":
        _record_task_pool_tag_empty(pool_tag, repo_key, _tag_bucket)
        _parts.append("标签映射空集（tag_map_empty）")
    _reason_detail = '；'.join(_parts) or '未知原因'
    _now = datetime.now(timezone.utc).isoformat()
    _lead = (f"指定引擎集合（{len(engine_ids)} 台）全部不可用"
             if explicit else f"绑定的 {len(engine_ids)} 台引擎全部不可达")
    _reason = (f"{_lead}，任务停止派发"
               f"{'，标签=' + pool_tag if pool_tag else ''}：{_reason_detail}"
               f"（grape#253）")
    if note:
        _reason += f"；{note}"
    _transient = any(_buckets[_k] for _k in _DISPATCH_TRANSIENT_BUCKETS)
    if _transient:
        _outcome = _handle_dispatch_transient_unreachable(
            c, task_id, _reason, _reason_detail, engine_details=_engine_details)
        if _outcome in ("parked", "skipped", "exhausted"):
            return
    try:
        from src.domains.runtime.engine.transient_retry import (
            DISPATCH_PERMANENT, DISPATCH_UNREACHABLE, failure_hints)
        _error_class = DISPATCH_UNREACHABLE if _transient else DISPATCH_PERMANENT
        _hints = failure_hints(_error_class)
    except Exception:
        _error_class = "dispatch_unreachable_permanent"
        _hints = {"retryable": False, "suggested_action": "manual_intervention"}
    _failure_info = {
        "error_type": "DispatchError", "phase": "dispatch",
        "message": _reason, "error_class": _error_class,
        "retryable": bool(_hints.get("retryable")),
        "suggested_action": _hints.get("suggested_action", ""),
    }
    if _engine_details:
        _failure_info["engines"] = _engine_details
    if _hints.get("action_label"):
        _failure_info["action_label"] = _hints["action_label"]
    _fail_task_with_reason(
        c, task_id, _reason, _now,
        log_msg=f"task {task_id} failed: pool engines {engine_ids} all unreachable "
                f"({_error_class}, grape#253)",
        failure_info=_failure_info)


def _enqueue_explicit_pool_reachability_gate(c, *, task_id: str, engine_ids: list,
                                             pool_tag: str, repo_key: str = "",
                                             task_user_id: int = 0) -> str:
    """Issue #6564：入队落库后对显式引擎集合/池绑定任务做一次物理可达性预检。

    显式集合任务（runtime_id=0 + pool_engine_ids 非空）绕开 #4443 的 broadcast 池闸门
    （``queue_starve.should_gate`` 只认 runtime_id=0 + pool_tag，从不校验集合成员），
    集合内全部引擎物理不可达时仍落 queued，靠 claimer sweep 的 120s/900s 窗口收敛，
    生产实测同一 sweep tick 批量终态（180s~2333s）。此处短路「出生即全灭」：

    - 任一引擎物理可达 → 不动，保持 queued 由 claim 正常派发；
    - 全部不可达 → 复用 ``_fail_task_pool_unreachable``（#5098 二分）：永久桶立即判死，
      瞬时桶回队列 + 停放退避，二者都同步事件，不再进入长期空转。

    探测复用 ``_check_pool_engines_reachable`` 的缓存与超时；``require_broadcast=False``
    与显式集合认领口径（#5935/#5978）一致，避免把广播关闭但可被定向认领的引擎误判为
    不可达。W2 fail-open：探测/取数异常一律跳过闸门、保持原 queued 交 sweep 兜底，
    绝不因探测故障判死。Lock contract：调用方已持有 db_lock。

    Returns:
    - ``converged``：已按 #5098 收敛（判死或停放），调用方跳过后续闸门；
    - ``keep``：集合内存在可达引擎，保持 queued，交 claim 正常派发；
    - ``fail_open``：探测故障，跳过所有闸门保持 queued，交 sweep 兜底。
    """
    if not task_id or not engine_ids:
        return "keep"
    _probe_errors: list = []
    try:
        _reachable = _check_pool_engines_reachable(
            engine_ids, pool_tag, repo_key=repo_key, task_user_id=task_user_id,
            require_broadcast=False, probe_errors=_probe_errors)
    except Exception as _probe_e:  # noqa: BLE001 - 探测故障 fail-open，不判死
        log.warning(f"enqueue: explicit pool reachability probe failed, keep queued "
                    f"task={task_id} engines={engine_ids} tag={pool_tag}: {_probe_e}")
        return "fail_open"
    if _reachable:
        return "keep"
    if _probe_errors:
        log.warning(f"enqueue: explicit pool reachability probe error(s), keep queued "
                    f"task={task_id} engines={engine_ids} errors={_probe_errors} "
                    f"tag={pool_tag}")
        return "fail_open"
    try:
        _fail_task_pool_unreachable(
            c, task_id, engine_ids, pool_tag, repo_key=repo_key,
            task_user_id=task_user_id, explicit=True)
        return "converged"
    except Exception as _fail_e:  # noqa: BLE001 - 收敛故障 fail-open，不判死
        log.warning(f"enqueue: explicit pool unreachable convergence failed, keep queued "
                    f"task={task_id} engines={engine_ids}: {_fail_e}")
        return "fail_open"


def _engine_has_free_slot(c, eid, *, fail_open: bool = True) -> bool:
    """引擎是否仍可接取：引擎空槽 **且** 所属 worker（凭据）未饱和。

    引擎维度复用 ``_real_active_count``；worker 维度复用
    ``worker_capacity.worker_verdict``（与 claim_by_tag / 派发判定同尺子）——引擎
    仍有空槽但同凭据下合计已达上限时，该引擎实际接不了活，归因必须据此判满载，否则
    会把 worker 饱和误归 ``unclaimed``。

    ``fail_open`` 决定容量事实读取异常时的取向：归因侧默认 True（单次读失败不得把可
    认领引擎提前判满载）；优先级闸传 False（读不到容量不得据此压制低优引擎）。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        c.execute("SELECT max_concurrent, credential_id FROM agent_runtimes WHERE id=?",
                  (int(eid),))
        _r = c.fetchone()
        if _r:
            _mc, _cid = _r[0], (_r[1] or 0)
            if _mc and _real_active_count(c, int(eid)) >= _mc:
                return False
            _w = _worker_verdict(c, int(_cid))
            if _w and _w.get("blocked"):
                return False
        return True
    except Exception as e:  # noqa: BLE001 - 容量读失败按 fail_open 取向，留痕可排障
        log.warning(f"engine_has_free_slot: capacity read failed eid={eid} "
                    f"fail_open={fail_open}: {e}")
        return fail_open


def _engines_free_slot_map(c, engine_ids) -> dict:
    """批量取一轮扫描所需的容量事实：``{eid: 是否可接取}``。

    与 ``_engine_has_free_slot`` 同一判定（引擎 ``max_concurrent`` vs
    ``_real_active_count``，且所属凭据 worker 未饱和），用聚合查询覆盖全部候选引擎，
    调用方按轮缓存结果，避免「任务数 × 引擎数」次 SQL 扇出。读失败返回 ``{}``，调用方
    按 fail-open 取向处理而不是断言满载。
    Lock contract：调用方已持有 db_lock。
    """
    ids: list[int] = []
    for eid in engine_ids or []:
        try:
            v = int(eid)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in ids:
            ids.append(v)
    if not ids:
        return {}
    from src.domains.runtime.engine.worker_capacity import worker_verdicts as _wvs
    ph = ",".join("?" for _ in ids)
    _slot_ph = ",".join("?" for _ in _SLOT_OCCUPYING_STATUSES)
    try:
        c.execute(
            f"SELECT id, max_concurrent, credential_id FROM agent_runtimes WHERE id IN ({ph})",
            tuple(ids))
        _cfg = {int(r[0]): (r[1], int(r[2] or 0)) for r in c.fetchall()}
        c.execute(
            "SELECT runtime_id, COUNT(*) FROM agent_tasks WHERE runtime_id IN ("
            f"{ph}) AND status IN ({_slot_ph}) "
            "GROUP BY runtime_id", tuple(ids) + _SLOT_OCCUPYING_STATUSES)
        _active = {int(r[0]): int(r[1] or 0) for r in c.fetchall()}
        _worker = _wvs(c, [cid for _mc, cid in _cfg.values()])
    except Exception as e:  # noqa: BLE001 - 读失败交调用方 fail-open
        log.warning(f"engines_free_slot_map: capacity batch read failed ids={ids}: {e}")
        return {}

    def _free(eid: int) -> bool:
        cfg = _cfg.get(eid)
        if not cfg:
            return True
        mc, cid = cfg
        if mc and _active.get(eid, 0) >= mc:
            return False
        w = _worker.get(cid)
        if w and w.get("blocked"):
            return False
        return True

    return {eid: _free(eid) for eid in ids}


def _classify_unclaimed_reason(c, engine_ids: list, pool_tag: str = "",
                               repo_key: str = "", task_user_id=0,
                               *, require_broadcast: bool = True,
                               facts_cache: dict | None = None) -> str:
    """Issue #3635：900s 安全网判死前的「无人认领」原因分类。

    各维度独立判定但共用 ``_engine_facts`` 单一尺子（物理可达 / 后端健康 / tag / scope /
    广播），不预设调用方已确认可达：

    - physically_unreachable：池内没有任何「物理可达」引擎（在线 + 健康 + probe + 心跳）；
    - tag_map_empty：物理可达但池内没有任何引擎绑定该 tag（数学空集，Issue #7400）；
    - backend_degraded：物理可达，但全部被后端健康态 claim_allowed 拒绝；
    - capability_mismatch：物理可达且后端健康，有该 tag 引擎但没有一个满足 scope；
    - broadcast_disabled：tag/scope/后端均通过，但全部引擎关闭了广播（Issue #5935）；
    - all_busy：可用引擎（可达/后端/标签/scope/广播均通过）全部达到 max_concurrent 上限；
    - unclaimed：可用引擎有空槽却始终没有引擎来认领（claimer 未覆盖/进程未跑）。

    Issue #7400：tag_map_empty 与 capability_mismatch 分开——前者是「该 tag 在池内
    无映射」（capability_mismatch 家族的数学空集），不得落 unclaimed 也不得进入
    unclaimed 宽限；口径与 queue_starve.REASON_NO_TAG_CAPABILITY 同源。

    Issue #5935：``require_broadcast`` 仅池/非定向语境为 True；定向 claim 传 False，
    此时不产生 ``broadcast_disabled``（定向认领不受开关影响，避免反向假信号）。
    Issue #6719：显式集合（``engine_ids`` 非空的非定向池任务）不属于定向语境，归因
    同样开启广播探测；广播关闭引擎若仍有空槽归 ``broadcast_disabled``，全部满载归
    ``all_busy``。

    ``repo_key`` / ``task_user_id`` 用于 scope 判定，必须由调用方透传，保证分类口径与
    实际认领/判决一致。Lock contract：调用方已持有 db_lock。

    ``facts_cache``：调用方已逐引擎采集过 ``_engine_facts`` 时以 ``{eid: facts}`` 传入，
    聚合归因复用而非重采（Issue #4471 CS4-23）。
    """
    if not engine_ids:
        return "physically_unreachable"
    _physical = []
    _tag_capable = False
    _usable = []
    _broadcast_off = []
    _backend_blocked = False
    for _eid in engine_ids:
        if facts_cache is not None and int(_eid) in facts_cache:
            _f = facts_cache[int(_eid)]
        else:
            try:
                _f = _engine_facts(c, _eid, pool_tag, repo_key, task_user_id,
                                   require_broadcast=require_broadcast)
            except Exception:
                _f = None
        if not _f or not _f["physical"]:
            continue
        _physical.append(int(_eid))
        if _f["tag_ok"]:
            _tag_capable = True
        if not _f["backend_ok"]:
            _backend_blocked = True
            continue
        if not (_f["tag_ok"] and _f["scope_ok"]):
            continue
        if require_broadcast and not _f["broadcast_ok"]:
            _broadcast_off.append(int(_eid))
            continue
        _usable.append(int(_eid))
    if not _physical:
        return "physically_unreachable"
    if not _tag_capable:
        return "tag_map_empty"
    if not _usable:
        if _broadcast_off:
            if any(_engine_has_free_slot(c, _eid) for _eid in _broadcast_off):
                return "broadcast_disabled"
            return "all_busy"
        return "backend_degraded" if _backend_blocked else "capability_mismatch"
    for _eid in _usable:
        if _engine_has_free_slot(c, _eid):
            return "unclaimed"
    return "all_busy"
def _classify_unclaimed_engine_reason(c, eid, pool_tag: str = "", repo_key: str = "",
                                      task_user_id=0, *, require_broadcast: bool = True,
                                      facts: dict | None = None) -> str:
    """单引擎「无人认领」归因，与 ``_classify_unclaimed_reason`` 同源。

    聚合分类只给出整池的第一命中桶，混合池（一仓满载、一仓能力不符）无法在
    failure_info 里区分到引擎；这里逐引擎复用同一份 ``_engine_facts`` 事实，
    供失败体带 per-engine reason。调用方已采集过 facts 时通过 ``facts`` 传入，
    避免重复采集。Lock contract：调用方已持有 db_lock。
    """
    if facts is not None:
        _f = facts
    else:
        try:
            _f = _engine_facts(c, eid, pool_tag, repo_key, task_user_id,
                               require_broadcast=require_broadcast)
        except Exception as _e:
            log.warning(f"engine facts collection failed eid={eid}: {_e}")
            return "facts_unavailable"
    if not _f or not _f["physical"]:
        return "physically_unreachable"
    if not _f["backend_ok"]:
        return "backend_degraded"
    if not _f["tag_ok"]:
        return "tag_map_empty"
    if not _f["scope_ok"]:
        return "capability_mismatch"
    if require_broadcast and not _f["broadcast_ok"]:
        return ("broadcast_disabled" if _engine_has_free_slot(c, int(eid))
                else "all_busy")
    return "unclaimed" if _engine_has_free_slot(c, int(eid)) else "all_busy"


def _record_task_pool_tag_empty(pool_tag: str, repo_key: str,
                                reason: str = "tag_map_empty") -> None:
    """Issue #7400：映射空集指标——判死/收敛各计一次，埋点异常不阻断 sweeper。"""
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_pool_tag_empty(pool_tag, repo_key, reason)
    except Exception:  # noqa: BLE001 - 观测失败不得影响判死
        return


_UNCLAIMED_REASON_TEXT = {
    "all_busy": "池内引擎全部满载（all_busy）",
    "backend_degraded": "池内引擎后端健康降级（backend_degraded）",
    "broadcast_disabled": "引擎已关闭广播、未作为广播候选被认领（broadcast_disabled）",
    "capability_mismatch": "池内引擎能力标签/scope 不匹配（capability_mismatch）",
    "tag_map_empty": "池内不存在任何绑定该标签的引擎（tag_map_empty）",
    "physically_unreachable": "池内引擎物理不可达（physically_unreachable）",
    "unclaimed": "池内引擎空闲但无 claimer 认领（unclaimed）",
}


def _fail_task_pool_unclaimed(c, task_id: str, engine_ids: list, pool_tag: str = "",
                              waited_seconds: int = 0, note: str = "",
                              repo_key: str = "", task_user_id: int = 0,
                              explicit: bool = False,
                              *, require_broadcast: bool = True):
    """Issue #1487/#3635：池内引擎可达但超过硬窗口仍无人认领 → 诚实失败。

    与 _fail_task_pool_unreachable 的区别：**引擎是好的**，只是没有引擎来领
    （引擎进程没跑、被更高优先级任务占满、或本机 claimer 未覆盖该 tag）。
    因此不能复用「全部不可达 + 四分类」文案——那会把可达引擎误报成离线。
    Issue #3635 把原因细分为 all_busy / capability_mismatch / physically_unreachable / unclaimed。
    Issue #5935 增 broadcast_disabled；定向语境（require_broadcast=False）不产生该桶。
    """
    from datetime import datetime, timezone
    _names = []
    _engine_details = []
    _facts_cache = {}
    for _eid in engine_ids:
        _facts = None
        _name = ""
        try:
            _facts = _engine_facts(c, _eid, pool_tag, repo_key, task_user_id,
                                   require_broadcast=require_broadcast)
            _name = (_facts or {}).get("name") or ""
        except Exception:
            _facts = None
        _facts_cache[int(_eid)] = _facts
        if not _name:
            try:
                c.execute("SELECT name FROM agent_runtimes WHERE id=?", (int(_eid),))
                _r = c.fetchone()
                if _r and _r[0]:
                    _name = _r[0]
            except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
                pass
        if _name:
            _names.append(_name)
        try:
            _eid_bucket = _classify_unclaimed_engine_reason(
                c, _eid, pool_tag, repo_key, task_user_id,
                require_broadcast=require_broadcast, facts=_facts)
        except Exception:
            _eid_bucket = "unclassified"
        _engine_details.append(
            _engine_failure_detail(c, _eid, _name, _eid_bucket, _facts))
    _label = ', '.join(_names) or ', '.join(str(x) for x in engine_ids)
    _bucket = _classify_unclaimed_reason(c, engine_ids, pool_tag,
                                         repo_key=repo_key, task_user_id=task_user_id,
                                         require_broadcast=require_broadcast,
                                         facts_cache=_facts_cache)
    if _bucket == "tag_map_empty":
        _record_task_pool_tag_empty(pool_tag, repo_key, _bucket)
    _bucket_text = _UNCLAIMED_REASON_TEXT.get(_bucket, _bucket)
    if explicit and _bucket == "unclaimed":
        _bucket_text = "指定引擎集合内引擎空闲但无 claimer 认领（unclaimed）"
    if explicit and _bucket == "tag_map_empty":
        _bucket_text = "指定引擎集合内没有任何引擎具备该标签能力（tag_map_empty）"
    if explicit and _bucket == "broadcast_disabled":
        _bucket_text = (
            "指定引擎集合内引擎均已关闭广播（broadcast_enabled=0），集合仍可被这些引擎认领"
            "但未被认领（broadcast_disabled）")
    _lead = (f"指定引擎集合（{len(engine_ids)} 台）" if explicit
             else f"绑定的 {len(engine_ids)} 台引擎")
    _reason = (f"{_lead}（{_label}）在 {waited_seconds}s 内未被认领，"
               f"原因={_bucket_text}，任务停止派发"
               f"{'，标签=' + pool_tag if pool_tag else ''}（Issue #3635 排队超时安全网）")
    if _bucket == "broadcast_disabled":
        _reason += ("；请打开这些引擎的广播开关（broadcast_enabled=1）、改绑参与广播的引擎，"
                    "或确认集合内引擎的 claimer 是否在拉取")
    if note:
        _reason += f"；{note}"
    _failure_info = {
        "error_type": "UnclaimedError", "phase": "claim",
        "error_code": _bucket, "retryable": False,
        "suggested_action": ("enable_broadcast_or_check_claimer"
                             if explicit else "enable_broadcast_or_rebind")
        if _bucket == "broadcast_disabled" else "manual_intervention",
        "engines": _engine_details,
    }
    _fail_task_with_reason(c, task_id, _reason, "",
                           log_msg=f"task {task_id} failed: bound engines {engine_ids} never claimed "
                                   f"within {waited_seconds}s ({_bucket}, Issue #1487)",
                           failure_info=_failure_info)


def _fail_task_pool_unhealthy(c, task_id: str, engine_ids: list, waited_seconds: int,
                              explicit: bool = False):
    """Issue #253 改动3（方案 A）：绑定引擎物理可达但健康分不足 → 限时等待超时后诚实失败。

    _check_stale_queued_tasks 在 120s 窗口耗尽时调用。替代原"无限等待"死区
    （引擎活着但低分：健康分门禁拦它认领 + 可达即不撕证 = 永久 queued）。

    Lock contract：同 _fail_task_pool_unreachable，调用方已持有 db_lock。
    """
    _names = []
    _engine_details = []
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_healthy
    except Exception:
        _is_healthy = None
    for _eid in engine_ids:
        _name = ""
        try:
            c.execute("SELECT name FROM agent_runtimes WHERE id=?", (int(_eid),))
            _r = c.fetchone()
            if _r and _r[0]:
                _name = _r[0]
        except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
            pass
        if _name:
            _names.append(_name)
        if _is_healthy is not None:
            try:
                _health_bucket = "healthy" if _is_healthy(int(_eid)) else "unhealthy"
            except Exception:
                _health_bucket = "unknown"
        else:
            _health_bucket = "unknown"
        _engine_details.append(
            _engine_failure_detail(c, _eid, _name, _health_bucket, None))
    _name_str = ', '.join(_names) or ', '.join(str(x) for x in engine_ids)
    _lead = (f"指定引擎集合（{len(engine_ids)} 台）不可用"
             if explicit else f"绑定的 {len(engine_ids)} 台引擎")
    _reason = (f"{_lead}（{_name_str}）在线但健康分不足，"
               f"等待 {waited_seconds}s 未恢复，任务停止派发（grape#253）")
    _failure_info = {
        "error_type": "UnhealthyError", "phase": "claim",
        "error_code": "unhealthy", "retryable": False,
        "suggested_action": "manual_intervention",
        "engines": _engine_details,
    }
    _fail_task_with_reason(
        c, task_id, _reason, "",
        log_msg=f"task {task_id} failed: pool engines {engine_ids} unhealthy "
                f"after {waited_seconds}s wait (grape#253)",
        failure_info=_failure_info)


def _check_pool_has_healthy(engine_ids: list) -> bool:
    """检查 pool_engine_ids 中是否有健康分达标的引擎（Issue #134 扩展）。

    与 _check_pool_engines_reachable 的区别：
    - reachable 只看物理可达性（在线/能力/scope/槽位），不看健康分
    - has_healthy 只看健康分，用于区分「低分等待」与「物理不可达」两条判死路径

    返回 True = 池中有健康引擎，低分引擎应被 claim_by_tag 挡住
    返回 False = 池中全不健康（不降级改派全局池）：物理可达者在
    _check_stale_queued_tasks 的限时窗口到点后诚实失败，物理不可达者直接失败
    """
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_engine_healthy
    except Exception:
        return True
    for eid in engine_ids:
        try:
            if _is_engine_healthy(eid):
                return True
        except Exception:
            continue
    return False


def get_execution_mode() -> str:
    """返回当前执行模式：env 优先，其次 meta 表。"""
    _m = os.environ.get("DEVOPS_EXECUTION_MODE", "")
    if _m:
        return _m
    try:
        from src.domains.mgmt.public import get_meta_value
        _m = get_meta_value("execution_mode") or ""
    except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
        pass
    return _m or _DEFAULT_MODE


def set_execution_mode(mode: str):
    """设置执行模式（落 meta 表，运维可改键值；读取实时生效，无需重启）。"""
    try:
        from src.domains.mgmt.public import set_meta_value
        set_meta_value("execution_mode", mode)
        log.info(f"execution_mode set to {mode}")
    except Exception as e:
        log.warning(f"set_execution_mode failed: {e}")


def runtime_credential_id(runtime_id: int):
    """按 runtime_id 反查引擎宿主 credential_id；查不到返回 None。

    credential_id=0 → 本机引擎（服务器装着该 CLI）；>0 → 远端 worker 承载的引擎。
    """
    if not runtime_id:
        return None
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        return (row[0] or 0) if row else None
    except Exception:
        return None


_RUNTIME_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

from src.kernel.config import get_task_recover_stale_seconds as _get_recover_stale_cfg
_TASK_RECOVER_STALE_SECONDS = _get_recover_stale_cfg()


def _parse_reap_task_env(raw, task_id: str = "") -> dict | None:
    """回读 agent_tasks.env_extra 供回收阈值使用（enc:v1 信封）。

    Issue #2423 起该列以加密信封落库，直接 json.loads 必失败；#5165 C-1 的
    任务级档位对现网行就永远不可见。这里走统一解密入口（与 get_task 同口径）：
    明文脏值只告警不回写（回收循环持有写事务，嵌套自愈会放大锁），解不开回
    None，由调用方退回 agent_type 口径。
    """
    if isinstance(raw, dict):
        return raw or None
    if not raw or not isinstance(raw, str):
        return None
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        env = decrypt_env_extra(raw, task_id=task_id, plaintext_policy="report")
        return env if isinstance(env, dict) and env else None
    except Exception as e:
        log.warning(f"reap_stale_runtimes: decrypt env_extra failed "
                    f"task={task_id}: {e}")
        return None


def _recover_cutoff_for_agent(agent_type: str,
                              task_env: dict | None = None) -> str:
    """Issue #516 M1 / #5165：running 任务回收阈值与 worker 档位看门狗同源。

    worker 侧任务超时已由 ``timeout_policy.resolve_policy`` 按 skill 档位派生
    （standard/long/xlong/max），服务端若仍用固定阈值或旧的 agent_type 口径回收
    running 任务，会在 worker 本地仍在执行时重派 → 双跑，也会与档位割裂。
    此处以同一 ``resolve_policy`` 解析该 agent 的超时上限，再加固定余量
    （对齐旧部署约定 TASK_RECOVER_STALE_SECONDS >= worker 超时）。
    ``task_env`` 传任务自身的 env（agent_tasks.env_extra）：autopilot 等任务级
    注入（如 RUNTIME_TIMEOUT_TIER=max）在 worker 侧生效，回收侧必须看到同一
    份 env 才能算出同一阈值，否则 max 任务在 3600s 被回炉、本地却跑到 7200s。
    解析失败回退旧固定阈值（行为不回退）。
    """
    _grace = max(_TASK_RECOVER_STALE_SECONDS - _WORKER_TASK_TIMEOUT_DEFAULT, 0)
    try:
        from src.domains.runtime.engine.timeout_policy import resolve_policy
        _at = (agent_type or "").strip().lower()
        _task: dict = {"agent_type": _at, "skill": _at}
        if isinstance(task_env, dict) and task_env:
            _task["env"] = {str(k): str(v) for k, v in task_env.items()
                            if v is not None}
        _policy = resolve_policy(task=_task)
        _to = float(_policy["task_timeout"])
        return (datetime.now(timezone.utc) - timedelta(seconds=_to + _grace)).isoformat()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(seconds=_TASK_RECOVER_STALE_SECONDS)).isoformat()

from src.kernel.config import get_runtime_task_timeout as _get_runtime_task_timeout_cfg
_WORKER_TASK_TIMEOUT_DEFAULT = _get_runtime_task_timeout_cfg()
if _TASK_RECOVER_STALE_SECONDS < _WORKER_TASK_TIMEOUT_DEFAULT:
    log.warning(
        f"Config coupling risk: TASK_RECOVER_STALE_SECONDS={_TASK_RECOVER_STALE_SECONDS}s < "
        f"RUNTIME_TASK_TIMEOUT={_WORKER_TASK_TIMEOUT_DEFAULT}s — running tasks may be re-dispatched "
        f"before worker local timeout, causing double execution (Issue #259)"
    )


def _runtime_timeout_env_kv() -> dict:
    """Issue #470 / #5165：enqueue 不再下发任务级 ``RUNTIME_TASK_TIMEOUT``。

    Issue #470 曾把全局 ``get_runtime_task_timeout()`` 固定值 setdefault 进
    env_extra。但 Issue #5165 起任务超时改由 worker ``timeout_policy`` 按 skill
    档位（standard/long/xlong/max）派生，该注入会被 ``resolve_policy`` 当作
    「任务级显式覆盖」而钉死四档为同一全局值，导致档位倍率对任务超时失效。
    故此处返回空 dict：保留调用点与 #470 seam 稳定，实际档位由 worker 派生；
    部署级 os.environ / 用户 env_extra 显式设置仍最高优先（不乘档位）。
    """
    return {}


def _remote_runtime_ready(runtime_id: int) -> bool:
    """远端引擎是否可用：引擎 status=online、last_seen 新鲜、凭据未吊销。

    心跳间隔 15s，失联 > _RUNTIME_STALE_SECONDS 视为不可用（防 auto 模式任务卡 queued）。
    """
    try:
        from src.domains.runtime.engine.health import parse_dt
        now = time.time()
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status, last_seen_at, credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        if not row:
            return False
        engine_status, last_seen_at, cid = row
        if (engine_status or "") != "online":
            return False
        ts = parse_dt(last_seen_at)
        if ts is not None and now - ts > _RUNTIME_STALE_SECONDS:
            return False
        if cid:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT status FROM runtime_credentials WHERE id=?", (cid,))
                cred = c.fetchone()
            if cred and cred[0] != "active":
                return False
        return True
    except Exception as e:
        log.warning(f"runtime_execution_kind: health check failed: {e}")
        return False


def _runtime_claimable_reason_locked(c, runtime_id: int) -> str:
    """Issue #4742：定向任务（chat 类）目标引擎「当前可认领」判定（与 claim 侧同一把尺子）。

    尺子 = claim()/claim_by_tag() 对引擎的闸门序列（#1487/#3928 收敛后口径）：
    engine_health_ok（唯一真源）→ probe_status ∈ {ok,pending,''} → backend_health.claim_allowed
    （熔断/半开/session 闸门）→ 远端凭据 active。与 _check_pool_engines_reachable 的
    引擎级闸门一致，但不判 tag 能力/scope——定向 claim（WHERE runtime_id=?）本就不判
    这两项，多判会把「实际可认领」误拒成不可入队（send 侧复刻 #1487 病根）。

    reason 词表与 _claim_reject_reason 同源（指标标签基数有界），另含
    engine_not_found / credential_inactive / backend_blocked。

    Lock contract：调用方必须已持有 db_lock（同 _check_pool_engines_reachable）。
    返回 '' = 可认领；否则返回固定 reason 枚举。
    """
    try:
        c.execute("SELECT status, healthy, probe_status, last_seen_at, credential_id, installed "
                  "FROM agent_runtimes WHERE id=?", (int(runtime_id or 0),))
        r = c.fetchone()
    except Exception:
        return "engine_not_found"
    if not r:
        return "engine_not_found"
    from src.domains.runtime.engine.health import engine_health_ok as _health_ok_fn
    if not _health_ok_fn(r[4] or 0, r[0], r[1], r[5], r[3],
                         stale_seconds=_RUNTIME_STALE_SECONDS):
        return _claim_reject_reason(r[2] or "", r[4] or 0, r[5], r[1])
    _probe = (r[2] or "").strip().lower()
    from src.domains.runtime.engine.health import probe_status_allows_claim as _allows_claim2
    if (r[4] or 0) and not _allows_claim2(_probe):
        return _claim_reject_reason(_probe, r[4] or 0, r[5], r[1])
    try:
        from src.domains.runtime.engine import backend_health as _bh4742
        if not _bh4742.claim_allowed(int(runtime_id or 0), cursor=c):
            return "backend_blocked"
    except Exception as _swallow_e:
        log.warning(f"_runtime_claimable_reason_locked: swallowed exception: {_swallow_e}")
        _record_swallowed("service._runtime_claimable_reason_locked")
    if r[4]:
        try:
            c.execute("SELECT status FROM runtime_credentials WHERE id=?", (r[4],))
            cred = c.fetchone()
            if cred and (cred[0] or "") != "active":
                return "credential_inactive"
        except Exception as _swallow_e:
            log.warning(f"_runtime_claimable_reason_locked: swallowed exception: {_swallow_e}")
            _record_swallowed("service._runtime_claimable_reason_locked")
    return ""


def chat_target_claimable_reason(runtime_id: int) -> str:
    """Issue #4742：chat 入队前可认领判据（send/send/stream 共用；#3635 同源复用）。

    返回 '' = 可入队；否则返回 reason（不入队，send 返回可读错误/可重试状态，
    而不是 queued:true 后静默等待）。本函数是「入队侧可认领」唯一判据真源：
    _check_stale_queued_tasks 的空绑定 chat 收敛段与 #3635 的 sweep/claim 改造
    均复用同一把尺子（_runtime_claimable_reason_locked），不另立第二套逻辑。
    """
    with db_lock:
        return _runtime_claimable_reason_locked(_rt_db.cursor(), runtime_id)


def runtime_execution_kind(runtime_id: int, credential_id=None) -> str:
    """返回该任务的有效执行通道（auto 语义下的推导 / 强制模式直接生效）：

    ``credential_id``：调用方已查过的宿主 credential_id 可直接传入，避免同请求
    重复执行 ``runtime_credential_id`` 查询（None=未提供，按 runtime_id 现查）。

    - 全局显式 direct/queue_remote → 直接返回该强制值（向后兼容；历史遗留
      queue_local 已废除，归为 direct 本机执行）
    - auto 下按绑定引擎宿主推导：
      - credential_id == 0  → 本机引擎（服务器装着的 CLI）        → EXEC_MODE_DIRECT
      - credential_id >  0  → 远端 worker 承载的引擎             → EXEC_MODE_REMOTE
      - runtime_id=0 / 查不到（未绑定）→ EXEC_MODE_DIRECT（本机默认，见 §3.6）
    - auto 下远端引擎失联/凭据吊销 → 降级本机 direct 兜底（避免任务卡 queued）
    """
    mode = get_execution_mode()
    if mode != EXEC_MODE_AUTO:
        if mode == "queue_local":
            return EXEC_MODE_DIRECT
        return mode
    cid = runtime_credential_id(runtime_id) if credential_id is None else credential_id
    if cid is None:
        return EXEC_MODE_DIRECT
    if cid > 0:
        if _remote_runtime_ready(runtime_id):
            return EXEC_MODE_REMOTE
        log.warning(f"runtime_execution_kind: runtime_id={runtime_id} 远端引擎不可用，降级本机 direct")
        return EXEC_MODE_DIRECT
    return EXEC_MODE_DIRECT

_TASK_COLUMNS = (
    "id, agent_session_id, runtime_id, event_seq, issue_id, repo_key, agent_type, skill, "
    "skill_id, skill_allow_user, "
    "prompt, cwd, runtime_session_id, event_type, account, user_id, repo_gitcode_token, "
    "user_gitcode_token, "
    "env_extra, skill_files, server_url, sandbox_server_url, issue_session_id, project_info_files, project_info_meta, "
    "knowledge_files, project_info_file_urls, knowledge_file_urls, attachments, attempts, pool_agent_type, affinity_runtime_id, pool_tag, pool_engine_ids, "
    "pool_engine_uids, pool_selector, engine_uid, engine_name_snapshot, "
    "pool_engine_source, pool_explicit, engine_priorities, "
    "status, stream_ended, self_reported, pending_since, "
    "exit_code, result_text, errors, stderr, "
    "usage_json, started_at, completed_at, created_at, "
    "trace_context, "
    "event_seq_unmapped, "
    "sandbox_local_seq, seq_domain_mismatch"
)

from src.kernel.task_states import (  # noqa: E402
    ACTIVE_TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
)

TASK_TERMINAL_STATUSES = TERMINAL_TASK_STATUSES
TASK_ACTIVE_STATUSES = ACTIVE_TASK_STATUSES
TASK_PENDING_SELF_REPORT = "pending_self_report"
from src.domains.runtime.engine.worker_capacity import (  # noqa: E402
    SLOT_OCCUPYING_STATUSES as _SLOT_OCCUPYING_STATUSES,
    worker_verdict as _worker_verdict,
)
TASK_TIMEOUT_FAILED = "timeout_failed"
TASK_BLOCKED = "blocked"

_TASK_COLUMNS_LIST = [c.strip() for c in _TASK_COLUMNS.split(",")]
_STATUS_VIEW_COLUMNS = (
    "id", "status", "result_text", "exit_code", "errors",
    "created_at", "started_at", "completed_at",
)

_TASK_SIGNAL_COLUMNS = ("stream_ended", "self_reported")

_TABLE_COLS_CACHE: dict = {}
_TABLE_COLS_CACHE_DB_ID = id(db)


_pool_skip_log_cache: dict = {}
_POOL_SKIP_LOG_INTERVAL = 60.0


def _log_pool_skip_once(task_id, runtime_id: int, allowed):
    """记录一次「引擎被 pool 名单挡在门外」的取证日志（每 task+engine 60s 至多一条）。"""
    key = (task_id, runtime_id)
    now = time.time()
    try:
        if _pool_skip_log_cache.get(key, 0.0) + _POOL_SKIP_LOG_INTERVAL > now:
            return
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    _pool_skip_log_cache[key] = now
    if len(_pool_skip_log_cache) > 1000:
        _stale = [k for k, v in _pool_skip_log_cache.items() if v + _POOL_SKIP_LOG_INTERVAL < now]
        for k in _stale:
            _pool_skip_log_cache.pop(k, None)
    log.info(f"claim pool filter: engine {runtime_id} not in pool_engine_ids={allowed} "
             f"of task {task_id}, skip (Issue #605)")


_claim_reject_log_cache: dict = {}
_CLAIM_REJECT_LOG_WINDOW_DEFAULT = 600.0


def _claim_reject_window_s() -> float:
    """限流窗口（秒），env `CLAIM_REJECT_LOG_WINDOW_S` 可调，非法值回落 600。"""
    try:
        _w = float(os.environ.get("CLAIM_REJECT_LOG_WINDOW_S", "") or _CLAIM_REJECT_LOG_WINDOW_DEFAULT)
    except Exception:
        return _CLAIM_REJECT_LOG_WINDOW_DEFAULT
    return _w if _w >= 1.0 else _CLAIM_REJECT_LOG_WINDOW_DEFAULT


def _claim_reject_reason(probe_status: str, credential_id: int, installed, healthy,
                         backend_status: str = "", cooldown_gate_passed: bool = False,
                         sandbox_capacity_full: bool = False) -> str:
    """把闸门拒绝归一化成固定原因枚举（日志与指标共用，标签基数有界）。

    Issue #4814：provider 容量满（云沙箱引擎）也是一种认领拒绝，复用本枚举
    ——新增 ``sandbox_capacity``，与既有 ``(runtime, reason)`` 限频 / claim_metrics
    口径一致（标签取值仍为固定集合）。
    """
    if sandbox_capacity_full:
        return "sandbox_capacity"
    _ps = (probe_status or "").strip().lower()
    _bs = (backend_status or "").strip().lower()
    if _ps in ("spawn_failed",):
        return "spawn_failed"
    if _ps in ("failed", "fail"):
        return "probe_failed"
    if _ps == "degraded" and not (credential_id or 0):
        return "degraded_denied"
    if _ps == "model_unreachable":
        return "model_unreachable"
    if _bs in ("degraded", "unavailable"):
        return "backend_degraded" if (_bs == "degraded" and not cooldown_gate_passed) else f"backend_{_bs}"
    if _ps == "pending":
        return "probe_pending"
    if not (credential_id or 0) and not installed:
        return "not_installed"
    if healthy is not None and not bool(healthy):
        return "unhealthy"
    return "no_executor"


def _log_claim_reject_throttled(runtime_id: int, reason: str, detail: str = "") -> None:
    """同 `(runtime_id, reason)` 每窗口 ≤1 条 WARNING（Issue #4219，替换逐候选刷屏）。

    Issue #4814：``reason='sandbox_capacity'`` 是容量满（不是「无可用执行器」），
    文案单独区分，避免排障时把容量问题误读成引擎故障。
    """
    key = (int(runtime_id or 0), str(reason or "unknown"))
    now = time.time()
    window = _claim_reject_window_s()
    ent = _claim_reject_log_cache.get(key)
    if ent is None or (now - float(ent.get("ts") or 0.0)) >= window:
        suppressed = int((ent or {}).get("suppressed") or 0)
        _claim_reject_log_cache[key] = {"ts": now, "suppressed": 0}
        _tail = f", suppressed={suppressed} in last {int(window)}s" if suppressed else ""
        if key[1] == "sandbox_capacity":
            log.warning(f"claim_by_tag: runtime={key[0]} sandbox capacity full "
                        f"(reason={key[1]}{_tail}){detail}, skip claiming")
        else:
            log.warning(f"claim_by_tag: runtime={key[0]} has no verified executor "
                        f"(reason={key[1]}{_tail}){detail}, skip claiming")
    else:
        ent["suppressed"] = int(ent.get("suppressed") or 0) + 1
    if len(_claim_reject_log_cache) > 1000:
        _stale = [k for k, v in _claim_reject_log_cache.items()
                  if float(v.get("ts") or 0.0) + window < now]
        for k in _stale:
            _claim_reject_log_cache.pop(k, None)


def _note_claim_gate_open(runtime_id: int, probe_status: str = "") -> None:
    """闸门放行：清掉该 runtime 的拒绝限流状态，有历史抑制时补 1 条恢复 INFO。

    同时把「降级状态下仍放行认领」计入 `grape_claim_degraded_total`（Issue #4219）——
    这是「可认领但降权」的真实发生量，运维据此判断降级窗口是否在持续。
    """
    _ps = (probe_status or "").strip().lower()
    if _ps == "degraded":
        try:
            from src.kernel.claim_metrics import record_degraded as _rec_deg
            _rec_deg(runtime_id, "soft_probe_fail")
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass
    _keys = [k for k in list(_claim_reject_log_cache.keys())
             if k[0] == int(runtime_id or 0) and k[1] != "sandbox_capacity"]
    for _k in _keys:
        _st = _claim_reject_log_cache.pop(_k, None) or {}
        if int(_st.get("suppressed") or 0) > 0:
            log.info(f"claim_by_tag: runtime={_k[0]} claim gate recovered "
                     f"(reason={_k[1]}, suppressed={int(_st.get('suppressed') or 0)})")


def _engine_claim_capacity_state(cursor, runtime_id: int,
                                capacity_cache: dict | None = None,
                                runtime_row: tuple | None = None) -> tuple[bool, str, str]:
    """云引擎 provider 容量状态：``(blocked, detail, provider_id)``（Issue #4814）。

    fail-open：缺列/查询异常/非 cloud/无 provider 锚/配置缺行 → ``(False, "", "")``。
    Lock contract：调用方已持有 db_lock。

    ``capacity_cache``（QA round-19 CS4-02/CS7-02）：单次 claim/优先级判定内按
    provider 复用容量结果——同 provider 的多个候选引擎只算一次（复用
    ``_release_capacity_pinned_tasks`` 的 ``_block_cache`` 口径）；缓存生命周期
    = 调用方一次判定过程，绝不跨认领共享（在途认领会改变 active）。
    """
    if runtime_row is not None:
        row = runtime_row
    else:
        try:
            row = cursor.execute(
                "SELECT COALESCE(runtime_type,''), COALESCE(runtime_info,'{}') "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        except Exception:
            return False, "", ""
    if not row:
        return False, "", ""
    try:
        from src.domains.runtime.engine import sandbox_capacity as _sc
        provider_id = _sc.provider_id_of(row[1])
        if capacity_cache is not None and provider_id and provider_id in capacity_cache:
            blocked, detail = capacity_cache[provider_id]
            return bool(blocked), detail, provider_id
        blocked, detail = _sc.claim_capacity_block(runtime_id, row[0], row[1])
        if capacity_cache is not None and provider_id:
            capacity_cache[provider_id] = (bool(blocked), detail)
        return bool(blocked), detail, provider_id
    except Exception as _e:  # noqa: BLE001 - 容量判定绝不阻塞认领（fail-open）
        log.warning(f"claim capacity gate failed for runtime {runtime_id}: {_e}")
        return False, "", ""


def _claim_capacity_gate(cursor, runtime_id: int) -> bool:
    """认领准入容量闸：provider 容量满 → True（并记指标 + 限频 WARNING）。

    拒绝原因并入 ``sandbox_capacity``（复用 ``_claim_reject_reason`` /
    ``claim_metrics.record_rejected`` / 每 (runtime, reason) 每窗口 1 条 WARNING）。
    Lock contract：调用方已持有 db_lock。
    """
    blocked, detail, provider_id = _engine_claim_capacity_state(cursor, runtime_id)
    if not blocked:
        return False
    try:
        from src.domains.runtime.engine import sandbox_queue as _sq
        _sq.note_blocked_queue_long(cursor, runtime_id)
    except Exception as _lq:
        log.warning(f"claim capacity gate: queued-long check failed for runtime {runtime_id}: {_lq}")
    try:
        _reason = _claim_reject_reason("", 0, True, True, sandbox_capacity_full=True)
        from src.kernel.claim_metrics import record_rejected as _rec_rej
        _rec_rej(runtime_id, _reason)
        try:
            from src.domains.runtime.engine import sandbox_capacity as _sc
            _sc.note_capacity_rejection(provider_id, runtime_id, detail)
        except Exception as _nr:
            log.debug(f"claim capacity rejection note failed for {runtime_id}: {_nr}")
        _log_claim_reject_throttled(runtime_id, _reason, detail=f", {detail}")
    except Exception as _e:  # noqa: BLE001 - 计数/日志失败不影响「不认领」结论
        log.warning(f"claim capacity gate metric failed for runtime {runtime_id}: {_e}")
    return True


def _claim_park_fragment(cursor, alias: str = "") -> tuple[str, tuple]:
    """Issue #5400：认领候选的「容量预检停放」过滤片段（列缺失/异常 → 空片段）。"""
    try:
        from src.domains.runtime.engine import sandbox_queue as _sq_park
        return _sq_park.claim_park_filter(cursor, alias=alias)
    except Exception as _e:  # noqa: BLE001 - 过滤能力不可用时保持旧行为（fail-open）
        log.debug(f"claim park filter unavailable: {_e}")
        return "", ()


def _pool_filter_allows_uid(c, task_id: str, runtime_id: int) -> bool:
    """Issue #1011 UC-C1：pool 名单 uid 轨等价守卫。

    任务行 pool_engine_uids 非空时，认领引擎（runtime_id 解析出的 engine_uid）
    在 uid 池内 → 放行（即使 pool_engine_ids 镜像缺失/未同步）。uid 池为空
    （selector 模式 / legacy 任务）→ False（不干预，走既有 id 轨判定）。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        row = c.execute(
            "SELECT pool_engine_uids FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        uids_raw = (row[0] or "") if row else ""
        if not uids_raw:
            return False
        allowed_uids = json.loads(uids_raw)
        if not isinstance(allowed_uids, list) or not allowed_uids:
            return False
        urow = c.execute(
            "SELECT engine_uid FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        uid = (urow[0] or "").strip().lower() if urow else ""
        return bool(uid) and uid in [str(u or "").strip().lower() for u in allowed_uids]
    except Exception:
        return False


def _selector_blocks_with_tags(raw: str, tags) -> bool:
    """按已取好的引擎标签快照判定 selector（空/坏 selector → 放行，fail-safe）。"""
    if not raw:
        return False
    try:
        sel = json.loads(raw)
        if not isinstance(sel, dict) or not (sel.get("tags") or []):
            return False
        from src.domains.runtime.engine.engine_select import _selector_match
        return not _selector_match(sel, tags)
    except Exception:
        return False


def _selector_guard_blocks(c, task_id: str, runtime_id: int) -> bool:
    """Issue #1208 claim 第 ③ 级守卫：pool_selector 非空时认领引擎必须满足 selector。

    - 空 selector（None/空串/空 tags）→ False（不干预，legacy/uid 轨零变化）；
    - 引擎 agent_tags 快照（engine_capabilities 含派生冒号行）与 selector
      _selector_match 不命中 → True（调用方 FIFO 跳过 / bound fail-closed）；
    - 守卫异常 fail-safe 放行（不误杀，与既有守卫容错口径一致）。
    统一日志前缀 `claim guard [selector]`。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        row = c.execute("SELECT pool_selector FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        raw = (row[0] or "") if row else ""
        if not raw:
            return False
        from src.domains.runtime.engine.agent_tags import load_engine_tags
        tags = load_engine_tags(c, runtime_id) or set()
        blocked = _selector_blocks_with_tags(raw, tags)
        if blocked:
            log.info(f"claim guard [selector]: engine {runtime_id} "
                     f"tags={sorted(t for t in tags if ':' in t)} mismatch "
                     f"pool_selector={raw} of task {task_id}, skip (Issue #1208)")
        return blocked
    except Exception as e:
        log.warning(f"claim guard [selector] check failed for task {task_id}: {e}")
        return False


_DISK_SKIP_LOG_INTERVAL = 60.0
_disk_skip_log_cache: dict = {}

_DEFAULT_MIN_DISK_AVAIL_BYTES = 2 * 1024 ** 3
_DEFAULT_MIN_INODE_AVAIL = 1000
_DEFAULT_DISK_STALE_SECONDS = 120


def _disk_guard_config() -> dict:
    """磁盘守卫阈值（每次调用读 env，运维调参 ≤1 次 claim 生效）。"""
    def _int(name: str, default: int, minimum: int = 0) -> int:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            return default
        try:
            return max(minimum, int(float(raw)))
        except (TypeError, ValueError):
            return default

    return {
        "min_avail": _int("RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES",
                          _DEFAULT_MIN_DISK_AVAIL_BYTES),
        "min_inode": _int("RUNTIME_CLAIM_MIN_INODE_AVAIL", _DEFAULT_MIN_INODE_AVAIL),
        "stale": _int("RUNTIME_DISK_REPORT_STALE_SECONDS",
                      _DEFAULT_DISK_STALE_SECONDS, minimum=1),
    }


def _parse_disk_reported_at(raw) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _disk_guard_decision(c, task_id: str, runtime_id: int):
    """返回 None=放行，或 ``(reason, host, blocking)``。

    只读判定、不写库、不抛异常（列缺失/迁移未跑 → 返回 None = fail-open）。
    Lock contract：调用方已持有 db_lock。
    """
    row = c.execute(
        "SELECT rc.name, rc.disk_avail_bytes, rc.disk_total_bytes, rc.disk_inode_avail,"
        " rc.disk_inode_total, rc.disk_reported_at, rc.disk_pressure_state"
        " FROM agent_runtimes ar JOIN runtime_credentials rc"
        " ON rc.id=ar.credential_id WHERE ar.id=?", (runtime_id,)).fetchone()
    if not row:
        return None
    name, avail, _total, inode_avail, inode_total, reported, pressure = row
    host = str(name or "").strip() or "unknown"
    if str(pressure or "").strip().lower() == "cleanup_failed":
        return ("cleanup_failed", host, True)
    if avail is None:
        return None
    cfg = _disk_guard_config()
    reported_ts = _parse_disk_reported_at(reported)
    now_ts = time.time()
    if reported_ts is None or (now_ts - reported_ts) > cfg["stale"]:
        return ("stale", host, False)
    try:
        avail_i = int(avail)
    except (TypeError, ValueError):
        return None
    if avail_i < cfg["min_avail"]:
        return ("low_avail", host, True)
    try:
        if inode_avail is not None and inode_total is not None and int(inode_total) > 0:
            if int(inode_avail) < cfg["min_inode"]:
                return ("low_inode", host, True)
    except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
        pass
    return None


def _log_disk_skip_once(task_id, runtime_id: int, reason: str, host: str,
                        blocking: bool):
    """磁盘守卫取证日志（每 task+engine+reason 60s 至多一条，防 claim 轮询刷屏）。"""
    key = (task_id, runtime_id, reason)
    now = time.time()
    try:
        if _disk_skip_log_cache.get(key, 0.0) + _DISK_SKIP_LOG_INTERVAL > now:
            return
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    _disk_skip_log_cache[key] = now
    if len(_disk_skip_log_cache) > 1000:
        _stale = [k for k, v in _disk_skip_log_cache.items()
                  if v + _DISK_SKIP_LOG_INTERVAL < now]
        for k in _stale:
            _disk_skip_log_cache.pop(k, None)
    msg = (f"claim guard [disk]: engine {runtime_id}({host}) reason={reason} "
           f"task {task_id} " + ("reject" if blocking else "fail-open (Issue #4374)"))
    if blocking:
        log.info(msg)
    else:
        log.debug(msg)


def _note_disk_decision(task_id: str, runtime_id: int, decision) -> bool:
    """记账一条磁盘判定并返回是否阻断派发（无判定 → 放行）。

    ``_disk_guard_decision`` 只看引擎/凭据维度，与候选无关；批量预筛按 runtime
    取一次判定，再用本函数为每个被拦候选补指标与取证日志，口径与逐候选守卫一致。
    """
    if not decision:
        return False
    reason, host, blocking = decision
    try:
        from src.kernel.claim_disk_metrics import observe_skip as _observe_skip
        _observe_skip(host=host, reason=reason)
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    _log_disk_skip_once(task_id, runtime_id, reason, host, blocking)
    return bool(blocking)


def _disk_guard_blocks(c, task_id: str, runtime_id: int) -> bool:
    """Issue #4374 claim 第 ⑦ 级守卫：目标节点磁盘容量不足/清理失败 → 拒绝认领。

    - 放行返回 False；拒绝返回 True（调用方 FIFO 跳过 / bound fail-closed）；
    - 守卫自身异常 fail-open（不误杀，与既有守卫容错口径一致）；
    - 命中即计 ``grape_claim_skip_disk_total{host,reason}``（stale 也计数，便于
      观察旧 worker 覆盖进度，但不阻断派发）。
    Lock contract：调用方已持有 db_lock。
    """
    try:
        return _note_disk_decision(
            task_id, runtime_id, _disk_guard_decision(c, task_id, runtime_id))
    except Exception as e:
        log.debug(f"claim guard [disk] check failed for task {task_id}: {e}")
        return False


def _check_pool_selector_reachable(selector: dict, tag: str, repo_key: str = "",
                                   task_user_id: int = 0,
                                   repo_set_cache: dict | None = None) -> bool:
    """Issue #1208：selector 可达性 = 有引擎满足 selector 且物理可达（#259 同一把尺子）。

    尺子与 _check_pool_engines_reachable 完全一致：在线 + 心跳新鲜 + healthy +
    probe 正常 + 有 tag 能力 + scope 匹配；引擎集合按 selector 圈（不读名单列）。
    满槽不算不可达（Issue #306 同语义）。
    ``repo_set_cache`` 透传给 _engine_scope_ok（调用轮共享，逐任务扫描方必须在任务
    循环外建一次，锁内只查表）。
    Lock contract：调用方必须已持有 db_lock。
    """
    if not selector or not (selector.get("tags") or []):
        return False
    from src.domains.runtime.engine.engine_select import _selector_match
    from src.domains.runtime.engine.agent_tags import load_engine_tags
    try:
        c = db.cursor()
        c.execute("SELECT id, status, healthy, probe_status, last_seen_at, credential_id "
                  "FROM agent_runtimes")
        if repo_set_cache is None:
            repo_set_cache = {}
        from src.domains.runtime.engine.health import probe_status_allows_claim as _probe_allows_claim
        for rid, status, healthy, probe, last_seen, cred_id in c.fetchall():
            if (status or "") != "online":
                continue
            _ls = last_seen or ""
            if _ls:
                from src.domains.runtime.engine.health import parse_dt as _parse_dt
                _ts = _parse_dt(_ls)
                if _ts is not None and time.time() - _ts > _RUNTIME_STALE_SECONDS:
                    continue
            else:
                continue
            if (healthy if healthy is not None else 0) != 1:
                continue
            if not _probe_allows_claim(probe):
                if not ((probe or "") == "degraded" and not (cred_id or 0)):
                    continue
            try:
                from src.domains.runtime.engine import backend_health as _bh_sel
                if not _bh_sel.claim_allowed(rid, cursor=c):
                    continue
            except Exception as _swallow_e:
                log.warning(f"_check_pool_selector_reachable: swallowed exception: {_swallow_e}")
                _record_swallowed("service._check_pool_selector_reachable")
            if not _selector_match(selector, load_engine_tags(c, rid)):
                continue
            c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                      "AND (tag=? OR tag='all') LIMIT 1", (rid, tag))
            if not c.fetchone():
                continue
            if not _engine_scope_ok(c, rid, repo_key=repo_key, task_user_id=task_user_id,
                                    repo_set_cache=repo_set_cache):
                continue
            return True
    except Exception as e:
        log.warning(f"_check_pool_selector_reachable failed: {e}")
    return False


def _selector_candidate_engine_ids(selector: dict, tag: str, repo_key: str = "",
                                   task_user_id: int = 0,
                                   repo_sets: dict | None = None) -> list:
    """selector 轨圈出的候选引擎 id 列表（``selector_candidate_engines`` 单一入口）。

    供 ``_classify_selector_unclaimed_reason`` 与 Issue #5470 容量宽限的释放速率统计
    复用同一把尺子，避免两处重复调用导致漂移。``repo_sets`` 透传（调用轮共享缓存）。
    Lock contract：调用方已持有 db_lock。
    """
    from src.domains.runtime.engine.engine_select import selector_candidate_engines
    _matched, _ = selector_candidate_engines(
        selector, tag or "", repo_key=repo_key, user_id=task_user_id,
        repo_sets=repo_sets)
    return [m.get("runtime_id") for m in _matched if m.get("runtime_id")]


def _classify_selector_unclaimed_reason(c, selector: dict, tag: str, repo_key: str = "",
                                        task_user_id: int = 0,
                                        repo_sets: dict | None = None) -> str:
    """Issue #5360：selector 轨复用 id 轨 ``_classify_unclaimed_reason`` 同一把尺子。

    先按 selector 圈出候选引擎（selector/role/健康/scope/能力与认领同尺），再交给
    ``_classify_unclaimed_reason`` 分类；调用方仅对 ``unclaimed`` 给宽限，
    all_busy / capability_mismatch / physically_unreachable 保持既有口径立即判死。
    ``repo_sets`` 透传（调用轮共享缓存）。
    Lock contract：调用方已持有 db_lock。
    """
    _ids = _selector_candidate_engine_ids(
        selector, tag or "", repo_key=repo_key, task_user_id=task_user_id,
        repo_sets=repo_sets)
    return _classify_unclaimed_reason(
        c, _ids, tag or "", repo_key=repo_key, task_user_id=task_user_id)


def _pool_tag_capability_empty(c, tag: str) -> bool:
    """Issue #7400：tag→引擎映射空集判定（与 queue_starve.REASON_NO_TAG_CAPABILITY 同尺）。

    整张能力表没有任何启用行属瞬态（历史引擎只登记 role_tags、能力表尚未回填），
    按「有映射」处理，不误归空集；查询异常同样 fail-open。
    Lock contract：调用方已持有 db_lock。
    """
    _tag = (tag or "").strip()
    if not _tag:
        return False
    try:
        c.execute("SELECT COUNT(*) FROM engine_capabilities WHERE enabled=1")
        _row = c.fetchone()
        if int((_row[0] if _row else 0) or 0) <= 0:
            return False
        c.execute("SELECT 1 FROM engine_capabilities ec "
                  "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
                  "WHERE ec.enabled=1 AND (ec.tag=? OR ec.tag='all') LIMIT 1", (_tag,))
        return c.fetchone() is None
    except Exception as e:  # noqa: BLE001 - 探测失败不归空集（fail-open）
        log.debug(f"_pool_tag_capability_empty probe failed tag={_tag}: {e}")
        return False


def _fail_task_selector(c, task_id: str, reason: str):
    """Issue #1208：selector 任务判死（配置死/瞬时死文案分流，单函数封装）。

    与 _fail_task_pool_unreachable 同语义（宁失败不跑飞，保留 pool_selector，
    同步事件终态），reason 由 selector_enqueue_failure_reason 现算（重派不信旧判断：
    redispatch 时重跑即重新校验）。
    Lock contract：调用方必须已持有 db_lock。
    """
    from datetime import datetime, timezone
    _now = datetime.now(timezone.utc).isoformat()
    try:
        c.execute(
            "UPDATE agent_tasks SET status='failed', result_text='', errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status='queued'",
            (reason, _now, task_id))
        if c.rowcount:
            db.commit()
            log.warning(f"task {task_id} failed: selector dead-end (Issue #1208): {reason}")
            c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
            _es = c.fetchone()
            if _es and _es[0]:
                _sync_event_failed(_es[0], reason, completed_at=_now)
    except Exception as _e:
        log.warning(f"_fail_task_selector failed for task {task_id}: {_e}")
        try:
            db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_fail_task_selector: swallowed exception: {_swallow_e}")
            _record_swallowed("service._fail_task_selector")


def _table_columns_if_cached(table: str):
    """只读列缓存：命中返回列集合，未命中返回 None（不触发查询、不进锁）。

    2026-12-01 db_lock 排队事故：claim 前置阶段原来为了读一次「有没有 event_type 列」
    就无条件 `with db_lock:`——而该缓存在进程内早已填好，这次进锁纯属把每次 claim
    都排进进程锁队列（claim 当时占进程锁 33%，锁几乎无空闲）。命中缓存走本函数，
    一次锁都不进；未命中才由调用方进锁查一次。
    """
    from src.kernel import db_registry as _dbr
    if (id(db), _dbr.uses_own_dsn("runtime")) != _TABLE_COLS_CACHE_DB_ID:
        return None
    return _TABLE_COLS_CACHE.get(table)


def _table_columns(table: str) -> set:
    """表实际存在的列（PRAGMA，进程内缓存）。

    迁移动态列后代码兼容未迁移的旧库（如测试库）与已迁移库。

    Lock contract（Issue #259 Optional）：调用方必须已持有 db_lock。
    本函数不再嵌套 with db_lock——生产 db_lock=RLock（可重入，嵌套无碍），
    但测试 monkeypatch 裸 Lock（非重入）时嵌套获取会自死锁。
    PRAGMA 只读 + 进程内缓存，无锁竞争风险。

    2026-10-09 缓存失效修复：测试连跑时 monkeypatch 换 db（真实库 39 列 →
    内存库 38 列），列缓存仍命中旧库清单 → no such column（顺序依赖假红）。
    以 db 对象身份（id()）为缓存键，db 变更即整体失效。
    """
    global _TABLE_COLS_CACHE_DB_ID
    from src.kernel import db_registry as _dbr
    _cache_key = (id(db), _dbr.uses_own_dsn("runtime"))
    if _cache_key != _TABLE_COLS_CACHE_DB_ID:
        _TABLE_COLS_CACHE.clear()
        _TABLE_COLS_CACHE_DB_ID = _cache_key
    _cached = _TABLE_COLS_CACHE.get(table)
    if _cached is not None:
        return _cached
    try:
        _cur = _rt_db.cursor()
        try:
            _cur.execute(f"SHOW COLUMNS FROM {table}")
            _rows = _cur.fetchall()
            _col = {r[0] for r in _rows}
        except Exception:
            _cur.execute(f"PRAGMA table_info({table})")
            _rows = _cur.fetchall()
            _col = {r[1] for r in _rows}
    except Exception:
        _col = set()
    if _col:
        _TABLE_COLS_CACHE[table] = _col
    return _col


def _row_to_dict(row):
    return dict(zip(_TASK_COLUMNS_LIST, row))


def task_skill_allow_user(task: dict | None) -> bool:
    """任务持久化的「按名解析是否允许 user 档」口径（Issue #4040）。

    入队时 ``enqueue_task(allow_user=...)`` 落 ``agent_tasks.skill_allow_user``；
    claim 物化/zip/物化门禁必须沿用同一口径，否则场景任务（False）在 claim
    阶段按默认 True 重新命中同名个人技能，抵消禁个人档的主目标。
    缺列/无值 → **False**（默认安全：只认 repo→official）。历史行由 DDL 默认 1
    读成 True 不受影响；只有「列缺失/值为空」这种真正没有口径的任务才按 False
    处理——个人档永远需要显式开启，与 resolve_skill_id 的默认值同一方向。
    """
    if not task:
        return False
    val = task.get("skill_allow_user")
    if val is None:
        return False
    try:
        return int(val) != 0
    except (TypeError, ValueError):
        return str(val).strip().lower() not in ("", "0", "false", "none")


def _pack_skill_dir(skill_name, skill_path):
    """把技能目录（SKILL.md + references/**）打包为 {rel_path: content}（远端交付，见 skill-delivery-remote.md）"""
    import os as _os
    files = {}
    base = _os.path.dirname(skill_path) if skill_path else ""
    if not base or not _os.path.isdir(base):
        return {skill_name: {}}
    for root, _dirs, names in _os.walk(base):
        for n in names:
            full = _os.path.join(root, n)
            rel = _os.path.relpath(full, base).replace("\\", "/")
            try:
                with open(full, "r", encoding="utf-8") as f:
                    files[rel] = f.read()
            except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                pass
    return {skill_name: files}


def _skill_files_from_zip(zip_bytes: bytes, skill_name: str) -> dict:
    """OBS 模式双写（老 worker 过渡期兼容）：从技能 zip 提取可文本化文件，
    生成与 _pack_skill_dir 相同结构的 skill_files。二进制文件跳过（老 worker 能力边界）。

    （merge 修复：feat/obs-storage 合并 dev 时此函数丢失，补回——老 worker
    兼容通道；OBS 技能本地无目录，skill_files 须从 zip 提取）
    """
    import io as _io
    import zipfile as _zf
    files = {}
    try:
        with _zf.ZipFile(_io.BytesIO(zip_bytes)) as zf:
            sub = {}
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = info.filename.split("/", 1)
                inner = parts[1] if len(parts) == 2 and parts[0] == skill_name else info.filename
                try:
                    sub[inner] = zf.read(info.filename).decode("utf-8")
                except Exception:
                    continue
            if sub:
                files[skill_name] = sub
    except Exception as e:
        log.warning(f"_skill_files_from_zip failed: {e}")
    return files


def _encrypt_env_extra_for_write(env: dict) -> str:
    """env_extra 写入加密（dict → enc:v1 信封）。

    加密失败抛出（入队失败处理）——凭据不允许静默降级为明文落库；
    开发模式（无 cryptography）信封内为明文 JSON（credential_crypto 降级兼容）。
    """
    from src.domains.runtime.engine.env_extra_security import encrypt_env_extra
    return encrypt_env_extra(env)


ENV_EXTRA_REENCRYPT_BATCH_SIZE = 1000
ENV_EXTRA_REENCRYPT_MAX_BATCHES = 10
_ENV_EXTRA_FAILED_IDS_LOG_LIMIT = 20

_ENV_EXTRA_PLAINTEXT_WHERE = (
    "env_extra IS NOT NULL AND env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'")


def _reencrypt_env_extra_batch(*, limit: int = ENV_EXTRA_REENCRYPT_BATCH_SIZE,
                               last_id: str = "") -> dict:
    """加密一批明文 env_extra 行（keyset 分页，失败行保留原值）。

    返回 ``{"rows", "healed", "skipped", "failed", "failed_ids", "last_id"}``；``rows``
    为本批选中行数（0 表示已无明文行）。写通道统一 ``runtime_agent_tasks_write()``
    （#3770 QA 锁序口径）。

    QA #4444 Required-1：回写必须带原值 CAS（``AND env_extra=?``，读到该行时的原文）——
    三库拓扑下 sweep 只持 ``owner_lock("runtime")``，与 ``sync_task_session_token`` 的
    ``db_lock`` + MySQL 命名锁不互斥；无 CAS 时「读旧明文（含旧 token）→ 轮换写入新
    信封（新 token）→ sweep 用旧快照覆盖」会把 env_extra 回退成已作废凭据。rowcount=0
    记 ``heal_skipped``（与 ``heal_env_extra_plaintext_row`` 同一不变量口径），不覆盖新值。
    """
    import json as _json

    from src.domains.runtime.engine.env_extra_security import (
        encrypt_env_extra, record_env_extra_plaintext, runtime_agent_tasks_write)
    healed, skipped, failed, failed_ids = 0, 0, 0, []
    rows: list = []
    with runtime_agent_tasks_write() as db:
        c = db.cursor()
        c.execute(
            "SELECT id, env_extra FROM agent_tasks WHERE " + _ENV_EXTRA_PLAINTEXT_WHERE +
            " AND id > ? ORDER BY id LIMIT ?",
            (last_id, int(limit)))
        rows = c.fetchall()
        for row_id, raw in rows:
            try:
                env = _json.loads(raw)
                if not isinstance(env, dict):
                    raise ValueError("env_extra 不是 JSON 对象")
                sealed = encrypt_env_extra(env)
                c.execute(
                    "UPDATE agent_tasks SET env_extra=? WHERE id=? "
                    "AND env_extra IS NOT NULL AND env_extra<>'' "
                    "AND env_extra NOT LIKE 'enc:v1:%' AND env_extra=?",
                    (sealed, row_id, raw))
                changed = (getattr(c, "rowcount", 0) or 0) > 0
            except Exception:
                failed += 1
                record_env_extra_plaintext("heal_failed")
                if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                    failed_ids.append(str(row_id))
                continue
            if changed:
                healed += 1
                record_env_extra_plaintext("healed")
            else:
                skipped += 1
                record_env_extra_plaintext("heal_skipped")
        db.commit()
    return {
        "rows": len(rows),
        "healed": healed,
        "skipped": skipped,
        "failed": failed,
        "failed_ids": failed_ids,
        "last_id": str(rows[-1][0]) if rows else last_id,
    }


def _count_env_extra_plaintext_rows() -> int:
    """当前明文 env_extra 行数（Gauge 数据源；与验收 SQL 同口径）。"""
    from src.domains.runtime.engine.env_extra_security import runtime_agent_tasks_write
    with runtime_agent_tasks_write() as db:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE " + _ENV_EXTRA_PLAINTEXT_WHERE).fetchone()
    return int(row[0] or 0) if row else 0


def sweep_extend_running_session_tokens(*, ttl: int | None = None,
                                         limit: int = 500,
                                         window_factor: int = 2) -> dict:
    """Issue #6562：运行中任务的会话 token 滑动续期（**不轮换值**）。

    取数口径（QA O-2 后定稿）：**先取运行集合，再问这些 session_key 里哪些即将到期**
    （``expires_at <= now + window_factor×调度间隔``，且 ``revoked_at=0``、未过期）。
    不再先按全局 expires_at 排序截断再求交——那样「已结束但未 purge」的令牌会占住队首，
    每轮取到又被跳过、不推进队尾，运行中的长任务会被饿死（与原 F3 同形）。
    这样：
    - 已结束任务的 token 根本不进候选，不占窗口、也不会被续命；
    - 运行集合无 LIMIT，并发多大都能轮到；
    - 续期只改未撤销行（QA O-1），被 revoke 的令牌不会被复活。

    ``limit`` 参数保留兼容（旧调用方仍在传），当前实现按运行集合分块取数，不再用它截断。
    不需要读 token 明文；正在运行的 shell 持有旧值也继续可用（与 ``renew`` 轮换相反）。
    """
    from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_TTL, extend_session_token
    from src.kernel.ports import tokens as _tokens
    from src.domains.runtime.engine.env_extra_security import runtime_agent_tasks_write

    _ = limit
    _ttl = SESSION_TOKEN_TTL if ttl is None else int(ttl)
    _now0 = int(time.time())
    _interval = _env_int("GRAPE_TOKEN_EXTEND_INTERVAL_SECONDS", 600,
                         why="运行中会话 token 的续期轮询间隔")
    threshold = _now0 + max(60, int(window_factor) * _interval)
    try:
        with runtime_agent_tasks_write() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT id FROM agent_tasks WHERE status IN ('running','dispatched')")
            running = [str(r[0]) for r in cur.fetchall() if r and r[0] is not None]
    except Exception as _re:
        log.warning(f"session token extend sweep: running set read failed: {_re}")
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    if not running:
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    targets: list[str] = []
    _seen: set[str] = set()
    try:
        for _i in range(0, len(running), 200):
            _part = running[_i:_i + 200]
            for _row in _tokens.session_token_list_expiring_for_keys(_part, threshold, now=_now0):
                _k = str(_row[0])
                if _k not in _seen:
                    _seen.add(_k)
                    targets.append(_k)
    except Exception as _le:
        log.warning(f"session token extend sweep: list expiring for keys failed: {_le}")
        return {"tasks": 0, "extended": 0, "failed": 0, "ttl": _ttl}
    extended = failed = 0
    for _key in targets:
        try:
            if extend_session_token(_key, ttl=_ttl):
                extended += 1
            else:
                failed += 1
        except Exception as _e:
            failed += 1
            log.warning(f"session token extend failed for session {_key}: {_e}")
    return {"tasks": len(targets), "extended": extended, "failed": failed, "ttl": _ttl}


def sweep_env_extra_plaintext_rows(
        *, batch_size: int = ENV_EXTRA_REENCRYPT_BATCH_SIZE,
        max_batches: int = ENV_EXTRA_REENCRYPT_MAX_BATCHES) -> dict:
    """周期增量修复（Issue #4444）：有界多批重加密明文行，并刷新当前存量 Gauge。

    - 单轮最多 ``max_batches × batch_size`` 行，避免一次扫描压垮 DB；
    - 加密失败行保留原值，下一周期重试；``remaining`` 反映尚未收敛的行数；
    - QA #4444 Required-2：失败行 id 汇总（≤``_ENV_EXTRA_FAILED_IDS_LOG_LIMIT``）写入
      ``[4444-sweep]`` 日志——告警 ``GrapeEnvExtraPlaintextRows`` 指引值班按该日志定位行，
      只累加计数会让「密钥缺失/脏值」导致的永久失败行没有处置入口；
    - Gauge ``grape_env_extra_plaintext_rows_remaining`` 归零即「1 小时增量为 0」的收敛判据。
    """
    healed, skipped, failed, batches = 0, 0, 0, 0
    failed_ids: list[str] = []
    last_id = ""
    for _ in range(max(1, int(max_batches))):
        batch = _reencrypt_env_extra_batch(limit=batch_size, last_id=last_id)
        batches += 1
        healed += batch["healed"]
        skipped += batch.get("skipped", 0)
        failed += batch["failed"]
        for _fid in batch["failed_ids"]:
            if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                failed_ids.append(_fid)
        if not batch["rows"]:
            break
        last_id = batch["last_id"]
    remaining = _count_env_extra_plaintext_rows()
    try:
        from src.domains.insight.observability import set_env_extra_plaintext_rows
        set_env_extra_plaintext_rows(remaining)
    except Exception as _obs_e:  # noqa: BLE001 - 观测失败不拖垮修复
        log.debug(f"sweep_env_extra_plaintext_rows: 指标刷新失败: {_obs_e}")
    if healed or skipped or failed or remaining:
        log.info(f"[4444-sweep] env_extra re-encrypt: healed={healed} heal_skipped={skipped} "
                 f"kept_failed={failed} batches={batches} remaining={remaining} "
                 f"failed_rows={failed_ids}")
    if failed:
        log.warning(f"[4444-sweep] env_extra 加密失败 {failed} 行，已保留原值（未置 NULL）: "
                    f"rows={failed_ids} —— 需人工介入（密钥/脏值），修好后下周期自动重试")
    return {"batches": batches, "healed": healed, "skipped": skipped, "failed": failed,
            "failed_ids": failed_ids, "remaining": remaining}


def _fn_migrate_env_extra_encryption() -> None:
    """backfill（#2423 移植；口径按 #3770 修正）：存量 env_extra 明文行批量加密（幂等，分批 1000 行）。

    Issue #2423 C3：enqueue_task 曾把凭据明文写入 agent_tasks.env_extra。新写入路径
    已改 enc:v1 信封；本迁移把存量明文行逐行加密。

    Issue #3770 修正两处：
    - 选行口径改为「非空且非 `enc:v1:`」——旧口径 `LIKE '{%'` 会漏掉前导空格等脏值，
      与验收 SQL（`env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'`）不一致；
    - 失败行策略显式化：加密失败**保留原值**（旧实现置 NULL 会静默丢凭据）+ 计数 + 告警行 id，
      留待人工介入；并用 keyset 分页（`id > last_id ORDER BY id`）保证失败行不会被本轮重复选中
      （否则「保留原值」会让批次循环永远选到同一批行）。

    Issue #4444：批处理下沉到 `_reencrypt_env_extra_batch`，由周期任务
    `sweep_env_extra_plaintext_rows` 复用——迁移盖章后新出现的明文行不再只能等重启。

    读取兼容不依赖本迁移：decrypt_env_extra 对存量明文就地自愈/降级解析并节流告警。
    """
    done, batches, failures = 0, 0, 0
    failed_ids: list[str] = []
    last_id = ""
    while True:
        batch = _reencrypt_env_extra_batch(limit=ENV_EXTRA_REENCRYPT_BATCH_SIZE,
                                           last_id=last_id)
        if not batch["rows"]:
            break
        done += batch["healed"]
        failures += batch["failed"]
        for _fid in batch["failed_ids"]:
            if len(failed_ids) < _ENV_EXTRA_FAILED_IDS_LOG_LIMIT:
                failed_ids.append(_fid)
        batches += 1
        last_id = batch["last_id"]
    if done or failures:
        log.info(f"[3770-migrate] env_extra encryption backfill: encrypted={done} "
                 f"kept_failed={failures} batches={batches}")
    if failures:
        log.warning(f"[3770-migrate] env_extra 加密失败 {failures} 行，已保留原值（未置 NULL）: "
                    f"rows={failed_ids} —— 需人工介入（密钥/脏值），修好后重跑 202611220003")


def _collect_server_env(user_id, account, agent_type: str = ""):
    """服务端 DB 系凭据注入（user credentials / 账户 AK-SK），远端 worker 无本地 DB 也生效。

    huawei_cloud AK/SK 注入为 HUAWEICLOUD_SDK_AK / HUAWEICLOUD_SDK_SK 环境变量，
    供 SRE agent (cloud-deploy skill) 通过 hcloud CLI 认证使用。
    codearts AK/SK 注入为 CODEARTS_CLI_AK / CODEARTS_CLI_SK。

    Issue #2423 M0/M1（#2423 移植，凭据安全收敛）：
    - OAuth 身份 provider（gitcode/github）与 plugin:* provider 不再上行 env——
      token/PAT 运行期按需解析（get_task_token 等），OV 凭据走 tk_ 兑换（exec 端点）；
    - 其余 provider 的凭据类键（_KEY/_SK/_SECRET/_TOKEN/_PASSWORD/_PWD/_CREDENTIALS
      命名约定）不再上抬（C3：明文 env_extra 落库根因之一），非 secret 配置键保留。
    - AK/SK 上行收敛仅 sre 可见（0119137e9 语义并入）：非 sre 任务的 huawei_cloud/
      codearts AK/SK 零上行（agent_type 过滤）。
    """
    from src.kernel.scene_custom_env import is_secret_name
    from src.domains.runtime.engine.env_extra_security import OAUTH_IDENTITY_PROVIDERS, is_env_secret_key
    _env_agent_type = (agent_type or "").strip().lower()
    env = {}
    if has_user_id(user_id):
        try:
            from src.domains.mgmt.public import get_credentials
            for c in get_credentials(user_id):
                provider = c.get("provider", "")
                cfg = c.get("config", {})
                if provider == "huawei_cloud":
                    if _env_agent_type == "sre":
                        if cfg.get("ak"):
                            env["HUAWEICLOUD_SDK_AK"] = str(cfg["ak"])
                        if cfg.get("sk"):
                            env["HUAWEICLOUD_SDK_SK"] = str(cfg["sk"])
                    continue
                if provider == "codearts":
                    if _env_agent_type == "sre":
                        if cfg.get("ak"):
                            env["CODEARTS_CLI_AK"] = str(cfg["ak"])
                        if cfg.get("sk"):
                            env["CODEARTS_CLI_SK"] = str(cfg["sk"])
                    continue
                if provider in OAUTH_IDENTITY_PROVIDERS or provider.startswith("plugin:"):
                    continue
                for k, v in cfg.items():
                    if is_env_secret_key(k):
                        continue
                    env[k.upper()] = str(v)
        except Exception:  # noqa: BLE001 - best-effort: optional environment/metadata enrichment
            pass
    return env


_PROJECT_INFO_FILES = ("project-graph.md", "project-capabilities.md", ".metadata.json")


def load_project_info(repo_key: str) -> tuple[dict, dict]:
    """读取服务端权威 project-info（见 multi-issue-isolation-design.md §2.4）。

    返回 (files, meta)：
    - files: {rel_path: content}（project-graph.md / project-capabilities.md / .metadata.json）
    - meta: {last_commit_sha, branches, last_updated, degraded}
    无基线 → (files={}, meta={})。
    """
    if not repo_key:
        return {}, {}
    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.project_info.builder import normalize_project_info_meta
        owner, rname = split_owner_repo(repo_key)

        try:
            from src.domains.runtime.storage import get_storage
            _storage = get_storage()
        except Exception:
            _storage = None
        if _storage is not None:
            files = {}
            from src.domains.mgmt import public as _mgmt_public_kb
            rows = _mgmt_public_kb.baseline_knowledge_files_any(repo_key)
            for fp, ok in rows:
                if fp and ok:
                    fname = os.path.basename(fp)
                    if fname in _PROJECT_INFO_FILES or fname == ".metadata.json":
                        try:
                            data = _storage.read_bytes(ok)
                            if data:
                                files[fname] = data.decode("utf-8", errors="replace")
                        except Exception:
                            continue
            if files:
                meta = {}
                if ".metadata.json" in files:
                    try:
                        meta = json.loads(files[".metadata.json"])
                    except Exception:
                        meta = {}
                meta = normalize_project_info_meta(meta, files)
                files[".metadata.json"] = json.dumps(meta, ensure_ascii=False)
                return files, meta

        from src.kernel.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir(repo_key), "project-info")
        if not os.path.isdir(pi):
            return {}, {}
        files = {}
        for rel in _PROJECT_INFO_FILES:
            p = os.path.join(pi, rel)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        files[rel] = f.read()
                except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                    pass
        meta = {}
        mp = os.path.join(pi, ".metadata.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}
        meta = normalize_project_info_meta(meta, files)
        if files:
            files[".metadata.json"] = json.dumps(meta, ensure_ascii=False)
        return files, meta
    except Exception as e:
        log.warning(f"load_project_info failed for {repo_key}: {e}")
        return {}, {}


def load_project_info_with_obs(repo_key: str) -> tuple[dict, dict]:
    """Issue #95：和 load_project_info 同逻辑，但 files 值改为 {content, obs_key}。

    供 collect_knowledge_files → generate_file_urls 用，不暴露给前端。
    load_project_info 本身不变（repos.py / prompt_builder.py 不受影响）。
    """
    if not repo_key:
        return {}, {}
    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.project_info.builder import normalize_project_info_meta
        owner, rname = split_owner_repo(repo_key)

        try:
            from src.domains.runtime.storage import get_storage
            _storage = get_storage()
        except Exception:
            _storage = None
        if _storage is not None:
            files = {}
            from src.domains.mgmt import public as _mgmt_public_kb
            rows = _mgmt_public_kb.baseline_knowledge_files_any(repo_key)
            for fp, ok in rows:
                if fp and ok:
                    fname = os.path.basename(fp)
                    if fname in _PROJECT_INFO_FILES or fname == ".metadata.json":
                        try:
                            data = _storage.read_bytes(ok)
                            if data:
                                files[fname] = {"content": data.decode("utf-8", errors="replace"), "obs_key": ok}
                        except Exception:
                            continue
            if files:
                meta = {}
                if ".metadata.json" in files:
                    try:
                        meta = json.loads(files[".metadata.json"]["content"])
                    except Exception:
                        meta = {}
                meta = normalize_project_info_meta(meta, files)
                files[".metadata.json"] = {"content": json.dumps(meta, ensure_ascii=False), "obs_key": ""}
                return files, meta

        from src.kernel.repo_key import workspace_repo_dir
        pi = os.path.join(workspace_repo_dir(repo_key), "project-info")
        if not os.path.isdir(pi):
            return {}, {}
        files = {}
        for rel in _PROJECT_INFO_FILES:
            p = os.path.join(pi, rel)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        files[rel] = {"content": f.read(), "obs_key": ""}
                except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                    pass
        meta = {}
        mp = os.path.join(pi, ".metadata.json")
        if os.path.isfile(mp):
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}
        meta = normalize_project_info_meta(meta, files)
        if files:
            files[".metadata.json"] = {"content": json.dumps(meta, ensure_ascii=False), "obs_key": ""}
        return files, meta
    except Exception as e:
        log.warning(f"load_project_info_with_obs failed for {repo_key}: {e}")
        return {}, {}


def warm_knowledge_cache(repo_key: str, agent_type: str = "", issue_id: str = "",
                         scene_id: str = "") -> dict:
    """Issue #2132 B1：知识缓存预热（在线程池中执行，建单侧在时延预算内等待）。

    调 collect_knowledge_files 走一遍三源读取，把 OBS 内容灌进进程内缓存
    （read_with_cache 的 hash 口径）；随后的 run_pipeline 再取同名条目即命中缓存、
    不再打对象存储。失败只返回空 dict 并告警——预热是纯优化，绝不影响建单。
    """
    try:
        return collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=issue_id,
                                       scene_id=scene_id)
    except Exception as e:
        log.warning(f"warm_knowledge_cache({repo_key}) failed: {e}")
        return {}


def collect_knowledge_files(repo_key: str, agent_type: str = "", issue_id: str = "",
                            scene_id: str = "") -> dict:
    """Issue #95：统一过滤知识文件，返回三批 {rel: {content, obs_key}}。

    三源不交叉：
    - load_project_info_with_obs → baseline (source='system')
    - member_files_pi → member (source='manual')
    - agent_knowledge_files → agent (source='agent')

    enqueue_task 和 direct 物化都调此函数，过滤逻辑只写一遍。
    返回 {"project_info": {rel: {content, obs_key}}, "meta": dict, "knowledge": {rel: {content, obs_key}}}
    """
    from src.api.session_store import get_issue_scene
    from src.domains.mgmt.knowledge import member_files_pi, agent_knowledge_files

    _scene_id = scene_id
    if not _scene_id and issue_id:
        try:
            _scene_id, _ = get_issue_scene(repo_key, issue_id)
        except Exception:
            _scene_id = ""
    _inum = _issue_num(issue_id)

    _pif, _pim = load_project_info_with_obs(repo_key)

    try:
        for rel, meta in member_files_pi(repo_key, agent_type, _inum, _scene_id or "").items():
            _pif.setdefault(rel, meta)
    except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
        pass

    _know = {}
    try:
        _know = agent_knowledge_files(repo_key, agent_type=agent_type, issue_num=_inum, scene_id=_scene_id or "")
    except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
        pass

    try:
        from src.domains.mgmt.knowledge import knowledge_entry_limit, record_knowledge_truncation
        _limit = knowledge_entry_limit(repo_key)
        if _limit and len(_know) > _limit:
            record_knowledge_truncation(len(_know) - _limit, repo_key)
            _keep = list(_know.keys())[:_limit]
            _know = {k: _know[k] for k in _keep}
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass

    if issue_id and _inum:
        try:
            with _cursor_for("runtime") as _oc_c:
                _row = _oc_c.execute(
                    "SELECT org_context_snapshot_id FROM issue "
                    "WHERE repo_key=? AND issue_number=?",
                    (repo_key, _inum)).fetchone()
            _snap_id = str((_row or [""])[0] or "")
            if _snap_id and _snap_id != "0":
                from src.domains.mgmt import public as _mgmt_snap

                _snap_files, _snap_missing = _mgmt_snap.load_org_snapshot_files(_snap_id)
                for rel, content in (_snap_files or {}).items():
                    _know[rel] = {"content": content, "obs_key": ""}
                # 已声明但读不到正文的条目必须可见：否则 .org-context/ 静默缺文件。
                if _snap_missing and isinstance(_pim, dict):
                    _pim["context_missing"] = sorted(_snap_missing)
                    log.warning(
                        f"org-context snapshot partial: {len(_snap_missing)} manifest "
                        f"file(s) unreadable snapshot={_snap_id} repo={repo_key} "
                        f"issue={issue_id} missing={sorted(_snap_missing)}")
        except Exception as _e:
            if isinstance(_pim, dict):
                _pim["context_degraded"] = "org_snapshot"
            log.warning(
                f"org-context snapshot read degraded (issue 属 runtime 域，域读失败，"
                f".org-context/ 未注入) repo={repo_key} issue={issue_id} "
                f"route={_domain_route_label('runtime')} target_db=runtime "
                f"pid={os.getpid()} host={_host_label()}: {_e}")

    return {"project_info": _pif, "meta": _pim, "knowledge": _know}


def _obs_gate_failure_reason(skill: str, sid: int, kind: str,
                             detail: dict | None) -> str:
    """Issue #4413 S4：把 OBS 访问失败（denied/upstream/error）与「缺包」分开表述。

    返回文案刻意不含 re-upload 指引——非 404 的存储失败重传无效，应重试并核查
    AK/SK、桶策略与时钟偏移；同时带 `obs_denied` / `obs_upstream` / `obs_error` 标记
    供日志检索。对象键只留在 `obs_op_failed` 日志里，不进入门禁文案/事件失败消息。
    """
    d = detail or {}
    status = d.get("status", "")
    code = d.get("errorCode", "") or "-"
    rid = d.get("requestId", "") or "-"
    marker = {"denied": "obs_denied", "upstream": "obs_upstream"}.get(kind, "obs_error")
    return (f"skill '{skill}' (sid={sid}) materialization source unavailable: "
            f"OBS access failed (non-missing, {marker} op=get "
            f"status={status or 0} errorCode={code} requestId={rid}); "
            f"retry later and check AK/SK, bucket policy and host clock skew")


def verify_skill_materializable(skill: str, skill_id: int = 0, repo_key: str = "",
                                user_id: str | int = "",
                                allow_user: bool = True) -> tuple:
    """Issue #630：技能物化完整性校验（Pipeline enqueue 前门禁）。

    校验「配置了技能」时是否存在可完整物化的内容源（SKILL.md + references）：
      ① skill_id / 名称解析命中 skill 表（resolve_skill_id user→repo→official）；
      ② OBS 对象键（file_path）可读 → worker 端按 sid 整包拉取 zip 物化；
      ③ 本地技能目录完整（validate_skill_dir：SKILL.md + references）；
      ④ sid=0 时允许官方内置包（resolve_official_skill_path，部署随包分发）。
    返回 (ok, reason, sid)。

    空壳技能行（legacy create_skill/迁移注册、file_path 空 + 本地目录无 SKILL.md）
    → (False, ...)，调用方显式阻断派发不静默降级。
    技能未配置（skill 为空）恒 (True, ...)，不误伤未配置场景（Spec 风险表）。
    """
    skill = (skill or "").strip()
    if not skill:
        return True, "skill not configured", 0
    from src.domains.mgmt.public import (
        resolve_skill_id, get_skill_by_id, get_skill_path, get_skill_object_key,
    )
    sid = int(skill_id or 0)
    if not sid:
        try:
            sid = int(resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                       allow_user=allow_user) or 0)
        except Exception:
            sid = 0
    if sid:
        _sk = None
        try:
            _sk = get_skill_by_id(sid)
        except Exception:
            _sk = None
        if not _sk:
            return False, f"skill '{skill}' (sid={sid}) not found or inactive", sid
        _okey = (_sk.get("file_path") or "").strip() or get_skill_object_key(sid)
        _storage_unavailable = False
        _obs_kind = ""
        _obs_detail: dict | None = None
        if _okey:
            _st = None
            try:
                from src.domains.runtime.storage import get_skill_storage
                _st = get_skill_storage()
            except Exception:
                _st = None
            if _st is not None:
                try:
                    _read_object = getattr(_st, "read_object", None)
                    if callable(_read_object):
                        _data, _obs_kind, _obs_detail = _read_object(_okey)
                    elif _st.read_bytes(_okey) is not None:
                        _obs_kind = "ok"
                    else:
                        _obs_kind = "missing"
                except Exception as _re:
                    _obs_kind = "upstream"
                    _obs_detail = {"kind": "upstream", "status": 0, "message": str(_re)}
                if _obs_kind == "ok":
                    return True, f"obs object ok (key={_okey})", sid
            else:
                _storage_unavailable = True
        try:
            _full = get_skill_path(sid)
        except Exception:
            _full = ""
        if _full:
            from src.domains.runtime.engine.skill_materialize import validate_skill_dir
            ok, missing, _extra, _vd = validate_skill_dir(os.path.dirname(_full))
            if ok:
                return True, "local skill dir ok", sid
            if _obs_kind and _obs_kind not in ("ok", "missing"):
                _reason = _obs_gate_failure_reason(skill, sid, _obs_kind, _obs_detail)
                log.warning(f"skill gate: {_reason}")
                return False, _reason, sid
            _st_note = "storage unavailable; " if _storage_unavailable else ""
            return False, (f"skill '{skill}' (sid={sid}) materialization source missing: "
                           f"{_st_note}no readable obs object"
                           + (f" (key={_okey})" if _okey else " (file_path empty)")
                           + f", local dir incomplete (missing: {', '.join(missing[:5])}); "
                           f"re-upload the skill package to fix"), sid
        if _obs_kind and _obs_kind not in ("ok", "missing"):
            _reason = _obs_gate_failure_reason(skill, sid, _obs_kind, _obs_detail)
            log.warning(f"skill gate: {_reason}")
            return False, _reason, sid
        _st_note = "storage unavailable; " if _storage_unavailable else ""
        return False, (f"skill '{skill}' (sid={sid}) materialization source missing: "
                       f"{_st_note}no obs file_path and no local skill dir; "
                       f"re-upload the skill package to fix"), sid
    try:
        from src.kernel.config import resolve_official_skill_path
        _official = resolve_official_skill_path(skill)
        if _official and os.path.isfile(_official):
            return True, "official skill bundle ok", 0
    except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
        pass
    return False, (f"skill '{skill}' unresolvable (no skill row, no official bundle); "
                   f"check scene skill binding or upload the skill first"), 0


TASK_CLAIMABLE_STATUSES = ("queued", "pending", "running")


def is_task_claimable(status) -> bool:
    """任务状态是否为可被引擎认领/继续执行的活跃态（queued/pending/running）。

    Issue #2547 入队后置校验口径：redispatch 入队成功后断言新任务落库且处于
    其中之一，否则视为「入队未生效」（宁失败不跑飞）。
    """
    return (status or "") in TASK_CLAIMABLE_STATUSES


REPO_DISPATCH_BUSY = "REPO_DISPATCH_BUSY"
_REPO_DISPATCH_LEASE_TTL = 30
_REPO_DISPATCH_LEASE_WAIT_SECONDS = _REPO_DISPATCH_LEASE_TTL + 5
_REPO_DISPATCH_LEASE_JITTER_RATIO = 0.2
_REPO_DISPATCH_LEASE_RETRY_INTERVAL = 0.25


REPO_DISPATCH_BUSY_LOG_FINGERPRINT = "task enqueue busy for repo"


class RepoDispatchBusyError(RuntimeError):
    """同仓 enqueue 等待 repo-dispatch 租约预算耗尽（瞬态可重试，非永久失败）。

    - `error_code`：稳定的 `REPO_DISPATCH_BUSY`，调度侧据此走瞬态通道（不消耗 attempt）；
    - 文案保留 `task enqueue busy for repo {repo_key}`：既有 Loki 查询/看板/告警按该
      字面子串聚合，改名会让他们失明。
    """

    error_code = REPO_DISPATCH_BUSY

    def __init__(self, repo_key: str, waited_seconds: float = 0.0):
        self.repo_key = repo_key or ""
        self.waited_seconds = float(waited_seconds or 0.0)
        super().__init__(f"{REPO_DISPATCH_BUSY_LOG_FINGERPRINT} {repo_key}")


def acquire_repo_dispatch_lease(repo_key: str) -> tuple[str, float]:
    "同仓派发租约获取：enqueue_task 与 direct 派发（_create_direct_task）的共用入口。"
    dispatch_lease_key = repo_dispatch_lease_key(repo_key) if repo_key else ""
    if not dispatch_lease_key:
        return "", 0.0
    _lease_t0 = time.monotonic()
    _lease_ok = acquire_lock_with_retry(
        dispatch_lease_key, ttl=_REPO_DISPATCH_LEASE_TTL,
        interval=_REPO_DISPATCH_LEASE_RETRY_INTERVAL,
        wait_seconds=_REPO_DISPATCH_LEASE_WAIT_SECONDS,
        jitter_ratio=_REPO_DISPATCH_LEASE_JITTER_RATIO)
    _lease_waited = time.monotonic() - _lease_t0
    try:
        from src.domains.insight.public import (
            record_repo_dispatch_busy, record_repo_dispatch_lease_wait)
        record_repo_dispatch_lease_wait(repo_key, _lease_waited)
        if not _lease_ok:
            record_repo_dispatch_busy(repo_key)
    except Exception as _obs_e:
        log.debug(f"repo dispatch lease metrics skipped: {_obs_e}")
    if not _lease_ok:
        raise RepoDispatchBusyError(repo_key, waited_seconds=_lease_waited)
    return dispatch_lease_key, _lease_waited


def _collect_dispatch_attachments(repo_key: str, issue_id: str, agent_type: str) -> list:
    """Issue #4555：入队时采集 Issue 附件清单（复用 _attach_list，补 expires_at）。

    仅对会消费附件的角色（vod/issue/coding）采集；失败降级空清单，不阻断入队。
    角色门控与清单采集统一复用 ``issues_center.collect_task_attachments``。
    """
    from src.domains.runtime.issues_center import collect_task_attachments
    return collect_task_attachments(repo_key, issue_id, agent_type)


def event_seq_owned_by_other_task(cursor, event_seq, *, repo_key="", issue_id="",
                                  agent_type="", exclude_task_id=""):
    """Issue #6573：判定 event_seq 是否已被其它逻辑任务占用（借号）。

    归属 = (repo_key, issue_id, agent_type) 组合：同仓库/同 Issue/同角色的历史任务
    （重派、占位复用）共享同一 seq 是合法的；任一项非空且不等，即说明该 seq 属于
    另一台引擎的独立任务，此时不得落库借号。

    权威归属取该 seq 最早创建的既有行（事件原始 owner）。借号行是别处后写入的污染行，
    排序在 owner 之后；只与 owner 比对，owner 才能在「自身行 + 污染行共存」时被识别，
    借号方则因身份不符被拦下。``exclude_task_id`` 为兼容既有调用点保留，其语义已由
    权威行比对覆盖（owner 自身即权威行）。

    返回占用方诊断 dict（``task_id``/``repo_key``/``issue_id``/``agent_type``）或 None。
    cursor 必须与本次写入同事务，保证「检查 + 插入」之间无并发插入窗口。
    """
    if not event_seq:
        return None
    try:
        cursor.execute(
            "SELECT id, repo_key, issue_id, agent_type FROM agent_tasks "
            "WHERE event_seq=? ORDER BY created_at ASC, id ASC",
            (event_seq,))
        rows = cursor.fetchall() or []
    except Exception as e:  # noqa: BLE001 - 探列失败不阻断入队（保持历史行为）
        log.warning(f"event_seq ownership probe failed seq={event_seq}: {e}")
        return None
    if not rows:
        return None
    _repo = (repo_key or "").strip()
    _issue = (issue_id or "").strip()
    _agent = (agent_type or "").strip()

    def _conflict(_rk, _ii, _at):
        if _repo and _rk and _repo != _rk:
            return True
        if _agent and _at and _agent != _at:
            return True
        return bool(_issue and _ii and _issue != _ii)

    _owner_id, _owner_rk, _owner_ii, _owner_at = rows[0]
    _owner = {
        "task_id": str(_owner_id or ""),
        "repo_key": str(_owner_rk or "").strip(),
        "issue_id": str(_owner_ii or "").strip(),
        "agent_type": str(_owner_at or "").strip(),
    }
    if not _conflict(_owner["repo_key"], _owner["issue_id"], _owner["agent_type"]):
        return None
    return _owner


def _enqueue_target_is_sandbox(runtime_id, pool_engine_ids: str = "") -> bool:
    """任务目标引擎是否为平台托管沙箱运行时（Issue #6617）。

    以 ``agent_runtimes.runtime_type`` 判据：cloud/sandbox 等托管形态的引擎在沙箱内
    执行，其上报的 ``event_seq`` 可能来自沙箱本地计数而非本部署 events 表。读不到
    运行时信息时返回 False（不因探测失败阻断入队）。
    """
    _ids = []
    try:
        _rid = int(runtime_id or 0)
        if _rid > 0:
            _ids.append(_rid)
    except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
        pass
    if not _ids and pool_engine_ids:
        try:
            _ids = [int(x) for x in json.loads(pool_engine_ids) if int(x) > 0]
        except Exception:
            _ids = []
    if not _ids:
        return False
    from src.domains.runtime.engine.provider_check import _MANAGED_RUNTIME_TYPES
    try:
        with db_lock:
            c = _rt_db.cursor()
            _ph = ",".join("?" for _ in _ids)
            _rows = c.execute(
                f"SELECT COALESCE(runtime_type,'') FROM agent_runtimes WHERE id IN ({_ph})",
                _ids).fetchall()
        return any(str(r[0] or "").strip().lower() in _MANAGED_RUNTIME_TYPES
                   for r in _rows)
    except Exception as e:  # noqa: BLE001 - 探测失败不阻断入队
        log.warning(f"enqueue: sandbox runtime probe failed runtime_id={runtime_id}: {e}")
        return False


class TaskEnvInjectBlocked(RuntimeError):
    """Issue #6810：派发前接管 GRAPE_SERVER_URL 漏注入——任务未创建。

    `enqueue_task` 单点闸门已把事件置 failed（server_url_missing）并告警后抛出，
    调用方按「未入队」处理，不得继续落 dispatched 回执或等任务终态。
    """


def enqueue_task(*, agent_session_id, runtime_id, prompt, cwd="",
                 runtime_session_id="", event_type="", account="", user_id=0,
                 repo_gitcode_token="", user_gitcode_token="", env_extra=None,
                 event_seq=None, issue_id="", repo_key="", agent_type="",
                 skill="", skill_path="", skill_id=0, server_url="", issue_session_id="",
                 project_info_files=None, project_info_meta=None, knowledge_files=None,
                 project_info_file_urls=None, knowledge_file_urls=None,
                 attachments=None,
                 pool_agent_type="", affinity_runtime_id=0, pool_tag="", pool_engine_ids="",
                 pool_engine_source="", pool_selector="", engine_priorities="",
                 pool_explicit=None, allow_user=True):
    """业务层入队：确定路由（D3）+ 快照 + 技能打包 + 凭据注入。返回 task_id。

    引擎池（agent-cluster-design.md §4.1/§4.2）：runtime_id=0 + pool_agent_type 非空
    → 池调度任务，由池内任意空闲引擎 claim 时领取（claim 会把 runtime_id 定为实际引擎）。
    显式 runtime_id（>0）→ 确定路由，行为与现状一致。

    knowledge_files：共享知识快照（event-conversation-design.md §3.1.1），None 时自动打包；
    远端 worker 侧 materialize 到 cwd/.knowledge 并替换 {{KNOWLEDGE_DIR}}。

    skill_id：skill 表主键，优先于 skill_name 解析（避免 user/repo scope 的 owner_id 不匹配）。
    skill_id=0 时回退 resolve_skill_id 按名字解析（向后兼容）。
    allow_user（Issue #4040）：按名解析是否允许命中 user 档。场景/自动化入队传 False
    （只认 repo→official），避免同名个人技能被自动绑定；默认 True 保持 #367 行为。

    pool_engine_source（local-claimer 设计）：pool_engine_ids 的来源标记——
    'scene' = 用户在场景里显式绑定（白名单全灭时保持 failed，Issue #253 硬约束）；
    'auto'  = 引擎自动选择/兜底产生的绑定（全灭时同样 failed，不降级放行全站）；
    'directed' = engine_config.runtime_id 显式定向（Issue #2791，pool 收敛为单元素）；
    'scene_missing' = 场景未在仓内 scene pool 登记（Issue #3790，跳过全局模板回退）；
    ''      = 未标记（历史任务，按 scene 对待——保守不降级）。
    """
    if not agent_session_id:
        raise ValueError("agent_session_id is required")
    if not runtime_id and not pool_agent_type:
        raise ValueError("runtime_id or pool_agent_type is required (确定路由 D3)")
    _pei_653 = None
    if pool_engine_ids:
        try:
            _pei_653 = json.loads(pool_engine_ids)
        except Exception:
            _pei_653 = None
        if isinstance(_pei_653, list) and not _pei_653:
            raise ValueError(
                "pool_engine_ids resolved to an empty engine list (source="
                f"{pool_engine_source or 'scene'}, agent={pool_agent_type}); refusing enqueue "
                "to avoid silent global-pool fallback (Issue #653/#6990)")
    try:
        from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_5978
        pool_explicit = _rpe_5978(pool_engine_ids, pool_engine_source, hint=pool_explicit)
    except Exception as _rpe_e:
        log.warning(f"enqueue_task: resolve pool_explicit failed, default 0: {_rpe_e}")
        pool_explicit = 0
    _orig_event_seq = None
    _seq_domain_mismatch = ""
    if event_seq not in (None, "") and str(event_type or "") != "autopilot_event":
        try:
            if _enqueue_target_is_sandbox(runtime_id, pool_engine_ids):
                from src.domains.runtime.event_store import normalize_task_event_seq
                event_seq, _orig_event_seq, _seq_domain_mismatch = \
                    normalize_task_event_seq(repo_key, event_seq)
                if _seq_domain_mismatch:
                    log.warning(
                        f"enqueue: non-live event_seq rejected task_seq={_orig_event_seq} "
                        f"repo={repo_key or '-'} agent={agent_type or '-'} "
                        f"reason={_seq_domain_mismatch}")
        except Exception as _seq_e:  # noqa: BLE001 - 校验异常不阻断入队
            log.warning(f"enqueue: event_seq domain check failed repo={repo_key}: {_seq_e}")
    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    if not (event_type or "").strip() and event_seq:
        from src.domains.runtime.event_store import resolve_event_type_for_seq
        event_type, _event_type_hit = resolve_event_type_for_seq(
            event_seq, context=f"enqueue_task task={task_id}: event_type backfill")
        if _event_type_hit:
            log.info(f"enqueue_task: event_type backfilled from events "
                     f"seq={event_seq} -> {event_type} (task {task_id})")
    if (pool_selector or "").strip() and (pool_engine_ids or "").strip() not in ("", "[]"):
        log.warning(f"enqueue_task: conflicting pool_engine_ids={pool_engine_ids} and "
                    f"pool_selector={pool_selector} (task {task_id}); id pool wins, "
                    f"dropping stale selector (three-column exclusivity)")
        pool_selector = ""
    skill_files = {}
    _skill_obs_key = ""
    _resolved_skill_id = 0
    _skill_file_name = skill or ""
    if skill:
        try:
            from src.domains.mgmt.public import resolve_skill_id, get_skill_path, get_skill_object_key, get_skill_by_id
            if skill_id:
                _sk = get_skill_by_id(skill_id)
                if _sk:
                    _sid = skill_id
                    _path = get_skill_path(skill_id)
                    _okey = _sk.get("file_path") or ""
                else:
                    _sid = (resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                             allow_user=allow_user)
                            or resolve_skill_id(skill, allow_user=allow_user))
                    _path = get_skill_path(_sid) if _sid else (skill_path or "")
                    _okey = get_skill_object_key(_sid) if _sid else ""
            else:
                _sid = (resolve_skill_id(skill, repo_key=repo_key, user_id=user_id,
                                         allow_user=allow_user)
                        or resolve_skill_id(skill, allow_user=allow_user))
                _path = get_skill_path(_sid) if _sid else (skill_path or "")
                _okey = get_skill_object_key(_sid) if _sid else ""
            _resolved_skill_id = int(_sid or 0)
            _rrow = (_sk if (skill_id and _sk) else
                     (get_skill_by_id(_resolved_skill_id) if _resolved_skill_id else None))
            _skill_file_name = (_rrow.get("skill_name") if _rrow else "") or skill
            if _path and os.path.isdir(os.path.dirname(_path)) and not _okey:
                skill_files = _pack_skill_dir(_skill_file_name, _path)
            if _okey and not skill_files:
                _skill_obs_key = _okey
                skill_files = {_skill_file_name: {"__obs_key__": _okey}}
        except Exception as e:
            log.warning(f"enqueue: skill pack failed for {skill}: {e}")
    _collected = None
    if project_info_files is None or knowledge_files is None:
        try:
            _collected = collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=issue_id)
            if project_info_files is None:
                project_info_files = {rel: v["content"] for rel, v in _collected["project_info"].items()}
                project_info_meta = _collected["meta"]
            if knowledge_files is None:
                knowledge_files = {rel: v["content"] for rel, v in _collected["knowledge"].items()}
        except Exception as e:
            log.warning(f"enqueue: collect_knowledge_files failed for {repo_key}: {e}")
            if project_info_files is None:
                project_info_files = {}
                project_info_meta = {}
            if knowledge_files is None:
                knowledge_files = {}
            _collected = {"project_info": {}, "knowledge": {}}
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
    except Exception:
        _storage = None
    if _storage:
        if _collected is None:
            try:
                _collected = collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=issue_id)
            except Exception:
                _collected = {"project_info": {}, "knowledge": {}}
        _all_filtered = {}
        _all_filtered.update(_collected.get("project_info") or {})
        _all_filtered.update(_collected.get("knowledge") or {})
        _file_urls = _storage.generate_file_urls(_all_filtered) if _all_filtered else {}
    else:
        _file_urls = {}
    project_info_file_urls = {k: v for k, v in _file_urls.items()
                              if k.startswith("member/") or k in _PROJECT_INFO_FILES}
    knowledge_file_urls = {k: v for k, v in _file_urls.items()
                           if not k.startswith("member/") and k not in _PROJECT_INFO_FILES}
    if project_info_file_urls:
        project_info_files = {k: ("" if k in project_info_file_urls else v)
                              for k, v in (project_info_files or {}).items()}
    if knowledge_file_urls:
        knowledge_files = {k: ("" if k in knowledge_file_urls else v)
                           for k, v in (knowledge_files or {}).items()}
    if attachments is None:
        attachments = _collect_dispatch_attachments(repo_key, issue_id, agent_type)
    if not isinstance(attachments, list):
        attachments = []
    env = dict(env_extra or {})
    env["GRAPE_TASK_ID"] = task_id
    for k, v in _collect_server_env(user_id, account, agent_type=agent_type).items():
        env.setdefault(k, v)
    if "GRAPE_SERVER_URL" not in env:
        from src.kernel.prompt_builder import resolve_task_server_env as _resolve_6810
        for _k, _v in _resolve_6810(runtime_id).items():
            env.setdefault(_k, _v)
    from src.domains.runtime.pipeline.event_pipeline import (
        block_task_env_inject_failure as _gate_6810,
    )
    if _gate_6810(event_seq, repo_key, env, where="enqueue"):
        raise TaskEnvInjectBlocked(
            "GRAPE_SERVER_URL missing before dispatch; task not created (Issue #6810)")
    try:
        from src.domains.runtime.engine.session_tmpdir import inject_session_tmpdir_env
        inject_session_tmpdir_env(env, task_id)
    except Exception as _tmp_e:
        log.warning(f"enqueue: inject session tmpdir failed for {task_id}: {_tmp_e}")
    for k, v in _runtime_timeout_env_kv().items():
        env.setdefault(k, v)
    env["GRAPE_BOUND_SKILL"] = (skill or "").strip()
    _tk_uid = user_id or 0
    _usr = env.get("USER_ID") or ""
    if str(_usr).isdigit():
        _tk_uid = int(str(_usr))
    _token_diag = issue_and_inject_session_token(
        env, session_key=task_id, repo_key=repo_key, agent_type=agent_type,
        user_id=_tk_uid, task_id="", scope="enqueue")
    _sandbox_server_hint = ""
    try:
        from src.domains.mgmt.public import get_server_base_url as _gsbu
        _sandbox_server_hint = (_gsbu() or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001 - 取不到就留空，worker 侧回退其它候选
        pass
    _server_url = server_url or ""
    if not _server_url:
        try:
            from src.domains.mgmt.public import get_worker_connect_url
            _server_url = get_worker_connect_url()
        except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
            pass
    if not engine_priorities and pool_engine_ids and agent_type:
        try:
            _prio_scene = env.get("GRAPE_SCENE_ID") or ""
            if _prio_scene:
                from src.domains.runtime.engine.engine_select import get_scene_engine_priorities
                engine_priorities = get_scene_engine_priorities(
                    _prio_scene, agent_type, repo_key=repo_key, user_id=user_id)
        except Exception as _prio_e:
            log.warning(f"enqueue: resolve engine priorities failed for {repo_key}/{agent_type}: {_prio_e}")
    _task_span = None
    _task_trace_context = ""
    try:
        from src.kernel.otel import start_task_span, snapshot_trace_context
        _pipeline_tid = ""
        if repo_key and issue_id:
            try:
                from src.domains.insight.public import pipeline_trace_id
                _pipeline_tid = pipeline_trace_id(repo_key, issue_id, task_id)
            except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
                pass
        _task_span, _ = start_task_span(f"task {task_id} {agent_type or 'task'} enqueue", {
            "task_id": task_id, "agent_type": agent_type, "skill": skill,
            "repo_key": repo_key, "issue_id": issue_id, "runtime_id": runtime_id,
            "pool_tag": pool_tag, "pipeline_trace_id": _pipeline_tid,
            "event_seq": event_seq, "event_type": event_type,
        })
        if _task_span is not None:
            _task_trace_context = snapshot_trace_context(_task_span)
    except Exception:
        _task_span = None
        _task_trace_context = ""
    try:
        from src.domains.mgmt.public import engine_ref_snapshot
        _snap = engine_ref_snapshot(runtime_id, pool_engine_ids or "")
        from src.kernel.otel import start_task_span, snapshot_trace_context
        _pipeline_tid = ""
        if repo_key and issue_id:
            try:
                from src.domains.insight.public import pipeline_trace_id
                _pipeline_tid = pipeline_trace_id(repo_key, issue_id, task_id)
            except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
                pass
        _task_span, _ = start_task_span(f"task {task_id} {agent_type or 'task'} enqueue", {
            "task_id": task_id, "agent_type": agent_type, "skill": skill,
            "repo_key": repo_key, "issue_id": issue_id, "runtime_id": runtime_id,
            "pool_tag": pool_tag, "pipeline_trace_id": _pipeline_tid,
            "event_seq": event_seq, "event_type": event_type,
        })
        if _task_span is not None:
            _task_trace_context = snapshot_trace_context(_task_span)
    except Exception:
        _snap = (None, "", "")
    dispatch_lease_key, _ = acquire_repo_dispatch_lease(repo_key)
    try:
        with db_lock:
            c = _rt_db.cursor()
            _avail = _table_columns("agent_tasks")
            _insert_cols = [x for x in _TASK_COLUMNS_LIST if x not in _TASK_SIGNAL_COLUMNS and x in _avail]
            _unmapped_event = None
            _unmapped_event_seq = event_seq
            if event_seq:
                _unmapped_event = event_seq_owned_by_other_task(
                    c, event_seq, repo_key=repo_key, issue_id=issue_id,
                    agent_type=agent_type)
                if _unmapped_event:
                    log.warning(
                        "enqueue_task: event_seq unmapped (seq owned by another task) "
                        f"task_id={task_id} event_seq={event_seq} "
                        f"occupied_task_id={_unmapped_event.get('task_id') or '-'} "
                        f"occupied_repo_key={_unmapped_event.get('repo_key') or '-'} "
                        f"occupied_issue_id={_unmapped_event.get('issue_id') or '-'} "
                        f"occupied_agent_type={_unmapped_event.get('agent_type') or '-'} "
                        f"task_repo_key={repo_key or '-'} task_issue_id={issue_id or '-'} "
                        f"task_agent_type={agent_type or '-'}; cleared event_seq, "
                        "set event_seq_unmapped=1 (Issue #6573)")
                    event_seq = None
            _insert_vals = {
                "id": task_id,
                "agent_session_id": agent_session_id,
                "runtime_id": runtime_id,
                "event_seq": event_seq,
                "event_seq_unmapped": 1 if _unmapped_event else 0,
                "sandbox_local_seq": _orig_event_seq,
                "seq_domain_mismatch": _seq_domain_mismatch or "",
                "issue_id": issue_id or "", "repo_key": repo_key or "",
                "agent_type": agent_type or "", "skill": _skill_file_name or skill or "",
                "skill_id": _resolved_skill_id or (skill_id or 0),
                "skill_allow_user": 1 if allow_user else 0,
                "prompt": prompt, "cwd": cwd or "", "runtime_session_id": runtime_session_id or "",
                "event_type": event_type or "", "account": account or "", "user_id": user_id or 0,
                "repo_gitcode_token": repo_gitcode_token or "", "user_gitcode_token": user_gitcode_token or "",
                "env_extra": _encrypt_env_extra_for_write(env), "skill_files": json.dumps(skill_files), "server_url": _server_url,
                "sandbox_server_url": _sandbox_server_hint,
                "issue_session_id": issue_session_id or "",
                "project_info_files": json.dumps(project_info_files), "project_info_meta": json.dumps(project_info_meta),
                "knowledge_files": json.dumps(knowledge_files),
                "project_info_file_urls": json.dumps(project_info_file_urls), "knowledge_file_urls": json.dumps(knowledge_file_urls),
                "attachments": json.dumps(attachments, ensure_ascii=False),
                "attempts": 0, "pool_agent_type": pool_agent_type or "", "affinity_runtime_id": affinity_runtime_id or 0,
                "pool_tag": pool_tag or "", "pool_engine_ids": pool_engine_ids or "",
                "pool_engine_uids": _snap[2], "engine_uid": _snap[0], "engine_name_snapshot": _snap[1],
                "pool_selector": pool_selector or "",
                "pool_engine_source": pool_engine_source or "",
                "pool_explicit": int(pool_explicit or 0),
                "engine_priorities": engine_priorities or "",
                "status": "queued", "exit_code": None, "result_text": "",
                "errors": (json.dumps(
                    ([_token_diag] if _token_diag else [])
                    + ([{"code": "EVENT_SEQ_UNMAPPED",
                         "event_seq": _unmapped_event_seq,
                         "occupied_task_id": _unmapped_event.get("task_id") or ""}]
                       if _unmapped_event else []),
                    ensure_ascii=False)
                    if (_token_diag or _unmapped_event) else ""),
                "stderr": "",
                "usage_json": "{}", "started_at": None, "completed_at": None,
                "pending_since": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                if "trace_context" in _insert_cols and "trace_context" not in _insert_vals:
                    _insert_vals["trace_context"] = _task_trace_context
            except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
                pass
            _reuse_placeholder_id = ""
            try:
                from src.domains.runtime.engine.takeover_window import (
                    PLACEHOLDER_EVENT_TYPE as _PH_EVENT_TYPE,
                    PLACEHOLDER_OCCUPYING_STATUSES as _PH_OCCUPYING,
                )
                if event_type == _PH_EVENT_TYPE:
                    _ph_status_sql = ",".join("?" * len(_PH_OCCUPYING))
                    _ph_row = c.execute(
                        "SELECT id FROM agent_tasks WHERE repo_key=? AND event_seq=? "
                        "AND agent_type=? AND event_type=? "
                        f"AND status IN ({_ph_status_sql}) "
                        "ORDER BY created_at ASC, id ASC LIMIT 1",
                        (repo_key or "", event_seq, agent_type or "",
                         _PH_EVENT_TYPE, *_PH_OCCUPYING)).fetchone()
                    _reuse_placeholder_id = str(_ph_row[0] or "") if _ph_row else ""
            except Exception as _phe:
                log.warning(f"enqueue_task: placeholder dedupe check failed: {_phe}")
            if _reuse_placeholder_id:
                task_id = _reuse_placeholder_id
                log.info(f"enqueue_task: reuse unfinished placeholder task={task_id} "
                         f"seq={event_seq} agent={agent_type}")
            else:
                c.execute(
                    f"INSERT INTO agent_tasks ({', '.join(_insert_cols)}) VALUES ({','.join(['?'] * len(_insert_cols))})",
                    [_insert_vals[x] for x in _insert_cols],
                )
                _rt_db.commit()
                try:
                    from src.domains.runtime.engine import queue_starve as _qs
                    _explicit_gate_applied = False
                    _explicit_probe_failed = False
                    _route_tag = (pool_tag or pool_agent_type or "").strip()
                    from src.domains.runtime.engine.takeover_window import (
                        normalize_engine_ids as _normalize_engine_ids,
                    )
                    _explicit_ids = _normalize_engine_ids(_pei_653)
                    if _explicit_ids and int(runtime_id or 0) == 0:
                        _gate_result = _enqueue_explicit_pool_reachability_gate(
                            c, task_id=task_id, engine_ids=_explicit_ids,
                            pool_tag=_route_tag, repo_key=repo_key or "",
                            task_user_id=user_id or 0)
                        _explicit_gate_applied = (_gate_result == "converged")
                        _explicit_probe_failed = (_gate_result == "fail_open")
                    if (not _explicit_gate_applied and not _explicit_probe_failed
                            and _qs.should_gate(
                                runtime_id=runtime_id, pool_tag=pool_tag,
                                pool_agent_type=pool_agent_type)):
                        _probe = _qs.probe_claim_candidates(
                            c, pool_tag=pool_tag or pool_agent_type,
                            repo_key=repo_key or "", user_id=user_id or 0,
                            engine_ids=_explicit_ids or None)
                        _qs.apply_structural_gate(
                            c, task_id=task_id, probe=_probe, commit=_rt_db.commit)
                except Exception as _qs_e:
                    log.warning(
                        "enqueue: queue-starved gate skipped "
                        f"task={task_id} repo_key={repo_key or '-'} "
                        f"pool_tag={(pool_tag or pool_agent_type) or '-'} "
                        f"error_type={type(_qs_e).__name__} error={_qs_e}")
    finally:
        if dispatch_lease_key:
            release_lock(dispatch_lease_key)
    from src.domains.runtime.engine.instances import runtime_instance_name
    _inst = runtime_instance_name(runtime_id)
    log.info(f"Task enqueued: {task_id} agent={agent_type} repo={repo_key} issue={issue_id or '-'} skill={skill} runtime={runtime_id}({_inst}) session={agent_session_id}")
    if _task_span is not None:
        try:
            _task_span.end()
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass
    try:
        from src.domains.insight.public import record_task_enqueued
        record_task_enqueued(task_id, event_type or agent_type or "other", runtime_id)
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event("task:enqueued", task_id=task_id,
                               payload={"agent_type": agent_type, "runtime_id": runtime_id,
                                        "repo_key": repo_key, "skill": skill})
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    return task_id


def set_agent_pool(agent_type: str, runtime_ids: list[int], weight: int = 1, priority: int = 5):
    """替换某 Agent 类型的引擎池绑定（先删后插，单事务）。runtime_ids 为空列表 → 清空池（回到兜底链）。"""
    if not agent_type:
        raise ValueError("agent_type is required")
    with db_lock:
        c = _rt_db.cursor()
        c.execute("DELETE FROM agent_type_runtime_pool WHERE agent_type=?", (agent_type,))
        for rid in (runtime_ids or []):
            c.execute(
                "INSERT OR IGNORE INTO agent_type_runtime_pool (agent_type, runtime_id, weight, priority) VALUES (?,?,?,?)",
                (agent_type, int(rid), int(weight), int(priority)))
        _rt_db.commit()
    log.info(f"Agent pool set: {agent_type} -> {runtime_ids or []} (weight={weight}, priority={priority})")


def get_agent_pool(agent_type: str) -> list[dict]:
    """返回某 Agent 类型的引擎池绑定（含引擎实时状态，供管理端/调度展示）。"""
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT p.runtime_id, p.weight, p.priority, p.enabled, p.remark, "
                "       r.name, r.status, r.healthy, r.busy_slots, r.max_concurrent, r.version, "
                "       r.credential_id, COALESCE(rc.device_name, ''), COALESCE(rc.last_ip, '') "
                "FROM agent_type_runtime_pool p "
                "LEFT JOIN agent_runtimes r ON r.id = p.runtime_id "
                "LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
                "WHERE p.agent_type=? ORDER BY p.priority ASC, p.id ASC",
                (agent_type,))
            rows = c.fetchall()
        except Exception as e:
            log.warning(f"get_agent_pool failed: {e}")
            return []
    return [{
        "runtime_id": r[0], "weight": r[1], "priority": r[2], "enabled": bool(r[3]),
        "remark": r[4] or "", "name": r[5] or "", "status": r[6] or "offline",
        "healthy": bool(r[7]), "busy_slots": r[8] or 0, "max_concurrent": r[9] or 0,
        "version": r[10] or "", "credential_id": r[11] or 0,
        "device_name": r[12] or "", "last_ip": r[13] or "",
    } for r in rows]


def pool_runtime_ids(agent_type: str) -> list[int]:
    """池内 enabled 且在线（心跳在线）的引擎 id 列表（claim 池调度用）。

    只返回在线引擎：池内引擎全离线/不存在时返回空 → 调用方（入队/对话）回退
    默认 runtime，避免任务下发到 offline worker 后无人领取而永久 queued
    （issue #41 卡住根因：池绑定 runtime 9/12/18 全部 offline，任务挂起）。
    """
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT p.runtime_id FROM agent_type_runtime_pool p "
                "JOIN agent_runtimes r ON r.id = p.runtime_id "
                "WHERE p.agent_type=? AND p.enabled=1 AND r.status='online'",
                (agent_type,))
            return [r[0] for r in c.fetchall()]
        except Exception:
            return []


def _issue_num(issue_id) -> int:
    """'#5' / '5' / 5 → 5；无法解析返回 0。"""
    if not issue_id:
        return 0
    m = re.search(r"(\d+)", str(issue_id))
    return int(m.group(1)) if m else 0


def _runtime_broadcast_enabled(cursor, runtime_id) -> bool:
    """本引擎是否参与广播池认领（Issue #5326）。

    读 `agent_runtimes.broadcast_enabled`（1=参与），只影响池分支（runtime_id=0）：
    关闭后 claim / claim_by_tag 仍可认领 `pool_engine_ids` 集合非空且本引擎在集合内的
    池任务，空集合（'' / '[]'）是无约束广播不认领；定向/绑定（runtime_id=?）不受影响。
    **fail-open**：列缺失/读异常/值为空一律按 1（照旧参与广播），避免一次性把所有
    引擎摘出池（Spec 失败取向）。
    """
    try:
        cursor.execute(
            "SELECT broadcast_enabled FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = cursor.fetchone()
    except Exception:
        return True
    if not row:
        return True
    return _broadcast_enabled_value(row[0])


_ENV_VIS_FAIL_TTL_SEC = _env_int("GRAPE_ENV_VIS_FAIL_TTL_SECONDS", 24 * 3600)
_ENV_VIS_BLOCK_LOG_INTERVAL = _env_int("GRAPE_ENV_VIS_BLOCK_LOG_SECONDS", 600,
                                      why="被闸门拦下的 runtime 告警节流窗口")
_ENV_VIS_BLOCK_THROTTLE_MAX_ENTRIES = 2048
_ENV_VIS_BLOCK_THROTTLE_TTL_FACTOR = 10
_env_vis_block_log_at: dict = {}
_env_vis_columns_missing = False


def _env_visibility_allows(runtime_id, *, cursor=None, now: float | None = None,
                           bound: bool = False) -> bool:
    """``bound``（显式定向认领，许可链对号入座）不受闸门影响。

    与 #5326 广播开关同口径：定向任务不是「随机派给一台读不到凭据的机器」，而是
    已经绑定到这台机器的许可链/交棒链。拦掉它只会让链路卡住等 24h，不会省一次失败。
    """
    if not runtime_id or bound:
        return True
    if (os.environ.get("GRAPE_ENV_VIS_GATE") or "").strip().lower() == "off":
        return True
    global _env_vis_columns_missing
    if _env_vis_columns_missing:
        return True
    _sql = ("SELECT env_probe_verdict, env_probed_at, env_visibility "
            "FROM agent_runtimes WHERE id=?")
    try:
        if cursor is not None:
            row = cursor.execute(_sql, (int(runtime_id),)).fetchone()
        else:
            with db_lock:
                row = _rt_db.cursor().execute(_sql, (int(runtime_id),)).fetchone()
    except Exception as _ce:
        # 只有「列不存在」才闭锁整张闸门；连接抖动/超时等瞬时异常不能把闸门永久关掉
        _msg = str(_ce).lower()
        if any(_k in _msg for _k in ("no such column", "unknown column", "does not exist")):
            _env_vis_columns_missing = True
            log.warning(f"env visibility gate disabled (columns unavailable: {_ce})")
        else:
            log.debug(f"env visibility gate skipped on transient error: {_ce}")
        return True
    if not row:
        return True
    verdict = str(row[0] or "").strip().lower()
    if verdict != "fail":
        return True
    probed_at = str(row[1] or "").strip()
    try:
        from datetime import datetime as _dt
        ts = _dt.fromisoformat(probed_at.replace("Z", "+00:00")).timestamp()
    except Exception:
        return True
    if (now if now is not None else time.time()) - ts > _ENV_VIS_FAIL_TTL_SEC:
        return True

    _now = now if now is not None else time.time()
    _last = _env_vis_block_log_at.get(int(runtime_id), 0.0)
    if _now - _last >= _ENV_VIS_BLOCK_LOG_INTERVAL:
        _env_vis_block_log_at[int(runtime_id)] = _now
        if len(_env_vis_block_log_at) > _ENV_VIS_BLOCK_THROTTLE_MAX_ENTRIES:
            _cut = _now - _ENV_VIS_BLOCK_LOG_INTERVAL * _ENV_VIS_BLOCK_THROTTLE_TTL_FACTOR
            for _rk, _ts in list(_env_vis_block_log_at.items()):
                if _ts < _cut:
                    del _env_vis_block_log_at[_rk]
        log.warning(f"claim: runtime {runtime_id} blocked by env visibility fail "
                    f"(probed_at={probed_at}, suppressed repeats for "
                    f"{int(_ENV_VIS_BLOCK_LOG_INTERVAL)}s)")
    try:
        from src.domains.insight.observability import record_env_visibility_block
        record_env_visibility_block("contract_fail")
    except Exception as _m:
        log.debug(f"env visibility metric skipped: {_m}")
    return False


def _backfill_claim_event_type(task: dict | None, source: str) -> dict | None:
    """Issue #5030（PR 架构复审 F2）：claim 响应下发权威 event_type。

    原有读侧兜底 `agent._backfill_task_event_type` 在 **worker 进程内**按 event_seq 查
    events——远端 worker 无 MySQL、本地 sqlite 的 managed_repos/events 为空表形态，
    存量空值任务行被远端 worker 领取时回填可能恒不命中。claim/claim_by_tag 由控制面
    执行（持有 runtime 库读权限），在这里把事件真实类型注入响应 task dict（不落库），
    让远端 worker 的 `task.event_type` 直接有值，无需依赖本地 events 可读性。

    仅在 task.event_type 为空时触发单条主键点查；查询失败只记日志，不影响认领。
    """
    if not task or (task.get("event_type") or "").strip():
        return task
    seq = task.get("event_seq") or 0
    if not seq:
        return task
    from src.domains.runtime.event_store import resolve_event_type_for_seq
    _value, _hit = resolve_event_type_for_seq(
        seq, context=f"{source} task={task.get('id') or ''}: event_type backfill")
    if _hit:
        task["event_type"] = _value
        log.info(f"{source}: event_type backfilled from events seq={seq} -> {_value} "
                 f"(task {task.get('id') or ''}, was empty; dispatched to worker)")
    return task


def _recover_stale_dispatched() -> None:
    """回收超时未 start 的 dispatched 任务。

    活跃度批量查询失败时 **fail-closed**：本轮不回收并记告警/指标。cwd/backend
    未确认、或旧引擎 pid 探测失败（非「无匹配」）的行本轮不回收——无法杀旧进程时
    requeue 会让新旧进程并跑。
    锁内只做「仍 dispatched」的原子 UPDATE 与槽位/事件同步；杀进程始终在锁外。
    读取走 ``_rt_read_ctx``：多库拓扑在读连接上完成，单库/SQLite 回落 db_lock 路径。
    """
    _STALE_RECOVER_MAX_ATTEMPTS = 50
    _stale = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    _active_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    try:
        with _rt_read_ctx() as c:
            c.execute(
                "SELECT id, runtime_id, event_seq, attempts FROM agent_tasks "
                "WHERE status='dispatched' AND started_at < ? AND started_at IS NOT NULL",
                (_stale,))
            stale_rows = c.fetchall() or []
            if not stale_rows:
                return
            _ids = [r[0] for r in stale_rows]
            _marks = ",".join("?" for _ in _ids)
            try:
                c.execute(
                    f"SELECT DISTINCT task_id FROM task_messages "
                    f"WHERE task_id IN ({_marks}) AND created_at > ?",
                    tuple(_ids) + (_active_cutoff,))
                active = {str(r[0]) for r in (c.fetchall() or [])}
            except Exception as _ae:
                log.warning(f"recover stale dispatched: activity query failed, "
                            f"fail-closed skip all ({len(_ids)} tasks): {_ae}")
                try:
                    from src.kernel.claim_metrics import record_rejected as _rr
                    _rr(0, "stale_activity_unreadable")
                except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
                    pass
                return
            to_recover = [r for r in stale_rows if str(r[0]) not in active]
            if not to_recover:
                log.info(f"recover stale dispatched: 0/{len(stale_rows)} tasks "
                         f"(all active)")
                return
            _rids = [r for r in to_recover if r[1]]
            _rrids = {r[1] for r in _rids}
            _rmarks = ",".join("?" for _ in _rrids)
            backend_by_rid = {}
            if _rrids:
                try:
                    c.execute(f"SELECT id, name FROM agent_runtimes WHERE id IN ({_rmarks})",
                              tuple(_rrids))
                    for _rid, _name in (c.fetchall() or []):
                        _n = (_name or "").lower()
                        backend_by_rid[_rid] = (
                            "hermes" if "hermes" in _n else
                            "codearts" if "codearts" in _n else "opencode")
                except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
                    pass
            detail = {}
            _dmarks = ",".join("?" for _ in to_recover)
            try:
                c.execute(
                    f"SELECT id, cwd, runtime_id, agent_type FROM agent_tasks "
                    f"WHERE id IN ({_dmarks})", tuple(r[0] for r in to_recover))
                for _tid, _cwd, _rid, _atype in (c.fetchall() or []):
                    detail[str(_tid)] = (_cwd, _rid, _atype)
            except Exception:  # noqa: BLE001 - best-effort: display title fallback
                pass
    except Exception as _e:
        log.warning(f"recover stale dispatched read failed: {_e}")
        return

    def _has_cwd(row) -> bool:
        _d = detail.get(str(row[0]))
        return bool(_d) and bool(_d[0])

    _without_detail = [r for r in to_recover if not _has_cwd(r)]
    if _without_detail:
        log.warning(f"recover stale dispatched: cwd unavailable for "
                    f"{len(_without_detail)}/{len(to_recover)} tasks, skip them this round")
        try:
            from src.kernel.claim_metrics import record_rejected as _rr
            _rr(0, "stale_cwd_unreadable")
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass
        to_recover = [r for r in to_recover if _has_cwd(r)]
    if not to_recover:
        return

    def _backend_of(row):
        _rid = row[1]
        return backend_by_rid.get(_rid) if _rid else None

    _unconfirmed_backend = [r for r in to_recover if _backend_of(r) is None]
    if _unconfirmed_backend:
        log.warning(f"recover stale dispatched: backend unresolved for "
                    f"{len(_unconfirmed_backend)}/{len(to_recover)} tasks, skip them this round")
        try:
            from src.kernel.claim_metrics import record_rejected as _rr
            _rr(0, "stale_backend_unresolved")
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass
        to_recover = [r for r in to_recover if _backend_of(r) is not None]
    if not to_recover:
        return

    from src.domains.runtime.engine.agent import _kill_stale_engine, _stale_engine_pids
    _stale_pids = {
        str(_tid): _stale_engine_pids(
            {"cwd": detail[str(_tid)][0], "id": _tid},
            backend_by_rid[_rid])
        for _tid, _rid, _seq, _attempts in to_recover
    }
    _probe_failed = [r for r in to_recover if _stale_pids.get(str(r[0])) is None]
    if _probe_failed:
        log.warning(f"recover stale dispatched: pid probe failed for "
                    f"{len(_probe_failed)}/{len(to_recover)} tasks, skip them this round")
        try:
            from src.kernel.claim_metrics import record_rejected as _rr
            _rr(0, "stale_probe_unreadable")
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass
        to_recover = [r for r in to_recover
                      if _stale_pids.get(str(r[0])) is not None]
    if not to_recover:
        return

    _actually_recovered = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            for _tid, _rid, _seq, _attempts in to_recover:
                _d = detail[str(_tid)]
                _pool_fill = _d[2] or ""
                _att = (_attempts or 0) + 1
                c.execute(
                    "UPDATE agent_tasks SET attempts=?, "
                    "status=CASE WHEN ? >= ? THEN 'failed' ELSE 'queued' END, "
                    "runtime_id=CASE WHEN ? >= ? THEN runtime_id ELSE 0 END, "
                    "pool_tag=CASE WHEN ? < ? AND pool_tag='' "
                    "THEN ? ELSE pool_tag END, "
                    "pool_agent_type=CASE WHEN ? < ? AND pool_agent_type='' "
                    "THEN ? ELSE pool_agent_type END, "
                    "started_at=NULL, "
                    "result_text=CASE WHEN ? >= ? THEN '回收超限(dispatched 超时 50 次)' ELSE result_text END "
                    "WHERE id=? AND status='dispatched'",
                    (_att,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS, _pool_fill,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS, _pool_fill,
                     _att, _STALE_RECOVER_MAX_ATTEMPTS, _tid))
                if c.rowcount:
                    _actually_recovered.append(_tid)
                    if _rid:
                        release_busy_slot(_rid, cursor=c)
                    if _seq:
                        c.execute("SELECT status FROM agent_tasks WHERE id=?", (_tid,))
                        _after = c.fetchone()
                        if _after and _after[0] == "failed":
                            _sync_event_failed(
                                _seq,
                                "回收超限：dispatched 超时回收 50 次仍无有效认领，任务判死")
            _rt_db.commit()
            if _actually_recovered:
                log.info(f"recover stale dispatched: {len(_actually_recovered)}/{len(stale_rows)} "
                         f"tasks ({len(stale_rows) - len(_actually_recovered)} skipped: active)")
        except Exception as _e:
            _rt_db.rollback()
            _actually_recovered = []
            log.warning(f"recover stale dispatched failed: {_e}")

    if not _actually_recovered:
        return
    from src.domains.runtime.engine.os_adapter import TERM_GRACE_SECONDS
    _recovered_ids = {str(_tid) for _tid in _actually_recovered}
    _kill_jobs = []
    for _tid, _rid, _seq, _attempts in to_recover:
        if str(_tid) not in _recovered_ids:
            continue
        _d = detail[str(_tid)]
        _kill_jobs.append(({"cwd": _d[0], "id": _tid}, backend_by_rid[_rid],
                           _stale_pids.get(str(_tid), [])))

    def _run_kill(job):
        try:
            _kill_stale_engine(job[0], job[1], pids=job[2])
        except Exception as _ke:
            log.warning(f"recover: kill stale engine failed for task {job[0]['id']}: {_ke}")

    _workers = [threading.Thread(target=_run_kill, args=(_j,), daemon=True)
                for _j in _kill_jobs]
    for _t in _workers:
        _t.start()
    _deadline = time.monotonic() + float(TERM_GRACE_SECONDS)
    for _t in _workers:
        _t.join(max(0.0, _deadline - time.monotonic()))


def _paged_active_candidates(cursor, select_sql: str, where: str, params: tuple,
                             order_sql: str, active_issue: set, active_agent: set,
                             limit: int, label: str) -> list:
    """分页枚举候选并按活跃会话快照过滤（FIFO 顺序），返回最多 ``limit`` 个 id。

    ``claim()`` 与 ``claim_by_tag()`` 的候选枚举共用本函数，避免分页/过滤/截断
    告警两份实现分叉；两者仅 SELECT/WHERE/ORDER 的表别名不同。
    """
    out: list = []
    _offset = 0
    _scanned = 0
    _truncated = False
    for _page in range(_CLAIM_CANDIDATE_SCAN_PAGES):
        cursor.execute(
            f"{select_sql} WHERE {where} ORDER BY {order_sql} "
            f"LIMIT {_CLAIM_CANDIDATE_SCAN_LIMIT} OFFSET {_offset}", params)
        rows = cursor.fetchall() or []
        if not rows:
            break
        _scanned += len(rows)
        for _id, _isid, _asid in rows:
            _isid = str(_isid or "")
            if _isid:
                if _isid in active_issue:
                    continue
            elif str(_asid or "") in active_agent:
                continue
            out.append(_id)
            if len(out) >= limit:
                return out
        if len(rows) < _CLAIM_CANDIDATE_SCAN_LIMIT:
            break
        _offset += _CLAIM_CANDIDATE_SCAN_LIMIT
        if _page == _CLAIM_CANDIDATE_SCAN_PAGES - 1:
            _truncated = True
    if _truncated and len(out) < limit:
        log.warning(
            f"{label}: scan truncated scanned={_scanned} picked={len(out)} "
            f"limit={limit} page={_CLAIM_CANDIDATE_SCAN_LIMIT} "
            f"pages={_CLAIM_CANDIDATE_SCAN_PAGES}"
            f" — 队列深于扫描窗口，可调 GRAPE_CLAIM_SCAN_PAGES/GRAPE_CLAIM_SCAN_PAGE")
    return out


def _claim_scan_candidates(cursor, where: str, params: tuple, active_issue: set,
                           active_agent: set, limit: int) -> list:
    """``claim()`` 定向/池任务候选枚举（无表别名，FIFO）。"""
    return _paged_active_candidates(
        cursor, "SELECT id, issue_session_id, agent_session_id FROM agent_tasks",
        where, params, "created_at ASC, id ASC",
        active_issue, active_agent, limit, "claim")


def _claim_runtime_candidates(runtime_id, deterministic_only: bool = False) -> list:
    """为 ``claim()`` 枚举候选：定向任务优先，其次池任务（FIFO）。

    多库拓扑下走锁外只读连接；单库/SQLite 拓扑回落 db_lock 路径，枚举仍在锁内，
    只降低单次枚举工作量、不改锁口径。锁内再复核候选并原子 UPDATE。
    """
    try:
        with _rt_read_ctx() as c:
            active_issue, active_agent = _active_session_snapshot(c)
            _pk_sql, _pk_param = _claim_park_fragment(c)
            _limit = _CLAIM_CANDIDATE_LIMIT
            out = _claim_scan_candidates(
                c, f"runtime_id=? AND status='queued'{_pk_sql}",
                (runtime_id,) + tuple(_pk_param), active_issue, active_agent, _limit)
            if len(out) >= _limit or deterministic_only:
                return out
            _is_plugin = False
            try:
                from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
                _is_plugin = is_plugin_mode()
            except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                pass
            if _is_plugin:
                return out
            if _runtime_broadcast_enabled(c, runtime_id):
                _pool_where = "runtime_id=0 AND pool_agent_type != ''"
            else:
                _pool_where = ("runtime_id=0 AND pool_agent_type != '' "
                               "AND COALESCE(pool_engine_ids,'') NOT IN ('', '[]')")
            _pool = _claim_scan_candidates(
                c, f"{_pool_where} AND status='queued'{_pk_sql}",
                tuple(_pk_param), active_issue, active_agent, _limit + len(out))
            _seen = set(out)
            for _tid in _pool:
                if _tid in _seen:
                    continue
                out.append(_tid)
                if len(out) >= _limit:
                    break
            return out
    except Exception as _e:
        log.warning(f"claim: lock-free candidate enumeration failed: {_e}")
        return []


_CLAIM_REVIEW_COLUMNS = (
    "id", "status", "runtime_id", "pool_agent_type", "pool_engine_ids",
    "pool_engine_uids", "pool_selector", "issue_session_id", "agent_session_id",
    # 云沙箱 claim 门要判「该任务有没有可用 LLM」，需要归属字段（只多两列，同一行）
    "user_id", "repo_key",
)
_CLAIM_REVIEW_SELECT = ", ".join(_CLAIM_REVIEW_COLUMNS)


def _claim_review_rows(cursor, ids) -> dict:
    """按 ID 集合批量读候选判定字段（一次 SQL，条数不随候选数增长）。"""
    ids = [str(_i) for _i in (ids or [])]
    if not ids:
        return {}
    _ph = ",".join("?" for _ in ids)
    cursor.execute(
        f"SELECT {_CLAIM_REVIEW_SELECT} FROM agent_tasks WHERE id IN ({_ph})",
        tuple(ids))
    return {str(r[0]): dict(zip(_CLAIM_REVIEW_COLUMNS, r))
            for r in (cursor.fetchall() or [])}


def _active_session_snapshot(cursor) -> tuple[set, set]:
    """活跃会话串行槽快照：`_session_serial_conds_split` 的两支互斥口径的唯一实现。

    候选 issue_session_id 非空 → 只比活跃行 issue_session_id（进 active_issue）；
    为空 → 比活跃行 agent_session_id（进 active_agent）。active_agent 收录全部活跃行
    的 agent_session_id（含空串），不因该行 issue_session_id 非空而丢弃——活跃行在
    锁外枚举之后、锁内复核之前才流入 dispatched/running 时，只有这一口径能挡住
    共享同一 agent 会话、issue_session_id 为空的候选，保证串行槽不被并发放宽。
    """
    cursor.execute("SELECT issue_session_id, agent_session_id FROM agent_tasks "
                   "WHERE status IN ('dispatched','running')")
    _rows = cursor.fetchall() or []
    active_issue = {str(r[0]) for r in _rows if r[0]}
    active_agent = {str(r[1] or "") for r in _rows}
    return active_issue, active_agent


def _runtime_provider_template_ready(runtime_id) -> bool:
    """本引擎 provider 模板/绑定是否可调度（Issue #24 次 provider 闸门）。

    认领侧只做 provider 作用域判定：runtime → (provider_id, engine_type, template_id)，
    由 mgmt 模板注册表 + 绑定表给出 ready/reason。失效模板的引擎不得作为回池任务的
    次副本；定向任务不走此闸，交执行层收敛。

    依赖 mgmt ``sandbox_template_ready`` 的新实现（注册表 enabled/last_check_status
    + 绑定 status 双判定），本函数不自持进程内缓存；判定按「一轮 claim」复用一次，
    由 ``_claim_prepare_candidates`` 写入快照，避免逐候选重复探测。读失败 fail-open。
    """
    try:
        _rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        return True
    if _rid <= 0:
        return True
    try:
        from src.domains.mgmt.public import sandbox_template_ready
        from src.domains.runtime.public import engine_provider_template
        _pid, _eng, _tid = engine_provider_template(_rid)
    except Exception as e:  # noqa: BLE001 - fail-open，保留认领能力
        log.warning(f"claim: provider template probe failed runtime={_rid}: {e}")
        return True
    if not (_pid and _tid):
        return True
    try:
        _ready, _reason = sandbox_template_ready(_pid, _eng, _tid)
    except Exception as e:  # noqa: BLE001 - fail-open
        log.warning(f"claim: provider template readiness probe failed "
                    f"runtime={_rid} provider={_pid}: {e}")
        return True
    if not _ready:
        log.warning(f"claim: engine {_rid} provider template not ready "
                    f"({_reason or '-'}); skip as secondary provider")
        return False
    return True


def _claim_guard_snapshot(cursor, runtime_id) -> dict:
    """runtime 级守卫数据一次取齐：engine_uid / agent_tags / 磁盘判定。"""
    engine_uid = ""
    try:
        row = cursor.execute(
            "SELECT engine_uid FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        engine_uid = (row[0] or "").strip().lower() if row else ""
    except Exception as _e:
        log.debug(f"claim: engine_uid snapshot unavailable for {runtime_id}: {_e}")
    tags: set | None = set()
    try:
        from src.domains.runtime.engine.agent_tags import load_engine_tags
        tags = set(load_engine_tags(cursor, runtime_id) or ())
    except Exception as _e:
        tags = None
        log.debug(f"claim: engine tags snapshot unavailable for {runtime_id}: {_e}")
    try:
        disk = _disk_guard_decision(cursor, "", runtime_id)
    except Exception as _e:
        log.debug(f"claim: disk snapshot unavailable for {runtime_id}: {_e}")
        disk = None
    cloud = None
    try:
        from src.domains.runtime.engine.claim_cloud_gate import cloud_claim_snapshot
        cloud = cloud_claim_snapshot(cursor, runtime_id)
    except Exception as _e:
        log.debug(f"claim: cloud gate snapshot unavailable for {runtime_id}: {_e}")
        cloud = None
    return {"engine_uid": engine_uid, "tags": tags, "disk": disk, "cloud": cloud}


def _note_cloud_skip(task_id, runtime_id, reason: str, snapshot: dict) -> None:
    """云沙箱门跳过：只记账，不写库（写 blocked_reason 由锁外调用方做）。"""
    try:
        from src.domains.runtime.engine import claim_metrics as _cm
        for fn in ("note_cloud_gate_skip", "note_claim_skip"):
            f = getattr(_cm, fn, None)
            if f:
                f(reason, runtime_id=runtime_id, task_id=task_id)
                break
    except Exception as _e:
        log.debug(f"claim cloud gate metric skipped: {_e}")
    log.info(f"claim guard [cloud]: engine {runtime_id} skip task {task_id} reason={reason}")


def _claim_uid_pool_allows(raw: str, engine_uid: str) -> bool:
    """pool_engine_uids 非空且本引擎 uid 在名单内 → 放行（空/坏值不干预）。"""
    if not raw:
        return False
    try:
        allowed_uids = json.loads(raw)
    except Exception:
        return False
    if not isinstance(allowed_uids, list) or not allowed_uids:
        return False
    uid = (engine_uid or "").strip().lower()
    return bool(uid) and uid in [str(u or "").strip().lower() for u in allowed_uids]


def _claim_row_skip_reason(row, runtime_id, allow_broadcast: bool, snapshot: dict) -> str:
    """按锁外/锁内快照判定单候选是否可进入原子 UPDATE（空串=可认领）。

    纯判定、无副作用：磁盘判定只在快照命中阻断时返回 ``"disk"``，指标与取证日志
    由预筛侧 `_note_disk_decision` 按 runtime 记账一次，锁内复核不重复记账。
    """
    from src.domains.runtime.engine.claim_gate import task_block_reason
    _decision = snapshot.get("disk")
    _block = task_block_reason(
        row, runtime_id, allow_broadcast=allow_broadcast,
        engine_uid=snapshot.get("engine_uid") or "",
        tags=snapshot.get("tags"),
        disk_blocked=bool(_decision and _decision[2]),
        provider_template_ready=snapshot.get("provider_template_ready"))
    if not _block.allowed:
        return _block.reason
    task_id = row.get("id")
    # 云沙箱门：provider 不可用 / 容量满 / 无可用 LLM → 不消费任务（local 不受影响）。
    try:
        from src.domains.runtime.engine.claim_cloud_gate import cloud_skip_reason
        _cloud_reason = cloud_skip_reason(snapshot.get("cloud"), row)
        if _cloud_reason:
            _note_cloud_skip(task_id, runtime_id, _cloud_reason, snapshot)
            return _cloud_reason
    except Exception as _swallow_e:
        log.warning(f"_claim_row_skip_reason: cloud gate swallowed: {_swallow_e}")
        _record_swallowed("service._claim_row_skip_reason.cloud")
    _isid = str(row.get("issue_session_id") or "")
    _asid = str(row.get("agent_session_id") or "")
    if _isid:
        if _isid in (snapshot.get("active_issue") or set()):
            return "session"
    elif _asid in (snapshot.get("active_agent") or set()):
        return "session"
    return ""


def _claim_prepare_candidates(runtime_id, candidate_ids) -> tuple[list, dict, dict]:
    """锁外一次取回候选判定字段 + runtime 守卫快照，纯 Python 预筛出有序队列。

    取数/快照任一异常 → 空队列（fail-closed），不回落逐候选查询。
    """
    candidate_ids = list(candidate_ids or [])
    if not candidate_ids:
        return [], {}, {}
    try:
        with _rt_read_ctx() as c:
            rows = _claim_review_rows(c, candidate_ids)
            allow_broadcast = _runtime_broadcast_enabled(c, runtime_id)
            snapshot = _claim_guard_snapshot(c, runtime_id)
            active_issue, active_agent = _active_session_snapshot(c)
    except Exception as _e:
        log.warning(f"claim: lock-free candidate prefetch failed: {_e}")
        return [], {}, {}
    snapshot = dict(snapshot)
    snapshot["active_issue"] = active_issue
    snapshot["active_agent"] = active_agent
    # 只有存在池候选（runtime_id=0）时才探测 provider 模板就绪，且一轮
    # claim 只探测一次（写入快照复用）；空转轮询不额外压库。
    if any(int((_r or {}).get("runtime_id") or 0) == 0 for _r in rows.values()):
        snapshot["provider_template_ready"] = _runtime_provider_template_ready(runtime_id)
    if snapshot.get("disk"):
        _note_disk_decision(candidate_ids[0], runtime_id, snapshot["disk"])
    try:
        eligible = []
        _llm_blocked = []
        for _tid in candidate_ids:
            _row = rows.get(str(_tid))
            _reason = _claim_row_skip_reason(_row, runtime_id, allow_broadcast, snapshot)
            if _reason:
                if _reason == "cloud_llm_unavailable":
                    _llm_blocked.append((_tid, _row))
                continue
            eligible.append(_tid)
        # 锁外写 blocked_reason（配置恢复后自动可领；写失败不影响本轮认领）
        if _llm_blocked:
            try:
                from src.domains.runtime import public as _rt_public
                _snap = snapshot.get("cloud") or {}
                for _tid, _row in _llm_blocked:
                    _rt_public.mark_task_llm_blocked(
                        str(_tid),
                        reason=str(((_snap.get("llm_reasons") or {}).get(str(_tid)))
                                   or "no_user_credential"),
                        message="该任务没有可用 LLM 凭据：未被领取，配置后自动恢复",
                        hint="在用户/仓库/系统 LLM 凭据区配置对应 engine 或 common 凭据",
                        source="",
                        engine_type=str(_snap.get("engine_type") or ""),
                        mode=str(_snap.get("mode") or "user"))
            except Exception as _be:
                log.warning(f"claim: llm blocked marker failed: {_be}")
    except Exception as _e:
        log.warning(f"claim: lock-free candidate prefilter failed: {_e}")
        return [], {}, {}
    return eligible, rows, snapshot


def claim(runtime_id, expected_task_id=None, expected_event_seq=None, deterministic_only: bool = False) -> dict | None:
    """原子抢单 + 串行槽（见 multi-issue-isolation-design.md §3.3 / concurrency-design.md §2.3）。

    串行粒度（M2）：任务带 issue_session_id → 同 Issue 严格串行（跨 Issue 并行）；
    issue_session_id 为空（旧任务/#0 事件）→ 回退按 agent_session_id 串行（现状语义）。

    引擎池（agent-cluster-design.md §4.2）：本引擎属于某 Agent 池时，除自己的队列外，
    还可领取该池的未定任务（runtime_id=0 + pool_agent_type 匹配，领取后 runtime_id 定为
    本引擎）。affinity_runtime_id 命中本引擎的任务优先（会话亲和，§4.5）。
        deterministic_only=True（Issue #699 Phase 3，local_claimer 确定性认领用）：
    只认领 runtime_id 绑定到本引擎的定向 queued 任务，跳过 legacy 池兜底；
    默认 False，行为与历史完全一致。

    Issue #3927（审查 R5）：claim 的锁口径归因——`lock_owner("claim")` 使
    db_lock 的慢等待/持有指标可按 claim 与 complete/update_task_status 区分，
    灰度前据此确认 17–50s 排队命中的是哪把锁/哪个 owner。

    Issue #6734（双重校验）：本入口对引擎维度的容量不设服务端闸——直接 claim 是
    worker 主动按 runtime_id 取活，worker 自身按 `agent_runtimes.max_concurrent` 只领
    到自己槽位内的任务（领多丢弃由上方 stale-dispatched 回收兜底）；定向/绑定任务由
    派发侧 engine_select 选引擎时已按空槽过滤。跨引擎的 worker（凭据）维度无法由单个
    worker 自控，故本入口在此补 `_worker_saturated` 闸；claim_by_tag 则由引擎闸 + worker
    闸共同构成双重校验。
    """
    from src.kernel.lock_instrument import lock_owner
    _recover_stale_dispatched()
    _claim_candidates: list = []
    _claim_snapshot: dict = {}
    if expected_task_id is None:
        _claim_candidates = _claim_runtime_candidates(runtime_id, deterministic_only)
        _claim_candidates, _, _claim_snapshot = _claim_prepare_candidates(
            runtime_id, _claim_candidates)
    with lock_owner("claim"), db_lock:
        c = _rt_db.cursor()
        try:
            from src.domains.runtime.engine.claim_gate import engine_claim_block
            # 定向认领是 worker 主动按 runtime_id 取活：身份已由本次调用证明，
            # 不重复用探活/健康行判死；后端可用性与容量仍与 claim_by_tag 同尺。
            _egate = engine_claim_block(c, runtime_id, check_executor=False,
                                        check_capacity=False)
            if not _egate.allowed:
                try:
                    from src.kernel.claim_metrics import record_rejected as _rec_rej
                    _rec_rej(runtime_id, _egate.reason)
                except Exception as _me:  # noqa: BLE001 - 指标失败不影响拒绝结论
                    log.debug(f"claim gate: reject metric failed for {runtime_id}: {_me}")
                _log_claim_reject_throttled(
                    runtime_id, _egate.reason,
                    detail=(f", {_egate.detail}" if _egate.detail else ""))
                return None
            if _claim_capacity_gate(c, runtime_id):
                _rt_db.commit()
                return None
            try:
                _bound = (expected_task_id is not None
                          or expected_event_seq is not None
                          or bool(deterministic_only))
                if not _env_visibility_allows(runtime_id, cursor=c, bound=_bound):
                    return None
            except Exception as _eve:
                log.warning(f"claim: env visibility gate failed for {runtime_id}: {_eve}")
            _allow_broadcast = _runtime_broadcast_enabled(c, runtime_id)
            if expected_task_id is not None or _allow_broadcast:
                _pool_match_sql = "(runtime_id=? OR (COALESCE(runtime_id,0)=0 AND pool_agent_type != ''))"
            else:
                _pool_match_sql = "runtime_id=?"

            _pk_sql, _pk_param = _claim_park_fragment(c)
            if expected_task_id is not None:
                c.execute(f"""
                    SELECT id FROM agent_tasks
                    WHERE id=? AND event_seq=? AND status='queued'
                      AND {_pool_match_sql}
                      AND {_session_serial_guard_sql('agent_tasks', 'a2')}
                    LIMIT 1
                """, (expected_task_id, expected_event_seq, runtime_id))
                row = c.fetchone()
                if not row:
                    db.commit()
                    return None
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (row[0],))
                _pe_row = c.fetchone()
                if _pe_row and _pe_row[0]:
                    try:
                        _allowed = json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            if _pool_filter_allows_uid(c, row[0], runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            db.commit()
                            return None
                    except Exception as _swallow_e:
                        log.warning(f"claim: swallowed exception: {_swallow_e}")
                        _record_swallowed("service.claim")
                task_id = row[0]
            else:
                _candidate_ids = _claim_candidates
                if not _candidate_ids:
                    _rt_db.commit()
                    return None

            _is_bound = expected_task_id is not None
            _cand = [task_id] if _is_bound else _candidate_ids[:_CLAIM_CANDIDATE_LIMIT]
            if not _is_bound:
                _lock_rows = _claim_review_rows(c, _cand)
                _active_issue, _active_agent = _active_session_snapshot(c)
                _lock_snapshot = dict(_claim_snapshot)
                _lock_snapshot["active_issue"] = _active_issue
                _lock_snapshot["active_agent"] = _active_agent
            claimed = False
            _evt_seq = None
            for task_id in _cand:
                if _is_bound:
                    from src.domains.runtime.engine.claim_gate import task_claim_block
                    _tblock = task_claim_block(c, runtime_id, task_id,
                                               allow_broadcast=_allow_broadcast)
                    if not _tblock.allowed:
                        log.info(f"claim: bound task {task_id} not claimable "
                                 f"({_tblock.reason}), reject")
                        db.commit()
                        return None
                    # 云沙箱门：定向认领同样不得消费不可执行任务（local 不受影响）。
                    try:
                        from src.domains.runtime.engine.claim_cloud_gate import (
                            cloud_claim_snapshot as _ccs, cloud_skip_reason as _csr)
                        _csnap = _ccs(c, runtime_id)
                        if _csnap:
                            _brow = _claim_review_rows(c, [task_id]).get(str(task_id)) or {}
                            if _csr(_csnap, _brow):
                                _note_cloud_skip(task_id, runtime_id,
                                                 _csr(_csnap, _brow), {"cloud": _csnap})
                                db.commit()
                                return None
                    except Exception as _cge:
                        log.debug(f"claim: bound cloud gate skipped: {_cge}")
                else:
                    if _claim_row_skip_reason(
                            _lock_rows.get(str(task_id)), runtime_id,
                            _allow_broadcast, _lock_snapshot):
                        continue
                _qbc_sql, _qbc_param = _queued_baseline_clear_fragment()
                _park_sql = "" if _is_bound else _pk_sql
                _park_param = () if _is_bound else tuple(_pk_param)
                c.execute(
                    "UPDATE agent_tasks SET status='running', runtime_id=?, started_at=?"
                    + _qbc_sql + " WHERE id=? AND status='queued'" + _park_sql,
                    (runtime_id, datetime.now(timezone.utc).isoformat()) + _qbc_param
                    + (task_id,) + _park_param)
                claimed = c.rowcount > 0
                if claimed:
                    try:
                        from src.domains.runtime.engine.checkpoint import clear_tool_progress
                        clear_tool_progress(task_id)
                    except Exception as _cte:
                        log.debug(f"claim: clear tool progress skipped for {task_id}: {_cte}")
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_half2
                        _bh_half2.note_claim_started(c, runtime_id)
                    except Exception as _bhe:
                        log.debug(f"claim: half-open mark failed for {runtime_id}: {_bhe}")
                    refresh_busy_snapshot(runtime_id, cursor=c)
                    try:
                        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                        _evt_seq = c.fetchone()
                    except Exception as _ee:
                        log.warning(f"claim: sync event running failed for task {task_id}: {_ee}")
                    break
            _rt_db.commit()
        except Exception as e:
            log.warning(f"claim failed: {e}")
            _rt_db.rollback()
            return None
        if not claimed:
            return None

        # 事件置 running：在 claim 事务之外执行（短事务，不与上报/收敛抢同一行锁）
        _ev = locals().get("_evt_seq")
        if _ev and _ev[0]:
            try:
                _rt_db.cursor().execute(
                    "UPDATE events SET status='running', completed_at='' "
                    "WHERE seq=? AND status IN ('pending','running')",
                    (_ev[0],))
                _rt_db.commit()
            except Exception as _ee:
                log.warning(f"claim: sync event running failed for task {task_id}: {_ee}")
                try:
                    _rt_db.rollback()
                except Exception as _swallow_e:
                    log.warning(f"claim: swallowed exception: {_swallow_e}")
                    _record_swallowed("service.claim")
            try:
                from src.domains.runtime.event_store import record_dispatch_receipt
                from src.domains.runtime.pipeline.dispatch_closure import (
                    RECEIPT_PICKED, RECEIPT_STARTED)
                record_dispatch_receipt(_ev[0], [RECEIPT_PICKED, RECEIPT_STARTED])
            except Exception as _re:
                log.warning(f"claim: dispatch receipt failed seq={_ev[0]}: {_re}")
        task = _backfill_claim_event_type(get_task(task_id), "claim")
        if task:
            task["status"] = "running"
            try:
                _isid = task.get("issue_session_id") or ""
                _sid = task.get("runtime_session_id") or ""
                if _isid and _sid:
                    _eng_name = ""
                    with db_lock:
                        c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                        _er = c.fetchone()
                        _eng_name = (_er[0] or "") if _er else ""
                    with db_lock:
                        c.execute("SELECT session_engine FROM issue_agent_session WHERE id=?", (_isid,))
                        _sr = c.fetchone()
                    _ptr_engine = (_sr[0] or "") if _sr else ""
                    if _eng_name and _ptr_engine and _ptr_engine != _eng_name:
                        task["runtime_session_id"] = ""
                        _warned = False
                        try:
                            from src.domains.runtime.engine import backend_health as _bh_cross2
                            _warned = _bh_cross2.note_cross_engine(
                                task_id, runtime_id, _eng_name, _ptr_engine)
                        except Exception as _bhe:
                            log.debug(f"claim: cross-engine metric failed: {_bhe}")
                        if not _warned:
                            log.info(f"claim: drop cross-engine session pointer "
                                     f"(ptr={_ptr_engine} engine={_eng_name} task={task_id})")
            except Exception as e:
                log.warning(f"claim session engine guard failed: {e}")
            if task.get("event_seq"):
                try:
                    from src.domains.runtime.engine.instances import runtime_instance_name as _rin
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("UPDATE events SET runtime=? WHERE seq=?",
                                  (_rin(runtime_id), task["event_seq"]))
                        _rt_db.commit()
                except Exception as e:
                    log.warning(f"claim backfill event runtime failed: {e}")
        from src.domains.runtime.engine.instances import runtime_instance_name
        log.info(f"claim: runtime_id={runtime_id}({runtime_instance_name(runtime_id)}) task={task_id}")
        if task and (task.get("repo_gitcode_token") or ""):
            try:
                _rk = task.get("repo_key") or ""
                if _rk:
                    from src.kernel.token_resolver import TokenResolver
                    from src.domains.mgmt.public import create_provider_from_repo_key
                    _provider = create_provider_from_repo_key(_rk)
                    _resolver = TokenResolver(_provider)
                    for _strategy in _resolver.strategies:
                        if _strategy._fetch(_rk) and _strategy._is_expired(_rk):
                            _fresh_token = _resolver.get_token(_rk)
                            if not _fresh_token:
                                try:
                                    _fresh_token = _get_task_token(task) or ""
                                except Exception as _fte:
                                    log.warning(f"claim: task {task_id} token renew fallback failed: {_fte}")
                            task["repo_gitcode_token"] = _fresh_token
                            if not _fresh_token:
                                log.warning(f"claim: task {task_id} token expired and cannot be renewed → empty token injected")
                            else:
                                log.info(f"claim: task {task_id} token expired, renewed before injection")
                            break
            except Exception as _te:
                log.warning(f"claim: token freshness check failed for task {task_id}: {_te}")
        if task and not (task.get("repo_gitcode_token") or ""):
            try:
                task["repo_gitcode_token"] = _get_task_token(task)
            except Exception as _te:
                log.warning(f"claim: inject token failed for task {task_id}: {_te}")
        if task:
            try:
                _tk = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
                if _tk:
                    _renew_desc = (f"{_SESSION_TOKEN_RENEW_WINDOW}s"
                                   if _SESSION_TOKEN_RENEW_WINDOW is not None else "disabled")
                    apply_synced_session_token(task, _tk)
                    log.info(f"claim: task {task_id} session token fresh "
                             f"(renewed if expiring within {_renew_desc})")
            except Exception as _tke:
                log.warning(f"claim: session token renew failed for task {task_id}: {_tke}")
        try:
            from src.domains.insight.public import record_task_dispatched
            if task:
                _queue_wait = -1
                if task.get("created_at"):
                    try:
                        _created = datetime.fromisoformat(task["created_at"])
                        _queue_wait = (datetime.now(timezone.utc) - _created).total_seconds()
                    except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
                        pass
                record_task_dispatched(task_id, task.get("event_type") or task.get("agent_type") or "other",
                                       runtime_id, _queue_wait)
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass
        return task


def _db_lock_held() -> bool:
    """本线程是否已持有进程级 db_lock（读路径判断是否需要看到未提交写）。

    判据实现在 kernel（服务/路由三处读路径共用一份），这里只做薄封装；
    探测不可用时按未持锁处理（读路径 fail-open）。
    """
    try:
        from src.kernel.db_registry import db_lock_held as _kernel_held
        return _kernel_held()
    except Exception as _e:  # noqa: BLE001 - 判据不可用按未持锁处理（fail-open）
        log.debug(f"db_lock ownership probe unavailable: {_e}")
        return False


@contextlib.contextmanager
def _locked_rt_cursor():
    """原路径：进程级 db_lock + 主库连接（需要看到同线程未提交写的调用方用它）。"""
    with db_lock:
        yield _rt_db.cursor()


def _rt_read_ctx():
    """只读游标选择：多库拓扑且本线程未持锁 → 锁外复用连接；否则 → 原 db_lock 路径。"""
    try:
        from src.kernel import db_registry as _dbreg_gs
        if (_rt_db is _DEFAULT_RT_DB and _dbreg_gs.uses_own_dsn("runtime")
                and not _db_lock_held()):
            from src.kernel.db_registry import read_cursor_for as _rt_read_cursor
            return _rt_read_cursor("runtime")
    except Exception as _e:  # noqa: BLE001 - 拓扑判定失败按原路径处理
        log.debug(f"read cursor path probe failed: {_e}")
    return _locked_rt_cursor()


def get_task(task_id) -> dict | None:
    with _rt_read_ctx() as c:
        _cols = [x for x in _TASK_COLUMNS_LIST if x in _table_columns("agent_tasks")]
        c.execute(
            f"SELECT {', '.join(f't.{col}' for col in _cols)}, "
            f"r.provider as sandbox_provider, r.runtime_type, r.runtime_info, r.name as runtime_name "
            f"FROM agent_tasks t "
            f"LEFT JOIN agent_runtimes r ON t.runtime_id = r.id "
            f"WHERE t.id=?",
            (task_id,))
        row = c.fetchone()
    if not row:
        return None
    _t = dict(zip(_cols + ["sandbox_provider", "runtime_type", "runtime_info", "runtime_name"], row))
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra_with_status
        if isinstance(_t.get("env_extra"), str) and _t["env_extra"]:
            _t["env_extra"], _env_err = decrypt_env_extra_with_status(
                _t["env_extra"], task_id=_t.get("id") or task_id,
                agent_type=_t.get("agent_type") or "",
                credential_id=lambda: runtime_credential_id(_t.get("runtime_id")))
            if _env_err:
                _t["env_extra_error"] = _env_err
    except Exception:  # noqa: BLE001 - best-effort: optional environment/metadata enrichment
        pass
    return _t


def lookup_task_by_event_seq(runtime_id, expected_event_seq) -> dict | None:
    """按 (runtime_id, event_seq) 精确查询许可目标任务（Issue #520），只读。

    许可对号协议：worker 拿到许可后只认「event_seq 对号」的那个任务，
    避免并按/错领。命中返回身份字段，未命中返回 None（许可保留等待入队）。
    """
    try:
        _rid = int(runtime_id or 0)
        _seq = int(expected_event_seq or 0)
    except (TypeError, ValueError):
        return None
    if _rid <= 0 or _seq <= 0:
        return None
    with _rt_read_ctx() as c:
        c.execute(
            "SELECT id, issue_id, event_seq, agent_type, created_at FROM agent_tasks "
            "WHERE runtime_id=? AND event_seq=? LIMIT 1",
            (_rid, _seq))
        row = c.fetchone()
    if not row:
        return None
    return {"task_id": row[0], "issue_id": row[1], "event_seq": row[2],
            "agent_type": row[3], "created_at": row[4]}


def get_task_status_view(task_id) -> dict | None:
    with _rt_read_ctx() as c:
        _cols = [x for x in _STATUS_VIEW_COLUMNS if x in _table_columns("agent_tasks")]
        c.execute(
            f"SELECT {', '.join(_cols)} FROM agent_tasks WHERE id=?",
            (task_id,))
        row = c.fetchone()
    if not row:
        return None
    _row = dict(zip(_cols, row))
    return {
        "id": _row.get("id"),
        "status": _row.get("status"),
        "result_text": _row.get("result_text") or "",
        "exit_code": _row.get("exit_code"),
        "errors": _row.get("errors") or "",
        "created_at": _row.get("created_at"),
        "started_at": _row.get("started_at"),
        "completed_at": _row.get("completed_at"),
    }


def _has_verified_executor(probe_status: str, worker_version: str,
                           credential_id: int = 0, installed=None, healthy=None,
                           backend_status: str = "", cooldown_gate_passed: bool = False,
                           status=None, last_seen_at=None) -> bool:
    """引擎是否有可信的执行器（可安全参与任务认领）。

    本机 CLI 探测注册的引擎 worker_version 为空；在探活通过之前它们只是"展示用"
    条目，认领后任务会零输出挂死（event seq=9491 事故）。

    本机直连（credential_id=0）例外口径（Issue #592 对齐 origin/weekly-10）：
    本机探活结果**不落库**（save_agent_runtimes 只写 installed/version/healthy，
    probe_status 仅由远端 worker 上报写入），因此本机行的 probe_status 恒为 pending。
    按 installed+healthy 判定：放行真实可用的本机引擎，保留「未安装 / 探活失败」保护。

    Issue #3928：probe_status 的 fail/failed/spawn_failed/model_unreachable 与
    backend_status 的 degraded/unavailable、healthy=0 一律拒绝认领（worker_version
    不再短路放行）；pending/unknown 保留旧兼容，避免老 worker 全量停摆。

    冷却过期（``cooldown_gate_passed=True``，与 ``backend_health.claim_eligible``
    同尺）后放行一次半开试探——degraded 与 unavailable 同一口径。否则
    backend_status=unavailable 的云引擎会永久拒领：认领被拒 → 无 task_success
    → 永远无法恢复（2026-12-24 issue #98 实证：probe ok/online 的 3350 因
    stale unavailable 排队 8 分钟未认领，而派发候选过滤已按 claim_eligible 放行）。
    """
    _ps = (probe_status or "").strip().lower()
    _bs = (backend_status or "").strip().lower()
    from src.domains.runtime.engine.health import (
        PROBE_FAILURE_STATUSES as _probe_fail,
        is_concurrent_occupied as _is_concurrent,
    )
    if not _is_concurrent(_ps) and (_ps in _probe_fail or _ps in ("degraded", "unavailable")):
        _local_degraded_ok = (_ps == "degraded" and not (credential_id or 0)
                              and bool(installed) and healthy is not False)
        if not _local_degraded_ok:
            return False
    if _bs in ("degraded", "unavailable"):
        if not cooldown_gate_passed:
            return False
    if healthy is not None and not bool(healthy):
        return False
    if installed is not None and not int(installed or 0):
        return False
    if not (credential_id or 0):
        return bool(installed) and bool(healthy)
    return bool(worker_version) or _ps not in ("pending",)


def _normalize_task_priority_map(raw) -> dict[int, int]:
    """Issue #3564：任务优先级映射归一化（{engine_id: 1..9}，1 最高）。

    归一化唯一真源 = src.domains.mgmt.pipeline_config.normalize_engine_priorities
    （与写侧校验 / copy_scene 清洗同一把尺子）；此处仅负责 JSON 字符串入参解析、
    键转 int（认领侧按 int engine_id 比对）与正 id 过滤。
    """
    if not raw:
        return {}
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            return {}
    try:
        from src.domains.mgmt.pipeline_config import normalize_engine_priorities
        _canon = normalize_engine_priorities(data)
    except Exception:
        return {}
    out: dict[int, int] = {}
    for _k, _p in _canon.items():
        try:
            _eid = int(_k)
        except (TypeError, ValueError):
            log.warning("normalize_task_priority_map: skip non-numeric engine id %r", _k)
            continue
        if _eid > 0:
            out[_eid] = _p
    return out


def _task_queued_age_seconds(created_at) -> float:
    """queued 任务已等待秒数；无法解析返回 0（不触发超时旁路）。"""
    if not created_at:
        return 0
    try:
        _s = str(created_at).strip().replace("Z", "+00:00")
        _dt = datetime.fromisoformat(_s)
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - _dt).total_seconds())
    except Exception:
        return 0


def _engine_claimable_now(cursor, engine_id: int, task_tag: str, task_repo: str,
                          task_uid: int, capacity_cache: dict | None = None) -> bool:
    """Issue #3564 优先级闸尺子：高优引擎当前可接取（物理可达 + 健康分达标 + 未满载）。

    与 claim_by_tag 认领守卫链同口径（QA #3564：不可接取的高优引擎不得压制低优）：
    - 幽灵执行器闸复用 _has_verified_executor（与 claim_by_tag 认领前同口径：
      probe_status=pending 且无 worker_version 的远端引擎、spawn_failed、未安装/不健康
      的本机引擎均不构成可接取）；
    - 可达判定复用 _check_pool_engines_reachable（在线/健康/探活/tag/scope）；
    - 健康分闸复用 health_scorer.is_healthy(force_refresh=True)（与 claim_by_tag 的
      低分拦截同一把尺子：现算不读 60s 缓存陈旧分；判定异常时保守视为不可接取）；
    - 满槽判定复用 _engine_has_free_slot（与 claim_by_tag 同一把 _real_active_count 尺子；
      读异常按不可接取 fail-closed）。
    max_concurrent 为空/0 视为不限并发。Lock contract：调用方已持有 db_lock。
    """
    try:
        cursor.execute("SELECT probe_status, credential_id, installed, healthy, "
                       "status, last_seen_at FROM agent_runtimes WHERE id=?", (engine_id,))
        _pv = cursor.fetchone()
        _probe_status = (_pv[0] or "") if _pv else ""
        _cred_id = (_pv[1] or 0) if _pv else 0
        # 保留 NULL 语义（None = 旧库/缺列 fail-open），不提前 bool() 成 0。
        _installed = _pv[2] if _pv else None
        _healthy_flag = _pv[3] if _pv else None
        _status = (_pv[4] if _pv and len(_pv) > 4 else None)
        _last_seen = (_pv[5] if _pv and len(_pv) > 5 else None)
        _worker_version = ""
        try:
            cursor.execute("SELECT worker_version FROM agent_runtimes WHERE id=?", (engine_id,))
            _wv = cursor.fetchone()
            _worker_version = (_wv[0] or "") if _wv else ""
        except Exception:
            _worker_version = ""
        if not _has_verified_executor(_probe_status, _worker_version,
                                       credential_id=_cred_id,
                                       installed=_installed, healthy=_healthy_flag,
                                       status=_status, last_seen_at=_last_seen):
            return False
    except Exception:
        return False
    try:
        if not _check_pool_engines_reachable(
                [engine_id], task_tag or "", task_repo or "", task_user_id=task_uid or 0):
            return False
    except Exception:
        return False
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_engine_healthy
        if not _is_engine_healthy(engine_id, force_refresh=True):
            return False
    except Exception as _he:
        log.warning(f"claim guard [priority]: health check failed for engine {engine_id}: {_he}, "
                    f"treat as not claimable")
        return False
    try:
        if not _engine_has_free_slot(cursor, engine_id, fail_open=False):
            return False
    except Exception:
        return False
    try:
        if _engine_claim_capacity_state(cursor, engine_id, capacity_cache)[0]:
            return False
    except Exception as _swallow_e:
        log.warning(f"_engine_claimable_now: swallowed exception: {_swallow_e}")
        _record_swallowed("service._engine_claimable_now")
    return True


def _claim_priority_gate(cursor, task_id: str, runtime_id: int) -> tuple[bool, str]:
    """Issue #3564 认领侧优先级闸（claim_by_tag 守卫链末尾、FIFO 跳过段之前）。

    池内存在 p' < 本机 p 且当前可接取（可达+健康分达标+未满载）的引擎时，跳过该任务继续下一个；
    否则放行。未配置 engine_priorities（空列）= 旧行为，直接放行且不产生决策日志。
    未配置优先级的机器按池内最低档（ENGINE_PRIORITY_DEFAULT=9）处理。
    候选判定限定在任务 pool_engine_ids 与优先级映射的交集内（QA #3564：入队池已按
    健康过滤，被排除出池的高优引擎不得压制池内低优）；pool_engine_ids 为空（全量
    广播）维持旧语义——遍历全部映射键。
    queued 超时（>= _STALE_QUEUED_THRESHOLD）后忽略优先级，防高优可达但从不出手饿死低优。

    Lock contract：调用方（claim_by_tag）已持有 db_lock，判定与认领同临界区。
    返回 (should_skip, log_message)。
    """
    try:
        if "engine_priorities" not in _table_columns("agent_tasks"):
            return False, ""
        cursor.execute(
            "SELECT engine_priorities, pool_engine_ids, created_at, pool_tag, repo_key, user_id "
            "FROM agent_tasks WHERE id=?", (task_id,))
        _row = cursor.fetchone()
        if not _row:
            return False, ""
        pmap = _normalize_task_priority_map(_row[0])
        if not pmap:
            return False, ""
        _age = _task_queued_age_seconds(_row[2])
        if _age >= _STALE_QUEUED_THRESHOLD:
            return False, (f"claim guard [priority]: bypass task={task_id} runtime={runtime_id} "
                           f"queued {int(_age)}s >= {_STALE_QUEUED_THRESHOLD}s, ignore priority")
        _pool_ids: set[int] = set()
        try:
            _pool_raw = json.loads(_row[1]) if _row[1] else []
            if isinstance(_pool_raw, list):
                _pool_ids = {int(_x) for _x in _pool_raw
                             if isinstance(_x, (int, str)) and str(_x).strip().isdigit()}
        except Exception:
            _pool_ids = set()
        if _pool_ids:
            pmap = {eid: p for eid, p in pmap.items() if eid in _pool_ids}
            if not pmap:
                return False, ""
        _task_tag = _row[3] or ""
        _task_repo = _row[4] or ""
        _task_uid = _row[5] or 0
        _own_p = pmap.get(runtime_id, ENGINE_PRIORITY_DEFAULT)
        _cap_cache: dict = {}
        for _eid in sorted(pmap, key=lambda _e: (pmap[_e], _e)):
            _p = pmap[_eid]
            if _p >= _own_p:
                continue
            if _engine_claimable_now(cursor, _eid, _task_tag, _task_repo, _task_uid,
                                     capacity_cache=_cap_cache):
                return True, (
                    f"claim guard [priority]: skip task={task_id} for runtime={runtime_id} "
                    f"(p={_own_p}) — engine {_eid}(p={_p}) reachable and not full")
        return False, ""
    except Exception as _e:
        log.warning(f"claim guard [priority]: check failed for task={task_id} runtime={runtime_id}: {_e}")
        return False, ""


def _takeover_placeholder_row(cursor, task_id: str) -> dict | None:
    """读取 takeover placeholder 行（非 placeholder 返回 None）。"""
    from src.domains.runtime.engine.takeover_window import (
        PLACEHOLDER_EVENT_TYPE, PLACEHOLDER_SELECT_SQL,
    )
    try:
        cursor.execute(
            f"SELECT {PLACEHOLDER_SELECT_SQL} FROM agent_tasks WHERE id=? AND event_type=?",
            (task_id, PLACEHOLDER_EVENT_TYPE))
        row = cursor.fetchone()
    except Exception:
        return None
    if not row:
        return None
    cols = [d[0] for d in (cursor.description or [])]
    return dict(zip(cols, row))


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_STAGE_CACHE_TTL_SECONDS = _env_float("GRAPE_STAGE_CACHE_TTL_SECONDS", 5.0)
_STAGE_CACHE_MAX_ENTRIES = int(os.environ.get("GRAPE_STAGE_CACHE_MAX_ENTRIES") or 1024)
_STAGE_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_STAGE_CACHE_LOCK = threading.Lock()


def _current_stage_for_claim(repo_key: str, issue_id, allow_remote: bool = True) -> str:
    cache_key = (str(repo_key or ""), str(issue_id or ""))
    now = time.monotonic()
    with _STAGE_CACHE_LOCK:
        hit = _STAGE_CACHE.get(cache_key)
        if hit and now - hit[0] < _STAGE_CACHE_TTL_SECONDS:
            return hit[1]
    if not allow_remote:
        return ""
    try:
        from src.api.session_store import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
        stage = str(st.get("stage") or "")
    except Exception as _se:
        log.warning(f"claim_by_tag: read issue stage failed {repo_key}/{issue_id}: {_se}")
        stage = ""
    with _STAGE_CACHE_LOCK:
        if len(_STAGE_CACHE) >= _STAGE_CACHE_MAX_ENTRIES:
            _expired = [k for k, v in _STAGE_CACHE.items()
                        if now - v[0] >= _STAGE_CACHE_TTL_SECONDS]
            for _k in _expired:
                _STAGE_CACHE.pop(_k, None)
            while len(_STAGE_CACHE) >= _STAGE_CACHE_MAX_ENTRIES:
                _STAGE_CACHE.pop(next(iter(_STAGE_CACHE)), None)
        _STAGE_CACHE[cache_key] = (now, stage)
    return stage


_CLAIM_CANDIDATE_LIMIT = max(1, int(os.environ.get("GRAPE_CLAIM_CANDIDATE_LIMIT", "20")))
_CLAIM_CANDIDATE_SCAN_LIMIT = max(1, int(os.environ.get("GRAPE_CLAIM_SCAN_PAGE", "200")))
_CLAIM_CANDIDATE_SCAN_PAGES = max(1, int(os.environ.get("GRAPE_CLAIM_SCAN_PAGES", "5")))
_PLACEHOLDER_STAGE_PREFETCH_MAX = max(0, int(os.environ.get("GRAPE_CLAIM_STAGE_PREFETCH_MAX", "8")))


def _claim_candidate_sql(tag: str, scope: str, owner_id: str, owner_name: str, cursor,
                         ph_guard_t: str, ph_guard: str, limit: int, uid_hint: int = 0,
                         repos: tuple = ()):
    """绑定型认领（expected_task_id）用的候选 SQL：tag/scope/串行槽 + LIMIT。

    与 FIFO 枚举（_claim_candidates_fifo）同一口径的 tag/scope 过滤，区别是这里把
    「同会话已有 running」交给 SQL 的 _session_serial_guard_sql 判定（只取一行，
    走主键/索引，代价可忽略），供锁内按 expected 身份原子校验。

    ``uid_hint``：user scope 的用户 id，由 _claim_by_tag_plan 在 db_lock 之外解析好
    传进来（审查 M-02：别在锁内做跨域 username → uid 解析）；为 0 时才就地解析。
    """
    _tag_match = ("(t.pool_tag!='' AND COALESCE(t.runtime_id,0)=0)" if tag == "all"
                  else "(t.pool_tag=? AND COALESCE(t.runtime_id,0)=0)")
    _tag_match_noprefix = ("(pool_tag!='' AND COALESCE(runtime_id,0)=0)" if tag == "all"
                           else "(pool_tag=? AND COALESCE(runtime_id,0)=0)")
    params: list = [] if tag == "all" else [tag]
    if scope == "repo":
        _match_ph, _match_args = _claim_repo_match(_claim_repo_set(owner_id, repos))
        params.extend(_match_args)
        return (
            "SELECT t.id FROM agent_tasks t "
            f"WHERE {_tag_match} AND t.status='queued'{ph_guard_t} "
            f"AND {_claim_repo_key_expr('t')} IN ({_match_ph}) "
            f"AND {_session_serial_guard_sql('t', 'a2')} "
            f"ORDER BY t.created_at ASC LIMIT {int(limit)}"
        ), params
    if scope == "user":
        uid = str(uid_hint or "").strip()
        if not uid or uid == "0":
            from src.domains.mgmt import public as _mgmt_public_uid
            uid = str(_mgmt_public_uid.account_id_by_username_ci_any(
                owner_name, cursor=cursor) or "")
        params.append(uid)
        return (
            "SELECT t.id FROM agent_tasks t "
            f"WHERE {_tag_match} AND t.status='queued'{ph_guard_t} AND t.user_id=? "
            "AND (COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]') "
            "OR COALESCE(t.pool_engine_uids,'') NOT IN ('', '[]')) "
            f"AND {_session_serial_guard_sql('t', 'a2')} "
            f"ORDER BY t.created_at ASC LIMIT {int(limit)}"
        ), params
    return (
        "SELECT id FROM agent_tasks "
        f"WHERE {_tag_match_noprefix} AND status='queued'{ph_guard} "
        f"AND {_session_serial_guard_sql('agent_tasks', 'a2')} "
        f"ORDER BY created_at ASC LIMIT {int(limit)}"
    ), params
def _claim_repo_key_expr(alias: str = "t") -> str:
    """认领 repo 比较列：SQLite 用 ``LOWER()`` 对齐 ASCII 折叠，MySQL 用原列。

    MySQL 文本列按 ``*_ci`` collation 比较，``LOWER()`` 既无收益又使
    ``idx_agent_tasks_repo_status (repo_key, status)`` 失效（表达式键还需生成列）。
    SQLite 侧由 ``202612170008`` 的 ``(runtime_id, LOWER(repo_key), status)`` 索引兜底。
    """
    from src.kernel.session_manager import _is_mysql_backend
    return f"{alias}.repo_key" if _is_mysql_backend() else f"LOWER({alias}.repo_key)"


def _claim_repo_set(owner_id: str, repos: tuple = ()) -> list:
    """repo 作用域认领的仓库集合（Issue #5237）：主仓库(owner_id) ∪ 绑定集合，保序去重。

    owner_id 可能是「owner/repo」也可能带平台前缀，绑定集合存的是 ``provider:owner/repo``，
    统一剥前缀后比对——与任务行 t.repo_key 的裸名/带前缀两种存量写法都可比。
    """
    from src.kernel.repo_key import from_repo_key

    out: list = []
    for _raw in (owner_id, *(repos or ())):
        _bare = from_repo_key(str(_raw or "").strip()) or str(_raw or "").strip()
        if _bare and _bare not in out:
            out.append(_bare)
    return out


def _claim_repo_match(repos) -> tuple:
    """repo 作用域认领的 ``<repo 列> IN (...)`` 占位符与参数（Issue #5237）。

    比较列由 ``_claim_repo_key_expr`` 按后端分派（SQLite ``LOWER`` / MySQL 原列）。
    复用 ``kernel.repo_key.repo_key_candidates``：候选集覆盖全部平台卡 provider
    （gitee/gitlab 等非 gitcode/github 绑定仓不再静默失效），空候选集收敛为
    ``("NULL", ())``——``IN (NULL)`` 三值逻辑恒 UNKNOWN，不匹配任何行，且不产生
    ``IN ()`` 语法错误。与 engine_select.py 同口径（S100/D75：占位符与参数同源构造）。

    候选逐项走 ``repo_key_claim_fold``：SQL 侧比较 ``LOWER(t.repo_key)``，候选必须同
    口径折叠才命中（Issue #7246）。SQLite ``LOWER()`` 只折 ASCII，与非 ASCII 原样保留
    的折叠逐字节一致；MySQL ``LOWER()`` 按列 collation 折非 ASCII，非 ASCII 大小写
    变体等价只在 SQLite 成立（见迁移 202612170008 残留风险）。
    """
    from src.kernel.repo_key import repo_key_candidates, repo_key_claim_fold

    cands: list[str] = []
    for _bare in repos or ():
        for _c in (repo_key_candidates(_bare) or [_bare]):
            _folded = repo_key_claim_fold(_c)
            if _folded and _folded not in cands:
                cands.append(_folded)
    if not cands:
        return "NULL", ()
    return ",".join(["?"] * len(cands)), tuple(cands)


def _claim_candidates_fifo(cursor, tag: str, scope: str, owner_id: str, owner_name: str,
                           ph_guard_t: str, limit: int, uid_hint: int = 0,
                           extra_where: str = "",
                           repos: tuple = ()) -> list:
    """锁外枚举可认领候选（FIFO），按顺序返回最多 ``limit`` 个 id。

    2026-11-30：原来候选是「锁内 while 循环 + 相关子查询 NOT EXISTS + id NOT IN(已试过)」，
    每轮重跑一次重查询（单次 3.3~4.4s），一次认领持锁 8~27s，把同进程所有权 DB 操作排死。
    现在改成锁外一次枚举：扫 queued 候选（分页）+ 扫活跃会话集合 + Python 过滤，
    与 _session_serial_conds 同一口径：
        q.issue_session_id != '' → 与活跃行 issue_session_id 相同即阻塞
        q.issue_session_id == '' → 与活跃行 agent_session_id（含空串）相同即阻塞
    """
    _tag_match = ("(t.pool_tag!='' AND COALESCE(t.runtime_id,0)=0)" if tag == "all"
                  else "(t.pool_tag=? AND COALESCE(t.runtime_id,0)=0)")
    params: list = [] if tag == "all" else [tag]
    where = f"{_tag_match} AND t.status='queued'{ph_guard_t}{extra_where or ''}"
    if scope == "repo":
        _match_ph, _match_args = _claim_repo_match(_claim_repo_set(owner_id, repos))
        params.extend(_match_args)
        where += f" AND {_claim_repo_key_expr('t')} IN ({_match_ph})"
    elif scope == "user":
        uid = str(uid_hint or "").strip()
        if not uid or uid == "0":
            from src.domains.mgmt import public as _mgmt_public_uid
            uid = str(_mgmt_public_uid.account_id_by_username_ci_any(
                owner_name, cursor=cursor) or "")
        params.append(uid)
        where += (" AND t.user_id=?"
                  " AND (COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]')"
                  " OR COALESCE(t.pool_engine_uids,'') NOT IN ('', '[]'))")
    from src.domains.runtime.engine import sandbox_queue as _sq_park
    _pk_sql, _pk_param = _sq_park.claim_park_filter(cursor, alias="t")
    where += _pk_sql
    _where_params = tuple(params) + tuple(_pk_param)
    active_issue, active_agent = _active_session_snapshot(cursor)
    return _paged_active_candidates(
        cursor, "SELECT t.id, t.issue_session_id, t.agent_session_id FROM agent_tasks t",
        where, _where_params, "t.created_at ASC, t.id ASC",
        active_issue, active_agent, limit, "claim_by_tag")


def _prefetch_placeholder_stages(candidate_ids, allow_queue: bool) -> None:
    """锁外预热 takeover placeholder 的 issue stage（本进程唯一会发起 GSB hop 的点）。

    2026-11-30：这段原来是锁内 _takeover_placeholder_gate → _current_stage_for_claim 现拉，
    对端一慢就在 db_lock 内叠出 10s 级 ReadTimeout + failover，整进程冻结。
    现在只对本批候选里确实的 placeholder 预热，最多 8 个 key，失败不阻断认领。
    """
    if not allow_queue or not candidate_ids:
        return
    try:
        from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE
        _marks = ",".join("?" for _ in candidate_ids)
        keys: list = []
        with _rt_read_ctx() as c:
            c.execute(
                f"SELECT repo_key, issue_id FROM agent_tasks WHERE id IN ({_marks}) AND event_type=?",
                tuple(candidate_ids) + (PLACEHOLDER_EVENT_TYPE,))
            for _rk, _iid in (c.fetchall() or []):
                k = (str(_rk or ""), str(_iid or ""))
                if k[0] and k[1] and k not in keys:
                    keys.append(k)
        for k in keys[:_PLACEHOLDER_STAGE_PREFETCH_MAX]:
            _current_stage_for_claim(k[0], k[1], allow_remote=True)
    except Exception as _pe:
        log.debug(f"claim_by_tag: placeholder stage prefetch skipped: {_pe}")


def _claim_by_tag_plan(tag: str, runtime_id: int, allow_queue: bool, expected_task_id):
    """db_lock 之外的准备：能力/scope 解析 + 候选枚举 + placeholder stage 预热。

    返回 dict(scope/owner_id/owner_name/has_event_type/candidates)；
    None = 本引擎无该 tag 能力。candidates=None 表示绑定型认领（expected_task_id），
    身份原子校验仍在锁内完成。广播开关只在本函数内用于候选收窄，不写入返回的 plan；
    开关与候选枚举共用同一次锁外只读游标
    （复审 F1：不得另开 _rt_read_ctx() 把 db_lock 带回空队列轮询）。
    """
    with _rt_read_ctx() as c:
        c.execute(
            "SELECT ec.tag, rc.scope, rc.owner_id, rc.owner_name, COALESCE(rc.id,0) "
            "FROM engine_capabilities ec "
            "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
            "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
            "WHERE ec.runtime_id=? AND ec.enabled=1 AND (ec.tag=? OR ec.tag='all')",
            (runtime_id, tag))
        row = c.fetchone()
        _broadcast_enabled = _runtime_broadcast_enabled(c, runtime_id)
        _half_open_probe = False
        if row:
            try:
                from src.domains.runtime.engine.claim_gate import (
                    _runtime_probe_state, half_open_probe_pending)
                _half_open_probe = half_open_probe_pending(
                    _runtime_probe_state(c, runtime_id))
            except Exception as _pe:  # noqa: BLE001 - 读失败按非探测（保持阻断）
                log.debug(f"claim_by_tag: half-open probe check skipped for {runtime_id}: {_pe}")
    if not row:
        return None
    scope = row[1] or "global"
    owner_id = row[2] or ""
    owner_name = row[3] or ""
    _repos: list = []
    if scope == "repo":
        _cred_id = int(row[4] or 0) if len(row) > 4 else 0
        if _cred_id:
            try:
                from src.domains.runtime.public import credential_repo_keys as _crk_plan
                _repos = list(_crk_plan(_cred_id) or [])
            except Exception as _rke:  # noqa: BLE001 - 读不到集合时退回主仓库单值
                log.debug(f"claim_by_tag: repo set resolve failed cid={_cred_id}: {_rke}")
                _repos = []
    _uid = ""
    if scope == "user":
        try:
            from src.domains.mgmt import public as _mgmt_public_uid
            with _rt_read_ctx() as _uc:
                _uid = str(_mgmt_public_uid.account_id_by_username_ci_any(
                    owner_name, cursor=_uc) or "")
        except Exception as _ue:  # noqa: BLE001 - 解析失败按 uid=0 处理（认领不到 user 任务，不误认）
            log.debug(f"claim_by_tag: user scope uid resolve failed: {_ue}")
            _uid = ""
    _cols_cached = _table_columns_if_cached("agent_tasks")
    if _cols_cached is not None:
        _has_event_type = "event_type" in _cols_cached
    else:
        with db_lock:
            _task_cols = _table_columns("agent_tasks")
        _has_event_type = "event_type" in _task_cols
    _explicit_only = not _broadcast_enabled
    plan = {"scope": scope, "owner_id": owner_id, "owner_name": owner_name, "uid": _uid,
            "repos": tuple(_repos), "has_event_type": _has_event_type, "candidates": None,
            "half_open_probe": bool(_half_open_probe)}
    if expected_task_id is not None:
        return plan
    from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE as _PET
    _ph = "" if (allow_queue or not plan["has_event_type"]) else (
        f" AND COALESCE(t.event_type,'') <> '{_PET}'")
    with _rt_read_ctx() as c:
        plan["candidates"] = _claim_candidates_fifo(
            c, tag, scope, owner_id, owner_name, _ph, _CLAIM_CANDIDATE_LIMIT, uid_hint=_uid,
            repos=plan["repos"],
            extra_where=(" AND COALESCE(t.pool_engine_ids,'') NOT IN ('', '[]')"
                         if _explicit_only else ""))
    _prefetch_placeholder_stages(plan["candidates"], allow_queue)
    return plan


def _takeover_placeholder_gate(cursor, task_id: str, allow_queue: bool) -> tuple[bool, str]:
    """claim 前 placeholder 校验（stage/窗口/单通道）；非 placeholder 恒放行。"""
    if not allow_queue:
        return True, ""
    row = _takeover_placeholder_row(cursor, task_id)
    if not row:
        return True, ""
    from src.domains.runtime.engine.takeover_window import placeholder_claimable
    stage = _current_stage_for_claim(row.get("repo_key") or "", row.get("issue_id") or "",
                                      allow_remote=False)
    ok, why = placeholder_claimable(
        row, allow_queue=True, current_stage=stage, cancel_expired=False)
    if not ok and why == "window_passed":
        from src.domains.runtime.engine.takeover_window import (
            WINDOW_PASSED_REASON, cancel_placeholder_with_cursor,
        )
        try:
            cancel_placeholder_with_cursor(cursor, task_id, WINDOW_PASSED_REASON)
            _rt_db.commit()
        except Exception as _ce:
            log.warning(f"claim_by_tag: cancel expired placeholder {task_id} failed: {_ce}")
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"_takeover_placeholder_gate: swallowed exception: {_swallow_e}")
                _record_swallowed("service._takeover_placeholder_gate")
    return ok, why


def _claim_env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


_CLAIM_HEALTH_TTL = _claim_env_float("CLAIM_HEALTH_TTL", 30.0)
_CLAIM_HEALTH_CACHE_MAX = max(1, int(_claim_env_float("CLAIM_HEALTH_CACHE_MAX", 4096)))
_CLAIM_HEALTH_CACHE: dict[int, tuple[float, bool]] = {}
_CLAIM_HEALTH_CACHE_LOCK = threading.Lock()


def _claim_engine_healthy(runtime_id: int) -> bool:
    """认领健康闸：按引擎 TTL 缓存，异常按不健康处理（fail-closed）。

    健康判定只读运动库/健康分表，不做网络 IO，因此可以在 db_lock 之外执行。
    """
    if not runtime_id:
        return True
    _now = time.monotonic()
    if _CLAIM_HEALTH_TTL > 0:
        with _CLAIM_HEALTH_CACHE_LOCK:
            _hit = _CLAIM_HEALTH_CACHE.get(runtime_id)
        if _hit and (_now - _hit[0]) < _CLAIM_HEALTH_TTL:
            return _hit[1]
    try:
        from src.domains.runtime.engine.health_scorer import is_healthy as _is_healthy
        _ok = bool(_is_healthy(runtime_id, force_refresh=True))
    except Exception as _he:
        log.warning(f"claim_by_tag: health check failed for engine {runtime_id}: {_he}, reject this round")
        return False
    if _CLAIM_HEALTH_TTL > 0:
        with _CLAIM_HEALTH_CACHE_LOCK:
            if len(_CLAIM_HEALTH_CACHE) >= _CLAIM_HEALTH_CACHE_MAX:
                _CLAIM_HEALTH_CACHE.clear()
            _CLAIM_HEALTH_CACHE[runtime_id] = (_now, _ok)
    return _ok


def _claim_by_tag_impl(tag: str, runtime_id: int, expected_task_id=None, expected_event_seq=None,
                 allow_queue: bool = False, _llm_blocked=None) -> dict | None:
    """按标签认领任务 + scope 隔离（event-dispatch-redesign-v2.md §2.4）

    scope=global → 可认领所有仓库的 queued 任务
    scope=repo   → 只认领 owner_id 对应仓库的 queued 任务
    scope=user   → 只认领该用户创建的任务

    Issue #4360：``allow_queue=True``（默认关）额外纳入绑定本机的 takeover
    placeholder（当前 stage queued 节点），并在认领前校验 stage/窗口/单通道；
    默认 False 时 placeholder 对 claim_by_tag 不可见（SQL 显式排除）。

    Issue #3927（审查 R5）：同 claim，lock_owner 归因 db_lock 慢等待的持有方。
    """
    from src.kernel.lock_instrument import lock_owner
    from src.domains.runtime.engine.takeover_window import PLACEHOLDER_EVENT_TYPE

    _plan = _claim_by_tag_plan(tag, runtime_id, allow_queue, expected_task_id)
    if _plan is None:
        return None
    scope = _plan["scope"]
    owner_id = _plan["owner_id"]
    owner_name = _plan["owner_name"]
    _has_event_type = _plan["has_event_type"]
    _candidate_ids = _plan["candidates"]
    _ph_guard_t = "" if (allow_queue or not _has_event_type) else (
        f" AND COALESCE(t.event_type,'') <> '{PLACEHOLDER_EVENT_TYPE}'")
    _ph_guard = "" if (allow_queue or not _has_event_type) else (
        f" AND COALESCE(event_type,'') <> '{PLACEHOLDER_EVENT_TYPE}'")

    if expected_task_id is None and not _candidate_ids:
        return None

    # 健康闸与角色集都在锁外完成（临界区只保留单行校验 + 原子 UPDATE）。
    # 冷却已过的半开试探放行：健康分闸读的是熔断期留下的 healthy/score，若这里再拒
    # 一次，backend_status=unavailable 的引擎永远拿不到自证恢复的那次执行。
    if not _claim_engine_healthy(runtime_id) and not _plan.get("half_open_probe"):
        try:
            from src.domains.runtime.engine.instances import runtime_instance_name as _rin_h
            _eng_disp = _rin_h(runtime_id)
        except Exception:  # noqa: BLE001 - 仅用于日志展示名，取不到就退回 numeric id
            _eng_disp = runtime_id
        log.info(f"claim_by_tag: engine {runtime_id}({_eng_disp}) unhealthy "
                 f"(low score/consecutive failures), skip claiming")
        return None

    try:
        from src.domains.runtime.engine.engine_select import (
            engine_capability_tags as _ect, is_agent_role as _is_role)
    except Exception as _gie:
        log.warning(f"claim_by_tag: role guard import failed, fail-closed: {_gie}")
        return None
    try:
        _engine_roles: list = _ect(runtime_id) or []
    except Exception as _ere:
        log.warning(f"claim_by_tag: capability tags lookup failed for engine {runtime_id}: {_ere}")
        _engine_roles = []

    with lock_owner("claim_by_tag"), db_lock:
        c = _rt_db.cursor()
        try:
            from src.domains.runtime.engine.claim_gate import engine_claim_block
            _egate = engine_claim_block(c, runtime_id, check_capacity=False)
            if not _egate.allowed:
                try:
                    from src.kernel.claim_metrics import record_rejected as _rec_rej
                    _rec_rej(runtime_id, _egate.reason)
                except Exception as _me:  # noqa: BLE001 - 指标失败不影响拒绝结论
                    log.debug(f"claim gate: reject metric failed for {runtime_id}: {_me}")
                _log_claim_reject_throttled(
                    runtime_id, _egate.reason,
                    detail=(f", {_egate.detail}" if _egate.detail else ""))
                return None
            _probe_status = ""
            _cred_id, _max_concurrent = 0, None
            try:
                _pv = c.execute(
                    "SELECT COALESCE(probe_status,''), COALESCE(credential_id,0), "
                    "max_concurrent FROM agent_runtimes WHERE id=?",
                    (runtime_id,)).fetchone()
            except Exception:
                _pv = None
            if _pv:
                _probe_status = _pv[0] or ""
                _cred_id = int(_pv[1] or 0)
                _max_concurrent = _pv[2]
            try:
                _note_claim_gate_open(runtime_id, _probe_status)
            except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                pass

            if _max_concurrent is None:
                _mc_row = c.execute(
                    "SELECT max_concurrent FROM agent_runtimes WHERE id=?",
                    (runtime_id,)).fetchone()
                _max_concurrent = _mc_row[0] if _mc_row else None
            _active_before = _real_active_count(c, runtime_id)
            if _max_concurrent and _active_before >= int(_max_concurrent):
                return None
            if _claim_capacity_gate(c, runtime_id):
                _rt_db.commit()
                return None
            _candidate_ids = _plan["candidates"]
            if expected_task_id is not None:
                sql, params = _claim_candidate_sql(
                    tag, scope, owner_id, owner_name, c, _ph_guard_t, _ph_guard, 1,
                    uid_hint=_plan.get("uid") or 0, repos=_plan.get("repos") or ())
                c.execute(
                    sql.replace(" ORDER BY", " AND id=? AND event_seq=? ORDER BY"),
                    tuple(list(params) + [expected_task_id, expected_event_seq]))
                task_row = c.fetchone()
                if not task_row:
                    return None
                task_id = task_row[0]
                c.execute("SELECT pool_engine_ids FROM agent_tasks WHERE id=?", (task_id,))
                _pe_row = c.fetchone()
                if _pe_row and _pe_row[0]:
                    try:
                        _allowed = json.loads(_pe_row[0])
                        if _allowed and runtime_id not in _allowed:
                            if _pool_filter_allows_uid(c, task_id, runtime_id):
                                _allowed = None
                        if _allowed and runtime_id not in _allowed:
                            return None
                    except Exception as _swallow_e:
                        log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                        _record_swallowed("service.claim_by_tag")
                _candidate_ids = [task_id]
            elif not _candidate_ids:
                return None

            _is_bound = expected_task_id is not None
            claimed = False
            _evt_seq = None
            for task_id in _candidate_ids[:_CLAIM_CANDIDATE_LIMIT]:
                _skip = False
                if _is_bound:
                    _bt_row = c.execute("SELECT pool_tag FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
                    _bt_tag = (_bt_row[0] or "").strip().lower() if _bt_row else ""
                    if (_is_role(_bt_tag) and _bt_tag not in _engine_roles
                            and "all" not in _engine_roles):
                        log.warning(f"claim_by_tag: engine {runtime_id} caps={_engine_roles} "
                                    f"mismatch task {task_id} pool_tag={_bt_tag} (Issue #658/#3396), reject bound claim")
                        return None
                    if _selector_guard_blocks(c, task_id, runtime_id):
                        return None
                    _ph_ok, _ph_why = _takeover_placeholder_gate(c, task_id, allow_queue)
                    if not _ph_ok:
                        log.info(f"claim_by_tag: bound placeholder {task_id} not claimable "
                                 f"({_ph_why}), reject")
                        return None
                    if _disk_guard_blocks(c, task_id, runtime_id):
                        return None
                    # 校验通过 → 不跳过，落到下方原子 UPDATE（bound 不走 FIFO 跳段守卫）
                # 云沙箱门（claim-by-tag 通道）：provider 不可用 / 容量满 / 无可用 LLM
                # → 不消费任务；local runtime 的 snapshot 为 None，不受影响。
                try:
                    from src.domains.runtime.engine.claim_cloud_gate import (
                        cloud_claim_snapshot as _ccs2, cloud_skip_reason as _csr2)
                    _csnap2 = _ccs2(c, runtime_id)
                    if _csnap2:
                        _crow2 = _claim_review_rows(c, [task_id]).get(str(task_id)) or {}
                        _creason2 = _csr2(_csnap2, _crow2)
                        if _creason2:
                            _note_cloud_skip(task_id, runtime_id, _creason2, {"cloud": _csnap2})
                            if _creason2 == "cloud_llm_unavailable" and _llm_blocked is not None:
                                _llm_blocked.append((str(task_id), _csnap2))
                            continue
                except Exception as _cge2:
                    log.debug(f"claim_by_tag cloud gate skipped: {_cge2}")
                if not _is_bound:
                    c.execute("SELECT pool_engine_ids, pool_tag FROM agent_tasks WHERE id=?", (task_id,))
                    _pe_row = c.fetchone()
                    _task_pool_tag = ""
                    if _pe_row:
                        _task_pool_tag = (_pe_row[1] or "").strip().lower()
                    if (_is_role(_task_pool_tag) and _task_pool_tag not in _engine_roles
                            and "all" not in _engine_roles):
                        log.info(f"claim_by_tag: engine {runtime_id} caps={_engine_roles} mismatch "
                                 f"task {task_id} pool_tag={_task_pool_tag} (Issue #658/#3396), skip")
                        _skip = True
                    if not _skip:
                        from src.domains.runtime.engine.claim_gate import task_claim_block
                        _tblock = task_claim_block(c, runtime_id, task_id,
                                                   allow_broadcast=True,
                                                   check_route=False,
                                                   check_pool=False)
                        if not _tblock.allowed:
                            log.info(f"claim_by_tag: task {task_id} not claimable "
                                     f"({_tblock.reason}), skip")
                            _skip = True
                    if _pe_row and _pe_row[0]:
                        import json as _json
                        try:
                            _allowed = _json.loads(_pe_row[0])
                            if _allowed and runtime_id not in _allowed:
                                if _pool_filter_allows_uid(c, task_id, runtime_id):
                                    _allowed = None
                            if _allowed and runtime_id not in _allowed:
                                _task_tag = ""
                                _task_repo = ""
                                _task_uid = 0
                                try:
                                    c.execute("SELECT pool_tag, repo_key, user_id FROM agent_tasks WHERE id=?", (task_id,))
                                    _trow = c.fetchone()
                                    if _trow:
                                        _task_tag = _trow[0] or ""
                                        _task_repo = _trow[1] or ""
                                        _task_uid = _trow[2] or 0
                                except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                                    pass
                                _log_pool_skip_once(task_id, runtime_id, _allowed)
                                _skip = True
                        except Exception as _swallow_e:
                            log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                            _record_swallowed("service.claim_by_tag")
                    if not _skip:
                        _ph_ok, _ph_why = _takeover_placeholder_gate(c, task_id, allow_queue)
                        if not _ph_ok:
                            log.info(f"claim_by_tag: placeholder {task_id} not claimable "
                                     f"({_ph_why}), skip")
                            _skip = True
                    if not _skip:
                        _prio_skip, _prio_log = _claim_priority_gate(c, task_id, runtime_id)
                        if _prio_log:
                            log.info(_prio_log)
                        if _prio_skip:
                            _skip = True
                if _skip:
                    continue

                _holder = _session_serial_holder(c, task_id)
                if _holder is None or _holder:
                    log.debug(f"claim_by_tag: task {task_id} blocked by same-session "
                              f"holder {_holder}, skip")
                    continue

                _qbc_sql, _qbc_param = _queued_baseline_clear_fragment()
                from src.domains.runtime.engine.sandbox_queue import claim_park_filter as _cpf
                _qpk_sql, _qpk_param = _cpf(c, alias="", now_iso="")
                c.execute(
                    "UPDATE agent_tasks SET status='running', runtime_id=?, started_at=?"
                    + _qbc_sql + " WHERE id=? AND status='queued'" + _qpk_sql,
                    (runtime_id, datetime.now(timezone.utc).isoformat()) + _qbc_param
                    + (task_id,) + tuple(_qpk_param)
                )
                claimed = c.rowcount > 0
                if claimed:
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_half
                        _bh_half.note_claim_started(c, runtime_id)
                    except Exception as _bhe:
                        log.debug(f"claim_by_tag: half-open mark failed for {runtime_id}: {_bhe}")
                    try:
                        c.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?",
                                  (_active_before + 1, runtime_id))
                    except Exception as _bs_e:  # noqa: BLE001 - 快照刷新失败不影响认领
                        log.debug(f"claim_by_tag: busy snapshot refresh failed for {runtime_id}: {_bs_e}")
                    try:
                        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                        _evt_seq = c.fetchone()
                    except Exception as _ee:
                        log.warning(f"claim_by_tag: sync event running failed for task {task_id}: {_ee}")
                    break
            _rt_db.commit()
        except Exception as e:
            log.warning(f"claim_by_tag failed: {e}")
            _rt_db.rollback()
            return None
    if not claimed:
        return None

    # 事件置 running：在 claim 事务之外执行（短事务，不与上报/收敛抢同一行锁）
    _ev = locals().get("_evt_seq")
    if _ev and _ev[0]:
        try:
            _rt_db.cursor().execute(
                "UPDATE events SET status='running', completed_at='' "
                "WHERE seq=? AND status IN ('pending','running')",
                (_ev[0],))
            _rt_db.commit()
        except Exception as _ee:
            log.warning(f"claim_by_tag: sync event running failed for task {task_id}: {_ee}")
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                _record_swallowed("service.claim_by_tag")
        try:
            from src.domains.runtime.event_store import record_dispatch_receipt
            from src.domains.runtime.pipeline.dispatch_closure import (
                RECEIPT_PICKED, RECEIPT_STARTED)
            record_dispatch_receipt(_ev[0], [RECEIPT_PICKED, RECEIPT_STARTED])
        except Exception as _re:
            log.warning(f"claim_by_tag: dispatch receipt failed seq={_ev[0]}: {_re}")
    task = _backfill_claim_event_type(get_task(task_id), "claim_by_tag")
    if task:
        task["status"] = "running"
        try:
            _isid = task.get("issue_session_id") or ""
            _sid = task.get("runtime_session_id") or ""
            if _isid and _sid:
                _eng_name = ""
                with db_lock:
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
                    _er = c.fetchone()
                    _eng_name = (_er[0] or "") if _er else ""
                with db_lock:
                    c.execute("SELECT session_engine FROM issue_agent_session WHERE id=?", (_isid,))
                    _sr = c.fetchone()
                _ptr_engine = (_sr[0] or "") if _sr else ""
                if _eng_name and _ptr_engine and _ptr_engine != _eng_name:
                    task["runtime_session_id"] = ""
                    _warned = False
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_cross
                        _warned = _bh_cross.note_cross_engine(
                            task_id, runtime_id, _eng_name, _ptr_engine)
                    except Exception as _bhe:
                        log.debug(f"claim_by_tag: cross-engine metric failed: {_bhe}")
                    if not _warned:
                        log.info(f"claim_by_tag: drop cross-engine session pointer "
                                 f"(ptr={_ptr_engine} engine={_eng_name} task={task_id})")
        except Exception as e:
            log.warning(f"claim_by_tag session engine guard failed: {e}")
        if task.get("event_seq"):
            try:
                from src.domains.runtime.engine.instances import runtime_instance_name as _rin
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("UPDATE events SET runtime=? WHERE seq=?", (_rin(runtime_id), task["event_seq"]))
                    _rt_db.commit()
            except Exception as _swallow_e:
                log.warning(f"claim_by_tag: swallowed exception: {_swallow_e}")
                _record_swallowed("service.claim_by_tag")
    from src.domains.runtime.engine.instances import runtime_instance_name
    log.info(f"claim_by_tag: tag={tag} runtime={runtime_id}({runtime_instance_name(runtime_id)}) task={task_id}")
    if task and not (task.get("repo_gitcode_token") or ""):
        try:
            task["repo_gitcode_token"] = _get_task_token(task)
        except Exception as _te:
            log.warning(f"claim_by_tag: inject token failed for task {task_id}: {_te}")
    return task


_BUSY_SLOT_DECREMENT_SQL = (
    "UPDATE agent_runtimes SET busy_slots = "
    "CASE WHEN busy_slots > 0 THEN busy_slots - 1 ELSE 0 END WHERE id=?"
)




def claim_by_tag(tag: str, runtime_id: int, expected_task_id=None,
                 expected_event_seq=None, allow_queue: bool = False) -> dict | None:
    """claim-by-tag 入口：impl 返回后（锁已释放）补写 LLM blocked_reason。"""
    _blocked: list = []
    out = _claim_by_tag_impl(tag, runtime_id, expected_task_id,
                             expected_event_seq, allow_queue, _llm_blocked=_blocked)
    if _blocked:
        try:
            from src.domains.runtime import public as _rt_public
            for _tid, _snap in _blocked:
                _rt_public.mark_task_llm_blocked(
                    str(_tid),
                    reason=str(((_snap.get("llm_reasons") or {}).get(str(_tid)))
                               or "no_user_credential"),
                    message="该任务没有可用 LLM 凭据：未被领取，配置后自动恢复",
                    hint="在用户/仓库/系统 LLM 凭据区配置对应 engine 或 common 凭据",
                    source="",
                    engine_type=str(_snap.get("engine_type") or ""),
                    mode=str(_snap.get("mode") or "user"))
        except Exception as _be:
            log.warning(f"claim_by_tag: llm blocked marker failed: {_be}")
    return out

def _real_active_count(cursor, runtime_id: int) -> int:
    """该引擎当前真实 running/dispatched 任务数（方案 D 唯一事实源）。

    local-engine-busy-slots-zombie-fix-design.md §十：决策点一律以 agent_tasks 真实计数为准，
    依赖 covering 索引 idx_agent_tasks_runtime_status 走纯索引扫描（COVERING INDEX），
    成本与当前 running 数同量级，与历史行数解耦。
    """
    _slot_ph = ",".join("?" for _ in _SLOT_OCCUPYING_STATUSES)
    cursor.execute(
        "SELECT COUNT(*) FROM agent_tasks "
        f"WHERE runtime_id=? AND status IN ({_slot_ph})",
        (runtime_id,) + _SLOT_OCCUPYING_STATUSES)
    r = cursor.fetchone()
    return r[0] if r else 0


def _worker_saturated(cursor, credential_id: int) -> bool:
    """worker（凭据）总并发是否已达上限（认领链闸门，Issue #6734）。

    规则唯一真源在 ``worker_capacity.worker_verdict``（与派发判定同尺子）：
    0/空=不限额；>=1 时按该凭据下全部引擎 active 合计判定。缺列/行缺失→放行，
    上限已配置但计数不可读→按满载拒绝。Lock contract：调用方已持有 db_lock。
    """
    _v = _worker_verdict(cursor, credential_id)
    return bool(_v and _v.get("blocked"))


def refresh_busy_snapshot(runtime_id: int, cursor=None):
    """把 busy_slots 列重算为真实 active 数（展示快照，不参与调度决策）。

    方案 D：busy_slots 降级为展示快照，由调度周期 / claim 路径调用本函数刷新；
    任一递增/递减路径漏调都不影响决策正确性（决策读 _real_active_count）。
    """
    if not runtime_id:
        return
    if cursor is not None:
        _n = _real_active_count(cursor, runtime_id)
        cursor.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?", (_n, runtime_id))
        return
    from src.kernel.session_manager import db as _db, db_lock as _dl
    with _dl:
        _n = _real_active_count(_rt_db.cursor(), runtime_id)
        _rt_db.cursor().execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?", (_n, runtime_id))
        _rt_db.commit()


def release_busy_slot(runtime_id, cursor=None):
    """统一释放调度槽（唯一递减入口，防越界 clamp >=0）。

    - cursor 为空：自行获取 db_lock + commit（独立事务）；
    - 传入 cursor：复用调用方事务（与任务状态更新同事务，避免嵌套锁）。
    所有「任务不再占用某引擎槽位」的路径都必须经此收敛
    （complete/fail/cancel/requeue/redispatch/孤儿回收），
    避免僵尸 busy_slots 让 local_claimer/claim_by_tag 误判满载（#256）。
    """
    if not runtime_id:
        return
    if cursor is not None:
        cursor.execute(_BUSY_SLOT_DECREMENT_SQL, (runtime_id,))
        return
    from src.kernel.session_manager import db as _db, db_lock as _dl
    with _dl:
        _rt_db.cursor().execute(_BUSY_SLOT_DECREMENT_SQL, (runtime_id,))
        _rt_db.commit()


TIMEOUT_SOURCE_MARKER = "PENDING_SELF_REPORT_TIMEOUT"

TASK_ACTIVITY_GUARD_SECONDS = int(os.environ.get("TASK_ACTIVITY_GUARD_SECONDS", "600"))

TIMEOUT_REVIVE_WINDOW_SECONDS = int(os.environ.get("TIMEOUT_REVIVE_WINDOW_SECONDS", "1800"))


def _epoch_of(value) -> float | None:
    """库里时间串 → epoch 秒；不可解析返回 None（复用 health.parse_dt 的双后端口径）。"""
    if not value:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        _v = parse_dt(value)
        return float(_v) if _v is not None else None
    except Exception:
        return None


def task_last_activity(task_id) -> float | None:
    """任务最近一次产出消息的 epoch 秒；无消息 → None。

    取最近 20 条在 Python 侧取数值最大，而不是 SQL MAX(created_at)：历史行是无时区
    '%Y-%m-%d %H:%M:%S'，新行是带时区 ISO-8601（Issue #588），字符串比较会把 ' '(0x20)
    < 'T'(0x54) 误判（与 scheduler 判死扫描同一个坑）。
    """
    try:
        with db_lock:
            c = _rt_db.cursor()
            rows = c.execute(
                "SELECT created_at FROM task_messages WHERE task_id=? ORDER BY id DESC LIMIT 20",
                (task_id,)
            ).fetchall()
        _best = None
        for (_ts,) in rows or []:
            _e = _epoch_of(_ts)
            if _e is not None and (_best is None or _e > _best):
                _best = _e
        return _best
    except Exception as e:
        log.warning(f"task_last_activity failed for task {task_id}: {e}")
        return None


def task_recently_active(task_id, window_seconds: int | None = None) -> bool:
    """最近 window_seconds 内是否有产出消息（默认 TASK_ACTIVITY_GUARD_SECONDS）。

    回炉守卫的统一口径。窗口化是有意的：守卫不能永久拦住回炉，否则又回到
    seq#622「任务悬空卡死」；超过窗口仍无产出，照旧按原逻辑回收。
    """
    _win = TASK_ACTIVITY_GUARD_SECONDS if window_seconds is None else int(window_seconds)
    _ts = task_last_activity(task_id)
    if _ts is None:
        return False
    return _ts >= datetime.now(timezone.utc).timestamp() - _win


def validate_run_token(task: dict | None, run_token: str = "") -> str:
    """校验补报实例（run_token = 认领时刻 started_at，Step 4）。

    返回值：
    - "ok"   ：可继续处理（任务处于 running/dispatched，且 started_at 匹配）
    - "noop" ：已终态（幂等，调用方照旧走终态保护即可）
    - "stale"：旧执行实例补报（started_at 不匹配，或任务已回炉/未处于活动态）
      → 调用方应拒绝，防止 recover_orphans 回炉重跑后旧实例误 complete 新执行。
    """
    if not task or not run_token:
        return "ok"
    _st = task.get("status")
    if _st in TASK_TERMINAL_STATUSES:
        return "noop"
    if task.get("started_at") != run_token:
        return "stale"
    if _st not in ("running", "dispatched", TASK_PENDING_SELF_REPORT):
        return "stale"
    return "ok"


_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def _cascade_real_result(cursor, event_seq: int, task_result_text: str = None,
                         task_id: str = "") -> str:
    """取本次补偿可回填的真实结论（取不到返回空串）。

    优先用调用方传入的 `task_result_text`（同事务内刚 UPDATE 进 agent_tasks 的值），
    否则按 (event_seq, task_id) 反查本任务行的 result_text（同事务同游标，可见本次写入）。
    任务 id 必须限定：同一 event_seq 可能有多条重试任务，只按 event_seq 取最新会把
    **另一条任务**的结论回填到本事件（结论错配，Issue #1938 QA 复审指出）。
    已是补偿文案的文本不再当作「真实结论」回填（防自我复制成假答复）。
    """
    _cand = (task_result_text or "").strip()
    if not _cand:
        try:
            _sql = ("SELECT result_text FROM agent_tasks WHERE event_seq=? "
                    "AND result_text IS NOT NULL AND result_text!='' ")
            _params: tuple = (event_seq,)
            if task_id:
                _sql += "AND id=? "
                _params = (event_seq, task_id)
            _sql += "ORDER BY created_at DESC LIMIT 1"
            _assert_sql_arity(_sql, _params, context="agent_tasks result lookup",
                              event_seq=event_seq, columns=["result_text"])
            _row = cursor.execute(_sql, _params).fetchone()
            _cand = ((_row[0] if _row else "") or "").strip()
        except Exception as _e:
            log.warning(f"_cascade_real_result: lookup failed for seq={event_seq} task={task_id}: {_e}")
            return ""
    if not _cand and task_id:
        try:
            _cand = (_last_agent_message_text(cursor, task_id) or "").strip()
        except Exception as _e:  # noqa: BLE001 - 回填失败退回补偿文案
            log.debug(f"_cascade_real_result: message fallback failed for task={task_id}: {_e}")
            _cand = ""
    if not _cand or _cascade.is_cascade_result_text(_cand):
        return ""
    return _cand


def _last_agent_message_text(cursor, task_id: str) -> str:
    """取任务最后一条 agent 文本消息（task_messages 兼容 actor 列缺失的老库）。"""
    _base = ("SELECT content FROM task_messages WHERE task_id=? AND type='text' "
             "AND content IS NOT NULL AND content!='' ")
    for _where in ("AND (actor IS NULL OR actor='' OR lower(actor)='agent') ",
                   ""):
        try:
            _sql = _base + _where + "ORDER BY seq DESC, id DESC LIMIT 1"
            _assert_sql_arity(_sql, (task_id,), context="task message fallback",
                              columns=["content"])
            _row = cursor.execute(_sql, (task_id,)).fetchone()
            _text = str((_row[0] if _row else "") or "").strip()
            if _text:
                return _text[:2000]
        except Exception:  # noqa: BLE001 - 无 actor 列的旧库走下一分支
            continue
    return ""


_ORIGINAL_FAILURE_STATUSES = ("completed", "failed", "cancelled",
                              "timeout_failed", "blocked")


def _fetch_original_task_failure(cursor, event_seq: int, task_id: str = "") -> dict:
    """Issue #6511：回读原任务的原始失败证据（errors/result/exit_code/id）。

    补偿只拿到「任务终态 + 事件仍活跃」时，原始错误在 agent_tasks 行里；按 task_id
    精确回读，缺 task_id 时取该事件最新的终态任务（同一 event_seq 可有多条重试任务）。
    回读失败返回空 dict——补偿仍可继续，只标注原始证据缺失，绝不阻断收敛。
    """
    _sql = ("SELECT id, errors, result_text, exit_code FROM agent_tasks "
            "WHERE id=? LIMIT 1")
    _params: tuple = (task_id,)
    if not task_id:
        _ph = ",".join("?" * len(_ORIGINAL_FAILURE_STATUSES))
        _sql = ("SELECT id, errors, result_text, exit_code FROM agent_tasks "
                f"WHERE event_seq=? AND status IN ({_ph}) "
                "ORDER BY created_at DESC LIMIT 1")
        _params = (event_seq, *_ORIGINAL_FAILURE_STATUSES)
    try:
        _assert_sql_arity(_sql, _params, context="agent_tasks original failure lookup",
                          event_seq=event_seq, columns=["errors", "result_text", "exit_code"])
        row = cursor.execute(_sql, _params).fetchone()
    except Exception as _e:  # noqa: BLE001 - 原始证据回读失败不阻断收敛
        log.warning(f"_fetch_original_task_failure: lookup failed for seq={event_seq} "
                    f"task={task_id}: {_e}")
        return {}
    if not row:
        return {}
    return {"id": str(row[0] or ""), "errors": row[1], "result_text": row[2] or "",
            "exit_code": row[3]}


_ACTIVE_CONTROLLER_STATUSES = ("queued", "dispatched", "running",
                               TASK_PENDING_SELF_REPORT, "takeover")


def _has_active_sibling_task(cursor, event_seq: int, task_id: str = "") -> bool:
    """同事件是否仍有其它活跃执行行（sweeper 合成补偿的前置闸门）。"""
    _ph = ",".join("?" * len(_ACTIVE_CONTROLLER_STATUSES))
    _sql = (f"SELECT 1 FROM agent_tasks WHERE event_seq=? "
            f"AND status IN ({_ph})")
    _params: list = [event_seq, *_ACTIVE_CONTROLLER_STATUSES]
    if task_id:
        _sql += " AND id<>?"
        _params.append(task_id)
    _sql += " LIMIT 1"
    try:
        _assert_sql_arity(_sql, _params, context="active controller lookup",
                          event_seq=event_seq)
        return cursor.execute(_sql, _params).fetchone() is not None
    except Exception as _e:  # noqa: BLE001 - 读失败按无活跃主控处理（不阻断兜底收敛）
        log.warning(f"_has_active_sibling_task: lookup failed for seq={event_seq}: {_e}")
        return False


CASCADE_AUDIT_WINDOW_HOURS = 24
CASCADE_AUDIT_SCAN_LIMIT = 500

_SOURCELESS_ALERTED_SEQS: set = set()
_SOURCELESS_ALERTED_LOCK = threading.Lock()


def _sha_from_code_version(version: str) -> str:
    """从 ``g-<date>-<hash>`` 版本串取短哈希；``fp-`` 指纹等形态返回空串。

    指纹无法映射到 commit，因此不能用来判定「是否已部署」——只报「构建信息缺失」。
    """
    _parts = str(version or "").strip().rsplit("-", 2)
    if len(_parts) == 3 and _parts[0] == "g" and _parts[2]:
        return _parts[2]
    return ""


def _version_key(version: str) -> tuple:
    """版本串的数值点分键（``g-2026.12.01-abc123`` → ``(2026, 12, 1)``）。

    无数值段的形态（``fp-<指纹>``）返回空元组：指纹无法映射到 commit 先后，
    不能用来判定「是否已部署」。
    """
    return tuple(int(p) for p in str(version or "").replace("-", ".").split(".")
                 if p.isdigit())


def _expected_code_version() -> str:
    """集群期望版本（部署结论的比较基准）。

    优先显式覆盖 ``GRAPE_EXPECTED_CODE_VERSION``；未注入时取部署脚本在全部集群
    升级完成后写入的 ``meta.min_code_version``（与 DB 同源，多节点读到同一值）。
    """
    _env = (os.environ.get("GRAPE_EXPECTED_CODE_VERSION") or "").strip()
    if _env:
        return _env
    try:
        from src.api.db_setup import get_min_code_version
        return str(get_min_code_version() or "").strip()
    except Exception:
        return ""


def build_deploy_state() -> dict:
    """当前构建相对集群期望版本是否落后（Issue #6869）。

    只按版本串的数值点分前缀比较先后：``deploy_lag`` 仅在「构建版本 < 期望版本」
    成立——构建比期望新（本地热修/预发）不是「修复未部署」。任一侧缺失或只有
    指纹时无法定序，报 ``build_unknown``，不猜「未部署」。
    """
    try:
        from src.api.code_version import current_code_version
        _ver = str(current_code_version() or "")
    except Exception:
        _ver = ""
    _expected = _expected_code_version()
    _ver_key = _version_key(_ver)
    _expected_key = _version_key(_expected)
    if not _ver_key or not _expected_key:
        _state = "build_unknown"
    elif _ver_key < _expected_key:
        _state = "deploy_lag"
    else:
        _state = "deployed"
    return {"state": _state, "version": _ver, "sha": _sha_from_code_version(_ver),
            "expected": _expected}


def _deploy_state_hint(deploy: dict) -> str:
    """告警文案里的构建结论（只有 ``deploy_lag`` 允许出现「未部署」措辞）。"""
    _state = (deploy or {}).get("state") or "build_unknown"
    if _state == "deploy_lag":
        return (f"build {deploy.get('version') or '?'} 落后于期望 "
                f"{deploy.get('expected') or '?'}：修复未部署")
    if _state == "deployed":
        return "当前构建与期望一致，收敛路径仍未覆盖"
    return "构建信息缺失（未暴露可映射 commit 的 sha），无法判定部署状态"


def audit_sourceless_cascade_compensations(window_hours: int = CASCADE_AUDIT_WINDOW_HOURS,
                                           limit: int = CASCADE_AUDIT_SCAN_LIMIT) -> dict:
    """发布校验：按归因分桶统计窗口内的合成补偿终态。

    扫描覆盖全部终态（``completed``/``failed``/``cancelled``）：四类终态都可能产出
    合成补偿，只盯 ``failed`` 会漏掉 completed 无结论的补偿。

    分桶（Issue #6869）：``unattributed`` 是真正无源的补偿（回归信号）；
    ``lock_aborted`` 已有显式未收敛归因（任务已终态、事件终态写被行锁打断），
    不是「原始回报丢失」。无源补偿再按部署结论落入且仅落入其中一桶——
    ``deploy_lag`` 是构建落后于期望、``build_unknown`` 是无法判定，只有前者允许
    「修复未部署」措辞；各桶互斥，同一批 seq 只计入其所属的一桶。
    """
    _hours = max(1, int(window_hours or CASCADE_AUDIT_WINDOW_HOURS))
    _cutoff = (datetime.now(timezone.utc) - timedelta(hours=_hours)).isoformat()
    _cols = _events_columns()
    _fi_col = "failure_info" if "failure_info" in _cols else "''"
    _statuses = _cascade.EVENT_TERMINAL_STATUSES
    _ph = ",".join("?" * len(_statuses))
    _rows = []
    try:
        with db_lock:
            _c = _rt_db.cursor()
            _rows = _c.execute(
                f"SELECT seq, result, {_fi_col}, cascade_reason FROM events "
                f"WHERE status IN ({_ph}) AND cascade_reason=? AND completed_at>=? "
                "ORDER BY seq DESC LIMIT ?",
                (*_statuses, _cascade.REASON_SYNTHESIZED, _cutoff,
                 max(1, int(limit)))).fetchall()
    except Exception as _e:  # noqa: BLE001 - 发布校验失败不阻断巡检
        log.warning(f"audit_sourceless_cascade_compensations: scan failed: {_e}")
        return {"scanned": 0, "sourceless": 0, "seqs": [], "new_seqs": [],
                "buckets": {"unattributed": 0, "lock_aborted": 0,
                            "deploy_lag": 0, "build_unknown": 0},
                "build": {"state": "build_unknown"}, "error": str(_e)}
    _seqs = []
    _lock_aborted: list = []
    try:
        from src.domains.runtime.agents.failure_info import parse_failure_info
    except Exception:  # noqa: BLE001 - 归因解析不可用时只按 result 判
        parse_failure_info = None
    for _seq, _result, _fi_raw, _reason in _rows or ():
        _info = (parse_failure_info(_fi_raw) if parse_failure_info else {}) or {}
        if _cascade.is_lock_aborted_compensation(result_text=_result or "",
                                                 failure_info=_info):
            _lock_aborted.append(int(_seq))
            continue
        if _cascade.is_sourceless_compensation(
                result_text=_result or "", cascade_reason=_reason or "",
                failure_info=_info):
            _seqs.append(int(_seq))
    _cascade_metrics.set_sourceless(len(_seqs))
    with _SOURCELESS_ALERTED_LOCK:
        _new_seqs = [s for s in _seqs if s not in _SOURCELESS_ALERTED_SEQS]
        _SOURCELESS_ALERTED_SEQS.clear()
        _SOURCELESS_ALERTED_SEQS.update(_seqs)
    _deploy = build_deploy_state()
    _state = _deploy.get("state") or "build_unknown"
    _unattributed = len(_seqs)
    _buckets = {
        "unattributed": _unattributed if _state == "deployed" else 0,
        "lock_aborted": len(_lock_aborted),
        "deploy_lag": _unattributed if _state == "deploy_lag" else 0,
        "build_unknown": _unattributed if _state == "build_unknown" else 0,
    }
    if _new_seqs:
        log.error(
            f"cascade release check: buckets unattributed={_buckets['unattributed']} "
            f"lock_aborted={_buckets['lock_aborted']} deploy_lag={_buckets['deploy_lag']} "
            f"build_unknown={_buckets['build_unknown']} in last {_hours}h "
            f"(issue #6669) | {_deploy_state_hint(_deploy)}; new_seqs={_new_seqs[:20]}")
    elif _lock_aborted:
        # 已归因的锁类打断：可见但不计入无源，也不得再用「未部署」措辞。
        log.warning(
            f"cascade release check: {len(_lock_aborted)} lock-aborted compensation "
            f"terminal(s) in last {_hours}h carry cascade_converge attribution "
            f"(not unattributed); seqs={_lock_aborted[:20]}")
    return {"scanned": len(_rows or ()), "sourceless": len(_seqs),
            "seqs": _seqs, "new_seqs": _new_seqs,
            "buckets": _buckets, "build": _deploy}


def _cascade_event_terminal(cursor, event_seq: int, status: str, exit_code: int = None,
                            triggered_by: str = _cascade.TRIGGER_UPDATE_TASK_STATUS,
                            task_status: str = "", task_result_text: str = None,
                            task_id: str = "", failure_phase: str = "",
                            finish_reason: str = "", stalled=None,
                            failure_error_type: str = "",
                            failure_message: str = "",
                            ignore_backoff: bool = False):
    """Issue #3927 审查 R1 复审：级联终态写纳入 event_lock(seq)。

    与 `update_event_complete`/`update_event_status` 共用同一把事件维度锁，
    `SELECT status → UPDATE` 对同 seq 的 complete 写者原子；锁序仍
    db_lock（调用方持有）→ event_lock，无交叉死锁面。

    Issue #4350 复审：``ignore_backoff=True`` 供「同轮换新游标重试」强制穿透
    失败退避（否则同一秒内的降级重试必被 60s 窗口短路，瞬时故障无法同轮恢复）。
    """
    from src.kernel.lock_instrument import event_lock
    with event_lock(event_seq):
        return _cascade_event_terminal_impl(
            cursor, event_seq, status, exit_code=exit_code,
            triggered_by=triggered_by, task_status=task_status,
            task_result_text=task_result_text, task_id=task_id,
            failure_phase=failure_phase, finish_reason=finish_reason,
            failure_error_type=failure_error_type, failure_message=failure_message,
            stalled=stalled, ignore_backoff=ignore_backoff)


_EVENTS_CASCADE_COLUMNS = _cascade.CASCADE_FIELDS


def _invalidate_table_columns(table: str) -> None:
    """失效单表列缓存（Issue #3877：UPDATE 报 1054 后重探一次列集）。"""
    _TABLE_COLS_CACHE.pop(table, None)


def _events_columns() -> set:
    """events 实际列集（runtime 库）。

    探列失败返回空集 = 「未知」→ 调用方按全列写（保持历史行为，由异常路径兜底）；
    只有**确定**探到列集时才裁剪 SET 子句（Issue #3877：缺 cascade_* 只写存在列）。
    """
    try:
        return set(_table_columns("events") or ())
    except Exception as _e:  # noqa: BLE001 - 探列失败不阻断收敛主流程
        log.warning(f"_cascade_event_terminal: events column probe failed: {_e}")
        return set()


def _is_missing_column_error(exc) -> bool:
    """是否「列不存在」类错误（1054 / Unknown column / no such column）→ 可重探列集重试。"""
    _t = str(exc or "").lower()
    return "1054" in _t or "unknown column" in _t or "no such column" in _t


_RAW_CURSOR_MODULES = ("pymysql.cursors",)
_DIALECT_GUARD_WARNED: set = set()
#: 本小节与下方退避小节共用的状态锁（护栏告警去重 + ``_CASCADE_FAIL_STATE``）
_CASCADE_FAIL_LOCK = threading.Lock()


def _as_terminal_cursor(cursor):
    """把裸 pymysql 游标补回 ``_CompatCursor`` 方言层（Issue #4350 单一写入点兜底）。

    为什么兜在写入点：``?`` 占位符只有 ``db_registry._CompatCursor`` /
    ``mysql_compat.MySQLCompatCursor`` 会翻译成 ``%s``。调用方一旦把
    ``c.connection.cursor()``（经 ``_CompatCursor.__getattr__`` 透传到**裸 pymysql
    连接**再开游标）传进来，方言层被整个绕过——``_cascade_event_terminal_impl``
    第一条语句 ``SELECT status FROM events WHERE seq=?`` 就抛
    ``TypeError: not all arguments converted during string formatting``，被同一 try
    的 ``except`` 吞成 WARNING 并返回 False：事件永不收敛、4 副本 × 15 分钟重试刷屏
    （生产事件序号区间已脱敏）。#4303 修掉了 sweeper 里的一个调用点，本单在
    **唯一写入点**把这一类整体封死：拿到裸 pymysql 游标即包回 ``_CompatCursor``。

    非 pymysql 游标（sqlite3 原生 / ``MySQLCompatCursor`` / 测试替身）原样返回，
    不做任何包装（sqlite 上 ``?`` 是原生语法，包一层反而会译坏）。
    """
    try:
        if type(cursor).__module__ in _RAW_CURSOR_MODULES:
            from src.kernel import db_registry

            _kind = type(cursor).__name__
            _wrapped = db_registry._CompatCursor(cursor)
            with _CASCADE_FAIL_LOCK:
                _warn = _kind not in _DIALECT_GUARD_WARNED
                _DIALECT_GUARD_WARNED.add(_kind)
            _cascade_metrics.observe_raw_cursor(_kind)
            if _warn:
                log.warning(
                    f"_cascade_event_terminal: caller passed a raw pymysql cursor "
                    f"({_kind}) without the ?->%s dialect layer; it was wrapped in "
                    f"_CompatCursor at the terminal write point (Issue #4350). Fix the "
                    f"call site to pass a db_registry/_sweep_cursor cursor.")
            return _wrapped
    except Exception as _e:  # noqa: BLE001 - 护栏自身不得阻断收敛
        log.debug(f"_cascade_event_terminal: cursor dialect guard skipped: {_e}")
    return cursor


class _CascadeSkippedOutcome:
    """退避窗口内跳过：既非「收敛成功」也非「写失败」（Issue #4350 复审 R1）。

    ``False`` 与「写失败」同值会让 sweeper 把跳过当成失败，每轮对同一 stuck seq
    打 warning + error（恒定失败场景净日志量反而上升）。``bool()`` 仍是 False，
    ``if _cascade_event_terminal(...)`` 的既有调用方零改动；需要区分的调用方用
    ``is CASCADE_SKIPPED`` 判定。
    """

    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "CASCADE_SKIPPED"


CASCADE_SKIPPED = _CascadeSkippedOutcome()

_CASCADE_FAIL_STATE: dict = {}
_CASCADE_FAIL_STATE_MAX = 256


def _cascade_backoff_seconds(name: str, default: str):
    """env 秒数解析（Nit 修复）：非法值回落默认，不让 import 期抛错阻塞 service。"""
    try:
        return float(os.environ.get(name, default) or default)
    except (TypeError, ValueError):
        return float(default)


_CASCADE_BACKOFF_BASE = _cascade_backoff_seconds("CASCADE_FAIL_BACKOFF_BASE_SECONDS", "60")
_CASCADE_BACKOFF_MAX = _cascade_backoff_seconds("CASCADE_FAIL_BACKOFF_MAX_SECONDS", "1800")


def _cascade_backoff_delay(n: int) -> float:
    """第 ``n`` 次连续失败的退避时长（指数增长，封顶 ``_CASCADE_BACKOFF_MAX``）。"""
    try:
        _exp = min(20, max(0, int(n) - 1))
        return min(_CASCADE_BACKOFF_MAX, _CASCADE_BACKOFF_BASE * (2 ** _exp))
    except Exception:  # noqa: BLE001
        return _CASCADE_BACKOFF_MAX


def _cascade_in_backoff(event_seq) -> bool:
    """该 seq 是否仍在失败退避窗口内（窗口内跳过重试，不再周期性打日志）。"""
    try:
        with _CASCADE_FAIL_LOCK:
            _st = _CASCADE_FAIL_STATE.get(int(event_seq))
            return bool(_st) and time.monotonic() < float(_st.get("next") or 0.0)
    except Exception:  # noqa: BLE001 - 退避状态异常不得阻断收敛
        return False


def _cascade_note_failure(event_seq, task_status: str, reason: str, *,
                          lock: bool = False) -> tuple:
    """登记一次收敛失败，返回 ``(should_log, attempt, delay)``。

    ``should_log`` 只在「首次失败」或「失败原因/任务终态发生变化」时为 True——
    同一恒定失败的重复尝试不再刷屏，但**失败原因一变立即告警**（不静默新故障）。
    ``lock`` 标记本次是否行锁类（1205/1213）失败，调用方据此决定是否启用
    锁类独立退避预算（Issue #6869）。
    """
    try:
        with _CASCADE_FAIL_LOCK:
            if (int(event_seq) not in _CASCADE_FAIL_STATE
                    and len(_CASCADE_FAIL_STATE) >= _CASCADE_FAIL_STATE_MAX):
                try:
                    _CASCADE_FAIL_STATE.pop(next(iter(_CASCADE_FAIL_STATE)), None)
                except Exception:  # noqa: BLE001
                    _CASCADE_FAIL_STATE.clear()
            _st = _CASCADE_FAIL_STATE.setdefault(
                int(event_seq), {"n": 0, "next": 0.0, "reason": "", "status": "",
                                 "lock": False})
            _st["n"] = int(_st.get("n") or 0) + 1
            _delay = _cascade_backoff_delay(_st["n"])
            _st["next"] = time.monotonic() + _delay
            _changed = (_st.get("reason") != reason) or (_st.get("status") != task_status)
            _st["reason"] = reason
            _st["status"] = task_status
            _st["lock"] = bool(lock)
            return (bool(_changed or _st["n"] == 1), _st["n"], _delay)
    except Exception:  # noqa: BLE001
        return (True, 0, 0.0)


def _cascade_last_failure_is_lock(event_seq) -> bool:
    """该 seq 最近一次收敛失败是否行锁类（状态缺失按非锁类，沿用计次重试）。"""
    try:
        with _CASCADE_FAIL_LOCK:
            _st = _CASCADE_FAIL_STATE.get(int(event_seq))
            return bool(_st and _st.get("lock"))
    except Exception:
        return False


def _cascade_retry_decision(event_seq, attempt: int, lock_deadline: float,
                            attempts: int) -> tuple:
    """下一次是否继续重试、退避秒数、更新后的锁类预算截止时刻。

    非锁类失败按 ``atomic_retry_attempts()`` 计次；行锁类失败走独立墙钟预算
    （``lock_retry_total_seconds()``）：计次序列的最坏总退避 ≈1.55s 远小于生产
    行锁等待，会在锁释放前就耗尽。退避一律由调用方在 db_lock/event_lock 之外
    sleep——这里只算时长，不 sleep，也不延长任何一次持锁。
    """
    if _cascade_last_failure_is_lock(event_seq):
        _now = time.monotonic()
        if not lock_deadline:
            lock_deadline = _now + _cascade.lock_retry_total_seconds()
        _delay = _cascade.lock_retry_delay(attempt)
        _retry = ((_now + _delay) < lock_deadline
                  and attempt < _cascade.lock_retry_attempts())
        return _retry, _delay, lock_deadline
    return attempt < attempts, _cascade.atomic_retry_delay(attempt), lock_deadline


def _cascade_retry_sleep(event_seq, attempt: int, delay: float, *, what: str) -> None:
    """锁外退避（Issue #6869）：调用方已回滚并释放 db_lock / 事件行锁。"""
    log.warning(f"{what}: seq={event_seq} cascade not converged (attempt {attempt}), "
                f"retry in {delay:.2f}s")
    if delay > 0:
        time.sleep(delay)


def _cascade_clear_failure(event_seq) -> None:
    """收敛成功/无需收敛 → 清空该 seq 的失败退避状态。"""
    try:
        with _CASCADE_FAIL_LOCK:
            _CASCADE_FAIL_STATE.pop(int(event_seq), None)
    except Exception:  # noqa: BLE001 - best-effort: 退避状态清理失败不阻断收敛
        pass


def _reset_cascade_failure_backoff() -> None:
    """清空全部退避状态（测试用）。"""
    with _CASCADE_FAIL_LOCK:
        _CASCADE_FAIL_STATE.clear()
        _DIALECT_GUARD_WARNED.clear()


def _event_needs_convergence(cursor, event_seq) -> bool:
    """事件是否仍需终态收敛（Issue #5166 单一判据，两个收敛入口共用）。

    缺失或已终态 → ``False``（无需/无法再收敛，属幂等 noop 而非写失败）；
    其余状态（pending/running/dispatched，以及 skipped/takeover 等未终态边界态）
    → ``True``（仍需收敛，保守重试而不是按活跃集白名单漏判）。
    读取失败 → ``True``（宁可重试，不把未知状态当成已收敛）。
    """
    try:
        row = cursor.execute("SELECT status FROM events WHERE seq=?",
                             (event_seq,)).fetchone()
        if not row:
            return False
        return (row[0] or "") not in _TERMINAL_STATUSES
    except Exception:  # noqa: BLE001 - 读不出来按未收敛处理（保守重试）
        return True


def _write_cascade_failure_phase(cursor, event_seq, *, reason: str = "") -> bool:
    """单次写入 ``phase=cascade_converge`` 归因；``failure_info`` 列不存在返回 False。

    异常向上抛给调用方分流：锁类失败可在锁外重试，恒定失败（缺列/错配）不能。
    """
    from src.domains.runtime.event_store import _events_column_exists
    if not _events_column_exists(cursor, "failure_info"):
        return False
    from src.domains.runtime.agents.failure_info import (
        build_failure_info, failure_info_json, parse_failure_info)
    row = cursor.execute("SELECT status, failure_info FROM events WHERE seq=?",
                         (event_seq,)).fetchone()
    if not row or (row[0] or "") in _TERMINAL_STATUSES:
        return True
    _prev = parse_failure_info(row[1])
    _info = build_failure_info(
        error_type="CascadeConvergeError",
        phase=_cascade.FAILURE_PHASE_CASCADE_CONVERGE,
        message=(reason or "task terminal committed but event terminal cascade failed"),
        exit_code=_prev.get("exit_code"),
        error_code=_cascade.ERROR_CODE_CASCADE_CONVERGE)
    for _key in ("finish_reason", "terminal", "stalled"):
        if _key in _prev:
            _info[_key] = _prev[_key]
    cursor.execute("UPDATE events SET failure_info=? WHERE seq=?",
                   (failure_info_json(_info), event_seq))
    return True


def _persist_cascade_failure_phase(cursor, event_seq, *, reason: str = "") -> bool:
    """锁内单次尝试写入归因（Issue #6869：单次持锁时长不增加）。

    调用方持有 db_lock 与事件行锁；每次 UPDATE 都可能等满
    ``innodb_lock_wait_timeout``，锁内重试会把一次持锁成倍拉长且不受墙钟预算约束。
    行锁类失败在此只记 warning，由调用方提交后走
    :func:`_persist_cascade_failure_phase_deferred` 在锁外独立事务重试。
    """
    try:
        _ok = _write_cascade_failure_phase(cursor, event_seq, reason=reason)
    except Exception as _e:
        log.warning(f"_persist_cascade_failure_phase: failed for seq={event_seq}: {_e}")
        return False
    if not _ok:
        _cascade_metrics.observe_failed("unknown_column", stage="cascade_failure_phase")
        log.warning(f"_persist_cascade_failure_phase: no failure_info column for "
                    f"seq={event_seq}; attribution not persisted")
    return _ok
def _event_failure_phase(cursor, event_seq) -> str:
    """读取事件已有的 failure_info.phase（无列/无值/读失败返回空串）。"""
    try:
        from src.domains.runtime.event_store import _events_column_exists
        if not _events_column_exists(cursor, "failure_info"):
            return ""
        from src.domains.runtime.agents.failure_info import parse_failure_info
        row = cursor.execute("SELECT failure_info FROM events WHERE seq=?",
                             (event_seq,)).fetchone()
        return str(parse_failure_info(row[0] if row else None).get("phase") or "")
    except Exception:  # noqa: BLE001 - 归因读取失败不阻断收敛
        return ""
def _persist_cascade_failure_phase_with_retry(event_seq, *, reason: str = "") -> bool:
    """终态提交后独立事务写 failure_phase，锁等待类错误短退避重试。

    不能与失败的 events 终态 UPDATE 共用同一事务/游标：同一行锁会让两条写入一起
    抛 1205，归因与终态同时丢失。任务终态先提交，本函数再用单独事务补写归因，
    sleep 全部在 db_lock 之外——与原子重试「回滚后锁外退避」的约束一致。
    DB 异常向上传给 ``classify_failure``，锁等待识别为 ``lock_conflict``。
    """
    _attempts = _cascade.atomic_retry_attempts()
    _last_error = None
    for _attempt in range(1, _attempts + 1):
        _ok = False
        with db_lock:
            try:
                _c = _rt_db.cursor()
                _ok = _persist_cascade_failure_phase(_c, event_seq, reason=reason)
                _rt_db.commit()
            except Exception as _e:  # noqa: BLE001 - 单次失败交给下一轮重试
                _rt_db.rollback()
                _last_error = _e
                log.warning(f"_persist_cascade_failure_phase_with_retry: seq={event_seq} "
                            f"attempt={_attempt}/{_attempts} failed: {_e}")
                _ok = False
        if _ok:
            return True
        if _attempt < _attempts:
            time.sleep(_cascade.atomic_retry_delay(_attempt))
    _cascade_metrics.observe_failed(
        "db_error" if _last_error is None
        else _cascade_metrics.classify_failure(_last_error),
        stage="cascade_failure_phase")
    log.error(f"_persist_cascade_failure_phase_with_retry: exhausted for seq={event_seq}; "
              f"failure_phase={_cascade.FAILURE_PHASE_CASCADE_CONVERGE} not persisted "
              f"after {_attempts} attempts")
    return False


def _persist_cascade_failure_phase_deferred(event_seq, *, reason: str = "") -> bool:
    """锁外补写归因：每次尝试一个独立短事务，按锁类墙钟预算退避后重试。

    调用方的终态事务已提交、db_lock 已释放；补写只占自己的短临界区，退避 sleep
    在锁外，不延长任何一次持锁。写失败只影响归因字段，不影响任务终态。最终失败
    升为结构化告警——归因丢失本身就是故障。
    """
    try:
        with db_lock:
            _c0 = _rt_db.cursor()
            if _persist_cascade_failure_phase(_c0, event_seq, reason=reason):
                _rt_db.commit()
                return True
            _rt_db.rollback()
    except Exception:
        try:
            _rt_db.rollback()
        except Exception:
            pass
    _deadline = time.monotonic() + _cascade.lock_retry_total_seconds()
    _attempt = 0
    _last: BaseException | None = None
    while True:
        _attempt += 1
        _exc: BaseException | None = None
        _ok = False
        with db_lock:
            _c = _rt_db.cursor()
            try:
                _ok = _write_cascade_failure_phase(_c, event_seq, reason=reason)
                _rt_db.commit()
            except Exception as _e:
                _exc = _e
                try:
                    _rt_db.rollback()
                except Exception:
                    pass
        if _exc is None:
            if _ok:
                return True
            _cascade_metrics.observe_failed("unknown_column",
                                            stage="cascade_failure_phase")
            log.warning(f"_persist_cascade_failure_phase: no failure_info column for "
                        f"seq={event_seq}; attribution not persisted")
            return False
        _last = _exc
        if not _cascade.is_db_lock_error(_exc):
            break
        _delay = _cascade.lock_retry_delay(_attempt)
        if (time.monotonic() + _delay >= _deadline
                or _attempt >= _cascade.lock_retry_attempts()):
            break
        time.sleep(_delay)
    _reason = _cascade_metrics.classify_failure(_last)
    _cascade_metrics.observe_failed(_reason, stage="cascade_failure_phase")
    log.error(f"_persist_cascade_failure_phase: still failing for seq={event_seq} "
              f"after {_attempt} attempt(s) outside the terminal transaction | "
              f"reason={_reason} | error={_last}")
    return False


class CascadeSqlArityError(RuntimeError):
    """终态 SQL 的占位符数与实参数不一致（Issue #4350）。

    历史上这类错配只会被 ``except Exception`` 吞成一行 WARNING
    （``not all arguments converted during string formatting``）：事件永不收敛、
    4 副本周期性重试刷屏、归因字段与真实结论全部丢失。这里改成带完整上下文的
    显式异常，由 ``stage=update`` 的结构化日志 + 失败指标暴露，杜绝错配静默进生产。
    """


def _count_qmark_placeholders(sql: str) -> int:
    """统计 ``?`` 占位符个数（跳过 ``'`` / ``"`` / ````` 包裹的字面量与标识符）。"""
    _n, _quote, _i = 0, None, 0
    while _i < len(sql):
        _ch = sql[_i]
        if _quote:
            if _ch == _quote and sql[_i - 1:_i] != "\\":
                _quote = None
        elif _ch in "'\"`":
            _quote = _ch
        elif _ch == "?":
            _n += 1
        _i += 1
    return _n


def _assert_sql_arity(sql: str, params, *, context: str = "", event_seq=0,
                      columns=None) -> None:
    """写入前显式校验「占位符数 == 实参数」，错配抛 :class:`CascadeSqlArityError`。

    占位符与参数同源生成（同一份字段清单）仍会在两种情况下错配：清单被改动时
    某一项的 ``?`` 与「是否带参数」标志不再对应；或 SQL 里出现字面 ``?``。
    这类错配必须在**执行前**以带上下文的异常暴露，不能交给数据库驱动的
    ``%`` 格式化去抛一句无法归因的 ``not all arguments converted``。
    """
    _n_ph = _count_qmark_placeholders(sql)
    _n_p = len(params or ())
    if _n_ph != _n_p:
        _cols = ",".join(columns or []) or "-"
        raise CascadeSqlArityError(
            f"placeholder/param arity mismatch: placeholders={_n_ph} params={_n_p} "
            f"| context={context or '-'} | event_seq={event_seq} | columns={_cols} "
            f"| sql={sql[:240]}")


_CASCADE_TERMINAL_UPDATE_SPECS: tuple = (
    ("status", "status=?", True),
    ("exit_code", "exit_code=?", True),
    ("completed_at", "completed_at=?", True),
    ("result", "result=?", True),
    ("structured_output", "structured_output=COALESCE(?, structured_output)", True),
    ("cascade_reason", "cascade_reason=?", True),
    ("report_missing", "report_missing=1", False),
    ("triggered_by", "triggered_by=?", True),
    ("cascade_task_status", "cascade_task_status=?", True),
    ("cascade_prev_event_status", "cascade_prev_event_status=?", True),
    ("failure_info", "failure_info=?", True),
)


def _build_cascade_terminal_update(cols: set, values: dict):
    """按 events 实际列集拼终态 UPDATE，返回 ``(sql, params, missing_cascade)``。

    ``cols`` 为空集（探列失败/未知）→ 全列写，保持历史行为。
    ``missing_cascade`` 非空 = 本次**降级**（归因列没写进去，终态字段照常收敛）；
    一列都写不了（连 status 都不在）→ 抛错，绝不发空 SET 子句。

    Issue #4350：占位符与实参由**同一份清单**（:data:`_CASCADE_TERMINAL_UPDATE_SPECS`）
    生成，返回前再用 :func:`_assert_sql_arity` 机械校验数量一致；不一致即抛
    :class:`CascadeSqlArityError`（带 event_seq / 列名 / SQL 片段），不再让错配语句
    流进数据库驱动、被 ``except`` 吞成一句 ``not all arguments converted``。
    """
    _known = set(cols or ())
    _sets, _params, _written = [], [], []
    for _col, _frag, _has_param in _CASCADE_TERMINAL_UPDATE_SPECS:
        if _known and _col not in _known:
            continue
        if _col == "failure_info" and _col not in values:
            continue
        _sets.append(_frag)
        _written.append(_col)
        if _has_param:
            _params.append(values.get(_col))
    if not _sets:
        raise RuntimeError(f"events no writable terminal column: probed={sorted(_known)}")
    _missing = [c for c in _EVENTS_CASCADE_COLUMNS if _known and c not in _known]
    _sql = f"UPDATE events SET {', '.join(_sets)} WHERE seq=?"
    _all_params = _params + [values.get("event_seq")]
    _assert_sql_arity(_sql, _all_params, context="events terminal update",
                      event_seq=values.get("event_seq") or 0, columns=_written)
    return (_sql, _all_params, _missing)


def _release_event_active_guard(cursor, event_seq: int, triggered_by: str,
                                task_status: str) -> bool:
    """事件守卫释放（Issue #587 语义 + #3877 时序加固）。

    调用点已从「终态 UPDATE 之后同一 try」改进为 ``finally``：UPDATE 抛 1054/其它异常
    时守卫仍要删除，否则同角色新交接被去重挡到 TTL（30min）超时。
    本函数自身失败只记结构化日志 + 指标（stage=guard），绝不向上抛（不能把成功的
    收敛吞成异常）。
    """
    try:
        _g = cursor.execute(
            "SELECT repo_key, issue_id, agent_type, scene_id FROM events WHERE seq=?",
            (event_seq,)).fetchone()
        if not _g:
            return False
        cursor.execute(
            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? AND seq=?",
            (_g[0], _g[1] or "#0", _g[2] or "", event_seq))
        _cascade.record_compensation(
            agent_type=_g[2] or "", scene_id=(_g[3] if len(_g) > 3 else "") or "",
            triggered_by=triggered_by, task_status=task_status)
        return True
    except Exception as _ge:  # noqa: BLE001
        _reason = _cascade_metrics.classify_failure(_ge)
        _cascade_metrics.observe_failed(_reason, stage="guard")
        log.error(f"_cascade_event_terminal: failed for event {event_seq} -> guard release "
                  f"| stage=guard reason={_reason} | error={_ge}")
        return False


def _cascade_event_terminal_impl(cursor, event_seq: int, status: str, exit_code: int = None,
                                 triggered_by: str = _cascade.TRIGGER_UPDATE_TASK_STATUS,
                                 task_status: str = "", task_result_text: str = None,
                                 task_id: str = "", failure_phase: str = "",
                                 finish_reason: str = "", stalled=None,
                                 failure_error_type: str = "",
                                 failure_message: str = "",
                                 ignore_backoff: bool = False):
    """Issue #587/#1938: 任务终态级联事件收敛（事务内，幂等，终态保护）。

    仅当事件仍处于活跃态（pending/running/dispatched）时同步为任务终态；
    已终态事件不被另一终态覆盖（与 event_store.update_event_status 同语义）。

    Issue #1938 变更：
    - 补偿结论结构化落库（cascade_reason / report_missing / triggered_by / 原始任务终态 /
      最后已知事件状态），文案由 :mod:`cascade` 由字段渲染，**不再有硬编码常量与拼串兜底**；
    - 覆盖全部 ``TASK_TERMINAL_STATUSES``（含 ``timeout_failed``）：事件终态映射 `failed`、
      exit_code 恒非 0，纠正「超时失败被记成 completed/0」的数据失真；
    - 能取到真实结论（agent_tasks.result_text）时优先回填，取不到才写补偿文案。

    Issue #3877 变更（分库拓扑存量库缺 cascade 五列 → 1054 100% 收敛失败）：
    - UPDATE 按 ``events`` **实际列集**裁剪：缺 cascade 列只写终态列（降级，不整条失败）；
    - UPDATE 报 1054 时失效列缓存重探一次再写（并发迁移/连接级缓存漂移）；
    - ``event_active_guard`` 释放移入 ``finally``：UPDATE 失败也删守卫；
    - 失败/降级从静默 WARNING 升级为结构化日志 + 计数指标（Loki/Prometheus 可告警）。

    Issue #4350 变更（``not all arguments converted during string formatting`` 恒定失败）：
    - 入口过 :func:`_as_terminal_cursor` 方言护栏：裸 pymysql 游标包回 ``_CompatCursor``，
      ``?`` 占位符不再直送驱动（pymysql 的 ``query % args`` 即该 TypeError 的产生点）；
    - 终态 UPDATE 的占位符/实参由同一份列清单生成，写入前 :func:`_assert_sql_arity`
      显式校验数量，错配抛 :class:`CascadeSqlArityError`（带 event_seq/列名/SQL 上下文）；
    - 恒定失败的 seq 进指数退避（60s → 30min 封顶）并去重日志：同一失败原因只告警一次，
      原因变化立即再告警；收敛成功即清空状态，正常路径零影响。

    返回 ``True``（本次收敛）/ ``False``（写失败）/ :data:`CASCADE_SKIPPED`
    （退避窗口内跳过，``bool()`` 为 False 但可被调用方区分，Issue #4350 复审 R1）。
    ``ignore_backoff=True`` 强制穿透退避窗口（同轮降级重试，复审 R2）。
    """
    cursor = _as_terminal_cursor(cursor)
    if not ignore_backoff and _cascade_in_backoff(event_seq):
        log.debug(f"_cascade_event_terminal: event {event_seq} in failure backoff window, skip")
        return CASCADE_SKIPPED
    # Issue #4522：同 task 的详写终态提交中 → 级联让位，不写回报丢失补偿。
    if task_id and _cascade.is_detailed_terminal_in_progress(task_id):
        log.info(f"_cascade_event_terminal: skip cascade for event {event_seq} "
                 f"(task {task_id} detailed terminal write in progress, Issue #4522)")
        return CASCADE_SKIPPED
    try:
        cursor.execute("SELECT status FROM events WHERE seq=?", (event_seq,))
        row = cursor.fetchone()
        if not row:
            _cascade_clear_failure(event_seq)
            return False
        _prev_event_status = row[0] or ""
        if _prev_event_status in _TERMINAL_STATUSES:
            _cascade_clear_failure(event_seq)
            return False
        _task_status = (task_status or status or "").strip()
        _real = _cascade_real_result(cursor, event_seq, task_result_text, task_id=task_id)
        _orig = _fetch_original_task_failure(cursor, event_seq, task_id)
        from src.domains.runtime.agents.failure_info import (
            ACTIVE_EVENT_STATUSES, ERROR_KIND_NO_PROGRESS_HANG,
            normalize_task_errors, stall_evidence, terminal_task_errors)
        _orig_errors = normalize_task_errors(_orig.get("errors"))
        _orig_terminal_errors = terminal_task_errors(_orig_errors)
        _orig_stall = stall_evidence(_orig_errors)
        if (triggered_by == _cascade.TRIGGER_SWEEPER
                and _has_active_sibling_task(cursor, event_seq, task_id)):
            log.info(f"_cascade_event_terminal: event {event_seq} still has an active "
                     f"controller task, sweeper leaves convergence to it")
            return CASCADE_SKIPPED
        _orig_missing = (not _orig_terminal_errors
                         and not str(_orig.get("result_text") or "").strip())
        _prev_phase = _event_failure_phase(cursor, event_seq)
        _cascade_attr = (failure_phase == _cascade.FAILURE_PHASE_CASCADE_CONVERGE
                         or _prev_phase == _cascade.FAILURE_PHASE_CASCADE_CONVERGE)
        if _cascade_attr:
            _comp_reason = _cascade.FAILURE_PHASE_CASCADE_CONVERGE
        elif failure_phase:
            _comp_reason = failure_phase
        elif _orig_stall.get("stalled"):
            _comp_reason = str(_orig_stall.get("reason") or ERROR_KIND_NO_PROGRESS_HANG)
        else:
            _comp_reason = ""
        if (not _comp_reason and not _real and _orig_missing
                and _task_status == "failed"
                and (_prev_event_status or "") in ACTIVE_EVENT_STATUSES):
            _comp_reason = ERROR_KIND_NO_PROGRESS_HANG
        _outcome = _cascade.converge_terminal(
            task_status=_task_status, prev_event_status=_prev_event_status,
            triggered_by=triggered_by, real_result=_real,
            original_errors=_orig_terminal_errors,
            original_reason=_comp_reason)
        _event_status = _outcome["event_status"]
        _event_exit = _outcome["exit_code"]
        _reason = _outcome["cascade_reason"]
        _result = _outcome["result"]
        _structured = _outcome["structured_output"]
        _now = datetime.now(timezone.utc).isoformat()
        _failure_info = None
        try:
            from src.domains.runtime.event_store import _events_column_exists
            if _events_column_exists(cursor, "failure_info"):
                from src.domains.runtime.engine.finish_reason import (
                    FINISH_BLOCKED_PERMISSION, FINISH_CANCELLED, FINISH_FAILED,
                    FINISH_STALLED, FINISH_TIMEOUT, terminal_fields,
                )
                _terminal_reasons = (FINISH_TIMEOUT, FINISH_STALLED,
                                     FINISH_BLOCKED_PERMISSION, FINISH_CANCELLED,
                                     FINISH_FAILED)
                _explicit_reason = (finish_reason
                                    if finish_reason in _terminal_reasons else "")
                _phase_hint = ("" if _explicit_reason == FINISH_FAILED
                               else _explicit_reason) or failure_phase
                if _cascade_attr:
                    _phase_hint = _cascade.FAILURE_PHASE_CASCADE_CONVERGE
                if not _phase_hint and _orig_stall.get("stalled"):
                    _phase_hint = "stalled"
                _pre_fi = None
                if _explicit_reason or _phase_hint:
                    _pre_fi = {}
                    if _explicit_reason:
                        _pre_fi["finish_reason"] = _explicit_reason
                    if _phase_hint:
                        _pre_fi["phase"] = _phase_hint
                _pre_terms = terminal_fields(
                    status=_task_status, exit_code=_event_exit, result=_result,
                    failure_info=_pre_fi, stalled=stalled)
                if (_event_status == "failed" or _pre_terms.get("stalled")
                        or _explicit_reason
                        or _prev_unconverged
                        or _pre_terms.get("finish_reason") in _terminal_reasons):
                    _agent = _runtime = ""
                    _has_runtime = _events_column_exists(cursor, "runtime")
                    _meta = cursor.execute(
                        "SELECT agent_type" + (", runtime" if _has_runtime else "")
                        + " FROM events WHERE seq=?", (event_seq,)).fetchone()
                    if _meta:
                        _agent = str(_meta[0] or "")
                        _runtime = str(_meta[1] or "") if _has_runtime else ""
                    from src.domains.runtime.agents.failure_info import (
                        failure_info_for_compensation, failure_info_json)
                    if not _phase_hint and _event_status == "completed":
                        _phase_hint = "stream"
                    _orig_id = _orig.get("id") or task_id
                    _orig_exit = _orig.get("exit_code")
                    if _orig_exit is None:
                        _orig_exit = _event_exit
                    _fi = failure_info_for_compensation(
                        task_status=_task_status,
                        errors=_orig.get("errors"),
                        result=_orig.get("result_text") or "",
                        exit_code=_orig_exit,
                        phase=_phase_hint, agent=_agent, runtime=_runtime,
                        last_known_event={"status": _prev_event_status,
                                          "seq": event_seq},
                        original_task_id=_orig_id,
                        original_event_seq=event_seq,
                        original_stalled=(_orig_stall.get("stalled") or None),
                        original_finish_reason=_explicit_reason or "",
                        original_terminal=True)
                    if _cascade_attr:
                        _fi["error_code"] = _cascade.ERROR_CODE_CASCADE_CONVERGE
                        _fi["phase"] = _cascade.FAILURE_PHASE_CASCADE_CONVERGE
                        _fi["original_report_missing"] = False
                    _terms = terminal_fields(
                        status=_task_status, exit_code=_event_exit, result=_result,
                        failure_info=_fi, stalled=stalled)
                    _fi.update(_terms)
                    if failure_error_type:
                        _fi["error_type"] = failure_error_type
                    if failure_message:
                        _fi["message"] = failure_message
                    if _task_status == TASK_TIMEOUT_FAILED:
                        _fi["completion_reason"] = "timeout"
                    _failure_info = failure_info_json(_fi)
        except Exception as _fe:  # noqa: BLE001 - 归因失败不得阻断收敛
            log.warning(f"_cascade_event_terminal: build failure_info failed "
                        f"for seq={event_seq}: {_fe}")
    except Exception as _e:  # noqa: BLE001
        _reason = _cascade_metrics.classify_failure(_e)
        _cascade_metrics.observe_failed(_reason, stage="prepare")
        _should_log, _attempt, _delay = _cascade_note_failure(
            event_seq, (task_status or status or ""),
            f"prepare:{_reason}:{type(_e).__name__}",
            lock=_cascade.is_db_lock_error(_e))
        if _should_log:
            log.error(f"_cascade_event_terminal: failed for event {event_seq} -> {status} "
                      f"| stage=prepare reason={_reason} | attempt={_attempt} "
                      f"backoff={_delay:.0f}s | error={_e}")
        return False

    _values = {
        "event_seq": event_seq,
        "status": _event_status,
        "exit_code": _event_exit,
        "completed_at": _now,
        "result": _result,
        "structured_output": _structured,
        "cascade_reason": _reason,
        "triggered_by": triggered_by or "",
        "cascade_task_status": _task_status,
        "cascade_prev_event_status": _prev_event_status,
    }
    if _failure_info is not None:
        _values["failure_info"] = _failure_info
    _missing: list = []
    try:
        _sql, _params, _missing = _build_cascade_terminal_update(_events_columns(), _values)
        try:
            cursor.execute(_sql, _params)
        except Exception as _ue:  # noqa: BLE001
            if not _is_missing_column_error(_ue):
                raise
            _invalidate_table_columns("events")
            _sql, _params, _missing = _build_cascade_terminal_update(_events_columns(), _values)
            cursor.execute(_sql, _params)
    except Exception as _e:  # noqa: BLE001
        _reason = _cascade_metrics.classify_failure(_e)
        _cascade_metrics.observe_failed(_reason, stage="update")
        _should_log, _attempt, _delay = _cascade_note_failure(
            event_seq, _task_status, f"update:{_reason}:{type(_e).__name__}",
            lock=_cascade.is_db_lock_error(_e))
        if _should_log:
            log.error(f"_cascade_event_terminal: failed for event {event_seq} -> {status} "
                      f"| stage=update reason={_reason} "
                      f"missing_columns={','.join(_missing) or '-'} "
                      f"| attempt={_attempt} backoff={_delay:.0f}s | error={_e}")
        return False
    finally:
        _release_event_active_guard(cursor, event_seq, triggered_by, _task_status)
    _cascade_clear_failure(event_seq)
    _cascade_metrics.observe_report(
        backfilled=(_reason == _cascade.REASON_BACKFILLED),
        attributed=bool(_comp_reason))
    if _event_status == "failed":
        try:
            _evt = cursor.execute(
                "SELECT repo_key, issue_id FROM events WHERE seq=?",
                (event_seq,)).fetchone()
            if _evt and _evt[0]:
                from src.domains.runtime.issues_center import (
                    mark_issue_failed_with_cursor)
                mark_issue_failed_with_cursor(
                    cursor, _evt[0] or "", _evt[1] or "", event_seq)
        except Exception as _ife:  # noqa: BLE001 - 回写失败不得阻断收敛
            log.warning(f"_cascade_event_terminal: issue failed writeback "
                        f"failed seq={event_seq}: {_ife}")
    if _missing:
        _missing_label = _cascade_metrics.observe_degraded(_missing)
        log.warning(f"_cascade_event_terminal: degraded for event {event_seq} -> {status} "
                    f"| missing_columns={_missing_label} | wrote only existing columns "
                    f"| fix: apply migration 202611250001 (events cascade columns)")
    return True


_EVENT_ACTIVE_STATUSES = ("pending", "running", "dispatched")

RECONVERGE_SCAN_LIMIT = 200


def reconverge_terminal_gaps(seqs=None, limit: int = RECONVERGE_SCAN_LIMIT) -> dict:
    """Issue #3877 存量补偿入口：任务已终态但事件仍活跃 → 幂等重跑一次收敛。

    生产 1054 期间（seq 90081 / 94533 / 95284 等）事件卡在 running：任务早已终态，
    但 ``_cascade_event_terminal`` 的 UPDATE 抛错，事件终态与 cascade 归因都没落库。
    补列上线后跑本入口即可一次收敛，**可重复执行**（已终态事件走 noop 分支返回
    ``noop``，不会改写已落库结论）。

    收敛一律走 :func:`converge_event_to_task`：那是既有 `_real` 回填路径——能取到
    ``agent_tasks.result_text`` 就回填真实结论（``report_missing_backfilled``），
    取不到才写补偿文案（``report_missing_synthesized``）。

    返回 ``{scanned, converged, noop, results[]}``；``seqs`` 为空则扫全库（``limit`` 截断，
    同一 seq 多条重试任务只取最新一条，避免把别的任务的结论回填到本事件）。
    """
    _terminal = tuple(TASK_TERMINAL_STATUSES)
    _act = tuple(_EVENT_ACTIVE_STATUSES)
    _sql = (
        "SELECT e.seq, t.id, t.created_at FROM events e JOIN agent_tasks t "
        "ON t.event_seq = e.seq "
        f"WHERE e.status IN ({','.join('?' * len(_act))}) "
        f"AND t.status IN ({','.join('?' * len(_terminal))})")
    _params: list = list(_act) + list(_terminal)
    _want = [int(s) for s in (seqs or ()) if str(s).strip()]
    if _want:
        _sql += f" AND e.seq IN ({','.join('?' * len(_want))})"
        _params.extend(_want)
    _sql += " ORDER BY t.created_at DESC, e.seq DESC LIMIT ?"
    _params.append(max(1, int(limit)))

    _targets: list = []
    _seen: set = set()
    try:
        with db_lock:
            _rows = _rt_db.cursor().execute(_sql, _params).fetchall()
    except Exception as _e:  # noqa: BLE001 - 入口失败要可见地返回，不静默
        log.error(f"reconverge_terminal_gaps: scan failed | error={_e}")
        return {"scanned": 0, "converged": 0, "noop": 0, "results": [],
                "error": str(_e)}
    for _row in _rows or ():
        _seq = _row[0]
        if _seq in _seen:
            continue
        _seen.add(_seq)
        _targets.append((_seq, _row[1]))

    _results: list = []
    _converged = _noop = 0
    for _seq, _task_id in _targets:
        try:
            _r = converge_event_to_task(_task_id)
        except Exception as _e:  # noqa: BLE001 - 单条失败不阻断整批
            log.error(f"reconverge_terminal_gaps: seq={_seq} task={_task_id} failed | error={_e}")
            _results.append({"seq": _seq, "task_id": _task_id, "status": "failed",
                             "error": str(_e)})
            continue
        if _r.get("status") == "converged":
            _converged += 1
        elif _r.get("status") == "noop":
            _noop += 1
        _results.append({"seq": _seq, "task_id": _task_id, "status": _r.get("status", ""),
                         "cascade_reason": _r.get("cascade_reason", ""),
                         "event_status_after": _r.get("event_status_after", "")})
    if _targets:
        log.info(f"reconverge_terminal_gaps: scanned={len(_targets)} converged={_converged} "
                 f"noop={_noop} (Issue #3877 compensation)")
    return {"scanned": len(_targets), "converged": _converged, "noop": _noop,
            "results": _results}


def _recover_orphan_event_terminal(cursor, event_seq: int, *, reason: str, phase: str,
                                   exit_code: int = 1,
                                   statuses=("pending", "running")) -> int:
    """孤儿/超时回收直接判死（Issue #3433）：failed 终态补结构化失败原因。

    与 :func:`_cascade_event_terminal` 区分：后者按任务终态映射收敛（还写 cascade_* 归因），
    本函数只覆盖扫到无活跃任务支撑、需直接置 failed 的活跃事件；仍在调用方事务/游标内
    执行，避免嵌套获取不可重入的 db_lock。
    """
    _failure_sql = ""
    _failure_param = ()
    try:
        from src.domains.runtime.event_store import _events_column_exists
        if _events_column_exists(cursor, "failure_info"):
            _agent = _runtime = ""
            _has_runtime = _events_column_exists(cursor, "runtime")
            _meta = cursor.execute(
                "SELECT agent_type" + (", runtime" if _has_runtime else "")
                + " FROM events WHERE seq=?", (event_seq,)).fetchone()
            if _meta:
                _agent = str(_meta[0] or "")
                _runtime = str(_meta[1] or "") if _has_runtime else ""
            from src.domains.runtime.agents.failure_info import (
                failure_info_for_cascade, failure_info_json)
            _fi = failure_info_for_cascade(
                result=reason, exit_code=exit_code, phase=phase,
                agent=_agent, runtime=_runtime)
            _failure_sql = ", failure_info=?"
            _failure_param = (failure_info_json(_fi),)
    except Exception as _fe:
        log.warning(f"_recover_orphan_event_terminal: build failure_info failed "
                    f"for seq={event_seq}: {_fe}")
    _placeholders = ",".join("?" for _ in statuses)
    _now = datetime.now(timezone.utc).isoformat()
    cur = cursor.execute(
        "UPDATE events SET status='failed', exit_code=?, completed_at=?, result=?"
        + _failure_sql + f" WHERE seq=? AND status IN ({_placeholders})",
        (exit_code, _now, reason) + _failure_param + (event_seq, *statuses))
    _changed = getattr(cur, "rowcount", 0) or 0
    if _changed:
        try:
            _evt = cursor.execute(
                "SELECT repo_key, issue_id FROM events WHERE seq=?",
                (event_seq,)).fetchone()
            if _evt and _evt[0]:
                from src.domains.runtime.issues_center import mark_issue_failed_with_cursor
                mark_issue_failed_with_cursor(cursor, _evt[0] or "", _evt[1] or "", event_seq)
        except Exception as _ife:
            log.warning(f"_recover_orphan_event_terminal: issue failed writeback "
                        f"failed seq={event_seq}: {_ife}")
    return _changed


def mark_task_takeover(task_id: str) -> dict:
    """接管标记：任务被本地交互式会话接手，把关联事件从 cancelled 拉回「接管中」。

    为什么需要这一步：`cancel_task` 会让 worker 停下，并把关联事件收敛成
    cancelled —— 流水线于是显示「已取消 / 中断」。但对人的视角来说，接管意味着
    这个 Issue 仍有人在推进（本地 dsh 会话里），状态应当是「进行中」，否则一眼
    看上去像是流水线断了。

    为什么用独立状态 `takeover` 而不是直接写回 `running`：runner 已经退出，
    服务端再声称 running 会误导 claim/串行槽/超时判断。`takeover` 只表达
    「有人在本地接手」，pipeline_status 把它映射成 STATUS_RUNNING 供展示。

    幂等：重复调用只是再写一次同状态；任务没有关联事件时返回 no_event。
    """
    task = get_task(task_id)
    if not task:
        return {"status": "not_found", "task_id": task_id}
    seq = task.get("event_seq") or 0
    if not seq:
        return {"status": "no_event", "task_id": task_id}
    from src.kernel.lock_instrument import event_lock
    with db_lock, event_lock(seq):
        c = _rt_db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
        if not row:
            return {"status": "event_missing", "task_id": task_id, "event_seq": seq}
        before = row[0]
        c.execute("UPDATE events SET status='takeover', completed_at='' WHERE seq=?", (seq,))
        _rt_db.commit()
    return {"status": "marked", "task_id": task_id, "event_seq": seq,
            "before": before, "after": "takeover"}


def converge_event_to_task(task_id: str) -> dict:
    """Issue #587: 补偿收敛入口——按任务当前终态强制收敛关联事件（幂等，可重复调用）。

    供管理端补偿重试端点（routes/runtime.py /tasks/{id}/converge-event）与
    sweeper 兜底使用：任务已终态但事件仍 running/pending（回报丢失）时收敛。

    Issue #1938：终态判定改用 ``TASK_TERMINAL_STATUSES``（``timeout_failed`` 任务同样可补偿，
    此前会被误判 task_not_terminal → 超时任务的事件只能等 TTL 兜底）；补偿归因记为
    ``triggered_by='converge_event'``，并透传真实结论用于回填。
    """
    task = get_task(task_id)
    if not task:
        return {"status": "not_found", "task_id": task_id}
    _seq = task.get("event_seq") or 0
    _task_status = task.get("status") or ""
    if not _seq:
        return {"status": "no_event", "task_id": task_id, "task_status": _task_status}
    if _task_status not in TASK_TERMINAL_STATUSES:
        return {"status": "task_not_terminal", "task_id": task_id,
                "task_status": _task_status, "event_seq": _seq}
    _attempts = _cascade.atomic_retry_attempts()
    before = ""
    converged = False
    _after_row = None
    _retry_exhausted = False
    _lock_deadline = 0.0
    _phase_pending_reason = ""
    _attempt = 0
    while True:
        _attempt += 1
        _rollback = False
        _retry_delay = 0.0
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status FROM events WHERE seq=?", (_seq,))
            row = c.fetchone()
            _cur_before = row[0] if row else "(missing)"
            if not before:
                before = _cur_before
            if row and (_cur_before or "") in _TERMINAL_STATUSES:
                converged = False
                try:
                    _after_row = c.execute(
                        "SELECT status, cascade_reason, report_missing, triggered_by, "
                        "cascade_task_status, cascade_prev_event_status FROM events WHERE seq=?",
                        (_seq,)).fetchone()
                except Exception:  # noqa: BLE001 - 回读失败不阻断幂等结果
                    _after_row = None
                break
            from src.domains.runtime.engine.finish_reason import terminal_fields
            _terms = terminal_fields(
                status=_task_status, exit_code=task.get("exit_code"),
                errors=task.get("errors"), result=task.get("result_text") or "",
                task_status=_task_status)
            _prev_failure_phase = _event_failure_phase(c, _seq)
            if _prev_failure_phase != _cascade.FAILURE_PHASE_CASCADE_CONVERGE:
                _prev_failure_phase = ""
            converged = bool(_cascade_event_terminal(
                c, _seq, _task_status, exit_code=task.get("exit_code"),
                triggered_by=_cascade.TRIGGER_CONVERGE_EVENT,
                task_result_text=task.get("result_text") or "",
                task_id=task_id,
                finish_reason=_terms["finish_reason"],
                stalled=_terms["stalled"],
                ignore_backoff=True))
            if (_event_needs_convergence(c, _seq)
                    and not _cascade.is_detailed_terminal_in_progress(task_id)):
                _retry, _retry_delay, _lock_deadline = _cascade_retry_decision(
                    _seq, _attempt, _lock_deadline, _attempts)
                if _retry:
                    _rollback = True
                else:
                    _phase_reason = (
                        f"task={task_id} terminal={_task_status} but event "
                        f"terminal cascade failed after {_attempt} attempts")
                    if not _persist_cascade_failure_phase(c, _seq,
                                                          reason=_phase_reason):
                        # 锁内只许一次尝试；失败交给提交后的锁外独立事务补写。
                        _phase_pending_reason = _phase_reason
                    _retry_exhausted = True
            if _rollback:
                db.rollback()
            else:
                db.commit()
                try:
                    _after_row = c.execute(
                        "SELECT status, cascade_reason, report_missing, triggered_by, "
                        "cascade_task_status, cascade_prev_event_status FROM events WHERE seq=?",
                        (_seq,)).fetchone()
                except Exception as _re:
                    log.warning(f"converge_event_to_task: attribution readback failed seq={_seq}: {_re}")
                    _after_row = None
                break
        # 锁外短退避：回滚已生效，不与 db_lock / event_lock 交叉持锁。
        _cascade_retry_sleep(_seq, _attempt, _retry_delay, what="converge_event_to_task")
    if _phase_pending_reason:
        _persist_cascade_failure_phase_deferred(_seq, reason=_phase_pending_reason)
    _after = (_after_row[0] if _after_row else before)
    if _failure_phase_reason:
        if not _persist_cascade_failure_phase_with_retry(
                _seq, reason=_failure_phase_reason):
            log.warning(f"converge_event_to_task: failure_phase attribution "
                        f"not persisted for seq={_seq}")
    if converged:
        try:
            from src.domains.runtime.event_store import _drain_a2a_queue_after_terminal
            _drain_a2a_queue_after_terminal(_seq)
        except Exception as _qe:
            log.warning(f"converge_event_to_task: a2a queue drain failed: {_qe}")
    _status_out = "failed" if _retry_exhausted else ("converged" if converged else "noop")
    if _retry_exhausted:
        log.error(f"converge_event_to_task: cascade retries exhausted for seq={_seq} "
                  f"task={task_id}; failure_phase="
                  f"{_cascade.FAILURE_PHASE_CASCADE_CONVERGE}")
    return {"status": _status_out,
            "task_id": task_id, "task_status": _task_status, "event_seq": _seq,
            "event_status_before": before,
            "event_status_after": _after,
            "cascade_reason": (_after_row[1] if _after_row else "") or "",
            "report_missing": int((_after_row[2] if _after_row else 0) or 0),
            "triggered_by": (_after_row[3] if _after_row else "") or "",
            "cascade_task_status": (_after_row[4] if _after_row else "") or "",
            "cascade_prev_event_status": (_after_row[5] if _after_row else "") or ""}


_TASK_STATUS_SMALL_COLS = ("exit_code", "failure_category")
_TASK_STATUS_BIG_COLS = ("result_text", "usage_json", "errors", "stderr")

_task_big_pending_guard = threading.Lock()
_task_big_pending: set[str] = set()


def _task_big_mark_pending(task_id: str) -> None:
    with _task_big_pending_guard:
        _task_big_pending.add(str(task_id))


def _task_big_is_pending(task_id: str) -> bool:
    with _task_big_pending_guard:
        return str(task_id) in _task_big_pending


def _task_big_clear_pending(task_id: str) -> None:
    with _task_big_pending_guard:
        _task_big_pending.discard(str(task_id))


def pending_task_big_count() -> int:
    """待补写 agent_tasks 大字段的任务数（观测/测试/巡检用）。"""
    with _task_big_pending_guard:
        return len(_task_big_pending)


def _task_write_lockfree() -> bool:
    """大字段短写是否免进程锁：MySQL/池化连接每语句独立事务；SQLite 保守持锁。"""
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return _is_mysql_backend()
    except Exception:
        return False


def _write_task_big_fields(task_id: str, cols: dict, only_nonterminal: bool = True) -> bool:
    """Issue #3927 审查 R5：agent_tasks 大字段短写（db_lock 释放后执行）。

    **先写大字段、后写终态**：调用方在终态提交前调用本函数，保证
    「terminal ⇒ 大字段已写」不变式；`only_nonterminal=True` 时 UPDATE 带
    `status NOT IN (终态)` 条件，避免并发终态赢家被后到大字段覆盖。

    MySQL 拓扑不持进程锁；SQLite/单库共享连接保留 db_lock 短临界区
    （commit 为连接级语义，防跨线程事务交错）。返回是否写成功；失败由调用方
    登记 pending（重复调用带 payload 时补写）。
    """
    try:
        sets = ", ".join(f"{col}=?" for col in cols)
        params = [cols[col] for col in cols] + [task_id]
        sql = f"UPDATE agent_tasks SET {sets} WHERE id=?"
        if only_nonterminal:
            marks = ",".join("?" for _ in TASK_TERMINAL_STATUSES)
            sql += f" AND status NOT IN ({marks})"
            params += list(TASK_TERMINAL_STATUSES)
        if _task_write_lockfree():
            c = _rt_db.cursor()
            c.execute(sql, params)
            _rt_db.commit()
        else:
            with db_lock:
                c = _rt_db.cursor()
                c.execute(sql, params)
                _rt_db.commit()
        return True
    except Exception as _e:
        log.warning(f"update_task_status: write big fields failed for {task_id}: {_e}")
        return False


def task_owned_by_credential(task_id, credential_id) -> tuple:
    """[ghost-running] Worker receipt ownership guard: is the task still bound to
    an engine owned by the calling credential?

    A task gets its runtime_id written atomically at claim time
    (`UPDATE ... status='running', runtime_id=?, started_at=?`). Receipts such as
    task_start / messages must only apply to tasks that are still bound to an
    engine under the calling credential. Tasks already reset by a requeue
    (runtime_id=0, started_at=NULL) must be rejected, otherwise a late receipt
    flips a queued task back to running with no engine and no start timestamp,
    producing a task row that no sweeper can ever reclaim and that blocks the
    per-issue serial slot forever.

    Returns (allowed, reason). Guard failures are fail-open: a broken guard must
    not block worker reporting platform-wide, and update_task_status still fills
    in started_at as a second line of defense.
    """
    try:
        with db_lock:
            c = _rt_db.cursor()
            row = c.execute(
                "SELECT t.runtime_id, r.credential_id "
                "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
                "WHERE t.id=?",
                (task_id,)).fetchone()
            if not row:
                return False, "task_not_found"
            _rid = int(row[0] or 0)
            if _rid <= 0:
                return False, "no_engine_bound"
            if row[1] is None:
                return False, "runtime_not_found"
            _cid = int(row[1] or 0)
            _caller = int(credential_id or 0)
            if _cid and _caller and _cid != _caller:
                return False, "credential_mismatch"
            return True, ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"task_owned_by_credential({task_id},{credential_id}) failed, "
                    f"fail-open: {e}")
        return True, ""


def _is_db_locked(exc: BaseException) -> bool:
    """DB 繁忙/锁竞争判定（与 HTTP 503 降级同一分类，避免两处口径漂移）。"""
    try:
        from src.api.exception_handlers import is_db_busy_error
        return is_db_busy_error(exc)
    except Exception:
        return False


def _terminal_writeback_retry_attempts() -> int:
    return _env_int("GRAPE_TERMINAL_WRITEBACK_RETRY_ATTEMPTS", 3)


def _terminal_writeback_retry_delay(attempt: int) -> float:
    from src.kernel.env_values import env_float
    base = env_float("GRAPE_TERMINAL_WRITEBACK_RETRY_DELAY_S", 1.0, minimum=0.0)
    return base * max(1, int(attempt))


def _terminal_writeback_replay_attempts() -> int:
    return _env_int("GRAPE_TERMINAL_WRITEBACK_MAX_ATTEMPTS", 3)


def _read_task_started_at(task_id):
    """当前执行的 ``started_at``（journal 代次守卫用）；读失败返回 None。"""
    try:
        c = _rt_db.cursor()
        c.execute("SELECT started_at FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else None
    except Exception:
        return None


def update_task_status(task_id, status, **kw):
    """终态写回入口：遇 SQLite/MySQL 写锁有限重试，耗尽则落盘待补写。

    重试安全：`_update_task_status_once` 对已终态任务短路，且并发槽释放在同一事务
    内完成，重放一次已提交的终态写不会二次释放槽或二次级联事件。

    进程已 exit 后无法再靠内存重试恢复，故耗尽后把写回参数落到库文件旁的 journal
    （``terminal_writeback``），由 sweeper 在锁释放后幂等补写。
    """
    if not str(task_id or "").strip():
        return None
    _attempts = _terminal_writeback_retry_attempts()
    _last = None
    for _attempt in range(1, _attempts + 1):
        try:
            return _update_task_status_once(task_id, status, **kw)
        except Exception as _exc:
            if not _is_db_locked(_exc):
                raise
            _last = _exc
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"update_task_status: swallowed exception: {_swallow_e}")
                _record_swallowed("service.update_task_status")
            if _attempt < _attempts:
                _delay = _terminal_writeback_retry_delay(_attempt)
                log.warning(f"update_task_status: db locked for task {task_id} "
                            f"(attempt {_attempt}/{_attempts}), retry in {_delay:.2f}s")
                if _delay:
                    time.sleep(_delay)
    log.error(f"update_task_status: db stayed locked for task {task_id} after "
              f"{_attempts} attempt(s)")
    if status not in TASK_TERMINAL_STATUSES:
        raise _last
    log.error(f"update_task_status: deferring terminal write task {task_id} to journal")
    from src.domains.runtime.engine import terminal_writeback as _twb
    _started_at = _read_task_started_at(task_id)
    _path = _twb.defer(task_id, status, kw, started_at=_started_at or "",
                       error=str(_last or ""))
    if not _path:
        # 无法落盘就没有可跨进程补写的记录，不能假装 deferred 让任务永久 running。
        log.error(f"update_task_status: cannot journal terminal write task {task_id}; "
                  f"surfacing lock error to caller")
        raise _last
    return {"status": "deferred", "task_id": task_id}


def _mark_terminal_writeback_failed(task_id, status, record, exc) -> bool:
    """Final failure: rewrite the task as an explicit `blocked` with the cause.

    `blocked` is terminal and, unlike `failed`, is not picked up by automatic
    redispatch — a task that already produced external operations must not be
    rerun without a human confirming.
    """
    reason = f"终态写回失败（原状态={status}）：{exc}"[:500]
    errors = json.dumps([{
        "code": "TERMINAL_WRITEBACK_FAILED",
        "message": reason,
        "intended_status": status,
    }], ensure_ascii=False)
    _blocked_kw = {"exit_code": 1, "result_text": reason, "errors": errors,
                   "failure_category": "terminal_writeback_failed"}
    _started_at = str((record or {}).get("started_at") or "")
    if _started_at:
        _blocked_kw["expect_started_at"] = _started_at
    try:
        _update_task_status_once(task_id, TASK_BLOCKED, **_blocked_kw)
    except Exception as e:
        log.error(f"terminal writeback: mark blocked failed task={task_id}: {e}")
        return False
    log.error(f"terminal writeback: task={task_id} intended={status} could not be "
              f"written after {record.get('attempts')} replay(s); marked blocked")
    return True


def flush_deferred_terminal_writes() -> dict:
    """Reapply journaled terminal writes once the DB lock is gone (idempotent).

    Runs on the sweeper path. Each record replays through the same atomic terminal
    write, so task status, event status and busy slot release converge together.
    The record's ``started_at`` becomes an optimistic execution guard: if the task
    was requeued and re-claimed, the stale outcome is skipped instead of landing
    on the new execution. Lock errors keep the record for the next round;
    non-lock errors that exhaust the replay budget rewrite the task as `blocked`
    so it cannot stay `running` and cannot be auto-rerun.
    """
    from src.domains.runtime.engine import terminal_writeback as _twb
    _max_attempts = _terminal_writeback_replay_attempts()
    stats = {"replayed": 0, "skipped": 0, "failed": 0, "blocked": 0}
    for record in _twb.pending():
        task_id = str(record.get("task_id") or "")
        status = str(record.get("status") or "")
        kwargs = dict(record.get("kwargs")) if isinstance(record.get("kwargs"), dict) else {}
        _started_at = str(record.get("started_at") or "")
        if not task_id or status not in TASK_TERMINAL_STATUSES:
            _twb.resolve(record)
            continue
        if _started_at:
            _current = _read_task_started_at(task_id)
            if _current is not None and _current != _started_at:
                log.info(f"terminal writeback: task={task_id} execution superseded "
                         f"(started_at changed), drop stale {status}")
                _twb.resolve(record)
                stats["skipped"] += 1
                continue
            kwargs["expect_started_at"] = _started_at
        try:
            _update_task_status_once(task_id, status, **kwargs)
        except Exception as exc:
            attempts_after = int(record.get("attempts") or 0) + 1
            record = _twb.bump(record, str(exc))
            if _is_db_locked(exc) or attempts_after < _max_attempts:
                stats["failed"] += 1
                continue
            if _mark_terminal_writeback_failed(task_id, status, record, exc):
                _twb.resolve(record)
                stats["blocked"] += 1
            else:
                stats["failed"] += 1
            continue
        _twb.resolve(record)
        stats["replayed"] += 1
        log.info(f"terminal writeback: replayed task={task_id} status={status}")
    return stats


def _update_task_status_once(task_id, status, **kw):
    """终态幂等(重放安全): 已终态则不再更新(见 tech-impl 2.2).

    Issue #1938：可选关键字 ``cascade_trigger``（``update_task_status`` / ``sweeper``）
    用于给事件级联收敛补偿归因，不落 agent_tasks 列（不在 SQL 列清单内，安全忽略）。

    Issue #3927（审查 R5，复审修订）：claim 排队 17–50s 的锁口径是本 db_lock——
    complete 路径原本在锁内写全量 result_text/usage_json（可达数十 MB）+ 级联。现拆为：
    - db_lock 短临界区：终态判定 + status/completed_at/exit_code 小写 + 级联收敛；
    - 大字段（result_text/usage_json/errors/stderr）：在终态提交**之前**锁外短写
      （MySQL 免锁、SQLite/单库保留短临界区），失败登记 pending 并在重复调用
      携带 payload 时补写——保证「terminal ⇒ 大字段已写」不再有永久丢失窗口。
    `lock_owner("update_task_status:<id>")` 提供灰度归因（指标 owner 粗化，日志全量）。
    """
    _cascade_trigger = kw.get("cascade_trigger") or _cascade.TRIGGER_UPDATE_TASK_STATUS
    _expect_started_at = kw.get("expect_started_at")
    _expect_started_at_is_null = bool(kw.get("expect_started_at_is_null"))
    from src.kernel.lock_instrument import lock_owner
    _big_cols = {col: kw[col] for col in _TASK_STATUS_BIG_COLS if col in kw}
    with lock_owner(f"update_task_status:{task_id}"), db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT status, runtime_id, started_at FROM agent_tasks WHERE id=?",
                  (task_id,))
        row = c.fetchone()
        if not row:
            return
        if _expect_started_at is not None and str(row[2] or "") != str(_expect_started_at):
            log.info(f"update_task_status: optimistic started_at guard missed for task "
                     f"{task_id} (execution superseded), skip")
            return
        if _expect_started_at_is_null and str(row[2] or "").strip():
            log.info(f"update_task_status: optimistic started_at(is null) guard missed for "
                     f"task {task_id} (execution superseded), skip")
            return
        if row[0] in TASK_TERMINAL_STATUSES:
            if _big_cols and _task_big_is_pending(task_id):
                if _write_task_big_fields(task_id, _big_cols, only_nonterminal=False):
                    _task_big_clear_pending(task_id)
                    log.info(f"update_task_status: backfilled pending big fields "
                             f"for terminal task {task_id}")
            return
    _big_ok = True
    if _big_cols:
        _big_ok = _write_task_big_fields(task_id, _big_cols, only_nonterminal=True)
        if not _big_ok:
            _task_big_mark_pending(task_id)
            log.warning(f"update_task_status: big fields write failed, terminal still "
                        f"committed; pending backfill for task {task_id}")
    _cascade_attempts = _cascade.atomic_retry_attempts()
    _cascaded_seq = 0
    _cascade_retry_exhausted = False
    _cascade_lock_deadline = 0.0
    _cascade_phase_pending_reason = ""
    row = None
    _attempt = 0
    while True:
        _attempt += 1
        _rollback = False
        _retry_delay = 0.0
        _cascaded_seq = 0
        with lock_owner(f"update_task_status:{task_id}"), db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT status, runtime_id, started_at FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                return
            if row[0] in TASK_TERMINAL_STATUSES:
                return
            sets = ["status=?"]
            params = [status]
            _status_norm = str(status or "").strip().lower()
            if _status_norm == "running" and not str(kw.get("started_at") or "").strip():
                if not str(row[2] or "").strip():
                    sets.append("started_at=?")
                    params.append(datetime.now(timezone.utc).isoformat())
            if status in TASK_TERMINAL_STATUSES:
                sets.append("completed_at=?")
                params.append(kw.get("completed_at") or datetime.now(timezone.utc).isoformat())
            for col in _TASK_STATUS_SMALL_COLS:
                if col in kw:
                    sets.append(f"{col}=?")
                    params.append(kw[col])
            _where = "id=?"
            _where_params = [task_id]
            if _expect_started_at is not None:
                _where += " AND started_at=?"
                _where_params.append(_expect_started_at)
            elif _expect_started_at_is_null:
                _where += " AND (started_at IS NULL OR started_at='')"
            try:
                with bounded_lock_wait(c):
                    c.execute(f"UPDATE agent_tasks SET {', '.join(sets)} WHERE {_where}",
                              params + _where_params)
                    _updated = c.rowcount
            except Exception as _lock_e:
                from src.api.exception_handlers import is_db_busy_error
                if is_db_busy_error(_lock_e):
                    try:
                        _rt_db.rollback()
                    except Exception:  # noqa: BLE001 - 回滚失败不掩盖原始锁错误
                        pass
                    log.warning(f"update_task_status: bounded row-lock wait exceeded for "
                                f"task {task_id} (status={status}), fail fast as db-busy: "
                                f"{_lock_e}")
                raise
            if ((_expect_started_at is not None or _expect_started_at_is_null)
                    and (_updated or 0) == 0):
                log.info(f"update_task_status: optimistic started_at guard missed for task "
                         f"{task_id} (execution superseded), skip terminal write")
                return
            if status == "running":
                try:
                    c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                    _evt_seq = c.fetchone()
                    if _evt_seq and _evt_seq[0]:
                        c.execute(
                            "UPDATE events SET status='running', completed_at='' "
                            "WHERE seq=? AND status IN ('pending','running')",
                            (_evt_seq[0],))
                except Exception as _e:
                    log.warning(f"update_task_status: sync event running failed for task {task_id}: {_e}")
            if status in TASK_TERMINAL_STATUSES and row[1] and row[1] > 0:
                release_busy_slot(row[1], cursor=c)
                try:
                    from src.domains.runtime.engine import sandbox_queue as _sq_wake
                    _woken = _sq_wake.wake_earliest_queued(c, int(row[1]))
                    if _woken:
                        log.info(f"update_task_status: terminal release on runtime={row[1]}, "
                                 f"woke earliest queued task {_woken} (Issue #5400)")
                except Exception as _we:
                    log.warning(f"update_task_status: wake earliest queued failed for "
                                f"runtime {row[1]}: {_we}")
            if status in TASK_TERMINAL_STATUSES and row[1] and row[1] > 0:
                try:
                    from src.domains.runtime.engine import session_guard as _sg_out
                    _sg_out.note_claim_outcome(c, int(row[1]), status=status)
                except Exception as _sge:
                    log.debug(f"update_task_status: session claim outcome hook failed "
                              f"for task {task_id}: {_sge}")
            _event_seq = 0
            if status in TASK_TERMINAL_STATUSES:
                try:
                    _evt_row = c.execute(
                        "SELECT event_seq, repo_key, issue_id, agent_type "
                        "FROM agent_tasks WHERE id=?",
                        (task_id,)).fetchone()
                    _occ_event = None
                    if _evt_row and _evt_row[0]:
                        _occ_event = event_seq_owned_by_other_task(
                            c, _evt_row[0], repo_key=_evt_row[1], issue_id=_evt_row[2],
                            agent_type=_evt_row[3], exclude_task_id=task_id)
                        if _occ_event:
                            log.warning(
                                "update_task_status: event_seq unmapped, skip terminal "
                                f"cascade task_id={task_id} status={status} "
                                f"event_seq={_evt_row[0]} "
                                f"occupied_task_id={_occ_event.get('task_id') or '-'} "
                                "(seq owned by another task; not reusing it, Issue #6573)")
                    if _evt_row and _evt_row[0] and not _occ_event:
                        _event_seq = _evt_row[0]
                        from src.domains.runtime.engine.finish_reason import (
                            terminal_fields,
                        )
                        _phase = str(kw.get("failure_phase") or "").strip()
                        _phase_info = {"phase": _phase} if _phase else None
                        _terms = terminal_fields(
                            status=status, exit_code=kw.get("exit_code"),
                            errors=kw.get("errors"), result=kw.get("result_text"),
                            failure_info=_phase_info,
                            task_status=status, stalled=kw.get("stalled"))
                        if _cascade_event_terminal(c, _event_seq, status,
                                                   exit_code=kw.get("exit_code"),
                                                   triggered_by=_cascade_trigger,
                                                   task_status=status,
                                                   task_result_text=kw.get("result_text"),
                                                   task_id=task_id,
                                                   failure_phase=_phase,
                                                   finish_reason=_terms["finish_reason"],
                                                   stalled=_terms["stalled"],
                                                   ignore_backoff=True):
                            _cascaded_seq = _event_seq
                            log.info(f"update_task_status: cascaded event {_event_seq} -> "
                                     f"{status} for task {task_id} "
                                     f"(Issue #587 convergence, trigger={_cascade_trigger})")
                except Exception as _ce:
                    log.warning(f"update_task_status: terminal cascade failed for task {task_id}: {_ce}")
            # Issue #5166 原子性校验：终态任务必须同时拿到终态事件（或本无事件）。
            # 事件仍活跃 = 本次级联未成功，除最后一次外整事务回滚后重试。
            if (_event_seq and _event_needs_convergence(c, _event_seq)
                    and not _cascade.is_detailed_terminal_in_progress(task_id)):
                _retry, _retry_delay, _cascade_lock_deadline = _cascade_retry_decision(
                    _event_seq, _attempt, _cascade_lock_deadline, _cascade_attempts)
                if _retry:
                    _rollback = True
                else:
                    _phase_reason = (
                        f"task={task_id} terminal={status} but event terminal "
                        f"cascade failed after {_attempt} attempts")
                    if not _persist_cascade_failure_phase(c, _event_seq,
                                                          reason=_phase_reason):
                        # 锁内只许一次尝试；失败交给提交后的锁外独立事务补写。
                        _cascade_phase_pending_reason = _phase_reason
                    _cascade_retry_exhausted = True
            if _rollback:
                _rt_db.rollback()
            else:
                _rt_db.commit()
                break
        # 锁外短退避：回滚已生效，不与 db_lock / event_lock 交叉持锁。
        if _attempt < _cascade_attempts:
            _delay = _cascade.atomic_retry_delay(_attempt)
            log.warning(
                f"update_task_status: task {task_id} terminal convergence not atomic "
                f"(attempt {_attempt}/{_cascade_attempts}), rolled back, retry in "
                f"{_delay:.2f}s")
            time.sleep(_delay)
    if _cascade_failure_seq and _cascade_failure_phase_reason:
        if not _persist_cascade_failure_phase_with_retry(
                _cascade_failure_seq, reason=_cascade_failure_phase_reason):
            log.warning(f"update_task_status: failure_phase attribution not persisted "
                        f"for event {_cascade_failure_seq} (task {task_id})")
    if _cascade_retry_exhausted:
        log.error(f"update_task_status: terminal convergence retries exhausted for task "
                  f"{task_id} (event still active); committed task {status} with "
                  f"failure_phase={_cascade.FAILURE_PHASE_CASCADE_CONVERGE}")
    if _big_cols and _big_ok:
        _task_big_clear_pending(task_id)
    if _cascaded_seq:
        try:
            from src.domains.runtime.event_store import _drain_a2a_queue_after_terminal
            _drain_a2a_queue_after_terminal(_cascaded_seq)
        except Exception as _qe:
            log.warning(f"update_task_status: a2a queue drain after cascade failed: {_qe}")
    _cascade_resume = False
    if status == "cancelled":
        try:
            from src.domains.runtime.engine import cascade_resume as _cr
            _cancel_origin = str(kw.get("cancel_origin") or "").strip().lower()
            _explicit_resume = bool(kw.get("resume_from_cascade"))
            _system_trigger = _cascade_trigger in (
                _cascade.TRIGGER_SWEEPER, _cascade.TRIGGER_CONVERGE_EVENT)
            _eligible = _explicit_resume or (
                _system_trigger
                and _cancel_origin != "user"
                and _cr.task_report_missing_cascade(task_id))
            if _eligible:
                _cascade_resume = _cr.mark_resume_from_cascade(
                    task_id, reason=str(kw.get("result_text") or "")[:200],
                    trigger=str(_cascade_trigger or ""))
        except Exception as _cre:  # noqa: BLE001 - 标记失败不得阻断终态收口
            log.warning(f"update_task_status: mark resume-from-cascade failed "
                        f"for {task_id}: {_cre}")
    if (status in TASK_TERMINAL_STATUSES and status != TASK_TIMEOUT_FAILED
            and not _cascade_resume):
        try:
            from src.kernel.auth_sdk.auth_token import revoke_session_token
            revoke_session_token(task_id)
        except Exception as e:
            log.warning(f"update_task_status: revoke session token failed for {task_id}: {e}")
    if status in TASK_TERMINAL_STATUSES:
        try:
            from src.domains.runtime.engine.health_scorer import record_task_completion
            record_task_completion(row[1], status)
        except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
            pass


_SKIP_TAKEOVER_ABORT_ON_CANCEL = ContextVar("skip_takeover_abort_on_cancel", default=False)

QUEUE_REQUEUE_CODE = "RECENT_QUEUE_REQUEUE"
FORCE_REQUEUE_CODE = "RECENT_FORCE_REQUEUE"
_REQUEUE_GUARD_CODES = (FORCE_REQUEUE_CODE, QUEUE_REQUEUE_CODE)


def cancel_task(task_id):
    update_task_status(task_id, "cancelled")
    if _SKIP_TAKEOVER_ABORT_ON_CANCEL.get():
        return
    try:
        from src.domains.runtime.engine.takeover import abort_active_takeover_for_task
        abort_active_takeover_for_task(task_id, reason="task_cancelled")
    except Exception as e:  # noqa: BLE001 - 回收失败不阻断任务取消主路径
        log.warning(f"cancel_task: abort active takeover failed task={task_id}: {e}")


SESSION_CONFLICT_MAX_RETRY = 3


def _conflict_engine_candidates(c, rejecting_rid, pool_ids_raw, pool_uids_raw, tags):
    ids = []
    if pool_ids_raw:
        try:
            for x in json.loads(pool_ids_raw):
                rid = int(x)
                if rid > 0 and rid != rejecting_rid:
                    ids.append(rid)
        except Exception:
            pass
    if not ids and pool_uids_raw:
        try:
            uids = [str(u) for u in json.loads(pool_uids_raw) if str(u)]
            if uids:
                ph = ",".join("?" * len(uids))
                rows = c.execute(
                    f"SELECT id FROM agent_runtimes WHERE COALESCE(engine_uid,'') IN ({ph}) "
                    "AND id<>?", (*uids, rejecting_rid)).fetchall()
                ids = [int(r[0]) for r in rows if r[0] and int(r[0]) != rejecting_rid]
        except Exception:
            pass
    if not ids:
        tagset = sorted({t for t in tags if t})
        if tagset:
            try:
                ph = ",".join("?" * len(tagset))
                rows = c.execute(
                    "SELECT DISTINCT runtime_id FROM engine_capabilities "
                    "WHERE enabled=1 AND runtime_id<>? AND tag IN (" + ph + ")",
                    (rejecting_rid, *tagset)).fetchall()
                ids = [int(r[0]) for r in rows if r[0] and int(r[0]) != rejecting_rid]
            except Exception:
                pass
    return sorted(set(ids))


def _requeue_session_conflict(task_id, row, expect_started_at):
    """会话串行槽冲突回炉：计数判死、保留排队基线、排除拒绝引擎后回队。"""
    from src.domains.runtime.engine.transient_retry import parse_task_errors, TASK_ERROR_SLOTS
    _now = datetime.now(timezone.utc).isoformat()
    _rejecting_rid = int((row or (0,))[0] or 0)
    with db_lock:
        c = _rt_db.cursor()
        cols = _table_columns("agent_tasks")
        _has_cnt = (not cols) or ("session_conflict_retry_count" in cols)
        _erow = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        entries = parse_task_errors(_erow[0] if _erow else None)
        used = 0
        if _has_cnt:
            try:
                _rc = c.execute(
                    "SELECT COALESCE(session_conflict_retry_count,0) FROM agent_tasks "
                    "WHERE id=?", (task_id,)).fetchone()
                used = int(_rc[0] or 0) if _rc else 0
            except Exception:
                _has_cnt = False
        if not _has_cnt:
            for e in entries:
                if isinstance(e, dict) and e.get("error_code") == "SESSION_SLOT_CONFLICT":
                    try:
                        used = max(used, int(e.get("count") or 0))
                    except Exception:
                        pass
        new_used = used + 1
        entries.append({"error_code": "SESSION_SLOT_CONFLICT",
                        "engine_id": _rejecting_rid, "count": new_used, "at": _now})
        _entries_json = json.dumps(entries[-TASK_ERROR_SLOTS:], ensure_ascii=False)
        _where = "id=? AND status IN ('dispatched','running')"
        _where_params: list = [task_id]
        if expect_started_at:
            _where += " AND started_at=?"
            _where_params.append(expect_started_at)

        def _side_effects(event_status: str) -> None:
            if _rejecting_rid:
                try:
                    release_busy_slot(_rejecting_rid, cursor=c)
                except Exception as _re:
                    log.warning(f"requeue_session_conflict: release slot {_rejecting_rid} "
                                f"failed: {_re}")
            try:
                _evt = c.execute("SELECT event_seq FROM agent_tasks WHERE id=?",
                                 (task_id,)).fetchone()
                if _evt and _evt[0]:
                    c.execute("UPDATE events SET status=? WHERE seq=? "
                              "AND status IN ('running','pending')", (event_status, _evt[0]))
            except Exception as _ee:
                log.warning(f"requeue_session_conflict: sync event {event_status} failed: {_ee}")

        if new_used >= SESSION_CONFLICT_MAX_RETRY:
            _rt_text = ("会话槽异常：worker 会话串行槽残留占位，任务被同一会话反复退回，"
                        f"连续 {new_used} 次回炉未解除，判定失败。")
            if _has_cnt:
                _set = ("status='failed', session_conflict_retry_count=?, result_text=?, "
                        "errors=?, completed_at=?")
                _set_params: list = [new_used, _rt_text, _entries_json, _now]
            else:
                _set = "status='failed', result_text=?, errors=?, completed_at=?"
                _set_params = [_rt_text, _entries_json, _now]
            cur = c.execute(f"UPDATE agent_tasks SET {_set} WHERE {_where}",
                            (*_set_params, *_where_params))
            ret = (getattr(cur, "rowcount", 0) or 0) > 0
            if ret:
                _side_effects("failed")
            _rt_db.commit()
            log.warning(f"SESSION_SLOT_CONFLICT_EXHAUSTED: task {task_id} rejected by "
                        f"engine {_rejecting_rid}, {new_used}/{SESSION_CONFLICT_MAX_RETRY}, "
                        f"failed as session-slot abnormal")
            return ret

        _set_parts = ["status='queued'", "started_at=NULL"]
        _set_params = []
        if _has_cnt:
            _set_parts.append("session_conflict_retry_count=?")
            _set_params.append(new_used)
        _set_parts.append("errors=?")
        _set_params.append(_entries_json)
        try:
            _par = c.execute(
                "SELECT pool_agent_type, pool_tag, pool_engine_ids, pool_engine_uids, agent_type "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        except Exception:
            _par = None
        _pool_agent_type = (_par[0] if _par else "") or ""
        _pool_tag = (_par[1] if _par else "") or ""
        _pool_ids_raw = (_par[2] if _par else "") or ""
        _pool_uids_raw = (_par[3] if _par else "") or ""
        _agent_type = (_par[4] if _par else "") or ""
        if _pool_agent_type and ((not cols) or ("pool_engine_ids" in cols)):
            _candidates = _conflict_engine_candidates(
                c, _rejecting_rid, _pool_ids_raw, _pool_uids_raw,
                (_pool_tag, _pool_agent_type, _agent_type, "all"))
            _set_parts.append("runtime_id=0")
            _set_parts.append("pool_engine_ids=?")
            _set_params.append(json.dumps(_candidates) if _candidates else "")
            if (not cols) or ("pool_engine_uids" in cols):
                _set_parts.append("pool_engine_uids=''")
            if (not cols) or ("pool_engine_source" in cols):
                _set_parts.append("pool_engine_source='degraded'")
        cur = c.execute("UPDATE agent_tasks SET " + ", ".join(_set_parts)
                        + f" WHERE {_where}", (*_set_params, *_where_params))
        ret = (getattr(cur, "rowcount", 0) or 0) > 0
        if ret:
            _side_effects("pending")
        _rt_db.commit()
        log.warning(f"claim conflict requeue: task {task_id} rejected by engine "
                    f"{_rejecting_rid}, session_conflict_retry_count={new_used}/"
                    f"{SESSION_CONFLICT_MAX_RETRY} (baseline not refreshed)")
        return ret


def requeue_task(task_id, force: bool = False, expect_started_at: str | None = None,
                 resume_prompt: str | None = None,
                 resume_session_id: str | None = None,
                 queue_wait: str = "",
                 bump_attempts: bool = False,
                 clear_execution: bool = False,
                 errors_extra: "list | None" = None,
                 event_result: str | None = None,
                 session_conflict: bool = False):
    """将 dispatched/running 任务重置回 queued（客户端并发冲突跳过时回滚，避免任务悬空卡死）。

    见 seq#622 教训：客户端 _run_loop 因并发槽冲突 skip 任务后，服务端任务仍停留 dispatched，
    既不被执行也不重新排队 → 永久卡死。客户端冲突时应调本函数回滚。

    `force=True`（Issue #4449 容量预检排队）：跳过 #1071 活跃度守卫。守卫的前提是
    「任务仍在产出、回炉会打断活着的执行」；预检超限时 worker 尚未建箱、刚写的只有
    自己的 claim/预检日志，守卫会误拒回队（recycled=False）导致任务悬在 running。
    force 同时把 created_at 推到队尾，避免同一任务被立即重认领形成热循环。

    `queue_wait`（Issue #5400）：容量预检排队路径的原因码（如 ``sandbox_capacity_queue``）。
    该路径是「任务没跑过、只是没抢到 provider 槽位」，与真实 force-requeue（人工/重派）
    语义不同，故：
    - **不改写 created_at**——改写到队尾会让后建任务插队（#5400 现场失败形态），
      FIFO/唤醒序一律按任务原始 ``created_at``；
    - 不写 ``RECENT_FORCE_REQUEUE``（该标记只用于真实 force-requeue），改写
      ``RECENT_QUEUE_REQUEUE``（auto-fix 守卫同样识别，窗口语义不变）；
    - 记连续 throttle 次数，≥3 次进入停放退避（``sandbox_queue``），停止密集 claim。

    `expect_started_at`（Issue #4449 审查 Required-1）：代次乐观条件（= worker
    run_token = 认领时刻 `started_at`）。`client.requeue` 带 retries=4，响应丢失后的
    重试可能在任务已被重新 claim 后再次回队 → 把正在跑的新一轮打回 queued。
    传了该值即要求 `started_at` 未变，变了返回 False（不回队）。

    `resume_prompt` / `resume_session_id`（Issue #5425 缺交接续跑）：续跑载荷必须与
    回队 **同一条 UPDATE** 落库。分成「先回队、再写 prompt」两次提交时，另一进程
    worker 可在两次提交之间 claim 任务并读到旧 prompt（旧会话结束语），续跑退化成
    原任务重跑；同事务写死后，claim 只能看到已换好的 guidance。同时复位
    stream_ended/self_reported，让续跑轮按「新执行」重新自报与定案。

    `bump_attempts` / `clear_execution`（Issue #6696 信号终止重派）：重派视作新一次
    执行，`attempts+1` 并清空上一轮 exit_code/result_text/stream_ended/self_reported，
    否则重派轮沿用旧结果且 attempts 不推进、重试上限失效。`errors_extra` 与回队同事务
    追加结构化条目（归因/判定），`event_result` 同步写入事件 result 说明重派原因。

    `session_conflict`：会话串行槽冲突回炉，与普通回炉分流到
    `_requeue_session_conflict`——独立计数判死、不刷新排队基线、池路由排除刚拒绝的引擎。
    """
    _queue_wait = str(queue_wait or "").strip()
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT runtime_id, status, started_at FROM agent_tasks WHERE id=?",
                  (task_id,))
        row = c.fetchone()
    # Issue #1071（P3）：活着的任务不回炉。回炉会改写 started_at，而 started_at 就是
    # worker 的 run_token → 老 worker 紧接着的 complete/fail 立刻被 409 stale 拒收。
    # 只拦 running（dispatched 从未开始执行，谈不上「活着」）；窗口化见
    # TASK_ACTIVITY_GUARD_SECONDS，超窗口仍无产出照旧回炉，不留悬空卡死。
    if row and (row[1] or "") == "running" and not force and not session_conflict \
            and task_recently_active(task_id):
        log.info(f"requeue_task skipped: task {task_id} has recent task_messages activity "
                 f"(guard={TASK_ACTIVITY_GUARD_SECONDS}s)")
        return False
    if not row:
        return False
    if expect_started_at and str(row[2] or "") != str(expect_started_at):
        log.info(f"requeue_task skipped: task {task_id} execution changed "
                 f"(started_at {expect_started_at} -> {row[2]})")
        return False
    from src.domains.runtime.engine.takeover import (
        EXPECT_NO_GENERATION, terminate_for_requeue_safe)
    _exp_gen = EXPECT_NO_GENERATION if row[2] in (None, "") else row[2]
    terminate_for_requeue_safe(task_id, reason="service_requeue", actor="service/requeue",
                               revoke_worker=False, expected_started_at=_exp_gen)
    if session_conflict:
        return _requeue_session_conflict(task_id, row, expect_started_at)
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
        _rt_row = c.fetchone()
        _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
        _where = "id=? AND status IN ('dispatched','running')"
        _params: list = [task_id]
        if expect_started_at:
            _where += " AND started_at=?"
            _params.append(expect_started_at)
        _resume_sql, _resume_param = "", ()
        if resume_prompt is not None or resume_session_id is not None:
            _resume_sql = ", stream_ended=0, self_reported=0"
            _resume_param_list = []
            if resume_prompt is not None:
                _resume_sql += ", prompt=?"
                _resume_param_list.append(resume_prompt)
            if resume_session_id is not None:
                _resume_sql += ", runtime_session_id=?"
                _resume_param_list.append(resume_session_id)
            _resume_param = tuple(_resume_param_list)
        _reset_sql = ""
        if bump_attempts:
            _reset_sql += ", attempts=attempts+1"
        if clear_execution:
            _reset_sql += (", exit_code=NULL, result_text='', stream_ended=0, "
                           "self_reported=0")
        if force:
            if _queue_wait:
                c.execute("UPDATE agent_tasks SET status='queued', started_at=NULL"
                          + _reset_sql + _qbs_sql + _resume_sql + f" WHERE {_where}",
                          (*_qbs_param, *_resume_param, *_params))
            else:
                c.execute(f"UPDATE agent_tasks SET status='queued', started_at=NULL, created_at=?"
                          + _reset_sql + _qbs_sql + _resume_sql + f" WHERE {_where}",
                          (datetime.now(timezone.utc).isoformat(), *_qbs_param,
                           *_resume_param, *_params))
        else:
            c.execute(f"UPDATE agent_tasks SET status='queued', started_at=NULL"
                      + _reset_sql + _qbs_sql + _resume_sql + f" WHERE {_where}",
                      (*_qbs_param, *_resume_param, *_params))
        ret = c.rowcount > 0
        if ret and _rt_row and _rt_row[0]:
            release_busy_slot(_rt_row[0], cursor=c)
        if ret:
            try:
                c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                _evt_seq = c.fetchone()
                if _evt_seq and _evt_seq[0]:
                    if event_result:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            (event_result, _evt_seq[0]))
                    else:
                        c.execute(
                            "UPDATE events SET status='pending' WHERE seq=? AND status IN ('running','pending')",
                            (_evt_seq[0],))
            except Exception as _e:
                log.warning(f"requeue_task: sync event pending failed for task {task_id}: {_e}")
        if ret and _queue_wait:
            try:
                _mark_requeue_guard(c, task_id, code=QUEUE_REQUEUE_CODE, reason=_queue_wait)
            except Exception as _ge:
                log.warning(f"requeue_task: mark queue guard failed for {task_id}: {_ge}")
            try:
                from src.domains.runtime.engine import sandbox_queue as _sq
                _thr = _sq.record_capacity_throttle(task_id, cursor=c)
                if _thr.get("parked"):
                    log.info(f"requeue_task: task {task_id} parked after "
                             f"{_thr.get('streak')} consecutive capacity throttles "
                             f"(until {_thr.get('parked_until')})")
            except Exception as _se:
                log.warning(f"requeue_task: queue throttle bookkeeping failed for {task_id}: {_se}")
        elif ret and force:
            try:
                _mark_requeue_guard(c, task_id)
            except Exception as _ge:
                log.warning(f"requeue_task: mark requeue guard failed for {task_id}: {_ge}")
        if ret and errors_extra:
            try:
                from src.domains.runtime.engine.transient_retry import (
                    parse_task_errors, _prune_task_errors)
                _row = c.execute("SELECT errors FROM agent_tasks WHERE id=?",
                                 (task_id,)).fetchone()
                _entries = parse_task_errors(_row[0] if _row else None)
                for _e in errors_extra:
                    if _e not in _entries:
                        _entries.append(_e)
                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                          (json.dumps(_prune_task_errors(_entries), ensure_ascii=False),
                           task_id))
            except Exception as _ee:
                log.warning(f"requeue_task: merge errors_extra failed for {task_id}: {_ee}")
        _rt_db.commit()
        return ret


def _mark_requeue_guard(cursor, task_id: str, code: str = "RECENT_FORCE_REQUEUE",
                        reason: str = "") -> None:
    """errors JSON 里落回队守卫标记（带 until 时间戳，60s TTL）。

    `code`：真实 force-requeue = ``RECENT_FORCE_REQUEUE``（Issue #4449）；容量预检
    排队 = ``RECENT_QUEUE_REQUEUE``（Issue #5400，语义区分，auto-fix 守卫两者都识别）。
    60s 保护窗口 <undecided: 需回队后滞后消息批间隔分布测量定 TTL>。
    """
    from src.domains.runtime.engine.transient_retry import (
        parse_task_errors, _prune_task_errors)
    c = cursor
    row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    entries = parse_task_errors(row[0] if row else None)
    kept = [e for e in entries
            if not (isinstance(e, dict) and e.get("error_code") == code)]
    entry = {
        "error_code": code,
        "until": (datetime.now(timezone.utc) + timedelta(seconds=max(1, int(os.environ.get("GRAPE_FORCE_REQUEUE_GUARD_S", "60"))))).isoformat(),
        "marked_at": datetime.now(timezone.utc).isoformat(),
    }
    if reason:
        entry["reason"] = reason
    kept.append(entry)
    c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
              (json.dumps(_prune_task_errors(kept), ensure_ascii=False), task_id))


def recently_force_requeued(task_id: str) -> bool:
    """任务是否处于回队后的保护窗口内（auto-fix 据此跳过翻转）。

    Issue #5400：同时识别 ``RECENT_FORCE_REQUEUE``（真实 force-requeue）与
    ``RECENT_QUEUE_REQUEUE``（容量预检排队）——守卫窗口不再依赖单一标记。
    """
    from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
    try:
        with db_lock:
            c = _rt_db.cursor()
            row = c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        for e in parse_task_errors(row[0] if row else None):
            if (isinstance(e, dict) and e.get("error_code") in _REQUEUE_GUARD_CODES):
                try:
                    until = datetime.fromisoformat(str(e.get("until") or ""))
                except (TypeError, ValueError):
                    continue
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                return datetime.now(timezone.utc) < until
        return False
    except Exception as e:
        log.warning(f"recently_force_requeued check failed for {task_id}: {e}")
        return False


def peek_next_seq(task_id) -> int:
    """预读 task 下一个可用 seq（MAX+1）。Issue #975：路由层预留下列 seq 范围作回执。"""
    # 同 get_task：多库拓扑下锁外只读，已持锁的调用方沿用原路径。
    with _rt_read_ctx() as c:
        c.execute("SELECT COALESCE(MAX(seq),0) FROM task_messages WHERE task_id=?", (task_id,))
        return (c.fetchone()[0] or 0) + 1


def report_messages(task_id, messages, seq_start: int | None = None, task: dict | None = None) -> dict | None:
    """批量执行消息 → append_event_archive_log（M1 落档，脱敏）+ task_messages 结构化落库 + 实时 fanout

    seq_start（Issue #975）：路由层同步预定的批次 seq 起点（peek_next_seq 预留）。
    不传则沿用 MAX+1。批次回执（日志 + 返回值）带 seq 范围，供 worker/master 对账。

    返回（QA 复审修复，Spec #1）：**实际落库**的回执 dict
    {"count": 落库条数, "seq_start": 首条 seq, "seq_end": 末条 seq}；
    无可落库消息返回 None。落库异常时返回 {}（调用方不得当作成功范围）。
    非 dict 消息不计入 seq 消耗与回执（与 insert 跳过行为一致，杜绝假回执）。
    """
    task = task or get_task(task_id)
    if not task:
        return
    from src.domains.runtime.engine.log_redaction import (
        log_redact_engine as _log_redact_engine,
        redact_message as _redact_message,
    )
    _redactor = _log_redact_engine([_get_task_token(task)])
    _messages = [_redact_message(m, _redactor) for m in (messages or [])]
    _esq_parts = [f"seq={task.get('event_seq') or '?'}"]
    _issue_id = (task.get("issue_id") or "").strip().lstrip("#")
    if _issue_id and _issue_id != "0":
        _esq_parts.append(f"issue:#{_issue_id}")
    _agent_type = task.get("agent_type") or ""
    if _agent_type:
        _esq_parts.append(f"agent:{_agent_type}")
    _repo_key = task.get("repo_key") or ""
    if _repo_key:
        _esq_parts.append(f"repo:{_repo_key}")
    _esq = "|".join(_esq_parts)
    for m in _messages:
        if not isinstance(m, dict):
            continue
        _t = m.get("type")
        if _t in ("step_start", "step_finish", "text", "reasoning", "tool_use", "error", "task:retry"):
            _d = m.get("data")
            log.info(f"[task {task_id}] [{_esq}] {_t}: {str(_d)[:120]}")
    if task.get("event_seq"):
        try:
            from src.api.event_archive import append_event_archive_log
            tokens = [_get_task_token(task)]
            hint = task.get("issue_id") or ""
            for m in _messages:
                if isinstance(m, dict):
                    append_event_archive_log(task["repo_key"], task["event_seq"],
                                             m.get("type", "log"), m, tokens=tokens,
                                             issue_num_hint=hint)
        except Exception as e:
            log.warning(f"report_messages archive failed: {e}")
    if task.get("event_seq"):
        try:
            _logs = [{"type": m.get("type", "log"),
                      "data": m.get("data"),
                      "ts": datetime.now(timezone.utc).isoformat()}
                     for m in _messages if isinstance(m, dict)]
            if _logs:
                from src.domains.runtime.event_store import append_event_agent_logs
                append_event_agent_logs(task["event_seq"], _logs)
        except Exception as e:
            log.warning(f"report_messages event_agent_logs append failed: {e}")
    _persistable = [m for m in _messages if isinstance(m, dict)]
    for _m in _persistable:
        _payload = _waf_blocked_placeholder(_m)
        if not _payload:
            continue
        try:
            from src.kernel.waf_blocked_metrics import record_waf_blocked
            record_waf_blocked(_payload.get("status", 418), "messages",
                               count=int(_payload.get("count") or 1), task_id=task_id)
        except Exception as e:
            log.warning(f"report_messages waf_blocked metric failed: {e}")
    _seq_messages: list[dict] = []
    _receipt: dict | None = None
    if _persistable:
        try:
            with _messages_write_db() as _mdb:
                c = _mdb.cursor()
                _seq_first = None
                _reserved = int(seq_start) if seq_start is not None else None
                for _off, m in enumerate(_persistable):
                    _t = m.get("type", "log")
                    _d = m.get("data")
                    tool, content, input_json, output, tool_call_id = _normalize_message(_t, _d)
                    _now = datetime.now(timezone.utc).isoformat()
                    _ok = False
                    _last_err = None
                    for _attempt in range(3):
                        try:
                            if _reserved is not None:
                                seq = _reserved + _off
                                c.execute(
                                    "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, tool_call_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                    (task_id, seq, _t, tool, content, input_json, output, tool_call_id, _now))
                            else:
                                c.execute(
                                    "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, tool_call_id, created_at) "
                                    "SELECT ?, COALESCE(MAX(seq),0)+1, ?, ?, ?, ?, ?, ?, ? "
                                    "FROM task_messages WHERE task_id=?",
                                    (task_id, _t, tool, content, input_json, output, tool_call_id, _now, task_id))
                                _rid = getattr(c, "lastrowid", None)
                                if _rid:
                                    _sr = c.execute(
                                        "SELECT seq FROM task_messages WHERE id=?", (_rid,)).fetchone()
                                    seq = int(_sr[0]) if _sr else 0
                                else:
                                    _sr = c.execute(
                                        "SELECT COALESCE(MAX(seq),0) FROM task_messages WHERE task_id=?",
                                        (task_id,)).fetchone()
                                    seq = int((_sr[0] if _sr else 0) or 0)
                            _ok = True
                            break
                        except Exception as _ie:
                            _last_err = _ie
                            _reserved = None
                            if _attempt < 2:
                                time.sleep(0.01 * (2 ** _attempt))
                    if not _ok:
                        raise _last_err or RuntimeError("task_messages insert retries exhausted")
                    if _seq_first is None:
                        _seq_first = seq
                    _seq_messages.append({**m, "seq": seq})
                    seq += 1
                _mdb.commit()
                _receipt = {"count": len(_seq_messages), "seq_start": _seq_first,
                            "seq_end": _seq_messages[-1].get("seq")}
                if _seq_messages:
                    log.info(f"report_messages: task={task_id} persisted count={len(_seq_messages)} "
                             f"seq_range={_seq_first}..{_seq_messages[-1].get('seq')}")
        except Exception as e:
            try:
                _mdb_ref = locals().get("_mdb", _rt_db)
                _mdb_ref.rollback()
            except Exception as _swallow_e:
                log.warning(f"report_messages: swallowed exception: {_swallow_e}")
                _record_swallowed("service.report_messages")
            log.warning(f"report_messages task_messages insert failed: {e}")
            _receipt = {}
    try:
        from src.domains.runtime.engine.task_log_stream import fanout
        fanout(task_id, _seq_messages if _seq_messages else _messages)
    except Exception as e:
        log.warning(f"report_messages fanout failed: {e}")
    return _receipt


def _waf_blocked_placeholder(message: dict) -> dict | None:
    """返回 418 环境阻断占位的 payload，非占位返回 None。

    只认 ``type=log`` + ``error_kind=environment_blocked``（worker
    ``build_waf_blocked_placeholder`` 的产物）；先用字符串快速排除普通日志行，
    再解析 JSON，对落库热路径无实质开销。payload 携带真实 status/count，
    指标据此记录，避免主控硬编码状态码或把占位条数当成被拦条数。
    """
    if not isinstance(message, dict) or message.get("type") != "log":
        return None
    data = message.get("data")
    if not isinstance(data, str) or "environment_blocked" not in data:
        return None
    try:
        payload = json.loads(data)
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("error_kind") != "environment_blocked":
        return None
    return payload


def _normalize_message(_t: str, _d) -> tuple[str, str, str, str, str]:
    """worker 消息 → (tool, content, input_json, output, tool_call_id) 规范化。

    - tool_use: data 为 dict {tool, input, tool_call_id}（input 可能已是 JSON 字符串或 dict）
    - tool_finish: data 为 dict {text, tool, tool_call_id}
    - text/reasoning/step_*: data 为 str 或 {text/content}
    - output 列保留给未来 tool_result（worker 端暂未上报 tool_result 结构化输出）
    - tool_call_id（Issue #3819）：ACP toolCallId，实时 SSE 与持久化回源统一透传。
    """
    if isinstance(_d, dict):
        tool = str(_d.get("tool") or "")
        tool_call_id = str(_d.get("tool_call_id") or "")
        if _t == "tool_use":
            inp = _d.get("input") or {}
            if isinstance(inp, str):
                try:
                    json.loads(inp)
                    input_json = inp
                except Exception:
                    input_json = json.dumps({"raw": inp}, ensure_ascii=False)
            else:
                input_json = json.dumps(inp, ensure_ascii=False)
            return tool, "", input_json, "", tool_call_id
        content = str(_d.get("text") or _d.get("content") or "")
        return tool, content, "", "", tool_call_id
    return "", str(_d or ""), "", "", ""


def list_task_messages(task_id, since: int = 0, limit: int = 5000) -> list[dict]:
    """按 seq 增量拉取 task_messages（SSE 断线/新开页补数据用）。

    返回 [{seq, type, tool, content, input, output, tool_call_id, created_at}]，
    input 为解析后的 dict。tool_call_id 供前端把 tool_use 与 tool_finish 按 id join
    （Issue #3819：实时 fanout 与持久化回源同字段）。
    """
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, type, tool, content, input_json, output, tool_call_id, created_at FROM task_messages "
                "WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
                (task_id, since, limit))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"list_task_messages failed: {e}")
        return []
    out = []
    for r in rows:
        inp = {}
        try:
            inp = _json.loads(r[4] or "{}")
        except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
            pass
        out.append({"seq": r[0], "type": r[1], "tool": r[2] or "",
                    "content": r[3] or "", "input": inp, "output": r[5] or "",
                    "tool_call_id": (r[6] if len(r) > 6 else "") or "",
                    "created_at": normalize_event_time(r[7] if len(r) > 7 else "")})
    return out


def list_task_messages_recent(task_id, limit: int = 200) -> list[dict]:
    """拉取任务**最新**的 limit 条 task_messages，按时间正序返回。

    与 list_task_messages 的区别：后者从 seq=0 往后取，适合前端从头回放；
    本函数先按 seq DESC 取尾部再反转，用于「接管」这类只关心当前进展的场景 ——
    否则长任务的接管上下文会停在几小时前的任务开头。

    返回 [{seq, type, tool, content, input, output, tool_call_id, created_at}]，
    input 为解析后的 dict（tool_call_id 口径同 list_task_messages，Issue #3819）。
    """
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, type, tool, content, input_json, output, tool_call_id, created_at FROM task_messages "
                "WHERE task_id=? ORDER BY seq DESC LIMIT ?",
                (task_id, limit))
            rows = list(reversed(c.fetchall()))
    except Exception as e:
        log.warning(f"list_task_messages_recent failed: {e}")
        return []
    out = []
    for r in rows:
        inp = {}
        try:
            inp = _json.loads(r[4] or "{}")
        except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
            pass
        out.append({"seq": r[0], "type": r[1], "tool": r[2] or "",
                    "content": r[3] or "", "input": inp, "output": r[5] or "",
                    "tool_call_id": (r[6] if len(r) > 6 else "") or "",
                    "created_at": normalize_event_time(r[7] if len(r) > 7 else "")})
    return out


_WRITE_TOOL_EXACT = frozenset({"write", "write_file", "patch"})

_WROTE_FILES_CACHE: dict = {}
_WROTE_FILES_CACHE_MAX = 512


def _is_write_tool(tool: str) -> bool:
    t = (tool or "").strip().lower()
    return t in _WRITE_TOOL_EXACT or "write" in t or "patch" in t


def list_wrote_files(task_id) -> list[dict]:
    """派生查询：该任务写过的文件清单（Issue #977，/info 的 wrote_files 数据源）。

    - 数据源：task_messages 中 tool_use 消息的 input_json（write/patch 的 path +
      content/new_string 的 utf-8 字节数），不扫描工作区、不依赖 agent 自述。
    - 过滤：SQL 侧先按工具名收窄（write/patch 变体，与 _is_write_tool 同口径）
      + Python 侧精筛（input 含 path 与 content/new_string）。
    - 同 path 多次写入各记一条（保留全部 seq）；first_seen_at 取该条消息 created_at。
    - 性能（2026-11-04 压测）：原实现扫该任务全部 tool_use 行（10k 消息 36ms、
      大写入 221ms、40k 消息 146ms），且 /info 会被前端反复拉。改为
      「SQL 工具名预过滤」+「按 (task_id, max_seq) 记忆化」：任务消息无新增时命中缓存
      返回 ~µs；有新增消息（seq 前进）自动失效重算，不做纯 TTL 假缓存。
    """
    import json as _json
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT COALESCE(MAX(seq), 0) FROM task_messages WHERE task_id=?",
                      (task_id,))
            _max_seq = int(c.fetchone()[0] or 0)
            _hit = _WROTE_FILES_CACHE.get(str(task_id))
            if _hit and _hit[0] == _max_seq:
                return [dict(x) for x in _hit[1]]
            c.execute(
                "SELECT seq, tool, input_json, created_at FROM task_messages "
                "WHERE task_id=? AND type='tool_use' "
                "AND (LOWER(tool) LIKE '%write%' OR LOWER(tool) LIKE '%patch%') "
                "ORDER BY seq",
                (task_id,))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"list_wrote_files failed: {e}")
        return []
    out = []
    for seq, tool, input_json, created_at in rows:
        if not _is_write_tool(tool):
            continue
        try:
            inp = _json.loads(input_json or "{}")
        except Exception:
            continue
        if not isinstance(inp, dict):
            continue
        path = inp.get("path")
        if not isinstance(path, str) or not path:
            continue
        payload = inp.get("content")
        if not isinstance(payload, str):
            payload = inp.get("new_string")
        if not isinstance(payload, str):
            continue
        out.append({
            "path": path,
            "bytes": len(payload.encode("utf-8")),
            "tool": (tool or "").strip().lower(),
            "seq": seq,
            "first_seen_at": normalize_event_time(created_at or ""),
        })
    if len(_WROTE_FILES_CACHE) >= _WROTE_FILES_CACHE_MAX:
        _WROTE_FILES_CACHE.pop(next(iter(_WROTE_FILES_CACHE)), None)
    _WROTE_FILES_CACHE[str(task_id)] = (_max_seq, [dict(x) for x in out])
    return out


def report_progress(task_id, progress):
    task = get_task(task_id)
    if not task:
        return
    p = progress or {}
    with db_lock:
        c = _rt_db.cursor()
        c.execute("UPDATE agent_tasks SET result_text=? WHERE id=?", (str(p.get("msg", "")), task_id))
        _rt_db.commit()


def _detect_business_failure(agent_type, output, result_text):
    """检测 agent 进程正常退出(exit_code=0)但业务实际失败的情况。

    只解析结构化 JSON 输出的 conclusion 字段做失败关键词匹配。
    返回 True 表示业务失败（应覆盖 exit_code 为非 0）。

    仅对 sre agent_type 生效（部署类任务），其他 agent 不受影响。

    作用域收紧（issue 内部误判案例教训）：
    - 旧逻辑拼接 conclusion+next_step+issue_summary 全文匹配，且无结构化输出时
      降级扫整个 result_text；长距正则 `部署.*失败` 会跨整句把否定语境
      （"部署验证通过：唯一失败用例为基线既有失败（非本 PR 引入）"）连起来，
      把成功的任务误标 failed。
    - 现只扫 conclusion 单字段：它是 agent 对任务结果的一句定性结论，
      表述短、不含过程叙述，长距正则的跨句连词风险被结构性消除；
      next_step/issue_summary/result_text 里的过程性描述不再参与判定。
    - 长距 `.*` 模式一并收紧为短窗口，防止 conclusion 内部仍出现跨从句连词。
    """
    if agent_type != "sre":
        return False
    if not output:
        return False
    blob = output.get("conclusion", "") or ""
    if not blob:
        return False
    import re
    failure_patterns = [
        r"部署[了中于]{0,2}失败", r"部署[了中于]{0,2}中止", r"部署[了中于]{0,2}未成功",
        r"部署[了中于]{0,2}无法",
        r"无法购买", r"无法创建", r"无法部署",
        r"未完成.{0,4}认证", r"未实名", r"实名认证",
        r"凭证.{0,4}(?:不足|缺失|无效)",
        r"Ecs\\.0707", r"AccessDenied", r"auth.{0,8}fail",
        r"操作失败", r"执行失败",
        r"无法继续", r"中止\b",
    ]
    for pat in failure_patterns:
        if re.search(pat, blob, re.I):
            return True
    return False


def premature_end_marker() -> str:
    """「疑似提前结束」标记（唯一来源：适配器 src/domains/runtime/agents/hermes_acp.py）。

    懒加载转发，避免 runtime.service 与 agent 适配器在导入期互相牵扯；适配器
    不可用（未安装/裁剪）时回退到字面量，保证标记语义不变。
    """
    try:
        from src.domains.runtime.agents.hermes_acp import PREMATURE_END_MARKER as _pm
        return _pm
    except Exception:
        return "[PREMATURE_END_TURN]"


def _backfill_release_subissue_on_complete(task: dict | None, exit_code: int,
                                            result_text: str) -> None:
    """按 task.issue_id 反查发布子单回填结果三分支（方案 C，无需 payload 锚点）。

    - 任务须为 sre 且关联发布子单（issue 行 release_target_env 非空）；
      普通 sre 任务直接返回，零影响。
    - exit_code == 0：有 deploy_url 证据 → deployed_success；否则 not_executed
      （阶段 completed 不视为发布成功）。
    - exit_code != 0：deploy_failed（failure_reason 取 result_text 摘要）。
    - 幂等：release_result 已回填不再覆盖（_backfill_release_subissue_result 内部保护）。
    """
    if not task:
        return
    if (task.get("agent_type") or "") != "sre":
        return
    _issue_id = task.get("issue_id") or ""
    _issue_num = str(_issue_id).lstrip("#")
    if not is_native_issue_ident(_issue_num):
        return
    try:
        from src.domains.runtime.issues_center import _backfill_release_subissue_result
        _backfill_release_subissue_result(
            repo_key=task.get("repo_key") or "",
            issue_number=native_issue_number(_issue_num),
            exit_code=int(exit_code or 0),
            result_text=result_text or "")
    except Exception as _e:
        log.warning(f"_backfill_release_subissue_on_complete failed: {_e}")


_AGG_RECHECK_DEFAULT_DELAY = 60
_AGG_RECHECK_MAX_ROUNDS = 120
_AGG_NEXT_STEP_RE = re.compile(r"^a2a[-_:]?\s*([A-Za-z0-9_-]+)", re.IGNORECASE)


def _agg_recheck_delay() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_ORG_AGGREGATE_RECHECK_DELAY",
                                         str(_AGG_RECHECK_DEFAULT_DELAY))))
    except Exception:
        return _AGG_RECHECK_DEFAULT_DELAY


def _agg_recheck_max_rounds() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_ORG_AGGREGATE_MAX_ROUNDS",
                                         str(_AGG_RECHECK_MAX_ROUNDS))))
    except Exception:
        return _AGG_RECHECK_MAX_ROUNDS


def _start_timer(delay: int, fn, args: tuple):
    """可注入的定时器入口（测试替换，避免真实等待）。"""
    t = threading.Timer(delay, fn, args=args)
    t.daemon = True
    t.start()
    return t


def _aggregate_recheck_signal(transition: dict, output: dict | None,
                              result_text: str = "") -> bool:
    """组织聚合节点是否仍在等待目标终态（需要下一轮聚合而不是 pending_review）。

    仅对末节点 org_aggregate（skill=org-aggregate-cli）生效，避免影响普通场景。
    识别顺序：结构化 remaining → next_step 自指 → 结论中的等待语义。
    """
    node = (transition or {}).get("node") or {}
    node_id = str(node.get("id") or "").strip().lower()
    skill = str(node.get("skill") or "").strip().lower()
    if node_id != "org_aggregate" and skill != "org-aggregate-cli":
        return False
    role = str(node.get("tag") or node.get("id") or "").strip().lower()
    data = output if isinstance(output, dict) else {}
    rem = data.get("remaining")
    if isinstance(rem, (list, tuple, dict)) and len(rem) > 0:
        return True
    if isinstance(rem, str) and rem.strip():
        return True
    nxt = str(data.get("next_step") or "").strip()
    m = _AGG_NEXT_STEP_RE.match(nxt)
    if m and m.group(1).strip().lower() in {role, node_id, "qa", "org_aggregate"}:
        return True
    blob = " ".join(str(data.get(k) or "") for k in ("conclusion", "issue_summary"))
    if not blob and result_text:
        blob = result_text
    if any(k in blob for k in ("仍有未终态", "未全部终态", "等待下一轮聚合",
                               "下一轮聚合", "remaining targets")):
        return True
    return False


def _aggregate_round(task: dict) -> int:
    """读取当前聚合任务事件 payload 中的轮次（无则 0）。"""
    seq = (task or {}).get("event_seq") or 0
    if not seq:
        return 0
    try:
        with db_lock:
            row = _rt_db.cursor().execute(
                "SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return 0
        payload = json.loads(row[0] or "{}")
        return int(payload.get("aggregate_round") or 0)
    except Exception:
        return 0


def _aggregate_dispatch_ref(task: dict) -> str:
    """读取聚合任务事件 payload 中的 dispatch_id（UUID 字符串；无则空串）。

    D105/A12 后 grape_t_org_dispatch.id 是 TEXT uuid，历史 ``int()`` 强转会
    ValueError → 兜底收口永远拿到 0，聚合节点完成后无法定位批次。
    """
    seq = (task or {}).get("event_seq") or 0
    if not seq:
        return ""
    try:
        with db_lock:
            row = _rt_db.cursor().execute(
                "SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return ""
        payload = json.loads(row[0] or "{}")
        return str(payload.get("dispatch_id") or "")
    except Exception:
        return ""


def _aggregate_event_payload(task: dict) -> dict:
    """读取聚合任务事件 payload（无则空 dict）。"""
    seq = (task or {}).get("event_seq") or 0
    if not seq:
        return {}
    try:
        with db_lock:
            row = _rt_db.cursor().execute(
                "SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
        if not row:
            return {}
        return json.loads(row[0] or "{}")
    except Exception:
        return {}


def _is_org_aggregate_attribution(transition: dict | None,
                                  payload: dict | None) -> bool:
    """节点/事件是否归属组织聚合收口语义。

    节点 id/tag/skill 命中 ``org_aggregate`` / ``org-aggregate-cli``，或事件 payload
    携带聚合重排标记（``aggregate_recheck`` / ``aggregate_round``）。仅用于把组织聚合
    收口与普通单本末节点收口分开，避免普通单恒打聚合 skipped WARNING。
    """
    node = (transition or {}).get("node") or {}
    node_id = str(node.get("id") or "").strip().lower()
    tag = str(node.get("tag") or "").strip().lower()
    skill = str(node.get("skill") or "").strip().lower()
    if (node_id in {"org_aggregate", "org-aggregate"}
            or tag in {"org_aggregate", "org-aggregate"}
            or skill == "org-aggregate-cli"):
        return True
    data = payload if isinstance(payload, dict) else {}
    try:
        round_no = int(data.get("aggregate_round") or 0)
    except Exception:
        round_no = 0
    return bool(data.get("aggregate_recheck")) or round_no > 0


def _is_org_aggregate_recheck(payload: dict | None) -> bool:
    """事件是否为确需 dispatch_id 的聚合重排（payload 标记为准）。"""
    data = payload if isinstance(payload, dict) else {}
    if data.get("aggregate_recheck"):
        return True
    try:
        return int(data.get("aggregate_round") or 0) > 0
    except Exception:
        return False


def _finalize_org_aggregate_on_complete(task: dict,
                                        transition: dict | None = None) -> dict:
    """Issue #2251：org_aggregate 末节点完成时兜底做组织 Issue 收口。

    仅在批次已进入终态（completed/needs_review/partial_failed/failed/cancelled）
    时执行；未终态由 ``remaining / next_step=a2a-qa`` 重排路径处理，绝不提前
    pending_review。收口本身幂等（评论 flag + 状态条件更新），sweeper 已收口时
    不会重复评论。

    Issue #6129：收口入口先做组织聚合归属判定。非聚合（普通单本末节点）直接返回
    ``not_org_aggregate``，不再恒打 skipped WARNING；确属聚合重排却取不到
    dispatch_id 时返回独立 reason 并打 ERROR，与普通单本收口可区分。
    """
    payload = _aggregate_event_payload(task)
    if not _is_org_aggregate_attribution(transition, payload):
        log.debug(f"auto-advance: skip org aggregate finalize "
                  f"(non-aggregate task) issue={task.get('issue_id')}")
        return {"action": "not_org_aggregate"}
    if not _is_org_aggregate_recheck(payload):
        log.debug(f"auto-advance: skip org aggregate finalize "
                  f"(no aggregate batch) issue={task.get('issue_id')}")
        return {"action": "not_org_aggregate"}
    dispatch_id = _aggregate_dispatch_ref(task)
    if not dispatch_id:
        log.error(f"auto-advance: org aggregate finalize missing dispatch ref "
                  f"issue={task.get('issue_id')} event_seq={task.get('event_seq')}")
        return {"action": "skipped", "reason": "aggregate_dispatch_ref_missing"}
    from src.domains.mgmt import public as _mgmt_dispatch

    snap = _mgmt_dispatch.get_org_dispatch_snapshot(dispatch_id)
    if not snap:
        return {"action": "skipped", "reason": "dispatch_snapshot_missing"}
    status = str(snap.get("status") or "")
    if status not in _mgmt_dispatch.org_dispatch_terminal_statuses():
        log.info(f"auto-advance: org aggregate dispatch={dispatch_id} status={status} "
                 f"not terminal, skip finalize")
        return {"action": "skipped", "reason": "dispatch_not_terminal"}
    from src.domains.runtime.issues_center import finalize_org_issue_aggregation

    return finalize_org_issue_aggregation(snap, snap.get("targets") or [], status) or {}


def _schedule_aggregate_recheck(task: dict, transition: dict, scene_id: str,
                                round_no: int) -> bool:
    """持久化下一轮聚合：写 queued 重排事件作为重试真源，并挂定时器做低延迟快派。

    Issue #2118 复审：原实现只挂进程内 threading.Timer，重启即丢失、失败不降级。
    现在以持久化 queued 事件为真源——巡检 reconcile 到点补派；定时器仅加速，丢了
    也不影响。返回是否已成功持久化重排事件。
    """
    delay = _agg_recheck_delay()
    node = transition.get("node") or {}
    role = str(node.get("tag") or node.get("id") or task.get("agent_type") or "")
    recheck_transition = {
        "node": node,
        "next_node": node,
        "next_id": node.get("id"),
        "next_role": role,
        "terminal": True,
        "handoff": "complete",
    }
    try:
        seq = _create_auto_advance_a2a(
            task, role, scene_id, recheck_transition,
            idem_suffix=f"recheck:{round_no}",
            payload_extra={"aggregate_round": int(round_no),
                           "aggregate_recheck": True,
                           "dispatch_id": _aggregate_dispatch_ref(task),
                           "dispatch_revision": int(
                               (task or {}).get("dispatch_revision") or 1)},
            defer=delay)
    except Exception as e:
        log.warning(f"auto-advance: persist aggregate recheck failed "
                    f"issue={task.get('issue_id')}: {e}")
        return False
    if seq < 0:
        # 幂等命中：复用已存在的 queued 重排事件（append_event 撞键返回负 seq）
        seq = -seq
    if not seq:
        log.warning(f"auto-advance: persist aggregate recheck returned 0 "
                    f"issue={task.get('issue_id')} round={round_no}")
        return False
    try:
        _start_timer(delay, _run_aggregate_recheck,
                     (dict(task), dict(transition), scene_id, int(round_no), int(seq)))
    except Exception as e:
        log.warning(f"auto-advance: aggregate recheck timer failed "
                    f"(persisted event will recover) issue={task.get('issue_id')}: {e}")
    log.info(f"auto-advance: org aggregate recheck persisted, "
             f"issue={task.get('issue_id')} round={round_no} seq={seq} delay={delay}s")
    return True


def _run_aggregate_recheck(task: dict, transition: dict, scene_id: str,
                           round_no: int, seq: int = 0) -> None:
    """定时器快派：把已持久化的 queued 重排事件立即推送（先复核 stage/终态）。"""
    from src.api.session_store import get_issue_stage

    repo_key = task.get("repo_key") or ""
    issue_id = task.get("issue_id") or ""
    agent_type = task.get("agent_type") or ""
    try:
        st = get_issue_stage(repo_key, issue_id) or {}
        if (st.get("stage") or "") != agent_type:
            log.info(f"auto-advance(recheck): skip issue={issue_id} "
                     f"(stage='{st.get('stage')}', task_agent='{agent_type}')")
            return
        try:
            from src.api.patrol import issue_terminal
            status = (issue_terminal(repo_key, issue_id) or "").lower()
            if status:
                log.info(f"auto-advance(recheck): skip issue={issue_id} status={status}")
                return
        except Exception as _swallow_e:
            log.warning(f"_run_aggregate_recheck: swallowed exception: {_swallow_e}")
            _record_swallowed("service._run_aggregate_recheck")
        from src.domains.runtime.pipeline.event_pipeline import dispatch_delayed_recheck
        dispatched = dispatch_delayed_recheck(int(seq)) if seq else False
        log.info(f"auto-advance(recheck): issue={issue_id} round={round_no} "
                 f"seq={seq} dispatched={dispatched}")
    except Exception as e:
        log.warning(f"auto-advance(recheck) failed issue={issue_id} "
                    f"round={round_no}: {e}")


def _node_declares_auto_advance(node: dict) -> bool:
    """场景节点是否显式开启「完成即自动推进下一棒」（Issue #3688）。

    仅为 ``auto_advance`` 为真值的节点启用 #2118 的兜底派发；缺省即关闭，
    回到「技能自行 grape a2a handoff」的旧语义。接受布尔与字符串写法，
    便于场景编辑页/接口以 ``true`` / ``"true"`` / ``1`` 任一形态配置。
    """
    if not isinstance(node, dict):
        return False
    raw = node.get("auto_advance")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _auto_advance_after_complete(task: dict, output: dict | None = None,
                                 result_text: str = "", idem_suffix: str = "",
                                 retry_attempt: int = 0) -> dict:
    """Issue #2118：按场景 next/handoff 自动推进已完成节点。

    背景：团队/组织技能若因外部依赖（如 #2112 契约未就绪）未显式调用
    `grape a2a handoff`，流水线会停在当前节点。这里在 complete_task 终态收敛
    处按场景配置兜底：

    - 节点 next=done：当前 stage 仍是本 agent → 置 pending_review（人工审核）。
      org_aggregate 例外：结构化产出仍标记 remaining/next_step 自指时，不提前
      pending_review，而是延迟安排下一轮聚合（目标终态后自然收口）。
    - 节点 handoff=a2a：当前 stage 仍是本 agent（说明调用方未显式交办）→
      自动创建并派发下一节点的 A2A 事件；stage 已推进则由交办路径负责，绝不重复。
      派发失败不改 stage（避免 stage 指向未实际运行的下游）。

    仅处理 stage 仍归属本 agent 的场景，保证与既有「skill 自行 A2A」路径互斥。
    """
    repo_key = (task or {}).get("repo_key") or ""
    issue_id = (task or {}).get("issue_id") or ""
    agent_type = (task or {}).get("agent_type") or ""
    _next_role = ""
    if not repo_key or not issue_id or not agent_type:
        return {"action": "none", "reason": "missing_task_context"}
    try:
        from src.domains.mgmt.public import get_pipeline_transition, node_waits_for_dispatch
        from src.api.session_store import get_issue_scene, get_issue_stage, set_issue_stage

        _st = get_issue_stage(repo_key, issue_id) or {}
        _current_stage = (_st or {}).get("stage", "")
        if _current_stage != agent_type:
            log.info(f"auto-advance: skip issue={issue_id} agent={agent_type} "
                     f"(stage already '{_current_stage}')")
            return {"action": "none", "reason": "stage_already_advanced",
                    "stage": _current_stage}
        _scene_tuple = get_issue_scene(repo_key, issue_id)
        _scene_id = ((_scene_tuple[0] if _scene_tuple else "") or "default")
        _transition = get_pipeline_transition(_scene_id, agent_type, repo_key=repo_key)
        if not _transition:
            log.info(f"auto-advance: node '{agent_type}' not found in scene '{_scene_id}'")
            return {"action": "none", "reason": "node_not_found", "scene_id": _scene_id}
        if _transition.get("terminal"):
            _round = _aggregate_round(task) + 1
            _max_rounds = _agg_recheck_max_rounds()
            if _aggregate_recheck_signal(_transition, output, result_text):
                if _round <= _max_rounds and _schedule_aggregate_recheck(
                        task, _transition, _scene_id, _round):
                    return {"action": "recheck", "round": _round,
                            "scene_id": _scene_id}
                log.warning(f"auto-advance: aggregate recheck exhausted/failed "
                            f"issue={issue_id} round={_round} max={_max_rounds}")
            _final = {}
            try:
                _final = _finalize_org_aggregate_on_complete(task, _transition) or {}
            except Exception as e:
                log.warning(f"auto-advance: finalize org aggregate failed "
                            f"issue={issue_id}: {e}")
            _action = str(_final.get("action") or "")
            if _action == "not_org_aggregate":
                set_issue_stage(repo_key, issue_id, "pending_review", agent_type)
                return {"action": "pending_review", "scene_id": _scene_id}
            if _action == "pending":
                _next_round = _aggregate_round(task) + 1
                if _next_round <= _max_rounds and _schedule_aggregate_recheck(
                        task, _transition, _scene_id, _next_round):
                    return {"action": "recheck", "round": _next_round,
                            "scene_id": _scene_id}
                log.warning(f"auto-advance: aggregate finalize pending and recheck "
                            f"exhausted issue={issue_id} round={_next_round} "
                            f"max={_max_rounds}")
            elif _action == "finalized":
                if str(_final.get("issue_status") or "") == "pending_review":
                    set_issue_stage(repo_key, issue_id, "pending_review", agent_type)
                log.info(f"Last node {agent_type} finalized issue={issue_id} "
                         f"status={_final.get('issue_status') or ''}")
                return {"action": "finalized", "scene_id": _scene_id,
                        "issue_status": str(_final.get("issue_status") or "")}
            elif _action == "skipped":
                _reason = str(_final.get("reason") or "")
                if _reason == "aggregate_dispatch_ref_missing":
                    return {"action": "pending_finalize", "scene_id": _scene_id,
                            "reason": _reason}
                log.warning(f"auto-advance: org aggregate finalize skipped "
                            f"issue={issue_id} reason={_reason}")
                if _reason == "dispatch_not_terminal":
                    if _round <= _max_rounds and _schedule_aggregate_recheck(
                            task, _transition, _scene_id, _round):
                        return {"action": "recheck", "round": _round,
                                "scene_id": _scene_id}
                    return {"action": "pending_finalize", "scene_id": _scene_id,
                            "reason": _reason}
                set_issue_stage(repo_key, issue_id, "pending_review", agent_type)
                return {"action": "pending_review", "scene_id": _scene_id}
            return {"action": "pending_finalize", "scene_id": _scene_id}
        _cur_node = _transition.get("node") or {}
        _next_node = _transition.get("next_node") or {}
        _cur_id = str(_cur_node.get("id") or "")
        if node_waits_for_dispatch(_cur_node, _next_node):
            return {"action": "wait_for_dispatch", "node": _cur_id or "org_dispatch",
                    "scene_id": _scene_id}
        if not _node_declares_auto_advance(_transition.get("node") or {}):
            log.info(f"auto-advance: skip issue={issue_id} agent={agent_type} "
                     f"(node does not declare auto_advance)")
            return {"action": "none", "reason": "auto_advance_not_declared",
                    "scene_id": _scene_id,
                    "node": str((_transition.get("node") or {}).get("id") or "")}
        if _transition.get("handoff") != "a2a":
            return {"action": "none", "reason": "handoff_not_a2a",
                    "handoff": _transition.get("handoff") or ""}
        _next_role = _transition.get("next_role") or ""
        if not _next_role or _next_role == "done":
            return {"action": "none", "reason": "terminal_next"}
        _seq = _create_auto_advance_a2a(task, _next_role, _scene_id, _transition,
                                        idem_suffix=idem_suffix)
        if not _seq:
            if str(_next_role or "").strip() == "qa" and int(retry_attempt or 0) <= 0:
                try:
                    from src.domains.runtime.engine.qa_dispatch_recovery import (
                        handle_qa_dispatch_failure,
                    )
                    handle_qa_dispatch_failure(
                        task, "dispatch_failed", next_role=_next_role,
                        result_text=result_text or "")
                except Exception as _qde:
                    log.warning(f"auto-advance: qa dispatch recovery failed "
                                f"issue={issue_id}: {_qde}")
            return {"action": "none", "reason": "dispatch_failed",
                    "next_role": _next_role, "scene_id": _scene_id}
        return {"action": "a2a", "next_role": _next_role, "seq": _seq,
                "scene_id": _scene_id}
    except Exception as e:
        log.warning(f"auto-advance failed issue={issue_id} agent={agent_type}: {e}")
        _exc_next = str(_next_role or "").strip() or "qa"
        if (str(agent_type or "").strip() == "coding"
                and _exc_next == "qa"
                and int(retry_attempt or 0) <= 0):
            try:
                from src.domains.runtime.engine.qa_dispatch_recovery import (
                    handle_qa_dispatch_failure,
                )
                handle_qa_dispatch_failure(
                    task, f"error: {e}", next_role=_exc_next,
                    result_text=result_text or "")
            except Exception as _qde:
                log.warning(f"auto-advance: qa dispatch recovery failed "
                            f"issue={issue_id}: {_qde}")
        return {"action": "none", "reason": f"error: {e}"}


def run_auto_advance_hook(task_id: str, repo_key: str, issue_id: str,
                          agent_type: str, event_seq: int,
                          result_text: str = "", idem_suffix: str = "",
                          retry_attempt: int = 0) -> dict:
    """本地 direct 收尾的统一 auto-advance 入口（与远程 complete_task 同一判定）。

    Issue #2118/#2270：此前只有远程 worker 的 complete_task() 调用
    ``_auto_advance_after_complete``，本地执行路径（event_pipeline /
    direct_executor）在技能未显式 ``grape a2a handoff`` 时会停在中间节点。
    这里只做参数装配，判定/派发仍由 ``_auto_advance_after_complete`` 负责。
    """
    from src.domains.runtime.event_store import parse_agent_output_json

    task = {"id": task_id or "", "repo_key": repo_key, "issue_id": issue_id,
            "agent_type": agent_type, "event_seq": event_seq or 0}
    return _auto_advance_after_complete(
        task, output=parse_agent_output_json(result_text or ""),
        result_text=result_text or "", idem_suffix=idem_suffix,
        retry_attempt=retry_attempt)


def _create_auto_advance_a2a(task: dict, next_role: str, scene_id: str,
                             transition: dict, idem_suffix: str = "",
                             payload_extra: dict | None = None,
                             defer: int = 0,
                             dedup_round: bool = False,
                             round_report: dict | None = None) -> int:
    """创建并派发自动推进的 A2A 事件；返回事件 seq（失败 0）。

    Issue #2118 复审修复：
    - 同步确认路径：先派发、成功后才推进 stage，派发 failed/异常时 stage 保持当前节点；
    - 异步（plugin 事件驱动）路径：派发只代表「已发 handoff」，不提前写 stage，
      交由 listener 确认 dispatch_node 后按 stage_guard 推进（失败由 _fail_event 处理）；
    - defer>0：只持久化一条 queued 重排事件（不即时派发），真源交巡检 reconcile 补派。

    Issue #7178：``dedup_round=True`` 时把「同轮判定 + 落库 + 取代旧事件」放在同一
    把 ``db_lock`` 内完成，避免 next_hop 的判定与落库分属两段锁导致与并发 handoff
    双落。命中同轮已有事件时返回其 seq 的相反数（``-reuse_seq``），调用方按
    ``seq<0`` 的既有幂等命中语义复用。

    ``round_report`` 非空时回填锁内实际结果 ``{reused_seq, superseded_seqs}``：
    调用方披露的「取代了哪些旧事件」必须以锁内实际取代成功列表为准，不能在锁外
    预读——预读与落库之间存在并发窗口，且幂等键命中时事件 seq 与预读计划可能不同。
    """
    from src.domains.runtime.event_store import append_event
    from src.api.session_store import set_issue_stage
    from src.kernel.repo_key import from_repo_key

    repo_key = task.get("repo_key") or ""
    issue_id = task.get("issue_id") or ""
    issue_number = str(issue_id).lstrip("#")
    if not issue_number.isdigit():
        return 0
    repository = from_repo_key(repo_key) or (task.get("account") or "")
    account = task.get("account") or repository
    _title = ""
    try:
        from src.domains.runtime.issues_center import _get_issue_title
        _title = _get_issue_title(repo_key, int(issue_number)) or ""
    except Exception:
        _title = ""
    _title = _title or f"A2A: {next_role}"
    _node = transition.get("node") or {}
    _next_node = transition.get("next_node") or {}
    _next_skill = str(_next_node.get("skill") or "")
    _context = (
        f"流水线自动推进：{_node.get('id') or task.get('agent_type')} 已完成，"
        f"按场景 next/handoff 交由 {_next_node.get('id') or next_role}"
    )
    _payload = {
        "repository": repository,
        "account": account,
        "issue_number": issue_number,
        "pr_number": task.get("pr_number") or "",
        "context": _context[:500],
        "auto_advance": True,
        "ref_seq": int(task.get("event_seq") or 0),
        "stage_guard": {"from": str(task.get("agent_type") or "").strip(),
                        "to": str(next_role or "").strip()},
    }
    if payload_extra:
        _payload.update(payload_extra)
    if str(next_role or "").strip() == "qa" and str(_payload.get("pr_number") or "").strip():
        try:
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                persist_review_head,
            )
            _payload = persist_review_head(repo_key, _payload.get("pr_number"), _payload)
        except Exception as _rh_ex:
            log.warning(f"auto-advance: persist qa review head failed "
                        f"issue={issue_id}: {_rh_ex}")
    _evt = {
        "type": "a2a_event", "repository": repository, "account": account,
        "issue_id": issue_id, "issue_number": issue_number,
        "payload": _payload, "_a2a_context": _context,
    }
    if defer and defer > 0:
        _not_before = (datetime.now(timezone.utc)
                       + timedelta(seconds=int(defer))).isoformat()
        _payload["_not_before"] = _not_before
        _dispatch_evt = {
            "type": "a2a_event", "repository": repository, "account": account,
            "issue_id": issue_id, "issue_number": issue_number,
            "payload": {k: v for k, v in _payload.items() if k != "_a2a_queue"},
            "_a2a_context": _context,
        }
        _payload["_a2a_queue"] = {
            "existing_seq": 0,
            "dispatch": {
                "skill_name": _next_skill,
                "skill_id": int(_next_node.get("skill_id") or 0),
                "skill_path": str(_next_node.get("skill_path") or ""),
                "runtime_id": 0,
                "backend": "",
                "evt": _dispatch_evt,
            },
        }
    _task_key = task.get("id") or task.get("task_id") or task.get("event_seq") or ""
    _idem = f"auto:{_task_key}:{next_role}"
    if idem_suffix:
        _idem += f":{idem_suffix}"
    _idem = _idem[:128]

    def _append():
        return append_event(
            repo_key=repo_key, event_type="a2a_event", title=_title,
            issue_id=issue_id, source="a2a", agent_type=next_role, actor="",
            summary=f"A2A: → {next_role} (auto)", payload=_payload,
            status="queued" if defer and defer > 0 else "running",
            idempotency_key=_idem, skill=_next_skill,
        )

    if dedup_round:
        from src.kernel.session_manager import db_lock
        from src.domains.runtime.event_store import prepare_a2a_round_dedup, supersede_a2a_round
        from src.kernel.a2a_round_metrics import dedup_hit_inc
        with db_lock:
            _dd = prepare_a2a_round_dedup(repo_key, issue_id, next_role, _payload)
            if _dd.get("reuse_seq"):
                dedup_hit_inc("next_hop")
                _reuse = int(_dd["reuse_seq"])
                if round_report is not None:
                    round_report.update({"reused_seq": _reuse,
                                         "superseded_seqs": []})
                log.info(f"auto-advance: same-round reuse issue={issue_id} "
                         f"next={next_role} existing_seq={_reuse}")
                return -_reuse
            _supersede = [int(s) for s in (_dd.get("supersede_seqs") or [])]
            _seq = _append()
            _superseded = []
            if _seq > 0:
                _superseded = supersede_a2a_round(_supersede, int(_seq),
                                                  reason="same_issue_agent_new_round")
            elif _seq < 0 and _supersede:
                _superseded = supersede_a2a_round(_supersede, abs(int(_seq)),
                                                  reason="same_issue_agent_new_round")
            if round_report is not None:
                round_report.update({
                    "reused_seq": abs(int(_seq)) if _seq else 0,
                    "superseded_seqs": list(_superseded or []),
                })
    else:
        _seq = _append()
    if _seq <= 0:
        log.info(f"auto-advance: append_event skipped/failed issue={issue_id} "
                 f"next={next_role} seq={_seq}")
        return _seq
    if defer and defer > 0:
        log.info(f"auto-advance: deferred recheck event persisted issue={issue_id} "
                 f"next={next_role} seq={_seq} delay={defer}s")
        return _seq
    try:
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch
        _res = run_a2a_dispatch(
            repo_key, _seq, next_role, _evt,
            skill_name=_next_skill,
            skill_id=int(_next_node.get("skill_id") or 0),
            skill_path=str(_next_node.get("skill_path") or ""),
            issue_number=issue_number, repository=repository,
            ref_seq=int(task.get("event_seq") or 0),
            allow_queue=False,
        )
    except Exception as e:
        log.warning(f"auto-advance dispatch failed issue={issue_id} seq={_seq}: {e}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _fail_event(_seq, f"自动推进派发异常（target={next_role}）：{str(e)[:150]}")
        except Exception as _fe:
            log.warning(f"auto-advance fail_event failed seq={_seq}: {_fe}")
        return 0
    if (isinstance(_res, dict) and _res.get("status") == "queued"
            and int(_res.get("seq") or 0) == int(_seq)):
        log.info(f"auto-advance: dispatch queued issue={issue_id} "
                 f"next={next_role} seq={_seq} (rate limited; defer stage advance)")
        return _seq
    if isinstance(_res, dict) and _res.get("status") == "skipped":
        log.info(f"auto-advance: dispatch skipped issue={issue_id} "
                 f"next={next_role} seq={_seq} reason={_res.get('skipped') or ''}")
        return _seq
    _ok = (isinstance(_res, dict) and _res.get("status") == "ok"
           and int(_res.get("seq") or 0) == int(_seq))
    if not _ok:
        log.warning(f"auto-advance: dispatch not ok issue={issue_id} "
                    f"next={next_role} seq={_seq} result={_res}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _err = (_res or {}).get("error") if isinstance(_res, dict) else ""
            _fail_event(_seq, f"自动推进派发失败（target={next_role}）：{str(_err or _res)[:150]}")
        except Exception as _fe:
            log.warning(f"auto-advance fail_event failed seq={_seq}: {_fe}")
        return 0
    if isinstance(_res, dict) and _res.get("async"):
        log.info(f"auto-advance: async dispatch accepted, defer stage advance "
                 f"issue={issue_id} {task.get('agent_type')}→{next_role} seq={_seq}")
        return _seq
    set_issue_stage(repo_key, issue_id, next_role, next_role, a2a_seq=_seq)
    log.info(f"auto-advance: dispatched issue={issue_id} {task.get('agent_type')}"
             f"→{next_role} seq={_seq} result={_res}")
    return _seq


def _auto_advance_async_enabled() -> bool:
    """Issue #3927：complete 的 A2A 自动推进是否卸载到后台线程（M3 灰度开关）。

    默认关闭以保持既有同步语义（技能/测试按 stage 同步回写断言）；生产灰度阶段
    设 `COMPLETE_A2A_ASYNC=1` 后，A2A 派发不再占用 complete 请求线程。
    """
    return os.environ.get("COMPLETE_A2A_ASYNC", "").strip().lower() in (
        "1", "true", "yes", "on")


def _run_auto_advance_after_complete(task: dict, output: dict | None,
                                     result_text: str) -> dict:
    try:
        _adv = _auto_advance_after_complete(task, output=output,
                                            result_text=result_text or "")
        if _adv.get("action") in ("a2a", "recheck"):
            log.info(f"complete_task: auto-advanced issue={task.get('issue_id')} "
                     f"agent={task.get('agent_type')} action={_adv.get('action')} "
                     f"next={_adv.get('next_role')} round={_adv.get('round')} "
                     f"seq={_adv.get('seq')}")
        return _adv
    except Exception as _e:  # noqa: BLE001 - 自动推进失败不阻断终态
        log.warning(f"complete_task: auto-advance failed: {_e}")
        return {"action": "none", "reason": f"error: {_e}"}


def _schedule_auto_advance_after_complete(task: dict, output: dict | None,
                                          result_text: str):
    """Issue #3927：锁外/请求线程外执行 auto-advance（A2A 外呼不占 complete 线程）。"""
    if _auto_advance_async_enabled():
        threading.Thread(
            target=_run_auto_advance_after_complete,
            args=(task, output, result_text or ""),
            name=f"auto-advance:{task.get('id') or task.get('event_seq') or '?'}",
            daemon=True,
        ).start()
        return None
    return _run_auto_advance_after_complete(task, output, result_text or "")


def _worker_failure_phrasing(task, result_text, result_show, exit_code):
    """Issue #5454：worker/complete_task 失败收口也走统一失败话术与等待确认。

    与 direct 收尾同口径：能确认为结构化工具失败（只读/权限/策略）时渲染三段式并落
    ``awaiting_input``；通用未归类技术失败（如超时）保留原摘要（兼容 #494）。
    """
    try:
        import json as _json_fp
        from src.domains.runtime.agents.failure_attribution import (
            build_failure_payload, failure_summary)
        from src.domains.runtime.agents import failure_phrasing as _fp
        _raw = []
        for _t in (result_text, result_show):
            if str(_t or "").strip():
                _raw.append(str(_t).strip()[:2000])
                break
        _stored = (task or {}).get("errors")
        if _stored:
            try:
                _parsed = _json_fp.loads(_stored) if isinstance(_stored, str) else _stored
                if isinstance(_parsed, list):
                    _raw.extend(_parsed)
                elif _parsed:
                    _raw.append(_parsed)
            except Exception:
                _raw.append(str(_stored))
        if not _raw:
            return result_show
        _payload = build_failure_payload(_raw, exit_code)
        _user = failure_summary(_raw, exit_code, payload=dict(_payload))
        if _user and not str(result_show or "").strip():
            result_show = _user
        if _fp.is_new_phrasing_scope():
            log.warning(f"Task {(task or {}).get('id') or '-'} failure phrasing detail:\n"
                        f"{_fp.render_log(dict(_payload))}")
        _issue_id = (task or {}).get("issue_id") or ""
        _agent = (task or {}).get("agent_type") or ""
        if (_issue_id and _agent in ("issue", "coding", "qa", "sre")
                and _fp.needs_user_decision(_payload)):
            from src.domains.runtime.pipeline.event_pipeline import _issue_num_from
            from src.domains.runtime.issues_center import declare_issue_awaiting_input
            _num = _issue_num_from(_issue_id)
            if _num:
                _ap = _fp.awaiting_input_payload(dict(_payload))
                _aw = declare_issue_awaiting_input(
                    (task or {}).get("repo_key") or "", _num, _ap.get("questions", ""),
                    notify=True)
                log.info(f"Worker issue #{_num} awaiting_input declared "
                         f"changed={_aw.get('changed')} reason={_aw.get('reason') or 'ok'}")
    except Exception as _e:  # noqa: BLE001 - 话术生成失败只降级，不阻断收口
        log.warning(f"worker failure phrasing failed: {_e}")
    return result_show


def _consume_fold_terminal_report(task: dict | None, status: str,
                                  result_text: str) -> dict:
    """Issue #2075 兜底：coding 完成回报「已折叠终结」时落同一抑制标记。

    与 event_seq 解耦——无关联事件（手工/重试）的 coding 任务同样消费终态回报；
    终结前由 ``consume_coding_fold_report`` 复核承载 PR 已合入，否定语义不会误终结。
    """
    if not task or status != "completed":
        return {"status": "skipped:not_completed"}
    if (task.get("agent_type") or "") != "coding":
        return {"status": "skipped:not_coding"}
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        structured = parse_agent_output_json(result_text or "") or {}
    except Exception:
        structured = {}
    from src.domains.runtime.pr_issue_auto_close import consume_coding_fold_report
    return consume_coding_fold_report(
        task.get("repo_key") or "", task.get("issue_id") or "",
        result_text or "", structured)


def _has_termination_attribution(task_errors) -> bool:
    """task_errors 是否带信号终止归因（有则交给 termination_redispatch 专链）。"""
    try:
        from src.domains.runtime.agents.termination_attribution import extract_attribution
        return bool(extract_attribution(task_errors))
    except Exception:  # noqa: BLE001 - 归因解析失败按无归因处理，走完成证据
        return False


def _merge_engine_anomaly_summary(failure_info, task_errors):
    """把引擎空输出/零文本记录的重试结论并入 failure_info。

    该类记录随 worker diagnostics→error_frames 到达；failure_info 只直接展开
    termination_* 字段，重试决策与结果必须并入 message，事件结论才不为空。
    记录缺 ``error_code``/``message`` 时按无记录处理，不伪造。
    """
    if not isinstance(failure_info, dict):
        return failure_info
    from src.domains.runtime.agents.executor import ENGINE_ANOMALY_ERROR_CODE
    records = [e for e in (task_errors or [])
               if isinstance(e, dict)
               and str(e.get("error_code") or "") == ENGINE_ANOMALY_ERROR_CODE]
    if not records:
        return failure_info
    last = records[-1]
    if not failure_info.get("error_code"):
        failure_info["error_code"] = last.get("error_code")
    if failure_info.get("exit_code") is None and last.get("exit_code") is not None:
        failure_info["exit_code"] = last.get("exit_code")
    details = []
    if last.get("retry_outcome"):
        details.append(f"retry_outcome={last.get('retry_outcome')}")
    if last.get("side_effects"):
        details.append(f"side_effects={last.get('side_effects')}")
    if last.get("parsed_count") is not None:
        details.append(f"parsed_count={last.get('parsed_count')}")
    if last.get("termination_source"):
        details.append(f"termination_source={last.get('termination_source')}")
    if details:
        suffix = " | ".join(details)
        msg = str(failure_info.get("message") or "")
        if suffix not in msg:
            failure_info["message"] = f"{msg} | {suffix}" if msg else suffix
    return failure_info


_STAGE_STOP = object()

def _complete_task_leak_and_span(state):
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        _leak_out = scan_task_output(state.result_text, session_key=str(state.task_id),
                                     source="task completion")
        if _leak_out.get("hits"):
            try:
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _leak_out.get("revoked") else "unverified")
            except Exception:  # noqa: BLE001 - 指标失败不影响收尾
                pass
    except Exception as _lk:  # noqa: BLE001 - 泄漏检查失败不阻断收尾
        log.warning(f"complete_task: leak scan failed task={state.task_id}: {_lk}")
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {state.task_id} finish", {
            "task_id": state.task_id, "exit_code": state.exit_code,
            "result_len": len(state.result_text or ""),
            "outcome": "completed",
        }, trace_context=(get_task(state.task_id) or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass


def _complete_task_load_and_guard(state):
    state.task = get_task(state.task_id)
    if state.task and state.task.get("status") != "running":
        try:
            from src.domains.runtime.handoff_guard import resume_pending

            if resume_pending(state.task):
                log.info(f"Task {state.task_id} awaits handoff resume (status={state.task.get('status')}), "
                         f"skip stale complete_task (result={(state.result_text or '')[:60]})")
                return _STAGE_STOP
        except Exception as _rp:  # noqa: BLE001 - 保护判定失败保持既有行为
            log.debug(f"complete_task resume guard skipped task={state.task_id}: {_rp}")
    state.pm = premature_end_marker()
    state.premature = bool(state.pm) and state.pm in (state.result_text or "")
    state.sig_cause = ""
    state.sig_sandbox_id = ""
    if isinstance(state.exit_code, int) and state.exit_code < 0:
        from src.domains.runtime.agents.failure_info import (
            parse_term_cause, infer_term_cause)
        state.sig_cause = (parse_term_cause(state.result_text or "")
                      or infer_term_cause(state.exit_code, state.result_text or ""))
        if state.sig_cause in ("unknown_termination", "sandbox_evict"):
            _cur_sbx = ""
            try:
                from src.kernel.owner_db import db_pair as _dp_sbx
                _sdb, _slk = _dp_sbx("runtime")
                with _slk:
                    _sr = _sdb.cursor().execute(
                        "SELECT sandbox_id FROM grape_t_cloud_sandboxes WHERE task_id=? "
                        "ORDER BY last_refresh_at DESC LIMIT 1", (state.task_id,)).fetchone()
                _cur_sbx = str(_sr[0] or "") if _sr else ""
            except Exception as _se:  # noqa: BLE001 - 取不到就退回按 task_id 反查
                _cur_sbx = ""
                log.debug(f"complete_task sandbox_id lookup skipped for {state.task_id}: {_se}")
            try:
                from src.domains.runtime.agents.sandbox.lifecycle_events import (
                    sandbox_eviction_evidence)
                _evidence = sandbox_eviction_evidence(
                    task_id=state.task_id, sandbox_id=_cur_sbx)
            except Exception as _ee:  # noqa: BLE001 - 证据查询失败保持 unknown_termination
                _evidence = None
                log.warning(f"complete_task sandbox eviction evidence lookup failed "
                            f"for {state.task_id}: {_ee}")
            if _evidence:
                state.sig_cause = "sandbox_evict"
                state.sig_sandbox_id = str(_evidence.get("sandbox_id") or "")
    state.output_structured = None
    if state.task and state.task.get("status") == TASK_BLOCKED:
        log.info(f"Task {state.task_id} already blocked, skip complete_task (late report cannot "
                 f"override blocked terminal; result={state.result_text[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") in ("failed", "cancelled", TASK_TIMEOUT_FAILED):
        from src.domains.runtime.event_store import parse_agent_output_json
        _output = parse_agent_output_json(state.result_text or "")
        if _output and _output.get("actions") and _output.get("conclusion"):
            log.info(f"Task {state.task_id} was {state.task.get('status')} but has structured output, "
                     f"overriding to completed (reason=cleanup_after_structured_output)")
        else:
            log.info(f"Task {state.task_id} already {state.task.get('status')}, skip complete_task (result={state.result_text[:60]})")
            return _STAGE_STOP


def _complete_task_evidence_and_verdict(state):
    state.dv_result = None
    try:
        from src.domains.runtime.event_store import parse_agent_output_json as _parse_out
        state.pre_output = _parse_out(state.result_text or "")
    except Exception:
        state.pre_output = None
    from src.domains.runtime.engine.completion_evidence import (
        has_structured_delivery as _has_structured_delivery)
    state.revive_to_success = bool(state.exit_code != 0 and _has_structured_delivery(state.pre_output))
    state.asb_reason = None
    try:
        from src.kernel.account_security import (
            detect_in_task_text, find_structured_error)
        if state.task and state.task.get("errors"):
            state.asb_reason = find_structured_error(state.task.get("errors"))
        if not state.asb_reason:
            state.asb_reason = detect_in_task_text(state.result_text or "")
        if state.asb_reason:
            state.exit_code = 1
            state.asb_reason.setdefault("at", datetime.now(timezone.utc).isoformat())
            log.warning(f"Task {state.task_id}: account security blocked upstream comment "
                        f"(code={state.asb_reason.get('error_code')}), forcing blocked terminal")
    except Exception as _asbe:  # noqa: BLE001 - 分类失败保持既有收尾语义
        state.asb_reason = None
        log.debug(f"complete_task: account security detect skipped task={state.task_id}: {_asbe}")
    state.handoff_status = ""
    if state.task:
        try:
            from src.domains.runtime.handoff_guard import (
                check_task_handoff, STATUS_OK as _HG_OK)
            _handoff = check_task_handoff(state.task) or {}
            if str(_handoff.get("status") or "") == _HG_OK:
                state.handoff_status = _HG_OK
        except Exception as _hge:  # noqa: BLE001 - 判定失败退回退出码口径
            log.debug(f"complete_task: handoff evidence check failed task={state.task_id}: {_hge}")
    state.completion_verdict = None
    state.completion_override = False
    if (state.exit_code > 0 and not state.revive_to_success and not state.asb_reason
            and not _has_termination_attribution(state.task_errors)):
        from src.domains.runtime.engine.completion_evidence import (
            evaluate_completion_evidence, COMPLETE, PENDING_VERIFY)
        state.completion_verdict = evaluate_completion_evidence(
            structured_output=state.pre_output, result_text=state.result_text or "",
            error_frames=state.task_errors,
            handoff_status=state.handoff_status,
            agent_type=(state.task or {}).get("agent_type") or "")
        if state.completion_verdict["state"] in (COMPLETE, PENDING_VERIFY):
            state.completion_override = True
            state.exit_code = 0
            log.info(f"Task {state.task_id}: exit_code overridden by completion evidence "
                     f"state={state.completion_verdict['state']} "
                     f"evidence={state.completion_verdict.get('evidence')}")


def _complete_task_delivery_verify(state):
    if (state.task and (state.task.get("agent_type") or "") == "coding"
            and (state.exit_code == 0 or (state.revive_to_success and not state.asb_reason))):
        from src.domains.runtime.engine.delivery_verify import (
            is_a2a_entered, verify_coding_delivery_safe)
        state.dv_result = verify_coding_delivery_safe(
            state.task.get("repo_key") or "", state.task.get("issue_id") or "",
            "coding", state.task.get("skill") or "",
            is_a2a_entered(state.task.get("event_type")))
    from src.domains.runtime.engine.delivery_verify import is_delivery_unverified
    state.dv_failed = is_delivery_unverified(state.dv_result)
    from src.domains.runtime.engine.delivery_verify import is_delivery_pending
    state.dv_pending = is_delivery_pending(state.dv_result)
    # 交付核实条目先于归因构造，归因侧采信其 phase/error_type。
    state.dv_entry = None
    if state.dv_failed:
        state.exit_code = 1
        from src.domains.runtime.engine.delivery_verify import (
            delivery_unverified_error_entry)
        state.dv_entry = delivery_unverified_error_entry(
            state.dv_result, (state.task or {}).get("skill") or "")
        log.warning(f"Task {state.task_id}: coding delivery unverified "
                    f"(code={state.dv_result['code']}), overriding exit_code to 1")
    state.wd_failed = False
    state.wd_result = None
    if (isinstance(state.usage, dict) and state.usage.get("write_denied")
            and state.task and (state.task.get("agent_type") or "") == "coding"):
        from src.domains.runtime.engine.delivery_verify import (
            CODEARTS_WRITE_DENIED_CODE, codearts_write_denied_result)
        state.wd_result = codearts_write_denied_result()
        state.wd_failed = True
        state.exit_code = 1
        log.warning(f"Task {state.task_id}: codearts writes denied with zero output "
                    f"(code={CODEARTS_WRITE_DENIED_CODE}), overriding exit_code to 1")


def _complete_task_redispatch_and_provider(state):
    state.rv_result = None
    state.rv_outcome = ""
    state.rv_failed = False
    state.term_rd = None
    if state.task and not state.revive_to_success:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            state.term_rd = _trd.handle_task_failure(
                state.task_id, state.task, exit_code=state.exit_code,
                task_errors=state.task_errors)
            if state.term_rd and state.term_rd.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Task {state.task_id}: termination redispatch "
                         f"{state.term_rd.get('action')}, skip terminal write (exit={state.exit_code})")
                return _STAGE_STOP
        except Exception as _tre:  # noqa: BLE001 - 判定失败退回既有判死链路
            log.warning(f"complete_task: termination redispatch check failed "
                        f"for {state.task_id}: {_tre}")
            state.term_rd = None
    if (state.exit_code != 0 and not state.revive_to_success and state.task
            and not state.asb_reason and not state.dv_failed and not state.wd_failed):
        _pe = "not_backend"
        try:
            from src.domains.runtime.engine import backend_failover as _bf_pe
            _pe = _bf_pe.recover_provider_empty_on_complete(
                state.task_id, state.task, state.exit_code, state.task_errors)
        except Exception as _pe_err:  # noqa: BLE001 - 恢复检查故障退回既有判死链路
            log.warning(f"complete_task: provider empty recovery check failed "
                        f"for {state.task_id}: {_pe_err}")
        if _pe in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: provider empty response on complete path → "
                     f"{_pe}, skip terminal write (exit={state.exit_code})")
            return _STAGE_STOP


def _complete_task_result_validity_and_health(state):
    from src.domains.runtime.engine.delivery_verify import is_a2a_entered as _rv_is_a2a
    if (state.task and state.exit_code == 0 and not state.dv_failed and not state.wd_failed
            and not state.asb_reason):
        from src.domains.runtime.engine.result_validity import (
            assess_result_validity, is_result_invalid)
        _rv_a2a = _rv_is_a2a(state.task.get("event_type"))
        _rv_agent = (state.task.get("agent_type") or "")
        _rv_delivery_confirmed = bool(
            state.dv_result and state.dv_result.get("delivered") and not state.dv_failed)
        _rv_skip_identity = (
            not _rv_a2a
            or _rv_delivery_confirmed
            or _rv_agent not in ("issue", "sre"))
        _rv_env = state.task.get("env_extra") if isinstance(state.task.get("env_extra"), dict) else {}
        state.rv_result = assess_result_validity(
            state.result_text or "", issue_id=state.task.get("issue_id") or "",
            pr_number=_rv_env.get("PR_NUMBER") or None,
            branch=_rv_env.get("GRAPE_WORK_BRANCH") or "",
            structured_output=state.pre_output,
            agent_type=_rv_agent,
            skip_identity=_rv_skip_identity,
            a2a_handoff_ok=bool(state.handoff_status))
        if is_result_invalid(state.rv_result):
            state.rv_outcome = state.rv_result.get("outcome") or ""
            state.rv_failed = True
            state.exit_code = 1
            log.warning(f"Task {state.task_id}: result validity rejected "
                        f"(outcome={state.rv_outcome} code={state.rv_result.get('code')}), "
                        f"overriding exit_code to 1")
    if state.task and state.exit_code == 0 and not state.completion_override:
        try:
            from src.domains.runtime.engine import backend_health as _bh_done
            _bh_done.note_task_success(int(state.task.get("runtime_id") or 0))
        except Exception as _bhe:
            log.debug(f"complete_task: backend success hook failed: {_bhe}")


def _complete_task_transient_retry(state):
    from src.domains.runtime.engine.delivery_verify import is_delivery_unverified
    _dv_transient = {}
    if state.exit_code != 0 and not state.dv_failed and not state.wd_failed and not state.rv_failed:
        try:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(state.task_id, state.exit_code, "",
                                    result_text=state.result_text or "",
                                    delivery_out=_dv_transient,
                                    error_frames=state.task_errors):
                log.info(f"Task {state.task_id}: transient failure scheduled for retry, "
                         f"skip terminal write (exit={state.exit_code})")
                return _STAGE_STOP
        except Exception as _e:
            log.warning(f"complete_task: transient retry check failed for {state.task_id}: {_e}")
        if is_delivery_unverified(_dv_transient):
            state.dv_result = _dv_transient
            state.dv_failed = True
            state.exit_code = 1
            log.warning(f"Task {state.task_id}: transient degrade blocked by delivery verify "
                        f"(code={state.dv_result.get('code')}), overriding exit_code to 1")


def _complete_task_event_archive(state):
    from src.domains.runtime.event_store import parse_agent_output_json, update_event_complete
    from src.api.event_archive import finalize_event_archive
    state.output = parse_agent_output_json(state.result_text or "")
    state.output_structured = state.output
    if (state.exit_code != 0 and state.output and state.output.get("actions")
            and state.output.get("conclusion") and not state.dv_failed and not state.wd_failed
            and not state.asb_reason and not state.rv_failed):
        log.info(f"Task {state.task_id}: exit_code {state.exit_code} but has structured output, "
                 f"overriding to 0 (reason=cleanup_after_structured_output)")
        state.exit_code = 0
    if state.exit_code == 0 and _detect_business_failure(
            state.task.get("agent_type") or "", state.output, state.result_text):
        state.exit_code = 1
        log.info(f"Task {state.task_id}: business failure detected "
                 f"(agent={state.task.get('agent_type')}), overriding exit_code to 1")


    state.status = "completed" if state.exit_code == 0 else "failed"
    state.duration = None
    try:
        s = datetime.fromisoformat(state.task["started_at"]) if state.task.get("started_at") else None
        if s:
            state.duration = round((datetime.now(timezone.utc) - s).total_seconds(), 1)
    except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
        pass
    finalize_event_archive(state.task["repo_key"], state.task["event_seq"], state.status,
                           state.exit_code, state.duration, state.output,
                           tokens=[_get_task_token(state.task)],
                           issue_num_hint=state.task.get("issue_id") or "")
    _conclusion = ""
    if state.output and state.output.get("conclusion"):
        _conclusion = state.output["conclusion"]
    state.result_show = _conclusion or (state.result_text or "")[:200]
    if state.asb_reason:
        from src.kernel.account_security import block_result_text
        state.result_show = block_result_text(
            state.asb_reason, state.task.get("event_seq"), state.result_show)
    if state.premature:
        state.result_show = f"⚠️ {state.pm} 疑似提前结束（未走到收尾）：{state.result_show}"
    if state.dv_failed:
        from src.domains.runtime.engine.delivery_verify import not_delivered_message
        state.result_show = f"{not_delivered_message(state.dv_result)}｜{state.result_show}"
    elif state.dv_pending:
        from src.domains.runtime.engine.delivery_verify import not_delivered_message
        state.result_show = f"{not_delivered_message(state.dv_result)}｜{state.result_show}"
    if state.wd_failed:
        from src.domains.runtime.engine.delivery_verify import (
            codearts_write_denied_message)
        state.result_show = f"{codearts_write_denied_message(state.wd_result)}｜{state.result_show}"
    if state.rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_message)
        state.result_show = f"{result_validity_message(state.rv_result)}｜{state.result_show}"
    if state.status == "failed" and state.sig_cause:
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        if not _conclusion and "cause=" not in (state.result_show or ""):
            _cause_text = build_term_cause_text(
                state.sig_cause, state.exit_code, sandbox_id=state.sig_sandbox_id,
                include_sandbox_id=True)
            state.result_show = (f"{_cause_text} | {state.result_show}"
                            if (state.result_show or "").strip() else _cause_text)
        if "sandbox_id=" not in (state.result_show or ""):
            _sid_show = state.sig_sandbox_id or "null"
            state.result_show = (f"{state.result_show} sandbox_id={_sid_show}"
                            if (state.result_show or "").strip()
                            else f"sandbox_id={_sid_show}")


def _complete_task_event_complete(state):
    from src.domains.runtime.event_store import update_event_complete
    _failure_info = None
    if state.completion_override and state.status == "completed":
        from src.domains.runtime.engine.completion_evidence import (
            completion_failure_info)
        _failure_info = completion_failure_info(state.completion_verdict)
    if state.status == "failed":
        _fail_error_class = ""
        try:
            from src.domains.runtime.engine.transient_retry import (
                resolve_failure_retry_record)
            _retry_rec = resolve_failure_retry_record(
                _task_errors_json(state.task_id))
            _fail_error_class = _retry_rec.get("error_class") or ""
        except Exception as _fce:
            log.warning(f"complete_task: failure class lookup failed for {state.task_id}: {_fce}")
        state.result_show = _worker_failure_phrasing(
            state.task, state.result_text, state.result_show, state.exit_code)
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        # 失败原因取一手证据（worker 上报的 turn/stream 级 error 帧），
        # result_text 仅作 progress 辅助——不得把它当失败原因复用。
        # 交付核实拒绝瞬时降级发生在归因之前，按最终 dv_result
        # 补构造条目，保证归因先于落库拿到一手归因元数据。
        if state.dv_failed and not state.dv_entry:
            from src.domains.runtime.engine.delivery_verify import (
                delivery_unverified_error_entry)
            state.dv_entry = delivery_unverified_error_entry(
                state.dv_result, (state.task or {}).get("skill") or "")
        _failure_info = failure_info_for_exit(
            [state.dv_entry] if state.dv_entry else None,
            state.result_text or state.result_show, state.exit_code,
            cause=state.sig_cause, error_frames=state.task_errors,
            error_class=_fail_error_class,
            sandbox_id=state.sig_sandbox_id or None)
        if state.dv_failed and isinstance(_failure_info, dict):
            from src.domains.runtime.agents.failure_info import (
                merge_delivery_unverified_failure_info)
            _failure_info = merge_delivery_unverified_failure_info(
                _failure_info, state.dv_result)
    if state.dv_pending:
        from src.domains.runtime.engine.delivery_verify import (
            pending_recheck_failure_info)
        _failure_info = pending_recheck_failure_info(state.dv_result)
    if state.asb_reason:
        from src.kernel.account_security import block_failure_info
        _failure_info = block_failure_info(state.asb_reason, state.exit_code)
    _failure_info = _merge_engine_anomaly_summary(_failure_info, state.task_errors)
    update_event_complete(state.task["event_seq"], state.status, exit_code=state.exit_code,
                          duration=state.duration,
                          completed_at=datetime.now(timezone.utc).isoformat(),
                          result=state.result_show,
                          structured_output=state.output or None,
                          failure_info=_failure_info,
                          revive_from_timeout_failed=(
                              state.revive_from_timeout_failed and state.status == "completed"),
                          task_id=state.task_id,
                          repo_key=state.task.get("repo_key") or "",
                          issue_id=state.task.get("issue_id") or "")
    if state.status == "completed" and state.task.get("issue_id"):
        try:
            _fold_rep = _consume_fold_terminal_report(state.task, state.status, state.result_text or "")
            state.fold_consumed = True
            if (_fold_rep or {}).get("status") not in (
                    "skipped:no_report", "skipped:not_completed", "skipped:not_coding"):
                log.info(f"Task {state.task_id}: fold-terminal report -> "
                         f"{(_fold_rep or {}).get('status')}")
        except Exception as _fold_e:  # noqa: BLE001 - 兜底失败不回滚任务终态
            log.warning(f"Task {state.task_id}: consume fold-terminal report failed: {_fold_e}")
        _schedule_auto_advance_after_complete(state.task, state.output, state.result_text or "")


def _complete_task_event_finalize(state):
    state.status = "completed" if state.exit_code == 0 else "failed"
    state.fold_consumed = False
    if state.task and state.task.get("event_seq"):
        try:
            _complete_task_event_archive(state)
            _complete_task_event_complete(state)
        except Exception as e:
            log.warning(f"complete_task finalize failed: {e}")


def _complete_task_fold_fallback(state):
    if not state.fold_consumed:
        try:
            _fold_rep = _consume_fold_terminal_report(state.task, state.status, state.result_text or "")
            if (_fold_rep or {}).get("status") not in (
                    "skipped:no_report", "skipped:not_completed", "skipped:not_coding"):
                log.info(f"Task {state.task_id}: fold-terminal report -> "
                         f"{(_fold_rep or {}).get('status')}")
        except Exception as _fold_e:  # noqa: BLE001 - 兜底失败不回滚任务终态
            log.warning(f"Task {state.task_id}: consume fold-terminal report failed: {_fold_e}")


def _complete_task_build_errors(state):
    _err_items = []
    if state.completion_override and state.exit_code == 0:
        from src.domains.runtime.engine.sandbox_setup_retry import parse_task_errors
        _err_items = [e for e in parse_task_errors(_task_errors_json(state.task_id))
                      if e not in (None, "", [])]
        from src.domains.runtime.engine.completion_evidence import completion_error_entry
        _ce_entry = completion_error_entry(state.completion_verdict)
        if _ce_entry and _ce_entry not in _err_items:
            _err_items.append(_ce_entry)
    if state.asb_reason:
        _err_items.append(state.asb_reason)
    if state.premature:
        _err_items.append(
            f"{state.pm} 未检测到收尾记录（actions/conclusion），疑似提前结束；工作可能未完成")
    if (isinstance(state.exit_code, int) and state.exit_code < 0 and state.sig_cause
            and not (state.output_structured and state.output_structured.get("actions")
                     and state.output_structured.get("conclusion"))):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        _err_items.insert(0, build_term_cause_text(
            state.sig_cause, state.exit_code, sandbox_id=state.sig_sandbox_id,
            include_sandbox_id=True))
    _term_extra = []
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, extract_attribution)
        _term_attr = extract_attribution(state.task_errors)
        if _term_attr:
            _te = attribution_entry(_term_attr)
            if _te:
                _term_extra.append(_te)
    except Exception:  # noqa: BLE001 - 归因落库失败不阻断收尾
        pass
    if isinstance(state.term_rd, dict) and state.term_rd.get("entry"):
        _term_extra.append(state.term_rd["entry"])
    if _term_extra:
        _err_items = _term_extra + _err_items
    if state.dv_failed:
        from src.domains.runtime.engine.delivery_verify import delivery_unverified_error_entry
        _err_items.append(
            state.dv_entry or delivery_unverified_error_entry(
                state.dv_result, (state.task or {}).get("skill") or ""))
    elif state.dv_result and state.dv_result.get("pending_recheck"):
        from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
        _err_items.append(pending_recheck_entry(
            state.dv_result, (state.task or {}).get("skill") or ""))
    if state.wd_failed:
        from src.domains.runtime.engine.delivery_verify import (
            codearts_write_denied_error_entry)
        _err_items.append(codearts_write_denied_error_entry(
            state.wd_result, (state.task or {}).get("skill") or ""))
    if state.rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_error_entry)
        _err_items.append(result_validity_error_entry(
            state.rv_result, (state.task or {}).get("skill") or ""))
    # errors 是整列替换：先把库里已写的条目读回来合并——交接闸门写下的 HANDOFF_MISSING
    # 与重派溯源标记 NO_PROGRESS_REQUEUE 都不能被本次结构化错误项挤掉。槽位仍由同一裁剪器约束。
    state.err_kw = {}
    if _err_items:
        from src.domains.runtime.engine.transient_retry import _prune_task_errors
        _prior = _task_errors_json(state.task_id)
        _merged = _prior + [e for e in _err_items if e not in _prior]
        state.err_kw = {"errors": json.dumps(_prune_task_errors(_merged), ensure_ascii=False)}
    # Issue #6026：账号安全策略拦截 → 终态「需人工处理」(blocked)，不得为 completed；
    # 事件侧仍按 failed 归档（失败归因通道不变）。
    # Issue #6405：疑似退化输出同样转 blocked 人工复核；结构损坏/零交付按 failed。


def _complete_task_write_terminal(state):
    from src.domains.runtime.engine.result_validity import OUTCOME_BLOCKED
    _rv_blocked = state.rv_failed and state.rv_outcome == OUTCOME_BLOCKED
    _task_terminal_status = (
        TASK_BLOCKED if (state.asb_reason or _rv_blocked)
        else ("completed" if state.exit_code == 0 else "failed"))
    _category_kw = {}
    if state.rv_failed:
        from src.domains.runtime.engine.result_validity import (
            result_validity_demotion)
        _category_kw["failure_category"] = (
            result_validity_demotion(state.rv_result).get("failure_category") or "")
    update_task_status(state.task_id, _task_terminal_status,
                       exit_code=state.exit_code, result_text=state.result_text or "",
                       usage_json=json.dumps(state.usage or {}), **state.err_kw, **_category_kw)
    # Issue #7026：缺交接自愈终态标记——唯一收口点。errors 整列写入会覆盖本标记，
    # 所以只在终态与 errors 都已落库之后追加；仅成功终态（completed）需要判定，
    # 失败 / blocked / 瞬时重试回队不在此列。
    if _task_terminal_status == "completed" and state.task:
        try:
            from src.domains.runtime.handoff_guard import mark_handoff_recovered
            mark_handoff_recovered(state.task)
        except Exception as _hr:  # noqa: BLE001 - 标记失败只影响可见性，不阻断收尾
            log.warning(f"complete_task: handoff recovered mark failed task={state.task_id}: {_hr}")
    # Issue #4023：任务成功完成即打断「同 issue 连续失败」链（下一轮失败重新计数）。
    if state.exit_code == 0 and state.task:
        try:
            _reset_baseline_failure(state.task.get("issue_id"))
        except Exception as e:
            log.debug(f"complete_task: reset baseline failure chain skipped: {e}")
    _new_sid = (state.usage or {}).get("session_id") or ""
    _done_engine = (state.usage or {}).get("engine") or ""
    if _new_sid:
        try:
            from src.api.session_store import update_issue_session
            if state.task and state.task.get("issue_session_id"):
                update_issue_session(state.task["issue_session_id"], runtime_session_id=_new_sid,
                                     session_engine=_done_engine)
        except Exception as e:
            log.warning(f"complete_task update issue session failed: {e}")


def _complete_task_log_and_backfill(state):
    _t_agent = (state.task or {}).get("agent_type", "")
    _t_repo = (state.task or {}).get("repo_key", "")
    _t_skill = (state.task or {}).get("skill", "")
    _t_issue = (state.task or {}).get("issue_id", "")
    if state.exit_code == 0:
        log.info(f"Task completed: {state.task_id} agent={_t_agent} repo={_t_repo} issue={_t_issue or '-'} skill={_t_skill} exit={state.exit_code} outcome=completed")
    else:
        log.warning(f"Task ended (failed): {state.task_id} agent={_t_agent} repo={_t_repo} issue={_t_issue or '-'} skill={_t_skill} exit={state.exit_code} outcome=failed" + (f" cause={state.sig_cause}" if state.sig_cause else ""))
    if state.task and (state.task.get("agent_type") or "") == "sre" and state.task.get("issue_id"):
        try:
            _backfill_release_subissue_on_complete(state.task, state.exit_code, state.result_text or "")
        except Exception as _se:
            log.warning(f"complete_task production_release backfill failed: {_se}")


def _complete_task_post_hooks(state):
    if (state.exit_code == 0 or state.asb_reason) and state.task and state.task.get("issue_id"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import (
                _post_result_to_issue, _issue_num_from,
                _sync_issue_comments_to_conversation,
                _post_subtask_completion_to_parent, _post_all_subtasks_done,
            )
            from src.kernel.repo_key import from_repo_key
            _issue_id = state.task["issue_id"]
            _issue_num = _issue_num_from(_issue_id)
            _repo = from_repo_key(state.task["repo_key"]) or state.task.get("account") or ""
            _token = _get_task_token(state.task)
            _agent_type = state.task.get("agent_type") or ""
            _repo_key = state.task["repo_key"]
            _result_text = state.result_text or ""
            _post_text = _result_text
            if state.asb_reason:
                _concl = ""
                try:
                    from src.domains.runtime.event_store import parse_agent_output_json as _parse_asb_out
                    _concl = ((_parse_asb_out(_result_text) or {}).get("conclusion") or "")
                except Exception:
                    _concl = ""
                from src.kernel.account_security import block_post_text
                _post_text = block_post_text(state.asb_reason, _concl or _result_text)
            if _agent_type == "issue" and not state.asb_reason:
                try:
                    from src.api.session_store import is_subtask_mode_enabled, set_issue_stage
                    if is_subtask_mode_enabled(_repo_key, _issue_id):
                        set_issue_stage(_repo_key, _issue_id, "pending_review", "issue")
                        log.info(f"Multi-task mode: parent issue {_issue_id} stage=done (subtasks will trigger independently)")
                except Exception as _se:
                    log.warning(f"complete_task multi-task stage=done failed: {_se}")
            if _issue_num and _repo_key:
                try:
                    from src.kernel.token_resolver import TokenResolver, create_action_handler
                    from src.domains.mgmt.public import create_provider_from_repo_key
                    _p = create_provider_from_repo_key(_repo_key)
                    _r = TokenResolver(_p).resolve_config_level(_repo_key)
                    _r.issue_id = _issue_id
                    _h = create_action_handler(_r)
                    if _h:
                        _h.post_issue_comment(_repo_key, _issue_num, _post_text or "任务已完成。", _r, _agent_type)
                    elif _token:
                        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
                        _post_result_to_issue(_repo, _issue_num, _post_text, _token, _agent_type,
                                              agent_result=True, task_id=state.task_id,
                                              seq=state.task.get("event_seq"))

                except Exception as _pe:
                    log.warning(f"complete_task: handler.post_issue_comment failed: {_pe}")
                    if _token:
                        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
                        _post_result_to_issue(_repo, _issue_num, _post_text, _token, _agent_type,
                                              agent_result=True, task_id=state.task_id,
                                              seq=state.task.get("event_seq"))

            if _agent_type == "sre" and _issue_num and _token and not state.asb_reason:
                try:
                    from src.api.session_store import get_parent_issue, get_subtask_issues
                    _parent = get_parent_issue(_repo_key, _issue_id)
                    if _parent:
                        _parent_num = _issue_num_from(_parent)
                        _sub_num = _issue_num
                        if _parent_num and _sub_num and _repo:
                            _post_subtask_completion_to_parent(_repo, _sub_num, _parent_num, _result_text, _token)
                            _subs = get_subtask_issues(_repo_key, _parent)
                            _all_done = all(s.get("stage") == "done" or s.get("issue_id") == _issue_id for s in _subs)
                            if _all_done and len(_subs) > 0:
                                _post_all_subtasks_done(_repo, _parent_num, _subs, _token)
                except Exception as _se:
                    log.warning(f"complete_task subtask post failed: {_se}")
            if _issue_num and _result_text:
                try:
                    from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am
                    with _dl:
                        _c = _rt_db.cursor()
                        _c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                                   (_repo_key, _issue_num))
                        _row = _c.fetchone()
                    if _row and _row[0]:
                        _am(_row[0], "agent", f"[{_agent_type.upper()} Agent] {_result_text[:3000]}")
                except Exception as _se:
                    log.warning(f"complete_task sync to conversation failed: {_se}")
            if _issue_num and _repo and _token and not state.asb_reason:
                try:
                    _sync_issue_comments_to_conversation(_repo_key, _issue_num, _token, _agent_type, _repo)
                except Exception as _se:
                    log.warning(f"complete_task sync issue comments failed: {_se}")
            if _agent_type == "vod" and _result_text and _issue_id and not state.asb_reason:
                try:
                    _handle_vod_recommend_complete(_repo_key, _issue_id, _result_text, state.task_id, state.task, _token)
                except Exception as _se:
                    log.warning(f"complete_task vod recommend handler failed: {_se}")
            if _agent_type == "sre" and _result_text and not state.asb_reason:
                try:
                    from src.domains.runtime.pipeline.event_pipeline import register_sre_deploy_url
                    register_sre_deploy_url(_repo_key, _result_text)
                except Exception as _se:
                    log.warning(f"complete_task sre deploy_url register failed: {_se}")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import register_scene_deploy_url
                    register_scene_deploy_url(_repo_key, _issue_id, _result_text)
                except Exception as _se:
                    log.warning(f"complete_task scene deploy_url register failed: {_se}")
        except Exception as _pe:
            log.warning(f"complete_task post-completion hooks failed: {_pe}")


def _complete_task_observability(state):
    try:
        from src.domains.insight.public import record_task_terminal
        _terminal = "completed" if state.exit_code == 0 else "failed"
        _run_s = -1
        _total_s = -1
        if state.task:
            _now = datetime.now(timezone.utc)
            if state.task.get("started_at"):
                try:
                    _run_s = (_now - datetime.fromisoformat(state.task["started_at"])).total_seconds()
                except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
                    pass
            if state.task.get("created_at"):
                try:
                    _total_s = (_now - datetime.fromisoformat(state.task["created_at"])).total_seconds()
                except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
                    pass
            record_task_terminal(state.task_id, state.task.get("event_type") or state.task.get("agent_type") or "other",
                                 state.task.get("runtime_id", 0), _terminal, _run_s, _total_s)
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event("task:completed" if state.exit_code == 0 else "task:failed",
                               task_id=state.task_id, payload={"exit_code": state.exit_code})
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass


COMPLETE_TASK_STAGE_FUNCS = (
    _complete_task_leak_and_span,
    _complete_task_load_and_guard,
    _complete_task_evidence_and_verdict,
    _complete_task_delivery_verify,
    _complete_task_redispatch_and_provider,
    _complete_task_result_validity_and_health,
    _complete_task_transient_retry,
    _complete_task_event_finalize,
    _complete_task_fold_fallback,
    _complete_task_build_errors,
    _complete_task_write_terminal,
    _complete_task_log_and_backfill,
    _complete_task_post_hooks,
    _complete_task_observability,
)

COMPLETE_TASK_STAGE_HELPERS = (
    _complete_task_event_archive,
    _complete_task_event_complete,
)


_COMPLETE_TASK_ANNOTATIONS = dict(
    task_id=str,
    result_text=str,
    exit_code=int,
    usage=dict | None,
    revive_from_timeout_failed=bool,
    task_errors=list | None,
    task=dict | None,
    pm=str | None,
    premature=bool | None,
    sig_cause=str | None,
    sig_sandbox_id=str | None,
    output_structured=dict | None,
    dv_result=dict | None,
    pre_output=dict | None,
    revive_to_success=bool | None,
    asb_reason=str | None,
    handoff_status=str | None,
    completion_verdict=dict | None,
    completion_override=bool | None,
    dv_failed=bool | None,
    dv_pending=bool | None,
    wd_failed=bool | None,
    wd_result=dict | None,
    rv_result=dict | None,
    rv_outcome=str | None,
    rv_failed=bool | None,
    term_rd=object,
    status=str | None,
    fold_consumed=bool | None,
    output=dict | None,
    duration=float | None,
    result_show=str | None,
    err_kw=dict | None,
)

class CompleteTaskState:
    __slots__ = (
        'task_id',
        'result_text',
        'exit_code',
        'usage',
        'revive_from_timeout_failed',
        'task_errors',
        'task',
        'pm',
        'premature',
        'sig_cause',
        'sig_sandbox_id',
        'output_structured',
        'dv_result',
        'dv_entry',
        'pre_output',
        'revive_to_success',
        'asb_reason',
        'handoff_status',
        'completion_verdict',
        'completion_override',
        'dv_failed',
        'dv_pending',
        'wd_failed',
        'wd_result',
        'rv_result',
        'rv_outcome',
        'rv_failed',
        'term_rd',
        'status',
        'fold_consumed',
        'output',
        'duration',
        'result_show',
        'err_kw',
    )
    __annotations__ = build_annotations(__slots__, _COMPLETE_TASK_ANNOTATIONS)
    __required__ = frozenset({'task_id', 'result_text', 'exit_code', 'usage', 'revive_from_timeout_failed', 'task_errors'})
    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)

def complete_task(task_id, result_text, exit_code=0, usage=None,
                  revive_from_timeout_failed: bool = False, task_errors=None):
    """完成：解析结构化 output → 业务失败检测 → finalize_event_archive → update_event_complete → 终态。

    revive_from_timeout_failed（Issue #1071）：由 service.revive_timeout_task 传入，
    表示这是一次已校验过的「兜底超时判死后迟到结果」复活，允许把事件侧 failed 改判 completed。

    task_errors（Issue #5281）：worker 上报的 turn/stream 级 error 帧（一手失败证据）。
    exit!=0 判定失败时，failure_info.message 取该证据而非 result_text 的进度叙述。

    MR-2（2026-11-05）：task.finish span——从任务行 trace_context 恢复同一 trace；
    覆盖 complete 与 fail 两个终态（fail_task 单独埋同款）。未启用/坏数据 → 零影响。
    """
    state = CompleteTaskState(
        task_id=task_id, result_text=result_text, exit_code=exit_code,
        usage=usage, revive_from_timeout_failed=revive_from_timeout_failed,
        task_errors=task_errors)
    for _stage in COMPLETE_TASK_STAGE_FUNCS:
        _stage_result = _stage(state)
        if _stage_result is _STAGE_STOP:
            return None


def _rollback_on_db_busy(exc) -> None:
    """db-busy 上抛前回滚，避免未提交事务与行锁随连接带出 db_lock（Issue #6864 审查 F2）。

    1205/1213 经 `is_db_busy_error` 判定；非 db-busy 错误不动事务，保持调用方原语义。
    """
    from src.api.exception_handlers import is_db_busy_error
    if not is_db_busy_error(exc):
        return
    try:
        _rt_db.rollback()
    except Exception:  # noqa: BLE001 - 回滚失败不掩盖原始锁错误
        pass


def set_task_signal(task_id: str, signal: str, result_text: str = "") -> bool:
    """条件置双标记之一（stream_ended=worker 隐式 / self_reported=agent 显式）。

    - 仅当标记未置时置 1（重放安全）；置 `self_reported` 时同步写入 result_text（防值丢失）。
    - 返回 True = 本次调用是第一个落该标记的；调用方据此读取另一标记，决定是否 finalize。
    """
    if signal not in ("stream_ended", "self_reported"):
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            with bounded_lock_wait(c):
                if signal == "self_reported":
                    c.execute("UPDATE agent_tasks SET self_reported=1, result_text=? "
                              "WHERE id=? AND self_reported=0", (result_text or "", task_id))
                else:
                    c.execute("UPDATE agent_tasks SET stream_ended=1 WHERE id=? AND stream_ended=0", (task_id,))
                _first = c.rowcount > 0
            _rt_db.commit()
        return _first
    except Exception as e:
        from src.kernel.db_lock_metrics import LockAcquireTimeout
        if isinstance(e, LockAcquireTimeout):
            raise
        from src.api.exception_handlers import is_db_busy_error
        if is_db_busy_error(e):
            _rollback_on_db_busy(e)
            raise
        log.warning(f"set_task_signal({signal}) failed for {task_id}: {e}")
        return False


_finalize_locks_guard = threading.Lock()
_finalize_locks: dict[str, list] = {}


_FINALIZE_LOCK_TIMEOUT_SEC = 30.0


def _acquire_finalize_lock(task_id: str, timeout: float | None = None):
    """按任务取收尾单飞锁；同任务的流收尾必须串行判定。

    worker 补报队列会重放仍在等待 ack 的上报，同一任务可能同时到达两份
    stream-end。两份并发跑交接检测时，一份把任务置终态会让另一份的续跑
    前置条件（status=running）失效，链就只剩告警。这里让后到的一份等先到
    的一份定案，再按新状态判幂等。
    """
    if timeout is None:
        timeout = _FINALIZE_LOCK_TIMEOUT_SEC
    with _finalize_locks_guard:
        slot = _finalize_locks.get(task_id)
        if slot is None:
            slot = _finalize_locks[task_id] = [threading.RLock(), 0]
        slot[1] += 1
        lock = slot[0]
    if not lock.acquire(timeout=timeout):
        _drop_finalize_ref(task_id)
        return None
    return lock


def _drop_finalize_ref(task_id: str) -> None:
    with _finalize_locks_guard:
        slot = _finalize_locks.get(task_id)
        if slot is None:
            return
        slot[1] -= 1
        if slot[1] <= 0:
            _finalize_locks.pop(task_id, None)


def _release_finalize_lock(task_id: str, lock) -> None:
    try:
        lock.release()
    finally:
        _drop_finalize_ref(task_id)


_FINALIZE_DB_LOCK_PREFIX = "grape:finalize:"
#: MySQL GET_LOCK 名上限 64 字符（8.0 手册：Lock names are limited to 64 characters）。
_FINALIZE_DB_LOCK_NAME_HASH_LEN = 40


class _FinalizeClaim:
    """跨进程收尾认领句柄：池外专用连接上取/放 MySQL 命名锁，同一物理会话贯穿。

    为什么不用池化连接：`_rt_db` / `pooled=True` 的域连接在 commit 后把连接还回池，
    会话以 Sleep 驻留下来继续持锁；release 再从池首借出的往往不是那条会话，
    `RELEASE_LOCK` 落空返回 0 → 锁泄漏，续跑后的同一任务再收尾会被自己的旧锁挡掉。
    仓库既有 `_ReplicaLock`（engine/cleanup.py）同法：`pooled=False` 连接持有到本节结束。

    锁名用 task_id 的摘要而不是截断原文：超长 id 截断会撞名，摘要则稳定且落在
    GET_LOCK 的 64 字符上限内。
    """

    def __init__(self, task_id: str):
        self.task_id = str(task_id or "")
        leg = hashlib.sha256(self.task_id.encode("utf-8")).hexdigest()
        self.name = _FINALIZE_DB_LOCK_PREFIX + leg[:_FINALIZE_DB_LOCK_NAME_HASH_LEN]
        self._conn = None
        self._held = False

    def acquire(self) -> bool:
        conn = None
        try:
            from src.kernel import db_registry
            conn = db_registry.new_connection("runtime", autocommit=True, pooled=False)
            cur = conn.cursor()
            cur.execute("SELECT GET_LOCK(?, 0)", (self.name,))
            row = cur.fetchone()
            value = None if row is None else row[0]
            if value is None:
                log.warning(f"finalize claim errored task={self.task_id}: lock query NULL")
                self._close(conn)
                return True
            if int(value) == 1:
                self._conn, self._held = conn, True
                return True
            self._close(conn)
            return False
        except RuntimeError as e:
            log.debug(f"finalize claim unsupported task={self.task_id}: {e}")
            self._close(conn)
            return True
        except Exception as e:  # noqa: BLE001 - 取锁故障不阻断收尾
            log.warning(f"finalize claim failed task={self.task_id}: {e}")
            self._close(conn)
            return True

    def release(self) -> None:
        if self._conn is None:
            return
        try:
            if self._held:
                cur = self._conn.cursor()
                cur.execute("SELECT RELEASE_LOCK(?)", (self.name,))
                row = cur.fetchone()
                if not (row and int(row[0] or 0) == 1):
                    log.warning(f"finalize claim release missed task={self.task_id}: "
                                f"holding session gone, lock dropped with it")
        except Exception as e:  # noqa: BLE001 - 会话已断时锁已自动释放
            log.warning(f"finalize claim release failed task={self.task_id}: {e}")
        finally:
            self._close(self._conn)
            self._conn, self._held = None, False

    @staticmethod
    def _close(conn) -> None:
        if conn is None:
            return
        try:
            conn.close()
        except Exception as e:  # noqa: BLE001
            log.debug(f"finalize claim conn close failed: {e}")


def finalize_by_stream_end(task_id: str, fallback_text: str = "", exit_code: int = 0,
                           usage: dict | None = None, task_errors=None) -> bool:
    """单信号收尾入口：同一任务串行，重复上报幂等返回 False。"""
    task = get_task(task_id)
    if not task:
        return False
    _lock = _acquire_finalize_lock(task_id)
    if _lock is None:
        log.warning(f"finalize_by_stream_end: task {task_id} finalize lock timeout, "
                    f"skip duplicate stream-end")
        return False
    _claim = _FinalizeClaim(task_id)
    if not _claim.acquire():
        _release_finalize_lock(task_id, _lock)
        log.info(f"finalize_by_stream_end: task {task_id} already claimed by another "
                 f"finalize, skip duplicate stream-end")
        return False
    try:
        return _finalize_stream_end_locked(task_id, fallback_text, exit_code, usage, task,
                                           task_errors)
    finally:
        _claim.release()
        _release_finalize_lock(task_id, _lock)


def _finalize_stream_end_locked(task_id: str, fallback_text: str = "", exit_code: int = 0,
                                usage: dict | None = None, task: dict | None = None,
                                task_errors=None) -> bool:
    """单信号收尾（stream-end-finalize-single-signal-design.md）：引擎流结束即任务终态。

    不再区分「自报/普通」技能、不再等双信号；结构化 self_report 只是产物而非闸门：
    - Agent 已显式 self_report 且存了结构化 JSON → 以其为权威结论；
    - 否则回落调用方传入的流/引擎文本。
    complete_task 负责全部落库副作用（事件、结果、回帖、stage、token 延迟失效）。
    已终态 → 幂等返回 False（补挂走 enrich_task_on_late_report）。

    Issue #5281：``task_errors`` 为 worker 上报的 turn/stream 级 error 帧（一手失败
    证据），一并交给 complete_task 写 failure_info，避免失败原因退化成进度叙述。
    """
    if task is None or task.get("status") not in TASK_TERMINAL_STATUSES:
        task = get_task(task_id) or task
    if not task:
        return False
    _st = task.get("status")
    if _st == TASK_TIMEOUT_FAILED:
        return revive_timeout_task(task_id, fallback_text or "", exit_code, usage=usage or {})
    if _st in TASK_TERMINAL_STATUSES:
        return False
    try:
        from src.domains.runtime.handoff_guard import resume_pending
        if resume_pending(task):
            log.info(f"finalize_by_stream_end: task {task_id} awaits handoff resume, "
                     f"skip stale stream-end (status={_st})")
            return False
    except Exception as _rp:  # noqa: BLE001 - 守卫失败不阻断正常收尾
        log.debug(f"finalize resume_pending guard skipped task={task_id}: {_rp}")
    _failed_run = False
    if isinstance(exit_code, int) and exit_code != 0:
        _structured_ok = False
        try:
            from src.domains.runtime.event_store import parse_agent_output_json as _poj

            for _cand in (((task.get("result_text") or "")
                           if task.get("self_reported") == 1 else ""),
                          (fallback_text or "")):
                _o = _poj(_cand)
                if _o and _o.get("actions") and _o.get("conclusion"):
                    _structured_ok = True
                    break
        except Exception:  # noqa: BLE001 - 解析失败按失败运行处理（不放宽到闸门）
            _structured_ok = False
        if not _structured_ok:
            _failed_run = True
            log.info(f"finalize_by_stream_end: task {task_id} ended exit_code={exit_code} "
                     f"without structured output, skip handoff gate (failed run)")
    try:
        from src.domains.runtime import handoff_guard as _hg
        if _failed_run:
            _rep = {"status": _hg.STATUS_NOT_REQUIRED, "reason": "run_failed"}
        else:
            _rep = _hg.check_task_handoff(task)
        if _rep.get("status") == _hg.STATUS_MISSING:
            _miss = _hg.register_missing_handoff(task, alert_at=1) or {}
            _sent = False
            if (_miss.get("attempt") or 0) == 1:
                _resume = _hg.resume_missing_handoff(
                    task, dict(_rep, attempt=1), source="stream_end") or {}
                try:
                    from src.kernel.handoff_metrics import observe_resume

                    observe_resume("started" if _resume.get("started")
                                   else (_resume.get("reason") or "skipped"))
                except Exception:  # noqa: BLE001 - 指标失败不影响收尾
                    pass
                if _resume.get("started"):
                    log.info(f"finalize_by_stream_end: task {task_id} requeued for "
                             f"handoff resume (node={_rep.get('node')})")
                    return False
                _miss["should_alert"] = True
            if _miss.get("should_alert"):
                _sent = bool(_hg.notify_missing_handoff(
                    task, dict(_rep, attempt=_miss.get("attempt") or 0)))
                if _sent:
                    _hg.mark_alerted(task, _miss.get("attempt") or 0)
            try:
                from src.kernel.handoff_metrics import observe_alert, observe_check

                observe_check(_hg.STATUS_MISSING)
                observe_alert("sent" if _sent else "deferred")
            except Exception:  # noqa: BLE001 - 指标失败不影响收尾
                pass
            log.info(f"finalize_by_stream_end: task {task_id} completes with missing handoff "
                     f"(attempt={_miss.get('attempt')}, "
                     f"should_alert={_miss.get('should_alert')}, "
                     f"notified={_sent}, node={_rep.get('node')})")
    except Exception as e:  # noqa: BLE001 - 闸门异常不得阻断正常收尾
        log.warning(f"finalize_by_stream_end: handoff gate skipped task={task_id}: {e}")
    result_text = fallback_text or ""
    if task.get("self_reported") == 1 and task.get("result_text"):
        _stored = task.get("result_text") or ""
        try:
            import json as _j
            _d = _j.loads(_stored)
            if isinstance(_d, dict) and (_d.get("actions") or _d.get("conclusion")):
                result_text = _stored
        except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
            pass
    complete_task(task_id, result_text, exit_code, usage=usage or {},
                  task_errors=task_errors)
    return True


def _is_pending_self_report_timeout(task: dict) -> bool:
    """判死来源是否为「兜底超时」（sweep），而不是业务失败。

    Issue #1071：复活是窄口子，来源必须钉死——
    - 新行：sweep 写 errors 首元素 {"error_code": "PENDING_SELF_REPORT_TIMEOUT"}；
    - 存量行（改动前判死）：没有 error_code 标记，按 sweep 写死的判死文案兜底识别。
    业务失败（failed）永远走不到这里，2026-08-24 seq#2488 的「失败被成功覆盖」竞态不重开。
    """
    _errs = str(task.get("errors") or "")
    if not _errs:
        return False
    if TIMEOUT_SOURCE_MARKER in _errs:
        return True
    return ("内未自报完成/失败" in _errs) or ("pending_self_report 超时" in _errs)


def revive_timeout_task(task_id, result_text: str = "", exit_code: int = 0,
                        usage: dict | None = None) -> bool:
    """Issue #1071（P2）：迟到结果回收——判死后才回来的结构化结论不再永久丢弃。

    准入（全部满足才复活，任一不满足返回 False 并记原因）：
    1. 任务态 = timeout_failed（其它终态一律不动）；
    2. 从未复活过（revived_at 为空）——只复活一次，防反复重放刷状态；
    3. 判死时刻在 TIMEOUT_REVIVE_WINDOW_SECONDS 内（默认 30 分钟）；
    4. 判死来源是兜底超时（见 _is_pending_self_report_timeout），不是业务失败；
    5. 迟到结果含完整结构化产出（actions + conclusion），与 complete_task 既有判据一致。

    通过后：状态回 running（清 completed_at/exit_code，落 revived_at）→ 交给 complete_task
    走完整收尾（事件归档/事件改判/回帖/stage），事件侧 failed→completed 由
    update_event_complete(revive_from_timeout_failed=True) 这一个窄口子放行。
    """
    task = get_task(task_id)
    if not task or task.get("status") != TASK_TIMEOUT_FAILED:
        return False
    if task.get("revived_at"):
        log.info(f"revive skipped: task {task_id} already revived at {task['revived_at']}")
        return False
    from src.domains.runtime.event_store import parse_agent_output_json
    _out = parse_agent_output_json(result_text or "")
    if not (_out and _out.get("actions") and _out.get("conclusion")):
        log.info(f"revive skipped: task {task_id} late result has no complete structured output")
        return False
    if not _is_pending_self_report_timeout(task):
        log.info(f"revive skipped: task {task_id} was not failed by the timeout sweep "
                 f"(business failure stays failed)")
        return False
    _dead_at = _epoch_of(task.get("completed_at"))
    if _dead_at is not None:
        _age = datetime.now(timezone.utc).timestamp() - _dead_at
        if _age > TIMEOUT_REVIVE_WINDOW_SECONDS:
            log.info(f"revive skipped: task {task_id} judged {_age:.0f}s ago "
                     f"(window={TIMEOUT_REVIVE_WINDOW_SECONDS}s)")
            return False
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE agent_tasks SET status='running', completed_at=NULL, exit_code=NULL, "
            "revived_at=? WHERE id=? AND status='timeout_failed' "
            "AND (revived_at IS NULL OR revived_at='')",
            (datetime.now(timezone.utc).isoformat(), task_id)
        )
        _ok = c.rowcount > 0
        _rt_db.commit()
    if not _ok:
        log.info(f"revive skipped: task {task_id} changed state concurrently")
        return False
    log.info(f"timeout revive: task {task_id} timeout_failed -> running "
             f"(late structured result, re-finalizing)")
    complete_task(task_id, result_text or "", 0 if exit_code is None else exit_code,
                  usage=usage or {}, revive_from_timeout_failed=True)
    return True


def enrich_task_on_late_report(task_id: str, result_text: str = "") -> str:
    """单信号下「流结束后才到达的显式 self_report」幂等补挂（宽限窗内，token 仍有效）。

    返回：attached（completed 补挂结构化）/ promoted（failed 占位提升 completed）/ already / noop。
    守卫：仅本任务、仅结构化结论、仅未落库的缺位；failed 提升仅限「no-output 占位失败」
    （exit_code in (0, NULL)），真实 crash（exit_code!=0）不提升。
    只改结果存储（task/event 的 structured_output/result），不重放任何副作用（评论/回帖）。

    Issue #4440 复审 Spec 2：failed 占位提升 completed 也是成功通道，须经统一交付核实；
    无关联 PR / 查询失败 → 不提升（保持 failed）并落 CODING_DELIVERY_UNVERIFIED。
    """
    task = get_task(task_id)
    if not task:
        return "noop"
    status = task.get("status") or ""
    if status not in ("completed", "failed") or task.get("self_reported") != 1:
        return "noop"
    _raw = result_text or (task.get("result_text") or "")
    structured = None
    try:
        import json as _j
        _d = _j.loads(_raw)
        if isinstance(_d, dict) and (_d.get("actions") or _d.get("conclusion")):
            structured = _raw
    except Exception:
        structured = None
    if structured is None:
        return "noop"

    _event_seq = task.get("event_seq")
    if status == "completed":
        if _event_seq:
            # 已落 event 结构化 → 幂等 already
            try:
                with db_lock:
                    _r = _rt_db.cursor().execute(
                        "SELECT structured_output FROM events WHERE seq=?", (_event_seq,)).fetchone()
                if _r and (_r[0] or "").strip() not in ("", "null"):
                    return "already"
            except Exception as _swallow_e:
                log.warning(f"enrich_task_on_late_report: swallowed exception: {_swallow_e}")
                _record_swallowed("service.enrich_task_on_late_report")
            _set_task_late_result(task_id, task, structured, status="completed")
            return "attached"
        return "already"
    if task.get("exit_code") not in (0, None):
        return "already"
    from src.domains.runtime.engine.delivery_verify import (
        delivery_unverified_error_entry, is_a2a_entered, is_delivery_unverified,
        verify_coding_delivery_safe)
    _dv = verify_coding_delivery_safe(
        task.get("repo_key") or "", task.get("issue_id") or "",
        task.get("agent_type") or "", task.get("skill") or "",
        is_a2a_entered(task.get("event_type")))
    if is_delivery_unverified(_dv):
        try:
            from src.domains.runtime.engine.transient_retry import _append_task_error
            _append_task_error(
                task_id, delivery_unverified_error_entry(_dv, task.get("skill") or ""))
        except Exception as e:
            log.warning(f"enrich late report: record delivery unverified failed for "
                        f"{task_id}: {e}")
        log.warning(f"enrich late report: task {task_id} promotion blocked by delivery "
                    f"verify (code={_dv.get('code')}), keep failed")
        return "blocked"
    if _dv and _dv.get("pending_recheck"):
        try:
            from src.domains.runtime.engine.delivery_verify import pending_recheck_entry
            from src.domains.runtime.engine.transient_retry import _append_task_error
            _append_task_error(
                task_id, pending_recheck_entry(_dv, task.get("skill") or ""))
        except Exception as e:
            log.warning(f"enrich late report: record pending recheck failed for "
                        f"{task_id}: {e}")
    _set_task_late_result(task_id, task, structured, status="completed")
    return "promoted"


def _set_task_late_result(task_id: str, task: dict, result_text: str, status: str):
    """补挂/提升：更新 agent_tasks 与关联 event 的结果存储（无副作用重放）。"""
    _now_iso = datetime.now(timezone.utc).isoformat()
    _event_seq = task.get("event_seq") or 0
    _task_repo = task.get("repo_key") or ""
    _task_issue = task.get("issue_id") or ""
    from src.kernel.lock_instrument import event_lock
    from src.domains.runtime.event_store import _event_owner_mismatch
    with db_lock, event_lock(_event_seq):
        c = _rt_db.cursor()
        if _event_seq and _task_repo and _task_issue:
            c.execute("SELECT repo_key, issue_id FROM events WHERE seq=?", (_event_seq,))
            _ev_row = c.fetchone()
            if _ev_row and _event_owner_mismatch(
                    _ev_row[0], _ev_row[1], _task_repo, _task_issue):
                log.warning(
                    f"task {task_id} late self-report ownership mismatch — "
                    f"event seq={_event_seq} actual repo={_ev_row[0] or ''} "
                    f"issue={_ev_row[1] or ''}, expected repo={_task_repo} "
                    f"issue={_task_issue}; reject {status} write (Issue #6409)")
                return
        try:
            with bounded_lock_wait(c):
                c.execute(
                    "UPDATE agent_tasks SET status=?, result_text=?, exit_code=CASE WHEN ?='completed' THEN 0 ELSE exit_code END, "
                    "completed_at=? WHERE id=? AND status IN ('completed','failed')",
                    (status, result_text, status, _now_iso, task_id))
                if _event_seq:
                    c.execute(
                        "UPDATE events SET status=?, structured_output=?, result=?, completed_at=? WHERE seq=?",
                        (status, result_text, result_text, _now_iso, _event_seq))
        except Exception as _e:
            _rollback_on_db_busy(_e)
            raise
        _rt_db.commit()
    try:
        from src.kernel.auth_sdk.leak_guard import scan_task_output
        _lk = scan_task_output(result_text, session_key=str(task_id),
                               source="late self-report")
        if _lk.get("hits"):
            try:
                from src.domains.runtime.engine.auth_metrics import record_token_leak
                record_token_leak("revoked" if _lk.get("revoked") else "unverified")
            except Exception:  # noqa: BLE001 - 指标失败不影响收尾
                pass
    except Exception as _lke:  # noqa: BLE001 - 检查失败不阻断收尾
        log.warning(f"late self-report: leak scan failed task={task_id}: {_lke}")
    log.info(f"task {task_id} late self-report: {status} + structured attached (enrich)")


def overwrite_task_result(task_id: str, result_text: str, expected_result_text: str = "") -> str:
    """Issue #3604：self-report 冲正——CAS 覆盖终态任务的 result_text 与关联 event 结果。

    - 守卫：仅 completed/failed 可覆盖；expected_result_text 必须与当前
      agent_tasks.result_text 完全一致（CAS，并发双写互踩时后到者冲突）。
    - 只改结果存储（agent_tasks.result_text + events.structured_output/result），
      不重放任何副作用（评论/回帖/stage/token 失效），不改 status/completed_at。
    - 返回 overwritten / conflict。
    """
    with db_lock:
        c = _rt_db.cursor()
        c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
        _row = c.fetchone()
        _event_seq = _row[0] if _row else None
        try:
            with bounded_lock_wait(c):
                c.execute(
                    "UPDATE agent_tasks SET result_text=? WHERE id=? "
                    "AND status IN ('completed','failed') AND result_text=?",
                    (result_text or "", task_id, expected_result_text or ""))
                _ok = c.rowcount > 0
                if _ok and _event_seq:
                    c.execute(
                        "UPDATE events SET structured_output=?, result=? WHERE seq=?",
                        (result_text or "", result_text or "", _event_seq))
        except Exception as _e:
            _rollback_on_db_busy(_e)
            raise
        _rt_db.commit()
    if _ok:
        try:
            from src.kernel.auth_sdk.leak_guard import scan_task_output
            scan_task_output(result_text, session_key=str(task_id),
                             source="result overwrite")
        except Exception as _lko:  # noqa: BLE001 - 检查失败不阻断冲正
            log.warning(f"overwrite_task_result: leak scan failed task={task_id}: {_lko}")
        log.info(f"task {task_id} self-report result overwritten via CAS (storage-only, no side effects)")
    else:
        log.info(f"task {task_id} self-report overwrite conflict (status or expected_result_text mismatch)")
    return "overwritten" if _ok else "conflict"


def _handle_vod_recommend_complete(repo_key: str, issue_id: str, result_text: str,
                                   task_id: str, task: dict, repo_gitcode_token: str = ""):
    """VOD 智能推荐完成处理：解析 scene_id → 持久化 → 重派 VOD。

    remote worker 模式下 _execute_agent 不执行，此函数在 complete_task 中补触发，
    与 _execute_agent_inner 中的逻辑等价（event_pipeline.py L2261-2310）。
    """
    import re as _re
    _task_prompt = ""
    try:
        from src.kernel.session_manager import db as _rdb, db_lock as _rdb_lock
        with _rdb_lock:
            c = _rt_db.cursor()
            c.execute("SELECT prompt FROM agent_tasks WHERE id=?", (task_id,))
            _trow = c.fetchone()
            _task_prompt = _trow[0] if _trow else ""
    except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
        pass
    if not (_task_prompt and "智能推荐器" in _task_prompt and "{{SKILL_DIR}}" not in _task_prompt):
        return

    _rec_scene = ""
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        _scene_out = parse_agent_output_json(result_text) or {}
        _rec_scene = _scene_out.get("scene_id", "") or ""
    except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
        pass
    if not _rec_scene:
        _m_rec = _re.search(r'"scene_id"\s*:\s*"([^"]*)"', result_text)
        _rec_scene = _m_rec.group(1) if _m_rec else ""

    if not _rec_scene:
        log.info(f"VOD recommend: no scene_id for {issue_id}, pipeline terminated")
        return

    from src.api.session_store import set_issue_scene
    from src.domains.runtime.engine.engine_select import _repo_user_id
    from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
    _vod_issue_creator = ""
    try:
        from src.kernel.session_manager import db as _evdb, db_lock as _evdb_lock
        with _evdb_lock:
            _ec = _rt_db.cursor()
            _ec.execute(
                "SELECT actor FROM events WHERE repo_key=? AND issue_id=? AND actor!='' "
                "ORDER BY seq ASC LIMIT 1",
                (repo_key, issue_id))
            _erow = _ec.fetchone()
            if _erow:
                _vod_issue_creator = _erow[0] or ""
    except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
        pass
    _vod_uid = resolve_scene_owner_uid(
        repo_key, _rec_scene, candidates=(_vod_issue_creator,),
        preferred_uid=_repo_user_id(repo_key, issue_creator=_vod_issue_creator)) or None
    set_issue_scene(repo_key, issue_id, _rec_scene, scene_user_id=_vod_uid)
    log.info(f"VOD recommend: scene_id={_rec_scene} set for {issue_id} uid={_vod_uid or 'preserve'}")

    from src.domains.mgmt.pipeline_config import get_first_node, get_pipeline_config
    _vod_node = get_first_node(_rec_scene, repo_key=repo_key)
    if not _vod_node:
        _pcfg = get_pipeline_config(_rec_scene, repo_key=repo_key)
        _nodes = (_pcfg or {}).get("nodes", [])
        if _nodes:
            _vod_node = _nodes[0]
    if not _vod_node:
        log.warning(f"VOD recommend: no vod node for scene={_rec_scene}, skip redispatch")
        return

    _vod_skill = _vod_node.get("skill", "vod")

    _issue_num = str(issue_id).lstrip("#")
    _evt = {
        "repository": task.get("account") or "",
        "issue_id": issue_id,
        "payload": {"issue_number": _issue_num,
                    "issue": {"number": native_issue_number(_issue_num) if is_native_issue_ident(_issue_num) else _issue_num}},
    }
    _runtime_id = task.get("runtime_id") or 0
    try:
        from src.domains.mgmt.public import get_all_bot_usernames
        _evt["_bot_opened"] = _vod_issue_creator in (get_all_bot_usernames() or [])
    except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
        pass
    from src.domains.runtime.pipeline.event_pipeline import _redispatch_vod_after_recommend
    _role = _redispatch_vod_after_recommend(repo_key, issue_id, _vod_skill, _evt, _runtime_id)
    if _role:
        log.info(f"VOD recommend: redispatch role={_role} for {issue_id}")


def _fetch_issue_comments(repo_key: str, repo: str, issue_num: str, token: str) -> list:
    """查询 issue 已有评论列表（按卡驱动平台路由）。

    Issue #372 R10 P2-1: fail_task 发"Token 已过期"回帖前去重用。
    D29/S49 follow-up：读取统一走 event_pipeline 的卡驱动 helper
    （github/gitcode/gitee/gitlab 同一条代码路径；原 "github 否则 gitcode v5"
    二分会让 gitee/gitlab 仓读不到评论）。
    返回评论 dict 列表（每项含 body 字段），失败返回空列表。
    """
    try:
        from src.domains.runtime.pipeline.event_pipeline import _list_issue_comments_card
        return _list_issue_comments_card(repo_key, repo, issue_num, token)
    except Exception:
        return []


def _task_created_key(value):
    """created_at 归一键（比较用），返回 (可解析标志, epoch 秒, 原串)。

    历史上 agent_tasks.created_at 有 ISO 带时区（`2026-10-19T09:42:07.12+00:00`）与
    本地 `YYYY-MM-DD HH:MM:SS` 两种写法，字符串直接比较会在混写时误判。
    统一成同构三元组：可解析的恒大于不可解析的，同组内按时间戳比较，避免混类型比较。
    """
    _v = (value or "").strip()
    if not _v:
        return (0, 0.0, "")
    try:
        _dt = datetime.fromisoformat(_v.replace(" ", "T"))
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        return (1, _dt.timestamp(), _v)
    except Exception:
        return (0, 0.0, _v)


def _task_errors_json(task_id):
    """读取 agent_tasks.errors 的 JSON 列表（异常回退空列表）。"""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
        if row and row[0]:
            try:
                v = json.loads(row[0])
                return v if isinstance(v, list) else [str(v)]
            except Exception:
                return [str(row[0])]
    except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
        pass
    return []


def _task_elapsed_ms(task) -> int | None:
    """任务 started_at → completed_at（或当前）耗时毫秒；无法解析返回 None。"""
    if not isinstance(task, dict):
        return None
    try:
        from datetime import datetime, timezone

        def _dt(v):
            if not v:
                return None
            _v = datetime.fromisoformat(str(v))
            if _v.tzinfo is None:
                _v = _v.replace(tzinfo=timezone.utc)
            return _v

        _start = _dt(task.get("started_at") or task.get("created_at"))
        if not _start:
            return None
        _end = _dt(task.get("completed_at")) or datetime.now(timezone.utc)
        _ms = max(0, int((_end - _start).total_seconds() * 1000))
        return _ms if _ms <= 24 * 3600 * 1000 else None
    except Exception:
        return None


def _strip_task_diagnostics(errors_raw):
    """去掉 agent_tasks.errors 里 diagnostic=True 的条目（#2790 token 诊断等）。

    `errors` 既是诊断通道又是失败原因来源：诊断条目不得抢占 fail 兜底的「真实原因」。
    解析失败/非 JSON → 原样返回（保持历史兼容）。
    """
    _raw = str(errors_raw or "")
    if not _raw.lstrip().startswith("["):
        return errors_raw
    try:
        _vals = json.loads(_raw)
    except Exception:
        return errors_raw
    if not isinstance(_vals, list):
        return errors_raw
    _kept = [e for e in _vals if not (isinstance(e, dict) and e.get("diagnostic"))]
    return json.dumps(_kept, ensure_ascii=False) if _kept else ""


def friendly_failure_hint(task: dict | None) -> tuple[str, str]:
    """失败任务 → (发生了什么, 下一步行动) 的友好提示（chat-remote-failure-hint-design §2.2）。

    纯判定、无副作用、不写库；输入 `get_task` 的行 dict。
    输入为空 / 未命中任何分类 → 兜底「原始原因截断 + 参考任务详情/worker 日志」，
    严禁返回空文案（避免再次出现「查询失败: 」空尾）。
    """
    if not task:
        return "任务不存在或已被清理", "请重新发起对话重试"
    _errors = _strip_task_diagnostics(task.get("errors") or "")
    _result = task.get("result_text") or ""
    _stderr = task.get("stderr") or ""
    _exit = task.get("exit_code")
    _haystack = " ".join(str(x) for x in [_errors, _result, _stderr])
    if "NO_TOKEN_AVAILABLE" in _haystack or "no token available" in _haystack:
        return "仓库未配置可用凭据", "请检查仓库的机器人/token 配置后重试"
    for _code, _msg in _R16_ERROR_MESSAGES.items():
        if _code in _haystack:
            return "登录/授权状态失效（%s）" % _msg, "请重新授权后重试"
    try:
        from src.domains.runtime.engine.model_failure import (
            CATEGORY_NETWORK, CATEGORY_QUOTA, CATEGORY_TIMEOUT,
            classify_model_failure, format_user_message, log_failure)
        _mf = classify_model_failure(_haystack, _exit, has_output=bool(_result.strip()))
        if _mf.get("category") in (CATEGORY_QUOTA, CATEGORY_TIMEOUT, CATEGORY_NETWORK):
            _attempts = 0
            try:
                _parsed = json.loads(_errors) if str(_errors or "").lstrip().startswith("[") else []
                if isinstance(_parsed, list):
                    _attempts = sum(
                        1 for e in _parsed
                        if isinstance(e, dict)
                        and e.get("error_code") in ("TRANSIENT_RETRY", "TRANSIENT_RETRY_EXHAUSTED"))
            except Exception:
                _attempts = 0
            _can_resume = not any(
                _m in _haystack.lower() for _m in
                ("session not found", "retrying without session", "session lost"))
            _model = str(task.get("engine_name_snapshot") or task.get("runtime_name") or "")
            _elapsed_ms = _task_elapsed_ms(task)
            log_failure(_mf, session_id=str(task.get("agent_session_id") or task.get("id") or ""),
                        model=_model, elapsed_ms=_elapsed_ms, attempts=_attempts,
                        source="friendly_failure_hint")
            from src.kernel.config import GRAPE_TRANSIENT_RETRY_MAX as _RETRY_MAX
            _hint = format_user_message(
                _mf, attempts=_attempts,
                max_retries=(_RETRY_MAX if _attempts else 0),
                elapsed_ms=_elapsed_ms, model=_model, can_resume=_can_resume)
            _action = {
                CATEGORY_QUOTA: "请在「自定义模型」配置自有 API-Key 后重试，或等待额度刷新",
                CATEGORY_TIMEOUT: "请稍后重试，或简化问题后重发；同一会话可继续追问",
                CATEGORY_NETWORK: "请检查网络后重试；同一会话可继续追问",
            }[_mf["category"]]
            if not _can_resume:
                _hint += "原会话上下文已失效，无法从断点续跑，已尝试开启新会话。"
                _action = "请重新发起对话；若仍失败请参考任务详情或 worker 日志排障"
            return _hint, _action
    except Exception as _mfe:
        log.warning(f"friendly_failure_hint: model failure classify failed: {_mfe}")
    _eng_cli_markers = ("engine exit_code", "SQLiteError", "no such column", "databaseMigrations",
                        "localMigrations", "migration", "cli not found", "exit_code=")
    if any(_m in _haystack.lower() or _m in _haystack for _m in _eng_cli_markers):
        _detail = ""
        if _exit is not None:
            _detail = f"（exit_code={_exit}）"
        return (f"引擎执行异常{_detail}：本地引擎 CLI 可能损坏或与数据版本不兼容",
                "请检查所选 worker 上的引擎是否正常，或更换引擎后重试")
    if (_exit is not None and (str(_exit).startswith("-") or int(_exit or 0) < 0)) \
            or "timed out" in _haystack.lower() or "timeout" in _haystack.lower() \
            or "超时" in _haystack:
        return "任务执行超时", "请稍后重试，或简化问题后重发"
    _raw = ""
    for _src in (_errors, _result, _stderr):
        if _src:
            _raw = str(_src)
            break
    _raw = " ".join(_raw.split())[:200]
    if not _raw:
        _raw = "引擎未报告具体错误信息"
    return f"执行失败：{_raw}", "请参考任务详情或 worker 日志排障"


_BASELINE_REPEAT_THRESHOLD_DEFAULT = 3
_BASELINE_REPEAT_WINDOW_DEFAULT_SECONDS = 3600.0
_GENERIC_FAILURE_LOG_LIMIT_DEFAULT = 500
_BASELINE_ESCALATE_THRESHOLD_DEFAULT = 2
_baseline_failure_state = {}
_baseline_failure_lock = threading.Lock()


def _baseline_repeat_threshold() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_BASELINE_REPEAT_THRESHOLD", "") or
                          _BASELINE_REPEAT_THRESHOLD_DEFAULT))
    except Exception:
        return _BASELINE_REPEAT_THRESHOLD_DEFAULT


def _baseline_repeat_window_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_BASELINE_REPEAT_WINDOW_SECONDS", "") or
                              _BASELINE_REPEAT_WINDOW_DEFAULT_SECONDS))
    except Exception:
        return _BASELINE_REPEAT_WINDOW_DEFAULT_SECONDS


def _baseline_escalate_threshold() -> int:
    """#4410：同 Issue 连续同因失败升级人工的阈值（默认 2，`GRAPE_BASELINE_ESCALATE_THRESHOLD`）。"""
    try:
        return max(1, int(os.environ.get("GRAPE_BASELINE_ESCALATE_THRESHOLD", "") or
                          _BASELINE_ESCALATE_THRESHOLD_DEFAULT))
    except (TypeError, ValueError):
        return _BASELINE_ESCALATE_THRESHOLD_DEFAULT


def _baseline_escalate_enabled() -> bool:
    """#4410：升级动作总开关（`GRAPE_BASELINE_ESCALATE`，默认开；0/false/no/off 关闭）。"""
    raw = str(os.environ.get("GRAPE_BASELINE_ESCALATE", "1") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _generic_failure_log_limit() -> int:
    try:
        return max(400, int(os.environ.get("GRAPE_FAILURE_LOG_LIMIT", "") or
                            _GENERIC_FAILURE_LOG_LIMIT_DEFAULT))
    except Exception:
        return _GENERIC_FAILURE_LOG_LIMIT_DEFAULT


def _format_failure_error(error):
    """失败日志文本 + 结构化字段（Issue #4023）。

    - WorkspaceBaselineError 对象 → format_one_line() / to_dict()（同源、不截断）；
    - worker 上报字符串（client.fail 只回传 str(error)）→ 识别基线前缀原样保留，
      并按 key=value 还原结构化字段；
    - 其他异常 → 放宽上限，超限追加 `…(truncated N chars)`。

    返回 (log_text, structured|None)。
    """
    from src.domains.runtime.engine.repogit import (
        WorkspaceBaselineError, parse_baseline_error_text,
    )
    if isinstance(error, WorkspaceBaselineError):
        return error.format_one_line(), error.to_dict()
    text = str(error or "")
    fields = parse_baseline_error_text(text)
    if fields:
        return text, fields
    limit = _generic_failure_log_limit()
    if len(text) > limit:
        return f"{text[:limit]}…(truncated {len(text) - limit} chars)", None
    return text, None


def _baseline_issue_key(issue) -> str:
    """失败打点/重置统一用的 issue key（去掉入队侧 `#` 前缀，两侧归一后可比）。"""
    return str(issue or "-").strip().lstrip("#") or "-"


_BASELINE_ESCALATED_MARKER = "BASELINE_FAILURE_ESCALATED"
_PERSISTED_BASELINE_SCAN_LIMIT = 500


def _parse_task_ts(value) -> float:
    """agent_tasks 时间列 → epoch 秒（兼容 ISO 带时区与 sqlite 'YYYY-MM-DD HH:MM:SS'）。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            continue
    return 0.0


def _errors_has_code(errors_raw, code: str, reason: str = "") -> bool:
    """agent_tasks.errors（JSON 列表或原文）是否含指定 error_code。

    ``reason`` 非空时按错误 JSON 的 ``reason`` 字段过滤（#5325 复审：持久化侧须与
    进程内「同因」判据一致，避免不同根因被合并累计过早熔断）。字符串条目按
    ``parse_baseline_error_text`` 还原 reason；无法确认原因时不命中。
    """
    if not code:
        return False
    vals = errors_raw
    if isinstance(errors_raw, str):
        try:
            vals = json.loads(errors_raw)
        except Exception:
            if code not in errors_raw:
                return False
            if not reason:
                return True
            from src.domains.runtime.engine.repogit import parse_baseline_error_text
            return str(parse_baseline_error_text(errors_raw).get("reason") or "") == reason
    if not isinstance(vals, list):
        vals = [str(vals or "")]
    for entry in vals:
        if isinstance(entry, dict):
            if str(entry.get("error_code") or "") != code:
                continue
            if not reason or str(entry.get("reason") or "") == reason:
                return True
        elif isinstance(entry, str) and code in entry:
            if not reason:
                return True
            from src.domains.runtime.engine.repogit import parse_baseline_error_text
            if str(parse_baseline_error_text(entry).get("reason") or "") == reason:
                return True
    return False


def _persisted_baseline_failure_stats(repo_key: str, issue, error_type: str,
                                      window: float, reason: str = "") -> dict | None:
    """从持久化失败记录统计窗口内同 repo+issue+error_type 失败次数。

    成功完成任务（status=completed）作为「连续链」截断：只统计其完成时间之后的
    失败，进程重启/换设备后仍按同一 DB 口径累计。返回 None = 持久化面不可用，
    调用方回退进程内计数。
    """
    if not repo_key:
        return None
    issue_key = _baseline_issue_key(issue)
    if issue_key == "-" or not error_type:
        return None
    now = time.time()
    window_start = now - window
    try:
        # 只读扫描走独立读游标（多库拓扑锁外连接），不持进程级 db_lock 做批量读。
        with _rt_read_ctx() as c:
            c.execute(
                "SELECT id, created_at, completed_at, status, errors FROM agent_tasks "
                "WHERE repo_key=? AND issue_id IN (?, ?) "
                "ORDER BY created_at DESC LIMIT ?",
                (repo_key, issue_key, f"#{issue_key}",
                 _PERSISTED_BASELINE_SCAN_LIMIT))
            rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"baseline breaker: persisted failure query failed repo={repo_key} "
                    f"issue=#{issue_key}: {e}")
        return None
    success_at = 0.0
    parsed = []
    for row in rows:
        created_at = _parse_task_ts(row[1])
        completed_at = _parse_task_ts(row[2])
        status = str(row[3] or "")
        errors_raw = row[4]
        parsed.append((str(row[0] or ""), created_at, status, errors_raw))
        if status == "completed":
            done = completed_at or created_at
            if done > success_at:
                success_at = done
    count = 0
    first_at = 0.0
    last_at = 0.0
    escalated = False
    seen = set()
    for tid, created_at, status, errors_raw in parsed:
        if status not in ("failed", "timeout_failed", "blocked", "cancelled"):
            continue
        if created_at < window_start:
            continue
        if success_at and created_at <= success_at:
            continue
        if not _errors_has_code(errors_raw, error_type, reason):
            continue
        if tid in seen:
            continue
        seen.add(tid)
        count += 1
        first_at = created_at if not first_at else min(first_at, created_at)
        last_at = max(last_at, created_at)
        if _errors_has_code(errors_raw, _BASELINE_ESCALATED_MARKER):
            escalated = True
    return {"count": count, "first_at": first_at or now,
            "last_at": last_at or now, "escalated": escalated}


def _append_task_error_marker(task_id: str, code: str,
                              message: str = "baseline failure breaker escalated once") -> str:
    """把标记写入该失败任务的 errors，作为跨进程/跨设备「本链已升级/已通知」凭据。"""
    if not task_id:
        return "no_task"
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            errs = []
            if row and row[0]:
                try:
                    errs = json.loads(row[0])
                    if not isinstance(errs, list):
                        errs = [str(errs)]
                except Exception:
                    errs = [str(row[0])]
            if any(isinstance(e, dict) and e.get("error_code") == code for e in errs):
                return "present"
            errs.append({"error_code": code, "message": message})
            errs = errs[:1] + errs[1:][-4:] if len(errs) > 5 else errs
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(errs), task_id))
            _rt_db.commit()
        return "appended"
    except Exception as e:
        log.warning(f"baseline breaker: append escalation marker failed task={task_id}: {e}")
        return "failed"


def _record_baseline_failure(issue, reason, task_id: str = "", repo_key: str = "",
                             error_type: str = "") -> dict:
    """同 issue 连续同因失败计数（reason 变化或超窗即重置；同 task 去抖）。

    Issue #5325：计数优先读**持久化失败记录**（``repo_key`` + ``error_type`` 给定
    时按 DB 统计窗口内次数），使进程重启/换设备后同因失败仍累计并触发熔断；
    DB 面不可用（无 repo_key / 查询异常）时回退进程内计数，保持既有调用兼容。

    Issue #4410 增补：
    - ``task_id`` 去抖：同一 task 在同一窗口内重复上报同因失败只计一次
      （#4233 同一 task 同秒双发 failed 会把计数虚推一倍）；
    - ``escalate``：连续同因次数达升级阈值且该 issue 本轮尚未升级 → 调用方据此
      打 needs-human / 发 im 告警 / 暂停自动重派；``escalated`` 保证每轮只升级一次。
    """
    key = _baseline_issue_key(issue)
    r = str(reason or "unknown")
    now = time.time()
    window = _baseline_repeat_window_seconds()
    threshold = _baseline_repeat_threshold()
    esc_threshold = _baseline_escalate_threshold()
    tid = str(task_id or "").strip()
    with _baseline_failure_lock:
        st = _baseline_failure_state.get(key)
        if (not st or st.get("reason") != r
                or (now - float(st.get("last_at") or 0)) > window):
            st = {"reason": r, "count": 0, "first_at": now, "escalated": False}
        deduped = bool(tid) and st.get("last_task") == tid \
            and (now - float(st.get("last_at") or 0)) <= window
        if not deduped:
            st["count"] += 1
            st["last_task"] = tid
        st["last_at"] = now
        _baseline_failure_state[key] = st
        memory = {
            "count": st["count"],
            "first_at": st["first_at"],
            "last_at": st["last_at"],
            "escalated": bool(st.get("escalated")),
        }
    persisted = _persisted_baseline_failure_stats(
        repo_key, key, error_type, window, reason=r) if repo_key else None
    if persisted is not None:
        count = max(int(persisted.get("count") or 0), int(memory["count"] or 0), 0)
        first_candidates = [float(v) for v in
                            (persisted.get("first_at"), memory["first_at"]) if v]
        first_at = min(first_candidates) if first_candidates else now
        last_at = max(float(persisted.get("last_at") or 0),
                      float(memory["last_at"] or 0)) or now
        escalated = bool(persisted.get("escalated")) or memory["escalated"]
    else:
        count = memory["count"]
        first_at = memory["first_at"]
        last_at = memory["last_at"]
        escalated = memory["escalated"]
    return {
        "issue": key,
        "reason": r,
        "count": count,
        "first_at": first_at,
        "last_at": last_at,
        "window_seconds": window,
        "threshold": threshold,
        "triggered": count >= threshold,
        "task_id": tid,
        "deduped": deduped,
        "escalate_threshold": esc_threshold,
        "escalated": escalated,
        "escalate": count >= esc_threshold and not escalated,
    }


def _reset_baseline_failure(issue) -> None:
    """任务成功完成时清空该 issue 的连续失败链（key 归一与打点侧一致）。

    口径（Issue #4023 复审 Optional 明确）：按 issue 全量清链、**不区分
    agent_type**——连续失败链的语义是「同一 Issue 上的基线持续不一致」，
    属 Issue 级而非 Agent 级。同一 Issue 上其他 Agent（如 qa）成功完成即
    视为该 Issue 工作区已恢复可用，打断 coding 的连续失败链属预期行为
    （打点最多被延迟，不会漏报持续不一致）。

    Issue #4410：清链同时清 ``escalated`` 标记——人工处置后该 Issue 若再次连续
    同因失败，仍要能重新升级（否则一次升级会把它永久静音）。
    """
    with _baseline_failure_lock:
        _baseline_failure_state.pop(_baseline_issue_key(issue), None)


def _mark_issue_needs_human_label(repo_key: str, issue_num, label: str = "needs-human") -> str:
    """#4410：给 Issue 追加 ``needs-human`` 标签，返回状态串（best-effort）。

    标签是 ``a2a_terminal_guard`` 的停派判据（``TERMINAL_ISSUE_LABELS``），落上即
    「后续非 force 派发被短路」，是「暂停自动重派」的既有机制而非新开关。
    无可用 token / 上游失败都只返回 no_token/failed，绝不打断 fail_task。
    """
    if not repo_key:
        return "no_repo"
    try:
        from src.domains.mgmt.public import create_provider_from_repo_key
        from src.domains.runtime.vcs.api_client import VcsApiClient
        from src.kernel.repo_key import parse_repo_key
        from src.kernel.token_resolver import TokenResolver

        provider = create_provider_from_repo_key(repo_key)
        token = TokenResolver(provider).get_token(repo_key) if provider else ""
        if not token:
            return "no_token"
        _prov, owner, name = parse_repo_key(repo_key)
        client = VcsApiClient(_prov, token, owner, name)
        res = client.add_issue_labels(int(str(issue_num).lstrip("#")), [label])
        if not isinstance(res, dict) or "error" in res:
            log.warning(f"baseline escalation: label write failed issue=#{issue_num} "
                        f"repo={repo_key} res={str(res)[:200]}")
            return "failed"
        return "unchanged" if res.get("changed") is False else "applied"
    except Exception as e:  # noqa: BLE001 - 升级动作 best-effort，不得影响失败收尾
        log.warning(f"baseline escalation: label write exception issue=#{issue_num}: {e}")
        return "failed"


def _notify_baseline_escalation(repo_key: str, issue_num, reason: str, count: int,
                                threshold: int, detail: str = "") -> str:
    """#4410：im 告警。仓库群优先（#2432 失败通知口径，入 outbox 可观测），
    无群绑定/未入队时降级到 Issue 归属人私聊。返回投递状态串（best-effort）。"""
    text = (f"⚠️ Issue #{issue_num} 连续 {count} 次同因失败（{reason}），已升级人工处理：\n"
            f"1) 已打 needs-human 标签并暂停自动重派；\n"
            f"2) 工作区基线自愈对齐未成功，请核对分支与基线差异后手工处置。")
    if detail:
        text += f"\n现场：{detail}"
    try:
        from src.domains.runtime.im import notify as im_notify
        res = im_notify.notify_repo_group(repo_key, "pipeline_failed", text,
                                          issue_number=int(str(issue_num).lstrip("#")))
        if (res or {}).get("queued"):
            return "repo_group"
    except Exception as e:  # noqa: BLE001 - 通知失败不得影响升级流程
        log.warning(f"baseline escalation: im group notify failed issue=#{issue_num}: {e}")
    try:
        from src.domains.runtime.im import notify as im_notify
        im_notify.notify_issue_event(repo_key, issue_num, "needs_human", text)
        return "issue_owner"
    except Exception as e:  # noqa: BLE001
        log.warning(f"baseline escalation: im notify failed issue=#{issue_num}: {e}")
        return "none"


def _escalate_baseline_issue(task: dict, struct: dict, record: dict) -> dict:
    """#4410：同 Issue 连续同因失败 → needs-human + im 告警 + 暂停自动重派。

    触发条件（三者由 ``record`` 提供）：连续同因次数 ≥ ``_baseline_escalate_threshold()``
    且本轮尚未升级（``escalate`` 为真）。三个动作互相独立、全部 best-effort：
    任一失败都不影响 fail_task 的失败落库与事件收尾（可观测性不能成为新的故障源）。
    """
    out = {"escalated": False, "label": "", "pause": "", "im": "", "reason": ""}
    if not record.get("escalate"):
        return out
    issue_num = str((struct or {}).get("issue") or record.get("issue") or "").lstrip("#")
    if not issue_num:
        out["reason"] = "no_issue"
        return out
    repo_key = str((task or {}).get("repo_key") or "")
    reason = str(record.get("reason") or "diverged")
    count = int(record.get("count") or 0)
    threshold = int(record.get("escalate_threshold") or _baseline_escalate_threshold())
    with _baseline_failure_lock:
        st = _baseline_failure_state.get(_baseline_issue_key(issue_num))
        if not st or st.get("escalated"):
            return out
        st["escalated"] = True
    out["marker"] = _append_task_error_marker(
        str((task or {}).get("id") or ""), _BASELINE_ESCALATED_MARKER)
    try:
        from src.domains.runtime.issues_center import mark_issue_manual_status
        out["pause"] = mark_issue_manual_status(repo_key, issue_num,
                                               "needs_human_baseline") or "no_change"
    except Exception as e:  # noqa: BLE001
        out["pause"] = "failed"
        log.warning(f"baseline escalation: pause failed issue=#{issue_num}: {e}")
    if repo_key:
        out["label"] = _mark_issue_needs_human_label(repo_key, issue_num)
    else:
        out["label"] = "no_repo"
    detail = " ".join(
        f"{k}={v}" for k, v in (struct or {}).items()
        if k in ("expected_baseline", "actual_head", "ahead", "behind", "reason",
                 "expected_baseline_tip") and v not in (None, ""))
    out["im"] = _notify_baseline_escalation(repo_key, issue_num, reason, count, threshold,
                                            detail)
    try:
        from src.domains.runtime.engine import repogit as _rg
        _rg.note_baseline_escalated()
    except Exception:  # noqa: BLE001 - 计数失败不影响升级动作
        pass
    out["escalated"] = True
    log.error(f"baseline_mismatch_escalated issue=#{issue_num} repo={repo_key or '-'} "
              f"reason={reason} count={count} threshold={threshold} "
              f"pause={out['pause']} label={out['label']} im={out['im']}")
    return out


_FAILURE_ALERTED_PREFIX = "FAILURE_ALERTED"


def _failure_alert_epoch(task: dict) -> str:
    """失败通知纪元键：优先事件 seq，否则任务 id（重派产生新任务 → 新纪元）。"""
    task = task or {}
    seq = str(task.get("event_seq") or "").strip()
    if seq:
        return seq
    return str(task.get("id") or "").strip()


def _has_failure_alert_marker(task_id: str, marker: str) -> bool:
    """该任务是否已落过本纪元失败通知标记（errors 结构化条目/原文均可）。"""
    try:
        for entry in _task_errors_json(task_id) or []:
            if isinstance(entry, dict) and str(entry.get("error_code") or "") == marker:
                return True
            if isinstance(entry, str) and marker in entry:
                return True
    except Exception:
        return False
    return False


def _terminal_failure_retry_count(task_id: str) -> int:
    """从已落库的失败记录取「已重试次数」（瞬时类诊断的最大 attempts）。"""
    try:
        from src.domains.runtime.engine.transient_retry import SUMMARY_ERROR_CODES
        retries = 0
        for entry in _task_errors_json(task_id) or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("error_code") in SUMMARY_ERROR_CODES:
                try:
                    retries = max(retries, int(entry.get("attempts") or 0))
                except (TypeError, ValueError):  # best-effort: fallback parse/default value, main path continues
                    pass
        return retries
    except Exception:
        return 0


_FAILURE_ALERTED_MESSAGE = "terminal failure alert sent once"


def _claim_failure_alert_marker(task_id: str, marker: str) -> bool:
    """原子抢占本纪元失败通知标记，返回是否抢到（Issue #6139 QA 竞态修复）。

    「先查标记、后发送、再落标记」是非原子的（并发/多进程重复 ``fail_task`` 会
    各自读到未通知、各发一张卡）。这里改为发送前用**条件 UPDATE** 抢占：
    仅当 ``errors`` 尚未含该标记时追加，``rowcount>0`` 才算抢到；抢不到即代表
    已有他人负责发送。SQLite/MySQL 均原生支持 ``instr``，无方言分支。
    """
    if not task_id:
        return False
    needle = json.dumps(marker)
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            errs = []
            if row and row[0]:
                try:
                    errs = json.loads(row[0])
                    if not isinstance(errs, list):
                        errs = [str(errs)]
                except Exception:
                    errs = [str(row[0])]
            if any(isinstance(e, dict) and e.get("error_code") == marker for e in errs):
                return False
            errs.append({"error_code": marker, "message": _FAILURE_ALERTED_MESSAGE})
            errs = errs[:1] + errs[1:][-4:] if len(errs) > 5 else errs
            c.execute(
                "UPDATE agent_tasks SET errors=? WHERE id=? "
                "AND (errors IS NULL OR instr(errors, ?) = 0)",
                (json.dumps(errs), task_id, needle))
            claimed = int(getattr(c, "rowcount", 0) or 0) > 0
            _rt_db.commit()
        return claimed
    except Exception as e:
        log.warning(f"failure alert: claim marker failed task={task_id}: {e}")
        return False


def _release_failure_alert_marker(task_id: str, marker: str) -> None:
    """投递未成功时回滚抢占标记，使后续 ``fail_task`` 仍可补发（不静默吞告警）。"""
    if not task_id:
        return
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row or not row[0]:
                return
            try:
                errs = json.loads(row[0])
                if not isinstance(errs, list):
                    errs = [str(errs)]
            except Exception:
                return
            kept = [e for e in errs
                    if not (isinstance(e, dict) and e.get("error_code") == marker)]
            if len(kept) == len(errs):
                return
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(kept), task_id))
            _rt_db.commit()
    except Exception as e:
        log.warning(f"failure alert: release marker failed task={task_id}: {e}")


def _notify_terminal_failure(task_id: str, task: dict, error, exit_code,
                             error_code: str, terminal_status: str) -> dict:
    """Issue #6139：失败终态 IM 通知（kind=error）。

    - 仅发给 issue 归属人；解析不到归属人时兜底仓库 IM 群（notify_repo_group）。
    - 防抖：errors 落 ``FAILURE_ALERTED{epoch}``，同任务同失败纪元只发一次；
      重派产生新纪元（新任务/新 seq）后允许再发一次。
    - 仅 ``failed`` 终态发；blocked 终态已有 blocked 多级通知，不重复刷屏。
    - 内容：仓库 / Issue / 节点 / 失败原因 / 错误码 / 已重试次数；URL 跳任务详情。
    """
    out = {"notified": False, "reason": ""}
    if terminal_status != "failed":
        out["reason"] = "non_failed"
        return out
    task = task or {}
    repo_key = str(task.get("repo_key") or "")
    ident = str(task.get("issue_id") or "").strip().lstrip("#")
    issue_num = int(ident) if ident.isdigit() else 0
    if not repo_key or not issue_num:
        out["reason"] = "no_issue"
        return out
    epoch = _failure_alert_epoch(task)
    marker = f"{_FAILURE_ALERTED_PREFIX}{epoch}"
    if _has_failure_alert_marker(task_id, marker):
        out["reason"] = "already_alerted"
        return out
    node = str(task.get("agent_type") or task.get("event_type") or "")
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_display_name
        node = get_agent_display_name(node) or node
    except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
        pass
    reason = str(error or "").strip()
    retries = _terminal_failure_retry_count(task_id)
    url = ""
    try:
        from src.domains.runtime.handoff_guard import event_detail_url
        url = event_detail_url(task)
    except Exception:
        url = ""
    text_lines = ["任务在重试阶梯走完后仍失败（终态），请及时处理。", "",
                  f"Issue：#{issue_num}",
                  f"节点：{node or '—'}",
                  f"错误码：{error_code or '-'}",
                  f"已重试：{retries} 次"]
    if reason:
        text_lines.append(f"失败原因：{reason[:300]}")
    text = "\n".join(text_lines)
    fields = [("🧩 节点", node or "—"),
              ("🏷 错误码", str(error_code or "-")),
              ("🔁 已重试", f"{retries} 次"),
              ("❌ 失败原因", (reason or "—")[:120])]
    if not _claim_failure_alert_marker(task_id, marker):
        out["reason"] = "already_alerted"
        return out
    try:
        from src.domains.runtime.im import notify as im_notify
        uid, _conv, _title = im_notify._issue_owner(repo_key, issue_num)
        if uid:
            queued = bool(im_notify.notify_issue_event(
                repo_key, issue_num, "error", text, event_url=url, fields=fields,
                dedupe=False))
            out["reason"] = "issue_owner" if queued else "not_queued"
        else:
            res = im_notify.notify_repo_group(repo_key, "error", text,
                                              issue_number=issue_num,
                                              discriminator=f"error:{epoch}")
            queued = bool((res or {}).get("queued"))
            out["reason"] = ("repo_group" if queued
                             else str((res or {}).get("reason") or "no_target"))
            log.info(f"fail_task: no owner for {repo_key}#{issue_num}, "
                     f"fallback repo group notify reason={out['reason']}")
        if queued:
            out["notified"] = True
            return out
        _release_failure_alert_marker(task_id, marker)
        log.warning(f"fail_task: terminal failure notify not queued task={task_id} "
                    f"reason={out['reason']}")
        return out
    except Exception as e:
        _release_failure_alert_marker(task_id, marker)
        log.warning(f"fail_task: terminal failure notify failed task={task_id}: {e}")
        out["reason"] = "error"
        return out


def _note_capacity_failure(task, error: str = "", error_code: str = "") -> dict:
    """Issue #6132：磁盘/容量类失败 → 给失败 runtime 打容量标记（认领排除）。

    复用 ``backend_health.note_backend_failure``（熔断 + 冷却 + claim_allowed 排除），
    不新增派发链路；reason 以 ``capacity:`` 前缀标识容量类，冷却时长由 backend_health
    按容量类独立选取。非容量失败返回空 dict（既有行为不变）。
    """
    rid = int((task or {}).get("runtime_id") or 0)
    if rid <= 0:
        return {}
    probe = f"{error or ''}\n{error_code or ''}"
    from src.kernel.workspace_errors import (
        CAPACITY_ERROR_CODES, capacity_errno_reason, is_capacity_error_code)
    label = capacity_errno_reason(probe)
    code_hit = str(error_code or "").strip()
    if not is_capacity_error_code(code_hit):
        code_hit = next((c for c in CAPACITY_ERROR_CODES if c in probe), "")
    if not label and not is_capacity_error_code(code_hit):
        return {}
    try:
        from src.domains.runtime.engine import backend_health as _bh_cap
        _reason = f"{_bh_cap.CAPACITY_REASON_PREFIX}{label or code_hit}: {probe.strip()[:240]}"
        out = _bh_cap.note_backend_failure(rid, _reason)
        if out:
            log.warning(
                f"Task {(task or {}).get('id') or '-'}: capacity failure "
                f"({label or code_hit}) -> runtime {rid} circuit-opened "
                f"cooldown={out.get('cooldown_seconds')}s "
                f"circuit_open_until={out.get('circuit_open_until')}")
        return out
    except Exception as _ce:  # noqa: BLE001 - 容量标记失败不阻断失败落库
        log.warning(f"note capacity failure failed (runtime={rid}): {_ce}")
        return {}


def _fail_task_span(state):
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {state.task_id} finish FAIL", {
            "task_id": state.task_id, "exit_code": state.exit_code,
            "outcome": "failed", "error_head": str(state.error or "")[:200],
        }, trace_context=(get_task(state.task_id) or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass


def _fail_task_load_and_guard(state):
    state.task = get_task(state.task_id)
    if state.task and state.task.get("status") == "cancelled":
        log.info(f"Task {state.task_id} already cancelled, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    # 幂等保护：如果 task 已经 completed，不调 fail（防止 complete→fail 竞态覆盖）
    if state.task and state.task.get("status") == "completed":
        log.info(f"Task {state.task_id} already completed, skip fail_task (error={state.error[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == "failed":
        log.info(f"Task {state.task_id} already failed, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == TASK_TIMEOUT_FAILED:
        log.info(f"Task {state.task_id} already timeout_failed, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == TASK_BLOCKED:
        log.info(f"Task {state.task_id} already blocked, skip fail_task (error={str(state.error)[:60]})")
        return _STAGE_STOP
    if state.task and state.task.get("status") == "queued":
        log.info(f"Task {state.task_id} already queued, skip late failed report "
                 f"(error={str(state.error)[:60]})")
        return _STAGE_STOP


def _fail_task_stale_report_guard(state):
    if state.task and state.task.get("event_seq"):
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT id, created_at FROM agent_tasks WHERE event_seq=?",
                          (state.task["event_seq"],))
                _sibs = c.fetchall() or []
            _mine = state.task.get("id") or state.task_id
            _mykey = _task_created_key(state.task.get("created_at"))
            _newer = ""
            for _sid, _sca in _sibs:
                if _sid == _mine:
                    continue
                if _task_created_key(_sca) > _mykey:
                    _newer = _sid
                    break
            if _newer:
                log.info(f"Stale fail report discarded: task {state.task_id} superseded by {_newer} "
                         f"(event_seq={state.task['event_seq']}); task/event state left intact")
                return _STAGE_STOP
        except Exception as e:
            log.warning(f"fail_task stale-report check failed: {e}")


def _fail_task_termination_redispatch(state):
    state.term_rd = None
    if state.task:
        try:
            from src.domains.runtime.engine import termination_redispatch as _trd
            state.term_rd = _trd.handle_task_failure(
                state.task_id, state.task, exit_code=state.exit_code, task_errors=state.task_errors)
            if state.term_rd and state.term_rd.get("action") in (
                    _trd.ACTION_REQUEUED, _trd.ACTION_ALREADY):
                log.info(f"Task {state.task_id}: termination redispatch "
                         f"{state.term_rd.get('action')} (source="
                         f"{state.term_rd.get('entry', {}).get('termination_source')}), "
                         f"skip fail_task")
                return _STAGE_STOP
        except Exception as _tre:  # noqa: BLE001 - 判定失败退回既有恢复链
            log.warning(f"fail_task: termination redispatch check failed {state.task_id}: {_tre}")
            state.term_rd = None


def _fail_task_backend_session_sandbox_retry(state):
    try:
        from src.domains.runtime.engine import backend_failover as _bf
        _fo = _bf.handle_task_failure(
            state.task_id, state.task, state.error, state.exit_code,
            error_kind=_bf.structured_empty_kind(state.task_errors))
        if _fo in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: backend unavailable → failover {_fo}, "
                     f"skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
    except Exception as _fe:
        log.warning(f"fail_task: backend failover check failed for {state.task_id}: {_fe}")
    try:
        from src.domains.runtime.engine import session_guard as _sg
        _so = _sg.handle_task_failure(state.task_id, state.task, state.error, state.exit_code)
        if _so in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: session channel failure → retry {_so} on another "
                     f"engine, skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
        if _so in ("observed", "exhausted"):
            log.info(f"Task {state.task_id}: session channel classified ({_so}), continuing fail path")
    except Exception as _se:
        log.warning(f"fail_task: session guard check failed for {state.task_id}: {_se}")
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr
        _ss = _ssr.handle_task_failure(state.task_id, state.task, state.error, state.exit_code)
        if _ss == "scheduled":
            log.info(f"Task {state.task_id}: sandbox setup capacity failure scheduled for retry, "
                     f"skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
    except Exception as _sse:
        log.warning(f"fail_task: sandbox setup retry check failed for {state.task_id}: {_sse}")


def _fail_task_resource_and_transient_retry(state):
    try:
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        from src.domains.runtime.engine import sandbox_resource as _srf
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr_sbx
        _sr_text = str(state.error or "")
        _is_setup_error = ("sandbox setup failed" in _sr_text.lower()
                           or bool(_ssr_sbx.parse_setup_reason(_sr_text)))
        if _is_setup_error:
            _sr = None
        else:
            _sr_info = failure_info_for_exit(
                [state.error] if state.error else None, _sr_text, state.exit_code)
            _sr = _srf.handle_task_failure(
                state.task_id, state.task, failure_info=_sr_info, error=_sr_text, exit_code=state.exit_code)
        if _sr in ("requeued", "already_requeued"):
            log.info(f"Task {state.task_id}: sandbox resource failure -> {_sr}, "
                     f"skip fail_task (exit={state.exit_code})")
            return _STAGE_STOP
    except Exception as _sre:
        log.warning(f"fail_task: sandbox resource check failed for {state.task_id}: {_sre}")
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr_tr
        _error_text = str(state.error or "")
        _is_setup_error = ("sandbox setup failed" in _error_text.lower()
                           or bool(_ssr_tr.parse_setup_reason(_error_text)))
        if not _is_setup_error:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(state.task_id, state.exit_code, _error_text,
                                    error_frames=state.task_errors):
                log.info(f"Task {state.task_id}: transient failure scheduled for retry, "
                         f"skip fail_task (exit={state.exit_code})")
                return _STAGE_STOP
    except Exception as _e:
        log.warning(f"fail_task: transient retry check failed for {state.task_id}: {_e}")


def _fail_task_blocked_status_and_span(state):
    state.terminal_status = "failed"
    try:
        from src.domains.runtime.engine.stall_observe import (
            classify_blocking_error, blocked_observe_enabled)
        if state.task and blocked_observe_enabled() and classify_blocking_error(
                state.error, exit_code=state.exit_code,
                phase=str(state.task.get("event_type") or state.task.get("agent_type") or ""),
                agent_type=str(state.task.get("agent_type") or ""),
                engine=str(state.task.get("engine_name_snapshot") or state.task.get("engine") or "")):
            state.terminal_status = TASK_BLOCKED
    except Exception as _bce:
        log.warning(f"fail_task: blocked classification failed task={state.task_id}: {_bce}")
    try:
        from src.kernel.otel import start_task_span
        _fin_span, _ = start_task_span(f"task {state.task_id} finish FAIL", {
            "task_id": state.task_id, "exit_code": state.exit_code,
            "outcome": "failed", "error_head": str(state.error or "")[:200],
        }, trace_context=(state.task or {}).get("trace_context") or "")
        if _fin_span is not None:
            _fin_span.end()
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass


def _fail_task_archive_and_summary(state):
    state.result_show = None
    state.archived_hint: dict = {}
    try:
        from src.kernel.repo_archive import (
            FAILURE_LAYER_EXECUTION_WRITE,
            REASON_ARCHIVED,
            REASON_PROJECT_NOT_FOUND,
            REPO_ARCHIVED,
            archive_failure_fields,
            build_error_payload,
            classify as _archive_reason,
        )
        _arch_parts = [str(state.error or "")]
        _structured_archive: dict = {}
        try:
            for _e in _task_errors_json(state.task_id) or []:
                if isinstance(_e, dict):
                    _arch_parts.append(str(_e.get("message") or ""))
                    if (str(_e.get("error_code") or "") == REPO_ARCHIVED
                            or bool(_e.get("repo_state_fault"))):
                        _structured_archive = _structured_archive or _e
                else:
                    _arch_parts.append(str(_e or ""))
        except Exception:  # noqa: BLE001 - 历史错误读取失败不阻断归档判别
            pass
        _arch_text = "\n".join(p for p in _arch_parts if p)
        _structured_ec = str(state.error_code or "").strip()
        _has_structured = bool(_structured_archive) or _structured_ec == REPO_ARCHIVED
        _arch_reason = (str(_structured_archive.get("reason") or "")
                        or _archive_reason(404, _arch_text))
        if not _arch_reason and _has_structured:
            _arch_reason = REASON_ARCHIVED
        if _arch_reason:
            _arch_status = (404 if _arch_reason == REASON_PROJECT_NOT_FOUND else 403)
            state.archived_hint = build_error_payload(
                status_code=_arch_status,
                text=_arch_text, repo=(state.task or {}).get("repo_key") or "",
                layer=str(_structured_archive.get("failure_layer") or "")
                or FAILURE_LAYER_EXECUTION_WRITE,
                reason=_arch_reason,
                request_id=str(_structured_archive.get("request_id") or ""),
                failed_at=str(_structured_archive.get("failed_at") or ""))
            state.archived_hint.update(archive_failure_fields(state.archived_hint))
            try:
                from src.domains.runtime.engine.repo_archive_watch import observe_repo_archived
                observe_repo_archived(
                    (state.task or {}).get("repo_key") or "",
                    source="execution_fail", payload=state.archived_hint,
                    evidence=f"task={state.task_id}")
            except Exception as _oae:  # noqa: BLE001 - 观测失败不阻断判死
                log.warning(f"fail_task: repo_archive observe failed {state.task_id}: {_oae}")
    except Exception as _ae:  # noqa: BLE001 - 识别失败保持既有失败语义
        log.warning(f"fail_task: repo_archive detect failed {state.task_id}: {_ae}")
    try:
        from src.domains.runtime.engine import sandbox_setup_retry as _ssr2
        _ssx = _ssr2.exhausted_summary(state.task_id)
        if _ssx:
            state.result_show = _ssx
    except Exception as _sxe:
        log.warning(f"fail_task: sandbox setup exhausted summary failed for {state.task_id}: {_sxe}")
    state.fail_error_class = ""
    if state.archived_hint and not state.result_show:
        state.result_show = (
            "仓库状态故障（repo_archived）：目标仓库当前不可写，本次并非代码交付失败。"
            f"{state.archived_hint.get('recovery') or ''} "
            f"request-id={state.archived_hint.get('request_id') or '-'}")


def _fail_task_event_finalize(state):
    if state.task and state.task.get("event_seq"):
        try:
            from src.domains.runtime.event_store import update_event_complete
            from src.api.event_archive import finalize_event_archive
            try:
                from src.domains.runtime.engine.transient_retry import (
                    format_stream_failure_result, resolve_failure_retry_record)
                _retry_rec = resolve_failure_retry_record(
                    _task_errors_json(state.task_id))
                if _retry_rec:
                    state.fail_error_class = _retry_rec.get("error_class") or ""
                    _mf = {}
                    _elapsed_ms = _task_elapsed_ms(state.task)
                    try:
                        from src.domains.runtime.engine.model_failure import (
                            classify_model_failure, log_failure)
                        _mf = classify_model_failure(
                            (_retry_rec.get("reason") or "") + " " + str(state.error or ""), state.exit_code)
                        log_failure(
                            _mf, session_id=str(state.task.get("agent_session_id") or state.task_id),
                            model=str(state.task.get("engine_name_snapshot") or state.task.get("runtime_name") or ""),
                            elapsed_ms=_elapsed_ms,
                            attempts=_retry_rec.get("attempts") or 0,
                            source="fail_task")
                    except Exception as _mfe:
                        log.warning(f"fail_task: model failure classify failed for {state.task_id}: {_mfe}")
                    state.result_show = format_stream_failure_result(
                        state.fail_error_class, _retry_rec.get("attempts") or 0,
                        _retry_rec.get("max") or 0, _retry_rec.get("reason") or "",
                        exit_code=state.exit_code, errors=[str(state.error or "")],
                        category=_mf.get("category") or "",
                        upstream_status=_mf.get("upstream_status"),
                        elapsed_ms=_elapsed_ms,
                        model=str(state.task.get("engine_name_snapshot") or state.task.get("runtime_name") or ""))
            except Exception as _fe:
                log.warning(f"fail_task: failure summary build failed for {state.task_id}: {_fe}")
            finalize_event_archive(state.task["repo_key"], state.task["event_seq"], "failed",
                                   state.exit_code, None, None,
                                   tokens=[_get_task_token(state.task)],
                                   issue_num_hint=state.task.get("issue_id") or "")
            from src.domains.runtime.agents.failure_info import failure_info_for_exit
            _fail_full = state.result_show if state.result_show is not None else (state.error or "")
            from src.domains.runtime.engine.repogit import (
                parse_baseline_error_text as _parse_bl_text,
            )
            if _parse_bl_text(str(state.error or "")):
                _fail_msg = str(state.error or "")
            else:
                _fail_msg = (_fail_full or "")[:200]
            _fail_evidence = [state.error] if state.error else []
            if state.error_code:
                _fail_evidence.append({
                    "error_code": str(state.error_code), "message": str(state.error or "")})
            if state.archived_hint:
                from src.kernel.repo_archive import archive_failure_fields
                _fail_evidence.append({
                    **archive_failure_fields(state.archived_hint),
                    "message": str(state.error or "")[:800],
                })
            _fail_info = failure_info_for_exit(_fail_evidence or None,
                                               _fail_full, state.exit_code,
                                               error_class=state.fail_error_class,
                                               error_frames=state.task_errors)
            if state.error_code and not state.archived_hint:
                _fail_info["error_code"] = str(state.error_code)[:120]
            if state.archived_hint:
                _fail_info.update(archive_failure_fields(state.archived_hint))
                _fail_info.update({"phase": "execution", "phase_label": "执行阶段"})
            try:
                from src.domains.runtime.agents.failure_info import attach_failure_context
                from src.domains.runtime.db_read import runtime_read
                with runtime_read(_rt_db) as c:
                    _prev_ev = c.execute(
                        "SELECT status FROM events WHERE seq=?",
                        (state.task["event_seq"],)).fetchone()
                attach_failure_context(
                    _fail_info,
                    last_known_event={"status": (_prev_ev[0] if _prev_ev else ""),
                                      "seq": state.task["event_seq"]},
                    original_task_id=state.task_id,
                    original_event_seq=state.task["event_seq"])
            except Exception as _ctx_e:  # noqa: BLE001 - 关联增强失败不阻断失败落库
                log.debug(f"fail_task: attach failure context failed {state.task_id}: {_ctx_e}")
            update_event_complete(
                state.task["event_seq"], "failed", exit_code=state.exit_code,
                completed_at=datetime.now(timezone.utc).isoformat(),
                result=_fail_msg, task_id=state.task_id,
                failure_info=_merge_engine_anomaly_summary(_fail_info, state.task_errors),
                repo_key=state.task.get("repo_key") or "",
                issue_id=state.task.get("issue_id") or "")
        except Exception as e:
            log.warning(f"fail_task finalize failed: {e}")


def _fail_task_skill_mismatch_converge(state):
    try:
        from src.domains.runtime.engine.skill_mismatch_converge import (
            converge_skill_mismatch_failure, is_skill_mismatch_reason)
        if state.task and is_skill_mismatch_reason(str(state.error or "")):
            converge_skill_mismatch_failure(
                state.task.get("repo_key") or "", state.task.get("issue_id") or "",
                int(state.task.get("event_seq") or 0), str(state.error or ""),
                diag={"code": "skill_mismatch",
                      "agent_type": state.task.get("agent_type") or "",
                      "reason": str(state.error or "")[:300],
                      "missing_files": []},
                agent_type=state.task.get("agent_type") or "")
    except Exception as _cmce:
        log.warning(f"fail_task: skill_mismatch converge failed task={state.task_id}: {_cmce}")


def _fail_task_errors_and_status_update(state):
    state.err_log, state.err_struct = _format_failure_error(state.error)
    _new_err = str(state.error) if state.error else ""
    if state.err_struct is not None:
        _new_err = {"error_code": "WORKSPACE_BASELINE_MISMATCH",
                    "message": state.err_log}
        _new_err.update(state.err_struct)
    elif state.archived_hint:
        from src.kernel.repo_archive import archive_failure_fields
        _new_err = {
            **archive_failure_fields(state.archived_hint),
            "message": state.err_log,
            "repo": state.archived_hint.get("repo") or (state.task or {}).get("repo_key") or "",
        }
        if state.error_code:
            _new_err["worker_error_code"] = str(state.error_code)
    elif state.error_code:
        _new_err = {"error_code": str(state.error_code), "message": state.err_log}
    _term_extra = []
    try:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, extract_attribution)
        _term_attr = extract_attribution(state.task_errors)
        if _term_attr:
            _entry = attribution_entry(_term_attr)
            if _entry:
                _term_extra.append(_entry)
    except Exception:  # noqa: BLE001 - 归因落库失败不阻断判死
        pass
    if isinstance(state.term_rd, dict) and state.term_rd.get("entry"):
        _term_extra.append(state.term_rd["entry"])
    _fail_errors = json.dumps((_term_extra + ([_new_err] if _new_err else [])))
    try:
        _prior = _task_errors_json(state.task_id)
        if _prior:
            _merged = _term_extra + ([_new_err] if _new_err else []) + [
                e for e in _prior if e != _new_err and e != str(state.error)][:4]
            _fail_errors = json.dumps(_merged[:5])
    except Exception as _swallow_e:
        log.warning(f"_fail_task_errors_and_status_update: swallowed exception: {_swallow_e}")
        _record_swallowed("service._fail_task_errors_and_status_update")
    _result_text_write = (state.result_show if state.result_show is not None else "") \
        or state.err_log
    try:
        _cap_parts = [str(state.error or ""), str(state.error_code or "")]
        if isinstance(_new_err, dict):
            _cap_parts.extend([str(_new_err.get("error_code") or ""),
                               str(_new_err.get("message") or "")])
        elif _new_err:
            _cap_parts.append(str(_new_err))
        for _e in _task_errors_json(state.task_id) or []:
            if isinstance(_e, dict):
                _cap_parts.extend([str(_e.get("error_code") or ""),
                                   str(_e.get("message") or "")])
            elif _e:
                _cap_parts.append(str(_e))
        _note_capacity_failure(
            state.task, error="\n".join(p for p in _cap_parts if p), error_code=state.error_code)
    except Exception as _cpe:  # noqa: BLE001 - 容量标记失败不阻断失败落库
        log.warning(f"fail_task: capacity probe failed {state.task_id}: {_cpe}")
    update_task_status(state.task_id, state.terminal_status, exit_code=state.exit_code,
                       result_text=_result_text_write,
                       errors=_fail_errors)


def _fail_task_token_expiry_prepare(state):
    state.token_expiry_ctx = None
    _err_str = str(state.error or "")
    _task_token = _get_task_token(state.task) if state.task else ""
    if not _task_token and state.task:
        _rk = state.task.get("repo_key") or ""
        if _rk:
            try:
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                    _row = c.fetchone()
                    _existing_errors = []
                    if _row and _row[0]:
                        try:
                            _existing_errors = json.loads(_row[0])
                            if not isinstance(_existing_errors, list):
                                _existing_errors = [str(_existing_errors)]
                        except (json.JSONDecodeError, TypeError):
                            _existing_errors = [str(_row[0])]
                    _already_has_code = any(
                        isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE"
                        for e in _existing_errors
                    )
                    if not _already_has_code:
                        _existing_errors.append({
                            "error_code": "NO_TOKEN_AVAILABLE",
                            "message": _R16_ERROR_MESSAGES["NO_TOKEN_AVAILABLE"],
                            "rebind_url": "/#settings",
                        })
                        _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_existing_errors), state.task_id))
                        _rt_db.commit()
            except Exception as _swallow_e:
                log.warning(f"_fail_task_token_expiry_prepare: swallowed exception: {_swallow_e}")
                _record_swallowed("service._fail_task_token_expiry_prepare")
    state.is_401 = state.exit_code < 0 and is_auth_401_error(_err_str)
    if state.is_401 and state.task:
        _rk = state.task.get("repo_key") or ""
        if _rk:
            from src.kernel.token_resolver import TokenResolver
            from src.domains.mgmt.public import create_provider_from_repo_key
            _provider = create_provider_from_repo_key(_rk)
            _resolver = TokenResolver(_provider)
            _error_code = _resolver.detect_and_mark_expired(_rk)

            if _error_code:
                _expired_provider = _provider.provider_name
                _issue_id = state.task.get("issue_id") or ""
                _comment_token = ""

                def _global_comment() -> str:
                    """全局 bot 令牌（D37/S57 统一入口，按 provider 派生；失败降级空串）。"""
                    try:
                        from src.domains.mgmt.public import get_global_bot_token_for

                        return get_global_bot_token_for(_expired_provider) or ""
                    except Exception as _gce:  # noqa: BLE001 - 回帖失败不阻断收尾
                        log.warning(f"fail_task: global comment token unavailable: {_gce}")
                        return ""

                try:
                    from src.kernel.token_resolver import create_action_handler
                    _resolve_result = _resolver.resolve_config_level(_rk)
                    _resolve_result.issue_id = _issue_id
                    _handler = create_action_handler(_resolve_result)
                    if _handler:
                        _comment_token = _handler.get_comment_token(_resolve_result) or ""
                    else:
                        _comment_token = _global_comment()
                except Exception as _cte:
                    log.warning(f"fail_task: handler.get_comment_token failed: {_cte}")
                    _comment_token = _global_comment()
                    if not _comment_token:
                        _comment_token = _get_task_token(state.task) or ""

                _token_expired_err = {
                    "error_code": _error_code,
                    "message": _R16_ERROR_MESSAGES.get(_error_code, "token expired or revoked"),
                    "provider": _expired_provider,
                    "rebind_url": "/#account",
                }
                try:
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                        _row = c.fetchone()
                        _existing_errors = []
                        if _row and _row[0]:
                            try:
                                _existing_errors = json.loads(_row[0])
                                if not isinstance(_existing_errors, list):
                                    _existing_errors = [str(_existing_errors)]
                            except (json.JSONDecodeError, TypeError):
                                _existing_errors = [str(_row[0])]
                        _already_has_code = any(
                            isinstance(e, dict) and e.get("error_code") == _error_code
                            for e in _existing_errors
                        )
                        if not _already_has_code:
                            _existing_errors.append(_token_expired_err)
                            _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                            _err_obj = json.dumps(_existing_errors)
                            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_err_obj, state.task_id))
                            _rt_db.commit()
                except Exception as _swallow_e:
                    log.warning(f"_fail_task_token_expiry_prepare: swallowed exception: {_swallow_e}")
                    _record_swallowed("service._fail_task_token_expiry_prepare")
                state.token_expiry_ctx = (_rk, _issue_id, _resolver, _comment_token)
    return state.token_expiry_ctx


def _fail_task_token_expiry_notify(state):
    _rk, _issue_id, _resolver, _comment_token = state.token_expiry_ctx
    if _issue_id and _comment_token:
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue, _issue_num_from
        from src.kernel.repo_key import from_repo_key
        _issue_num = _issue_num_from(_issue_id)
        _repo = from_repo_key(_rk) or state.task.get("account") or ""
        if _issue_num and _repo:
            from src.domains.runtime.vcs.platform_card import display_name_for_repo_key
            _pName = display_name_for_repo_key(_rk)
            _msg = (
                f"<!-- grape-auto-comment -->\n"
                f"⚠️ {_pName} Token 已过期或被撤销，本次任务未能完成。"
                f"请在设置页重新绑定 {_pName} Token 后重试。"
            )
            _already_notified = False
            try:
                _comments = _fetch_issue_comments(
                    _rk, _repo, _issue_num, _comment_token
                )
                _already_notified = any(
                    "Token 已过期" in (_c.get("body") or "")
                    for _c in (_comments or [])
                    if isinstance(_c, dict)
                )
            except Exception:  # noqa: BLE001 - best-effort: optional metadata lookup with default fallback
                pass
            if not _already_notified:
                try:
                    from src.kernel.token_resolver import create_action_handler
                    _resolve_r = _resolver.resolve_config_level(_rk)
                    _resolve_r.issue_id = _issue_id
                    _h = create_action_handler(_resolve_r)
                    if _h:
                        _ok = _h.post_issue_comment(_rk, _issue_num, _msg, _resolve_r, state.task.get("agent_type") or "agent")
                        if not _ok:
                            raise RuntimeError("handler.post_issue_comment returned False")
                    else:
                        _post_result_to_issue(
                            _repo, _issue_num, _msg, _comment_token,
                            state.task.get("agent_type") or "", _rk,
                            agent_result=False, task_id=state.task_id,
                            seq=state.task.get("event_seq"),
                        )
                except Exception as _pe:
                    log.warning(f"fail_task: R10 issue comment post failed: {_pe}")
                    try:
                        with db_lock:
                            c = _rt_db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                            _row2 = c.fetchone()
                            _errs2 = []
                            if _row2 and _row2[0]:
                                try:
                                    _errs2 = json.loads(_row2[0])
                                    if not isinstance(_errs2, list):
                                        _errs2 = [str(_errs2)]
                                except (json.JSONDecodeError, TypeError):
                                    _errs2 = [str(_row2[0])]
                            _has_cpf = any(isinstance(e, dict) and e.get("error_code") == "COMMENT_POST_FAILED" for e in _errs2)
                            if not _has_cpf:
                                _errs2.append({
                                    "error_code": "COMMENT_POST_FAILED",
                                    "message": "failed to post comment to issue (token expired or no permission)",
                                })
                                _errs2 = _errs2[:1] + _errs2[1:][-4:] if len(_errs2) > 5 else _errs2
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs2), state.task_id))
                                _rt_db.commit()
                    except Exception as _swallow_e:
                        log.warning(f"_fail_task_token_expiry_notify: swallowed exception: {_swallow_e}")
                        _record_swallowed("service._fail_task_token_expiry_notify")

def _fail_task_token_expiry_check(state):
    state.is_401 = False
    try:
        _token_ctx = _fail_task_token_expiry_prepare(state)
        if _token_ctx is not None:
            _fail_task_token_expiry_notify(state)
    except Exception as _e:
        log.warning(f"fail_task: R10/R16 token expiry check failed: {_e}")


def _fail_task_no_token_and_session_check(state):
    if state.task and not state.is_401:
        try:
            _rk = state.task.get("repo_key") or ""
            if _rk:
                from src.kernel.token_resolver import TokenResolver
                from src.domains.mgmt.public import create_provider_from_repo_key
                _provider = create_provider_from_repo_key(_rk)
                _resolver = TokenResolver(_provider)
                _has_token = _resolver.get_token(_rk)
                if not _has_token:
                    _no_token_err = {
                        "error_code": "NO_TOKEN_AVAILABLE",
                        "message": _R16_ERROR_MESSAGES["NO_TOKEN_AVAILABLE"],
                        "rebind_url": "/#settings",
                    }
                    try:
                        with db_lock:
                            c = _rt_db.cursor()
                            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (state.task_id,))
                            _row = c.fetchone()
                            _existing_errors = []
                            if _row and _row[0]:
                                try:
                                    _existing_errors = json.loads(_row[0])
                                    if not isinstance(_existing_errors, list):
                                        _existing_errors = [str(_existing_errors)]
                                except (json.JSONDecodeError, TypeError):
                                    _existing_errors = [str(_row[0])]
                            _already_has_code = any(
                                isinstance(e, dict) and e.get("error_code") == "NO_TOKEN_AVAILABLE"
                                for e in _existing_errors
                            )
                            if not _already_has_code:
                                _existing_errors.append(_no_token_err)
                                _existing_errors = _existing_errors[:1] + _existing_errors[1:][-4:] if len(_existing_errors) > 5 else _existing_errors
                                _err_obj = json.dumps(_existing_errors)
                                c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (_err_obj, state.task_id))
                                _rt_db.commit()
                    except Exception as _swallow_e:
                        log.warning(f"_fail_task_no_token_and_session_check: swallowed exception: {_swallow_e}")
                        _record_swallowed("service._fail_task_no_token_and_session_check")
        except Exception as _e:
            log.warning(f"fail_task: R16.6 no-token check failed: {_e}")
    _isid = (state.task or {}).get("issue_session_id") or ""
    if _isid and state.exit_code < 0:
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute(
                    "SELECT exit_code FROM agent_tasks WHERE issue_session_id=? ORDER BY created_at DESC LIMIT 3",
                    (_isid,))
                rows = c.fetchall()
                if len(rows) >= 3 and all((r[0] or 0) < 0 for r in rows):
                    from src.api.session_store import update_issue_session
                    update_issue_session(_isid, runtime_session_id="", session_engine="")
                    log.info(f"fail_task: dead session detected (consecutive failures), cleared runtime_session_id for {_isid}")
        except Exception as e:
            log.warning(f"fail_task session check failed: {e}")


def _fail_task_terminal_log_and_baseline(state):
    state.ft = get_task(state.task_id) or {}
    log.warning(f"Task failed: {state.task_id} agent={state.ft.get('agent_type', '')} repo={state.ft.get('repo_key', '')} issue={state.ft.get('issue_id', '') or '-'} skill={state.ft.get('skill', '')} exit={state.exit_code} outcome={state.terminal_status} err={state.err_log}")
    if state.err_struct:
        try:
            _repeat = _record_baseline_failure(
                state.err_struct.get("issue"), state.err_struct.get("reason"), task_id=state.task_id,
                repo_key=str((state.task or {}).get("repo_key") or ""),
                error_type="WORKSPACE_BASELINE_MISMATCH")
            if _repeat.get("triggered"):
                _first_iso = datetime.fromtimestamp(
                    _repeat["first_at"], timezone.utc).isoformat()
                _last_iso = datetime.fromtimestamp(
                    _repeat["last_at"], timezone.utc).isoformat()
                log.error(
                    "baseline_mismatch_repeat issue=#{} reason={} count={} threshold={} "
                    "window_s={:.0f} first_at={} last_at={} path={} expected_baseline={} "
                    "actual_head={} ahead={} behind={} requested_baseline={} "
                    "expected_baseline_tip={} deduped={}".format(
                        _repeat.get("issue"), _repeat.get("reason"),
                        _repeat.get("count"), _repeat.get("threshold"),
                        _repeat.get("window_seconds") or 0, _first_iso, _last_iso,
                        state.err_struct.get("path", ""),
                        state.err_struct.get("expected_baseline", ""),
                        state.err_struct.get("actual_head", ""),
                        state.err_struct.get("ahead", ""),
                        state.err_struct.get("behind", ""),
                        state.err_struct.get("requested_baseline", ""),
                        state.err_struct.get("expected_baseline_tip", ""),
                        _repeat.get("deduped")))
            if _repeat.get("escalate") and _baseline_escalate_enabled():
                _esc = _escalate_baseline_issue(state.task, state.err_struct, _repeat)
                if _esc.get("escalated"):
                    log.info(f"Task {state.task_id} baseline escalation applied "
                             f"issue=#{state.err_struct.get('issue')} "
                             f"pause={_esc.get('pause')} label={_esc.get('label')} "
                             f"im={_esc.get('im')}")
        except Exception as _re:
            log.warning(f"fail_task: baseline repeat alert failed: {_re}")


def _fail_task_observability_and_notify(state):
    try:
        from src.domains.insight.public import record_task_terminal, record_task_failed
        _run_s = -1
        _total_s = -1
        if state.task:
            _now = datetime.now(timezone.utc)
            if state.task.get("started_at"):
                try:
                    _run_s = (_now - datetime.fromisoformat(state.task["started_at"])).total_seconds()
                except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
                    pass
            if state.task.get("created_at"):
                try:
                    _total_s = (_now - datetime.fromisoformat(state.task["created_at"])).total_seconds()
                except Exception:  # noqa: BLE001 - best-effort: fallback parse/default value, main path continues
                    pass
            record_task_terminal(state.task_id, state.task.get("event_type") or state.task.get("agent_type") or "other",
                                 state.task.get("runtime_id", 0), state.terminal_status, _run_s, _total_s)
            record_task_failed(state.task_id, state.task.get("event_type") or state.task.get("agent_type") or "other",
                               state.task.get("runtime_id", 0), str(state.error)[:200])
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    try:
        from src.domains.insight import public as _obs_public
        _obs_public.emit_event(f"task:{state.terminal_status}", task_id=state.task_id,
                               payload={"exit_code": state.exit_code, "error": str(state.error)[:200]})
    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
        pass
    try:
        from src.domains.runtime.engine.stall_observe import maybe_handle_blocked_failure
        maybe_handle_blocked_failure(state.task_id, state.task, state.error, state.exit_code)
    except Exception as _boe:
        log.warning(f"fail_task: blocked observability failed task={state.task_id}: {_boe}")
    try:
        _tf = _notify_terminal_failure(state.task_id, state.ft, state.error, state.exit_code, state.error_code,
                                       state.terminal_status)
        if _tf.get("notified"):
            log.info(f"fail_task: terminal failure notified task={state.task_id} "
                     f"reason={_tf.get('reason')}")
    except Exception as _tne:
        log.warning(f"fail_task: terminal failure notify failed task={state.task_id}: {_tne}")


FAIL_TASK_STAGE_FUNCS = (
    _fail_task_span,
    _fail_task_load_and_guard,
    _fail_task_stale_report_guard,
    _fail_task_termination_redispatch,
    _fail_task_backend_session_sandbox_retry,
    _fail_task_resource_and_transient_retry,
    _fail_task_blocked_status_and_span,
    _fail_task_archive_and_summary,
    _fail_task_event_finalize,
    _fail_task_skill_mismatch_converge,
    _fail_task_errors_and_status_update,
    _fail_task_token_expiry_check,
    _fail_task_no_token_and_session_check,
    _fail_task_terminal_log_and_baseline,
    _fail_task_observability_and_notify,
)

FAIL_TASK_STAGE_HELPERS = (
    _fail_task_token_expiry_prepare,
    _fail_task_token_expiry_notify,
)


_FAIL_TASK_ANNOTATIONS = dict(
    task_id=str,
    error=object,
    exit_code=int,
    error_code=str,
    task_errors=list | None,
    task=dict | None,
    term_rd=object,
    terminal_status=str | None,
    result_show=str | None,
    archived_hint=dict | None,
    fail_error_class=str | None,
    err_log=str | None,
    err_struct=dict | None,
    is_401=bool | None,
    ft=dict | None,
    token_expiry_ctx=tuple | None,
)

class FailTaskState:
    __slots__ = (
        'task_id',
        'error',
        'exit_code',
        'error_code',
        'task_errors',
        'task',
        'term_rd',
        'terminal_status',
        'result_show',
        'archived_hint',
        'fail_error_class',
        'err_log',
        'err_struct',
        'is_401',
        'ft',
        'token_expiry_ctx',
    )
    __annotations__ = build_annotations(__slots__, _FAIL_TASK_ANNOTATIONS)
    __required__ = frozenset({'task_id', 'error', 'exit_code', 'error_code', 'task_errors'})
    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)

def fail_task(task_id, error, exit_code=-1, error_code: str = "", task_errors=None):
    state = FailTaskState(task_id=task_id, error=error, exit_code=exit_code,
                          error_code=error_code, task_errors=task_errors)
    for _stage in FAIL_TASK_STAGE_FUNCS:
        _stage_result = _stage(state)
        if _stage_result is _STAGE_STOP:
            return None


def start_report_ingestion_loop(loop=None):
    """启动回报异步落库循环（FastAPI lifespan 调用，见 main.py）。"""
    try:
        import asyncio
        _loop = loop or asyncio.get_running_loop()
        _task = _loop.create_task(_ingestion_loop())
        return _task
    except Exception as e:
        log.warning(f"report ingestion loop not started (sync fallback): {e}")
        return None


_REPORT_FAILURE_COUNTS: dict = {}


def _record_report_failure(task_id: str, kind: str, reason: str):
    """回报失败落可见记录（agent_tasks.errors，追加合并 [-5:] 截断，不覆盖既有诊断）。"""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if not row:
                return
            _existing = []
            if row[0]:
                try:
                    _existing = json.loads(row[0]) or []
                except Exception:
                    _existing = [row[0]]
            _n = _REPORT_FAILURE_COUNTS.get(f"{task_id}:{kind}", 0) + 1
            _REPORT_FAILURE_COUNTS[f"{task_id}:{kind}"] = _n
            _entry = {
                "error_code": "REPORT_INGESTION_FAILED",
                "kind": kind,
                "task_id": task_id,
                "reason": str(reason)[:300],
                "retries": _n,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            _existing = [e for e in _existing
                         if not (isinstance(e, dict) and e.get("error_code") == "REPORT_INGESTION_FAILED"
                                 and e.get("kind") == kind)]
            _existing = _existing + [_entry]
            _existing = _existing[-5:]
            c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                      (json.dumps(_existing, ensure_ascii=False), task_id))
            _rt_db.commit()
            log.warning(f"report ingestion failed (recorded): task={task_id} kind={kind} "
                        f"retries={_n} reason={reason}")
    except Exception as _e:
        log.warning(f"_record_report_failure failed for {task_id}: {_e}")


async def _ingestion_loop():
    """攒批落库：messages/progress/usage 入队，批量写。complete/fail 仍同步（强一致）。"""
    import asyncio
    _report_queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
    global _ASYNC_REPORT_QUEUE
    _ASYNC_REPORT_QUEUE = _report_queue
    while True:
        try:
            batch = [await _report_queue.get()]
            while len(batch) < 50:
                try:
                    batch.append(await asyncio.wait_for(_report_queue.get(), timeout=0.2))
                except asyncio.TimeoutError:
                    break
            with db_lock:
                for kind, tid, payload, seq_start in batch:
                    try:
                        if kind == "messages":
                            report_messages(tid, payload, seq_start=seq_start)
                        elif kind == "progress":
                            report_progress(tid, payload)
                    except Exception as e:
                        log.warning(f"ingestion apply failed: {e}")
                        _record_report_failure(tid, kind, str(e))
                _rt_db.commit()
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning(f"ingestion loop error: {e}")
            await asyncio.sleep(1)


_ASYNC_REPORT_QUEUE = None


def enqueue_async_report(kind: str, task_id: str, payload, seq_start: int | None = None,
                         task: dict | None = None) -> dict | None:
    """异步回报入队（队列满降级同步，不丢数据）。seq_start：Issue #975 批次 seq 预留起点。

    返回（QA 复审，Spec #1）：同步兜底路径返回 report_messages 的实际落库回执
    （dict）；走异步队列时返回 None（实际回执以服务端 report_messages 日志为准）。
    task：路由层已读到的任务行，同步兜底时透传，避免 report_messages 再读一次。
    """
    q = _ASYNC_REPORT_QUEUE
    if q is None:
        if kind == "messages":
            return report_messages(task_id, payload, seq_start=seq_start, task=task)
        elif kind == "progress":
            report_progress(task_id, payload)
            return None
        return None
    try:
        q.put_nowait((kind, task_id, payload, seq_start))
        return None
    except Exception:
        if kind == "messages":
            return report_messages(task_id, payload, seq_start=seq_start, task=task)
        elif kind == "progress":
            report_progress(task_id, payload)
        return None


async def wait_task_terminal(task_id: str, timeout: float = 1800.0, poll_interval: float = 1.0) -> dict:
    """异步轮询任务直到终态（completed/failed/cancelled）。

    供 IM / web 等"入队 + 等结果"路径使用（见 multi-runtime-instance-design 配套）。
    超时抛 TimeoutError。返回终态 task dict（含 result_text / exit_code / usage_json.session_id）。

    poll_interval 从 3s 降为 1s——远端任务完成后飞书/web 等待者感知延迟减少 2/3，
    且不增加 DB 压力（单条 SELECT 查询 <1ms）。
    """
    import asyncio, time as _time
    deadline = _time.monotonic() + timeout
    while True:
        t = get_task(task_id)
        if t and t.get("status") in TASK_TERMINAL_STATUSES:
            return t
        if _time.monotonic() > deadline:
            raise TimeoutError(f"task {task_id} not finished within {timeout}s")
        await asyncio.sleep(poll_interval)


def batch_recover_stale_tasks(timeout_seconds: int = 300) -> dict:
    """Batch-recover stale dispatched tasks (Phase 5).

    Scans all dispatched tasks older than timeout_seconds that haven't started running.
    Requeues them back to queued status so other engines can claim.

    This replaces the per-claim stale check with a batch scan, reducing lock contention
    for 10万+ device scenarios.
    """
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)).isoformat()
    recovered = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT id, runtime_id, event_seq FROM agent_tasks "
                "WHERE status='dispatched' AND started_at IS NOT NULL AND started_at < ? "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM task_messages WHERE task_messages.task_id = agent_tasks.id"
                ") ORDER BY started_at ASC LIMIT 100",
                (cutoff,)
            )
            stale = c.fetchall()
            for row in stale:
                task_id, rid, seq = row[0], row[1], row[2]
                _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                c.execute(
                    "UPDATE agent_tasks SET status='queued', started_at=NULL"
                    + _qbs_sql + " WHERE id=? AND status='dispatched'",
                    _qbs_param + (task_id,)
                )
                if c.rowcount > 0:
                    if rid:
                        release_busy_slot(rid, cursor=c)
                    recovered.append({"task_id": task_id, "runtime_id": rid, "seq": seq})
            _rt_db.commit()
        except Exception as e:
            log.warning(f"batch_recover_stale_tasks failed: {e}")
            _rt_db.rollback()

    if recovered:
        log.info(f"Batch stale recovery: {len(recovered)} tasks requeued")
    return {"recovered": len(recovered), "tasks": recovered}


def heartbeat_consolidated(credential_id: int, runtime_ids: list[int], client_ip: str = "") -> dict:
    """Consolidated heartbeat (Phase 5): worker-level heartbeat instead of per-engine.

    One heartbeat call updates the credential + all its runtimes in a single transaction.
    Also triggers batch stale recovery opportunistically (every 10th heartbeat).
    """
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = _rt_db.cursor()
        c.execute(
            "UPDATE runtime_credentials SET last_seen_at=?, last_ip=? WHERE id=? AND status='active'",
            (now, client_ip, credential_id)
        )
        c.execute(
            "UPDATE runtime_credentials SET device_state='active', device_state_at=?"
            " WHERE id=? AND device_state!='active'",
            (now, credential_id)
        )
        if runtime_ids:
            ph = ",".join("?" for _ in runtime_ids)
            c.execute(
                f"UPDATE agent_runtimes SET status='online', last_seen_at=? WHERE id IN ({ph}) AND credential_id=?",
                [now] + runtime_ids + [credential_id]
            )
        _rt_db.commit()

    return {"status": "ok", "timestamp": now}


def reap_stale_runtimes() -> dict:
    """清理僵尸 runtime：把 last_seen_at 过期（> _RUNTIME_STALE_SECONDS）的远端引擎标 offline，
    并把绑定到这些 runtime 上的 dispatched 任务回收为 queued（防任务永久卡死）。

    场景：AI DevSpace 被删后 runtime 行残留 status=online 但 worker 不再心跳。
    由 main.py 每 60 秒调用一次（_reap_stale_loop）。
    """
    from src.domains.runtime.engine.health import parse_dt
    now = time.time()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=_RUNTIME_STALE_SECONDS)).isoformat()
    _recover_cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=_get_recover_stale_cfg())).isoformat()
    reaped = []
    with db_lock:
        c = _rt_db.cursor()
        try:
            c.execute(
                "SELECT id, name, credential_id, last_seen_at FROM agent_runtimes "
                "WHERE status='online' AND credential_id > 0 "
                "AND (last_seen_at IS NULL OR last_seen_at='' OR last_seen_at < ?)",
                (cutoff_iso,)
            )
            stale = c.fetchall()
            for row in stale:
                rid, rname, cid = row[0], row[1], row[2]
                c.execute(
                    "UPDATE agent_runtimes SET status='offline' WHERE id=?",
                    (rid,)
                )
                _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
                c.execute(
                    "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, attempts=attempts+1"
                    + _qbs_sql + " WHERE runtime_id=? AND status='dispatched'",
                    _qbs_param + (rid,)
                )
                recovered = c.rowcount
                try:
                    from src.domains.runtime.engine.task_timeout import (AGENT_TIMEOUT_DEFAULTS,
                                                          DEFAULT_TASK_TIMEOUT, load_timeout_config)
                    _cfg_ad = load_timeout_config().get("agent_defaults") or {}
                    _min_to = min([DEFAULT_TASK_TIMEOUT,
                                   _WORKER_TASK_TIMEOUT_DEFAULT] +
                                  [float(v) for v in AGENT_TIMEOUT_DEFAULTS.values()] +
                                  [float(v) for v in _cfg_ad.values()
                                   if isinstance(v, (int, float)) and float(v) > 0])
                except Exception:
                    _min_to = float(_TASK_RECOVER_STALE_SECONDS)
                _wide_cutoff = (datetime.now(timezone.utc) - timedelta(
                    seconds=min(_min_to, _TASK_RECOVER_STALE_SECONDS))).isoformat()
                c.execute(
                    "SELECT id, agent_type, started_at, env_extra FROM agent_tasks"
                    " WHERE runtime_id=? AND status='running'"
                    "   AND (started_at IS NULL OR started_at='' OR started_at < ?)",
                    (rid, _wide_cutoff)
                )
                for _task_id, _agent_t, _started_at, _task_env_raw in c.fetchall():
                    _task_env = _parse_reap_task_env(_task_env_raw, _task_id)
                    _cut = _recover_cutoff_for_agent(_agent_t or "", _task_env)
                    if _started_at and _cut and _started_at >= _cut:
                        continue
                    try:
                        if task_recently_active(_task_id):
                            log.info(f"reap_stale_runtimes: skip requeue task {_task_id} "
                                     f"(recent task_messages activity, runtime offline)")
                            continue
                    except Exception as _ae:
                        log.warning(f"reap_stale_runtimes: activity guard failed for "
                                    f"task {_task_id}: {_ae}")
                    _qbs_sql2, _qbs_param2 = _queued_baseline_set_fragment()
                    c.execute(
                        "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0,"
                        " attempts=attempts+1"
                        + _qbs_sql2 + " WHERE id=? AND status='running'",
                        _qbs_param2 + (_task_id,)
                    )
                    recovered += c.rowcount
                if recovered > 0:
                    c.execute(
                        "UPDATE agent_runtimes SET busy_slots=0 WHERE id=?",
                        (rid,)
                    )
                reaped.append({"runtime_id": rid, "name": rname, "recovered_tasks": recovered})
            if stale:
                _rt_db.commit()
        except Exception as e:
            log.warning(f"reap_stale_runtimes failed: {e}")
            try:
                _rt_db.rollback()
            except Exception as _swallow_e:
                log.warning(f"reap_stale_runtimes: swallowed exception: {_swallow_e}")
                _record_swallowed("service.reap_stale_runtimes")

    try:
        _check_stale_queued_tasks()
    except Exception as _sqe:
        log.warning(f"reap_stale_runtimes: _check_stale_queued_tasks failed: {_sqe}")

    try:
        _rel = _release_capacity_pinned_tasks()
        if _rel.get("released"):
            log.info(f"reap_stale_runtimes: released {_rel['released']} capacity-pinned "
                     f"task(s) to pool (scanned={_rel.get('scanned')})")
    except Exception as _rce:
        log.warning(f"reap_stale_runtimes: _release_capacity_pinned_tasks failed: {_rce}")

    try:
        from src.domains.runtime.engine.sandbox_capacity import reconcile_cloud_max_concurrent
        reconcile_cloud_max_concurrent()
    except Exception as _ce:
        log.warning(f"reap_stale_runtimes: cloud max_concurrent reconcile failed: {_ce}")

    try:
        from src.domains.runtime.engine.binding_health import sweep_scene_binding_health
        _bh = sweep_scene_binding_health()
        if not _bh.get("skipped") and (_bh.get("unbound") or _bh.get("error")):
            log.info(f"reap_stale_runtimes: binding health sweep {_bh}")
    except Exception as _bh_e:
        log.warning(f"reap_stale_runtimes: binding health sweep failed: {_bh_e}")

    try:
        from src.domains.runtime.engine.engine_select import _detach_dead_engine_bindings
        _detach_dead_engine_bindings()
    except Exception as _de:
        log.warning(f"reap_stale_runtimes: _detach_dead_engine_bindings failed: {_de}")

    return {"reaped": reaped}


_STALE_QUEUED_THRESHOLD = int(os.environ.get("HEALTH_STALE_QUEUED_THRESHOLD", "120"))
_STALE_QUEUED_HARD_THRESHOLD = int(
    os.environ.get("HEALTH_STALE_QUEUED_HARD_THRESHOLD", "900"))

_STALE_SWEEP_MAX_TASKS = int(
    os.environ.get("GRAPE_STALE_SWEEP_MAX_TASKS", "8") or 8)

_UNCLAIMED_GRACE_MARKER = "unclaimed_grace_at="
_UNCLAIMED_GRACE_SECONDS = int(
    os.environ.get("HEALTH_STALE_QUEUED_GRACE_SECONDS", "120"))
_UNCLAIMED_GRACE_ENABLED = (
    os.environ.get("HEALTH_STALE_QUEUED_GRACE_ENABLED", "1").strip().lower()
    not in ("0", "false", "off", "no"))

_SERVER_CLAIM_COMPENSATION_ENABLED = (
    os.environ.get("GRAPE_SERVER_CLAIM_COMPENSATION", "1").strip().lower()
    not in ("0", "false", "off", "no"))

_UNCLAIMED_GRACE_EXHAUSTED_NOTE = (
    "[unclaimed_grace] exhausted 已复查同会话占槽与 claimer 可认领性并延长一次宽限，"
    "宽限用尽仍未被认领（Issue #5360）")

_ALL_BUSY_GRACE_MARKER = "all_busy_grace_at="
_ALL_BUSY_GRACE_SECONDS = int(
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_SECONDS", "120"))
_ALL_BUSY_GRACE_ENABLED = (
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_ENABLED", "1").strip().lower()
    not in ("0", "false", "off", "no"))
_ALL_BUSY_RELEASE_WINDOW_SECONDS = int(
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_WINDOW_SECONDS", "30"))
_ALL_BUSY_RELEASE_MIN_COUNT = int(
    os.environ.get("HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_MIN_COUNT", "1"))

_ALL_BUSY_GRACE_EXHAUSTED_NOTE = (
    "已为满载但近窗口有释放的池延长一次容量宽限，宽限用尽仍满载（Issue #5470）")
_ALL_BUSY_CAPACITY_SHORTAGE_NOTE = (
    "近窗口内池内无可释放终态任务，判定容量真不足，建议扩池（提高 max_concurrent 或新增引擎）"
    "（Issue #5470）")


def _read_task_errors(c, task_id: str):
    """读 queued 任务的 errors（无行/异常 → None，调用方据此不下宽限结论）。"""
    try:
        _row = c.execute("SELECT errors FROM agent_tasks WHERE id=? AND status='queued'",
                         (task_id,)).fetchone()
        return None if not _row else (_row[0] or "")
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: grace read errors failed for {task_id}: {_e}")
        return None


def _unclaimed_grace_granted_epoch(errors_text: str):
    """errors 中的宽限授予时间戳（epoch 秒）；未授予/不可解析 → None。"""
    _m = re.search(_UNCLAIMED_GRACE_MARKER + r"([0-9T:.\-+Z]+)", errors_text or "")
    if not _m:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        return parse_dt(_m.group(1))
    except Exception:
        return None


def _request_claim_pull() -> bool:
    """Issue #5360：唤醒本机 claimer 立即拉取一次 claim（集中 import/try-except）。

    claim 唤醒是尽力而为，失败只影响「提前拉取」不影响宽限判定，故吞异常并留 debug。
    """
    try:
        from src.domains.runtime.engine.local_claimer import request_claim_now
        request_claim_now()
        return True
    except Exception as _e:
        log.debug(f"_check_stale_queued_tasks: request_claim_now failed: {_e}")
        return False


def _request_bound_claim_for_runtime(runtime_id: int, task_id: str, event_seq: int,
                                     tag: str = "") -> bool:
    """Issue #7400：把 bound claim 的 expected 身份投递给目标引擎（本机/远端）。"""
    try:
        from src.domains.runtime.engine.local_claimer import request_bound_claim_for_runtime
        return bool(request_bound_claim_for_runtime(runtime_id, task_id, event_seq, tag))
    except Exception as _e:
        log.debug(f"_check_stale_queued_tasks: request_bound_claim_for_runtime "
                  f"({runtime_id}, {task_id}) failed: {_e}")
        return False


def _server_claim_compensation(c, task_id: str, track: str) -> bool:
    """Issue #7400：900s 硬窗口命中 unclaimed 后的服务端定向挑单补偿。

    判死前按 tag/scope 选出可用且有空槽的目标引擎，把「由你认领并执行这条任务」的
    bound claim 请求（expected_task_id + expected_event_seq）投递给它。补偿**不代替
    引擎认领**——服务端认领后没有执行器，任务会停在 running 悬空，随后按「claim 后
    未建会话」再判死，只是换了个失败桶。真正的认领与执行由目标引擎在自己的原子
    claim（``claim_by_tag`` / ``claim`` bound 路径）里完成：本机引擎被 claimer 循环
    唤醒后拉取，远端 worker 从心跳回执的 ``wake_claims`` 取身份后认领执行。

    返回 True = 任务已离开 queued（本函数执行期间被其他主控认领），调用方跳过本轮
    判死；False = 已投递唤醒或无可投递目标，交回既有宽限与判死链兜底。
    仅 unclaimed 桶调用，all_busy/capability_mismatch/physically_unreachable/
    broadcast_disabled 不进入。Lock contract：调用方已持有 db_lock。
    """
    if not _SERVER_CLAIM_COMPENSATION_ENABLED:
        return False
    try:
        c.execute(
            "SELECT status, COALESCE(pool_tag,''), COALESCE(pool_engine_ids,''), "
            "COALESCE(pool_selector,''), COALESCE(repo_key,''), COALESCE(user_id,0), "
            "COALESCE(runtime_id,0), COALESCE(pool_engine_source,''), COALESCE(event_seq,0) "
            "FROM agent_tasks WHERE id=?", (task_id,))
        _row = c.fetchone()
    except Exception as _re:
        log.debug(f"_server_claim_compensation: read task {task_id} failed: {_re}")
        return False
    if not _row:
        return False
    (_status, _tag, _peids, _psel, _repo, _uid, _rid,
     _source, _seq) = _row
    if (_status or "") != "queued":
        return True
    if not _seq:
        return False
    _directed = int(_rid or 0) > 0 or (_source or "") == "directed"
    _explicit = (not _directed) and (_source or "") != "auto"
    if track == "selector":
        try:
            _sel = json.loads(_psel) if _psel else None
        except Exception:
            _sel = None
        if not isinstance(_sel, dict) or not (_sel.get("tags") or []):
            return False
        _candidates = _selector_candidate_engine_ids(
            _sel, _tag or "", repo_key=_repo or "", task_user_id=_uid or 0)
    elif track == "id":
        if not (_directed or _explicit):
            return False
        try:
            _candidates = [int(_x) for _x in (json.loads(_peids) if _peids else [])]
        except Exception:
            _candidates = []
        if not _candidates and _directed and int(_rid or 0) > 0:
            _candidates = [int(_rid)]
    else:
        return False
    _targets: list[int] = []
    for _eid in _candidates:
        try:
            _f = _engine_facts(c, _eid, _tag or "", _repo or "", _uid or 0,
                               require_broadcast=False)
        except Exception:
            _f = None
        if not _f or not _f.get("usable"):
            continue
        if not _engine_has_free_slot(c, int(_eid)):
            continue
        _targets.append(int(_eid))
    if not _targets:
        return False
    _delivered: list[int] = []
    for _eid in _targets:
        if _request_bound_claim_for_runtime(_eid, task_id, int(_seq), _tag or ""):
            _delivered.append(int(_eid))
    if _delivered:
        log.warning(f"_check_stale_queued_tasks: task {task_id} unclaimed past hard "
                    f"window -> delivered bound-claim request to engine(s) {_delivered} "
                    f"({track} track, Issue #7400)")
    try:
        c.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
        _st = c.fetchone()
    except Exception:
        _st = None
    return bool(_st and (_st[0] or "") != "queued")


def _grant_unclaimed_grace(c, task_id: str, track: str, errors_text: str) -> bool:
    """授予一次宽限（marker 写 errors，无 DDL），随后主动触发 claim 拉取。

    Lock contract：调用方已持有 db_lock。
    """
    _now = datetime.now(timezone.utc).isoformat()
    _note = (f"{_UNCLAIMED_GRACE_MARKER}{_now} [unclaimed_grace] {track} 轨在 "
             f"{_STALE_QUEUED_HARD_THRESHOLD}s 硬窗口命中 unclaimed；已复查同会话占槽与 "
             f"claimer 可认领性（存在空闲引擎），延长 {_UNCLAIMED_GRACE_SECONDS}s 宽限并"
             f"主动触发 claim 拉取（Issue #5360）")
    try:
        from src.domains.runtime.engine.queue_starve import append_diag
        _new = append_diag(errors_text, _note)
        if _UNCLAIMED_GRACE_MARKER not in (_new or ""):
            log.warning(f"_check_stale_queued_tasks: grace marker not persisted for {task_id} "
                        f"-> refuse grant (fail-closed)")
            return False
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued'",
                  (_new, task_id))
        if c.rowcount <= 0:
            return False
        _rt_db.commit()
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: grant unclaimed grace failed for {task_id}: {_e}")
        return False
    _request_claim_pull()
    log.warning(f"_check_stale_queued_tasks: task {task_id} hard-window unclaimed -> "
                f"granted one {_UNCLAIMED_GRACE_SECONDS}s grace + triggered claim pull "
                f"(Issue #5360)")
    return True


def _unclaimed_grace_decision(c, task_id: str, track: str) -> str:
    """unclaimed 判死前的宽限决策。

    - granted：本轮刚授予一次宽限（调用方跳过判死）；
    - waiting：宽限进行中（调用方继续等待，并再次触发 claim 拉取）；
    - exhausted：宽限已用尽仍 unclaimed（调用方判死并写明已复查/宽限）；
    - disabled：宽限关闭或无法确认，按既有语义判死。
    """
    if not _UNCLAIMED_GRACE_ENABLED:
        return "disabled"
    _errors = _read_task_errors(c, task_id)
    if _errors is None:
        return "disabled"
    if _UNCLAIMED_GRACE_MARKER not in (_errors or ""):
        return "granted" if _grant_unclaimed_grace(c, task_id, track, _errors) else "disabled"
    _granted = _unclaimed_grace_granted_epoch(_errors)
    if _granted is None:
        return "exhausted"
    if time.time() < _granted + _UNCLAIMED_GRACE_SECONDS:
        _request_claim_pull()
        return "waiting"
    return "exhausted"


def _recent_release_count(c, engine_ids: list, window_seconds: int):
    """Issue #5470：统计池内引擎近 ``window_seconds`` 秒的终态释放数。

    数据源为既有 ``agent_tasks.completed_at``（无需新增表）；终态集合复用单源
    ``TASK_TERMINAL_STATUSES``（含 timeout_failed / blocked），与 update_task_status
    释放槽位口径一致，避免只由这两类释放时被误判为容量真不足。
    查询限定 ``runtime_id`` 集合 + 时间窗，命中 ``idx_agent_tasks_runtime_status`` 的
    ``(runtime_id,status)`` 前缀做过滤；``completed_at`` 不在该索引内，仍需回表取列，
    并非纯覆盖索引扫描。
    读取失败返回 ``None``，调用方据此保守回落到既有判死逻辑（不引入新失败模式）。
    Lock contract：调用方已持有 db_lock。
    """
    if not engine_ids or window_seconds <= 0:
        return 0
    _ids = []
    for _eid in engine_ids:
        try:
            _ids.append(int(_eid))
        except (TypeError, ValueError):
            continue
    if not _ids:
        return 0
    _cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).isoformat()
    _ph = ",".join("?" for _ in _ids)
    _st_ph = ",".join("?" for _ in TASK_TERMINAL_STATUSES)
    try:
        c.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id IN (" + _ph + ") "
            "AND status IN (" + _st_ph + ") AND completed_at >= ?",
            tuple(_ids) + tuple(TASK_TERMINAL_STATUSES) + (_cutoff,))
        _r = c.fetchone()
        return int(_r[0]) if _r else 0
    except Exception as _e:
        log.warning(f"_recent_release_count failed for engines {_ids}: {_e}")
        return None


def _all_busy_grace_granted_epoch(errors_text: str):
    """errors 中的 all_busy 宽限授予时间戳（epoch 秒）；未授予/不可解析 → None。

    取**最后**一个 marker：跨排队 episode 的历史 marker 由决策/授予路径清理，
    仍保留取最后以防顺序异常。
    """
    _ms = re.findall(_ALL_BUSY_GRACE_MARKER + r"([0-9T:.\-+Z]+)", errors_text or "")
    if not _ms:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        return parse_dt(_ms[-1])
    except Exception:
        return None


def _strip_all_busy_grace_markers(text: str) -> str:
    """清掉历史 all_busy 宽限 marker（跨排队 episode 时避免旧 marker 被当作本轮已授予）。"""
    return re.sub(_ALL_BUSY_GRACE_MARKER + r"[0-9T:.\-+Z]+", "", text or "")


def _task_queued_episode_epoch(c, task_id: str):
    """当前排队 episode 起点 epoch（= max(created_at, serial_wait_since)）；无法判定 → None。

    各回收/回炉/重派路径均经 ``_queued_baseline_set_fragment`` 刷新 ``serial_wait_since``，
    claim→running 时清空；用它圈定「本轮排队」，使上一轮遗留的 all_busy marker 失效。
    ``None`` 表示无法判定（读失败/无时间列）→ 调用方按 marker 仍属本轮处理（保守）。
    """
    try:
        from src.domains.runtime.engine.health import parse_dt
        _col = "serial_wait_since" if _has_queued_baseline_column() else "NULL"
        _row = c.execute(
            f"SELECT created_at, {_col} FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception:
        return None
    if not _row:
        return None
    _epochs = []
    for _v in (_row[0], _row[1]):
        if not _v:
            continue
        try:
            _e = parse_dt(_v)
        except Exception:
            _e = None
        if _e is not None:
            _epochs.append(_e)
    return max(_epochs) if _epochs else None


def _all_busy_grace_marker_is_current(c, task_id: str, granted_epoch) -> bool:
    """marker 是否属于当前排队 episode（granted_epoch >= 本轮排队基线）。"""
    if granted_epoch is None:
        return False
    _base = _task_queued_episode_epoch(c, task_id)
    if _base is None:
        return True
    return granted_epoch >= _base


def _grant_all_busy_grace(c, task_id: str, track: str, errors_text: str,
                          recent_release: int) -> bool:
    """授予一次 all_busy 容量宽限（marker 写 errors，写后校验 fail-closed）。

    UPDATE 带 ``marker 缺省`` 谓词：多主控并发只有一方能写入成功（rowcount>0），
    另一方 rowcount=0 由调用方复读判定为已授予（waiting），不会重复授予或误判死。
    Lock contract：调用方已持有 db_lock。
    """
    _now = datetime.now(timezone.utc).isoformat()
    _note = (f"{_ALL_BUSY_GRACE_MARKER}{_now} [all_busy_grace] {track} 轨在 "
             f"{_STALE_QUEUED_HARD_THRESHOLD}s 硬窗口命中 all_busy；近 "
             f"{_ALL_BUSY_RELEASE_WINDOW_SECONDS}s 内池内释放 {recent_release} 个终态任务，"
             f"判定为满载但即将释放，延长 {_ALL_BUSY_GRACE_SECONDS}s 容量宽限（Issue #5470）")
    try:
        from src.domains.runtime.engine.queue_starve import append_diag
        _new = append_diag(_strip_all_busy_grace_markers(errors_text), _note)
        if _ALL_BUSY_GRACE_MARKER not in (_new or ""):
            log.warning(f"_check_stale_queued_tasks: all_busy grace marker not persisted for "
                        f"{task_id} -> refuse grant (fail-closed)")
            return False
        c.execute(
            "UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued' "
            "AND (errors IS NULL OR instr(errors, ?) = 0)",
            (_new, task_id, _ALL_BUSY_GRACE_MARKER))
        if c.rowcount <= 0:
            return False
        _rt_db.commit()
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: grant all_busy grace failed for {task_id}: {_e}")
        return False
    _request_claim_pull()
    log.warning(f"_check_stale_queued_tasks: task {task_id} hard-window all_busy -> "
                f"granted one {_ALL_BUSY_GRACE_SECONDS}s capacity grace "
                f"(recent_release={recent_release}, Issue #5470)")
    return True


def _all_busy_grace_decision(c, task_id: str, engine_ids: list, track: str) -> tuple:
    """all_busy 判死前的容量宽限决策（Issue #5470）。

    返回 ``(state, recent_release)``，``recent_release`` 供告警复用、避免二次查询：

    - granted：本轮刚授予一次宽限（调用方跳过判死）；
    - waiting：宽限进行中（调用方继续等待）；
    - exhausted：宽限已用尽仍满载（调用方判死并写明已宽限）；
    - no_capacity：近窗口内无释放，容量真不足（调用方判死并输出容量告警）；
    - disabled：宽限关闭或释放速率读取失败，保守回落既有判死逻辑。

    marker 只在当前排队 episode 内有效：任务被 claim 后再次回炉（serial_wait_since 刷新）
    时旧 marker 视为过期，可重新获得一轮宽限。
    Lock contract：调用方已持有 db_lock。
    """
    if not _ALL_BUSY_GRACE_ENABLED:
        return "disabled", None
    _errors = _read_task_errors(c, task_id)
    if _errors is None:
        return "disabled", None
    _granted = (_all_busy_grace_granted_epoch(_errors)
                if _ALL_BUSY_GRACE_MARKER in (_errors or "") else None)
    if _granted is not None and _all_busy_grace_marker_is_current(c, task_id, _granted):
        if time.time() < _granted + _ALL_BUSY_GRACE_SECONDS:
            _request_claim_pull()
            return "waiting", None
        return "exhausted", None
    if _granted is not None:
        _cleared = _strip_all_busy_grace_markers(_errors)
        if _ALL_BUSY_GRACE_MARKER not in _cleared:
            try:
                c.execute("UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued'",
                          (_cleared, task_id))
                if c.rowcount > 0:
                    _rt_db.commit()
                    _errors = _cleared
            except Exception as _ce:
                log.warning(f"_check_stale_queued_tasks: clear stale all_busy marker "
                            f"failed for {task_id}: {_ce}")
    _recent = _recent_release_count(c, engine_ids, _ALL_BUSY_RELEASE_WINDOW_SECONDS)
    if _recent is None:
        return "disabled", None
    if _recent < _ALL_BUSY_RELEASE_MIN_COUNT:
        return "no_capacity", _recent
    if _grant_all_busy_grace(c, task_id, track, _errors, _recent):
        return "granted", _recent
    _now_errors = _read_task_errors(c, task_id)
    if _now_errors is not None:
        _now_granted = _all_busy_grace_granted_epoch(_now_errors)
        if _now_granted is not None and _all_busy_grace_marker_is_current(
                c, task_id, _now_granted):
            return "waiting", _recent
    return "disabled", None


def _evaluate_all_busy_grace(c, task_id: str, engine_ids: list, track: str,
                             pool_tag: str = "") -> tuple:
    """id/selector 双轨共用的 all_busy 宽限收口，避免两轨决策/告警块漂移。

    返回 ``(skip, note)``：``skip=True`` 表示调用方应 continue 等待；否则 ``note`` 为
    判死附注（exhausted/no_capacity 时非空，且已输出容量告警）。Lock contract：已持有 db_lock。
    """
    try:
        _state, _recent = _all_busy_grace_decision(c, task_id, engine_ids, track)
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: {track} all_busy grace decision "
                    f"failed for {task_id}: {_e}")
        return False, ""
    if _state in ("granted", "waiting"):
        return True, ""
    if _state in ("exhausted", "no_capacity"):
        _note = (_ALL_BUSY_GRACE_EXHAUSTED_NOTE if _state == "exhausted"
                 else _ALL_BUSY_CAPACITY_SHORTAGE_NOTE)
        _log_all_busy_capacity_alert(c, task_id, engine_ids, pool_tag, _recent)
        return False, _note
    return False, ""


def _log_all_busy_capacity_alert(c, task_id: str, engine_ids: list, pool_tag: str = "",
                                 recent_release=None):
    """Issue #5470：真容量不足判死时输出 WARNING 容量告警/扩池建议。

    只为可观测：包含池 tag、各引擎实占/max、近窗口释放计数。引擎信息与实占均批量查询
    （避免 db_lock 内逐引擎 N+1）；``recent_release`` 由决策结果复用，缺省时才回查。
    Lock contract：调用方已持有 db_lock。
    """
    _ids = []
    for _eid in engine_ids:
        try:
            _ids.append(int(_eid))
        except (TypeError, ValueError):
            continue
    _details = []
    if _ids:
        _ph = ",".join("?" for _ in _ids)
        try:
            c.execute("SELECT id, name, max_concurrent FROM agent_runtimes WHERE id IN ("
                      + _ph + ")", tuple(_ids))
            _cfg = {int(_r[0]): (_r[1], _r[2]) for _r in c.fetchall()}
        except Exception:
            _cfg = {}
        try:
            _slot_ph = ",".join("?" for _ in _SLOT_OCCUPYING_STATUSES)
            c.execute("SELECT runtime_id, COUNT(*) FROM agent_tasks WHERE runtime_id IN ("
                      + _ph + ") AND status IN (" + _slot_ph + ") "
                      "GROUP BY runtime_id",
                      tuple(_ids) + _SLOT_OCCUPYING_STATUSES)
            _active = {int(_r[0]): int(_r[1] or 0) for _r in c.fetchall()}
        except Exception:
            _active = {}
        for _eid in _ids:
            _name, _max = _cfg.get(_eid, (None, None))
            _n = _active.get(_eid, 0)
            if _max is None:
                _details.append(f"{_name or _eid}(active={_n})")
            else:
                _details.append(f"{_name or _eid}(active={_n}/max={_max})")
    if recent_release is None:
        recent_release = _recent_release_count(c, engine_ids, _ALL_BUSY_RELEASE_WINDOW_SECONDS)
    log.warning(
        f"all_busy capacity exhausted for task {task_id}: pool_tag={pool_tag or '-'} "
        f"engines=[{', '.join(_details)}] recent_release({_ALL_BUSY_RELEASE_WINDOW_SECONDS}s)="
        f"{recent_release}; 建议扩池（提高 max_concurrent 或新增引擎）(Issue #5470)")


def _has_queued_baseline_column() -> bool:
    """Issue #3635：agent_tasks 是否有 ``serial_wait_since`` 专用计时列。

    旧库/精简测试 schema 可能尚无该列（生产库由注册式迁移 202611260017 补齐）；
    缺列时各路径回落以 ``created_at`` 为基线（仅新建即入队的任务，语义正确）。
    """
    return "serial_wait_since" in _table_columns("agent_tasks")


from src.domains.runtime.engine.queued_baseline import (  # noqa: E402
    queued_baseline_set_fragment as _qbs_set_fragment,
    queued_baseline_clear_fragment as _qbs_clear_fragment,
)


def _queued_baseline_set_fragment() -> tuple[str, tuple]:  # noqa: F811
    """Issue #3635：900s 硬窗口计时基线 SET 片段（A8 单一来源，见 queued_baseline.py）。"""
    return _qbs_set_fragment()


def _queued_baseline_clear_fragment() -> tuple[str, tuple]:  # noqa: F811
    """Issue #3635：claim 转 running 时清空计时基线（A8 单一来源，见 queued_baseline.py）。"""
    return _qbs_clear_fragment()


def _mark_waiting_serialized_session(c, tid: str, holder: str):
    """Issue #3635：同会话兄弟仍占槽 → 跳过判死并重置 900s 硬窗口计时基线。

    任务仍是 queued、不改状态；计时基线写入专用列 ``serial_wait_since``，**不改写**
    ``created_at``——后者同时驱动 FIFO（claim/claim_by_tag ``ORDER BY created_at``）
    与任务年龄/审计，每次 sweep 重写会把排队任务挪到队尾、年龄失真。
    result_text 记录 ``waiting_serialized_session=<holder>`` 供审计；仅当其为空或已是
    waiting_serialized_session=... 时覆盖，保留更具体的既有说明。
    """
    _now = datetime.now(timezone.utc).isoformat()
    _mark_text = (f"waiting_serialized_session={holder}（同 issue_session 已有 dispatched/running "
                  f"兄弟占槽，排队合法，兄弟终态后重新计时）")
    _baseline_col = ("serial_wait_since" if _has_queued_baseline_column()
                     else "created_at")
    try:
        c.execute(
            f"UPDATE agent_tasks SET {_baseline_col}=?, "
            "result_text=CASE WHEN COALESCE(result_text,'')='' "
            "OR result_text LIKE 'waiting_serialized_session=%' THEN ? ELSE result_text END "
            "WHERE id=? AND status='queued'",
            (_now, _mark_text, tid))
        _rt_db.commit()
        log.info(f"_check_stale_queued_tasks: task {tid} waiting_serialized_session={holder}, "
                 f"skip judgement and reset hard-window baseline this round (Issue #3635)")
    except Exception as _e:
        log.warning(f"_check_stale_queued_tasks: record waiting_serialized_session "
                    f"for {tid} failed: {_e}")


def _task_pool_engine_source(c, task_id: str) -> str:
    """读取任务的 pool_engine_source（缺列/异常按空串，保持既有 '' 语义）。"""
    try:
        c.execute("SELECT pool_engine_source FROM agent_tasks WHERE id=?", (task_id,))
        _sr = c.fetchone()
        return (_sr[0] or "") if _sr else ""
    except Exception:
        return ""


def _resolve_stale_broadcast_disabled(c, task_id, engine_ids, task_tag, task_repo, task_uid,
                                      task_source, require_broadcast,
                                      explicit=False, hard_expired=False) -> bool:
    """Issue #5935：健康分达标但不可认领时，先区分「广播关闭」与真不可达。

    广播关闭或满载都是绑定自身的问题，不再按 ``source=auto`` 降级改派全局池（Issue
    #6990 收口）：满载在硬窗口内等待、越过硬窗口按 #5470 容量宽限收口；广播关闭直接
    诚实失败并指向开关/改绑。返回 True = 已由本桶处理，调用方直接 ``continue``；
    False = 并非广播关闭/满载，交回 #1487 的物理不可达路径。
    Issue #6719：容量优先——广播关闭且满载归 ``all_busy``。
    ``explicit`` 与调用方的显式语境同判据，决定失败文案口径。
    调用方已持有 db_lock。
    """
    _bucket = _classify_unclaimed_reason(
        c, engine_ids, task_tag or "",
        repo_key=task_repo or "", task_user_id=task_uid or 0,
        require_broadcast=require_broadcast)
    if _bucket == "tag_map_empty":
        log.warning(f"_check_stale_queued_tasks: engine(s) {engine_ids} have no tag "
                    f"capability for {task_tag or '-'} -> fail task {task_id} (Issue #7400)")
        _fail_task_pool_unclaimed(
            c, task_id, engine_ids, task_tag or "",
            waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
            repo_key=task_repo or "", task_user_id=task_uid or 0,
            require_broadcast=require_broadcast, explicit=explicit)
        return True
    if _bucket == "all_busy":
        if not hard_expired:
            return True
        _skip, _note = _evaluate_all_busy_grace(
            c, task_id, engine_ids, "id", task_tag or "")
        if _skip:
            return True
        _fail_task_pool_unclaimed(
            c, task_id, engine_ids, task_tag or "",
            waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
            repo_key=task_repo or "", task_user_id=task_uid or 0,
            require_broadcast=require_broadcast, explicit=explicit,
            note=_note)
        return True
    if _bucket != "broadcast_disabled":
        return False
    _source = task_source or _task_pool_engine_source(c, task_id)
    log.warning(f"_check_stale_queued_tasks: engine(s) {engine_ids} broadcast disabled, "
                f"source={_source or '-'} -> fail task {task_id} (Issue #5935/#6719/#6990)")
    _fail_task_pool_unclaimed(
        c, task_id, engine_ids, task_tag or "",
        waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
        repo_key=task_repo or "", task_user_id=task_uid or 0,
        require_broadcast=require_broadcast, explicit=explicit)
    return True


def _fail_task_binding_unbound(c, task_id: str, state: dict, repo_key: str = "",
                               agent_type: str = ""):
    """Issue #5512：场景绑定实例全部解析不到（unbound）→ 快速失败 + 告警。

    与 ``_fail_task_pool_unreachable``（引擎存在但不可达）区分：这里绑定本身已悬空，
    重试/等待都不会自愈，必须显式失败并产出告警事件，提示重新绑定。
    Lock contract：调用方已持有 db_lock。
    """
    from datetime import datetime, timezone
    try:
        from src.domains.runtime.engine.binding_health import (
            alert_binding_unbound, fast_fail_seconds, unbound_fast_fail_reason)
    except Exception:  # noqa: BLE001 - 观测模块异常不得阻断判死
        fast_fail_seconds = lambda: 120  # noqa: E731
        unbound_fast_fail_reason = lambda s, repo_key="": "[unbound] 绑定实例全部解析不到"  # noqa: E731
        alert_binding_unbound = None
    scene_id = (state or {}).get("scene_id") or ""
    reason = unbound_fast_fail_reason(state or {}, repo_key=repo_key)
    reason += f"（快速失败窗口 {fast_fail_seconds()}s）"
    _now = datetime.now(timezone.utc).isoformat()
    _fail_task_with_reason(
        c, task_id, reason, _now,
        log_msg=f"task {task_id} failed: scene binding unbound (Issue #5512) "
                f"scene={scene_id} agent={agent_type}")
    if alert_binding_unbound is not None and scene_id:
        try:
            alert_binding_unbound(repo_key, scene_id, agent_type, state or {})
        except Exception as _ae:
            log.warning(f"_fail_task_binding_unbound: alert failed for {task_id}: {_ae}")


def _consecutive_unclaimed_streak(c, scene_id: str, agent_type: str,
                                  limit: int = 20) -> int:
    """Issue #5512：同场景同角色最近连续 unclaimed 失败次数（可审计留痕）。

    只统计「连续」：从最近一条终态任务往前数，遇到非 unclaimed 失败/成功即停止。
    查询异常回落 0（不因一次 DB 抖动误触发归因告警）。Lock contract：调用方已持有锁。
    """
    if not scene_id:
        return 0
    try:
        c.execute(
            "SELECT a.status, a.errors FROM agent_tasks a "
            "JOIN events e ON e.seq = a.event_seq "
            "WHERE e.scene_id=? AND a.agent_type=? "
            "AND a.status IN ('failed','completed') AND a.completed_at IS NOT NULL "
            "ORDER BY a.completed_at DESC LIMIT ?",
            (scene_id, agent_type or "", int(limit)))
        rows = c.fetchall()
    except Exception as e:
        log.warning(f"_consecutive_unclaimed_streak: query failed scene={scene_id}: {e}")
        return 0
    streak = 0
    for status, errors in rows:
        txt = (errors or "")
        if status == "failed" and "unclaimed" in txt.lower():
            streak += 1
        else:
            break
    return streak


def _binding_key(engine_ids) -> str:
    """Issue #5512：任务级绑定集合的稳定键（顺序无关的 int 列表 JSON）。"""
    try:
        _ids = sorted({int(x) for x in (engine_ids or []) if int(x) > 0})
    except (TypeError, ValueError):
        return ""
    return json.dumps(_ids) if _ids else ""


def _binding_set(engine_ids) -> frozenset:
    """Issue #5512：任务级绑定集合（int 集合，顺序无关）。"""
    try:
        return frozenset(int(x) for x in (engine_ids or []) if int(x) > 0)
    except (TypeError, ValueError):
        return frozenset()


def _stored_binding_set(stored) -> frozenset:
    """解析 ``agent_tasks.pool_engine_ids`` 列存值 → int 集合。

    写侧有多个入口（scheduler / event_pipeline / engine_select）各自对引擎
    list 做 ``json.dumps``，顺序取决于查询返回序，未排序也无 ORDER BY；因此
    不能按字符串精确匹配，只能解析后按集合比较。异常存值视为空集合。
    """
    if not stored:
        return frozenset()
    try:
        _vals = json.loads(stored) if isinstance(stored, str) else stored
    except (TypeError, ValueError):
        return frozenset()
    return _binding_set(_vals)


def _consecutive_unclaimed_streak_by_binding(c, engine_ids, agent_type: str,
                                             limit: int = 20) -> int:
    """Issue #5512：同一任务级绑定集合最近连续 unclaimed 失败次数。

    与按 scene 计数不同：issue_comment 触发的 QA 各自属于不同 scene，却绑定同一组
    engine（如 opencode/hwcloud）。以 pool_engine_ids 集合为键聚合，才能识别「绑定
    可用但永不 claim」的跨任务持续态。查询异常回落 0，不误触发归因告警。

    列存值为未排序 JSON，故按集合等价逐行比较；不同绑定的行跳过而非中断，避免
    其它绑定的任务打断本绑定的连续计数。扫描窗口按待匹配行数放大上限，命中
    ``limit`` 条同绑定行即停。Lock contract：调用方已持有锁。
    """
    target = _binding_set(engine_ids)
    if not target:
        return 0
    _scan = max(int(limit) * 50, 200)
    try:
        c.execute(
            "SELECT status, errors, pool_engine_ids FROM agent_tasks "
            "WHERE agent_type=? "
            "AND status IN ('failed','completed') AND completed_at IS NOT NULL "
            "ORDER BY completed_at DESC LIMIT ?",
            (agent_type or "", _scan))
        rows = c.fetchall()
    except Exception as e:
        log.warning(f"_consecutive_unclaimed_streak_by_binding: query failed: {e}")
        return 0
    streak = 0
    matched = 0
    for status, errors, stored in rows:
        if _stored_binding_set(stored) != target:
            continue
        txt = (errors or "")
        if status == "failed" and "unclaimed" in txt.lower():
            streak += 1
            matched += 1
            if matched >= int(limit):
                break
        else:
            break
    return streak


def _iter_locked_rows(ids, fetch_row):
    """每拿一次 db_lock 只产出一行，产完立刻释放。

    调用方的循环体（= 一个任务的判定：可达性 / 归因 / 宽限 / 降级落表）在 `yield` 处执行，
    也就是「持锁时长 ≈ 单任务成本」，不再随候选数量或队列深度线性增长。判定逻辑与
    `for (...) in c.fetchall()` 时期逐字一致，只是取行改成进锁后按 id 重取（状态可能已变，
    取不到就跳过——比旧版拿着可能过期的快照判定更安全）。
    """
    for _tid in ids:
        with db_lock:
            _row = fetch_row(_tid)
            if _row is None:
                continue
            yield _row


def _check_stale_queued_tasks():
    """Issue #253 改动3 / Issue #3635：queued 任务超时 → 限时等待收敛（宁失败，不跑飞）。

    当任务 queued 超过 _STALE_QUEUED_THRESHOLD（默认 120 秒）且 pool_engine_ids 非空时，
    按 issue #253 硬约束语义收敛（方案 A：低健康分限时等待，超时失败）：
    - Issue #3635：命中「同 issue_session 已有 dispatched/running 兄弟占槽」→ 本轮跳过并记
      waiting_serialized_session=<holder>，兄弟终态后由下一轮重新计时（同会话严格串行）。
    - 池中有健康引擎且物理可达 → 等待；超过 _STALE_QUEUED_HARD_THRESHOLD（默认 900s）
      仍未被认领 → 先按原因分类：仅 unclaimed（空闲引擎存在但 claimer 暂未拉取）给一次
      宽限并主动触发 claim 拉取（Issue #5360，_UNCLAIMED_GRACE_SECONDS 可 env 覆盖），
      宽限用尽才 _fail_task_pool_unclaimed；all_busy/capability_mismatch/
      physically_unreachable 保持既有口径立即判死。
    - 健康分达标但物理不可达（无标签能力/scope 不符/心跳过期）→ 两把尺子矛盾，
      以物理可达性为准，立即按原因分类失败（Issue #1487 改动C 闭环）
    - 引擎不健康或不可达 → 与来源无关一律 failed（#253 硬约束，不跑飞）；失败原因带
      逐引擎归因（不健康 / 不可达），供人工改绑/扩池。不按 source=auto
      降级放行全站。

    空绑定任务不进本函数（查询条件 pool_engine_ids!=''），广播语义不受影响。
    """
    _now = datetime.now(timezone.utc)
    cutoff = (_now - timedelta(seconds=_STALE_QUEUED_THRESHOLD)).isoformat()
    _stale_cutoff_epoch = _now.timestamp() - _STALE_QUEUED_THRESHOLD
    try:
        with _stale_sweep_facts_cache():
            with db_lock:
                c = _rt_db.cursor()
                _tasks_cols = _table_columns("agent_tasks")
                _serial_sel = ("serial_wait_since"
                               if "serial_wait_since" in _tasks_cols else "''")
                _exp_sel = ("pool_explicit" if "pool_explicit" in _tasks_cols else "0")
                _source_sel = ("pool_engine_source"
                               if "pool_engine_source" in _tasks_cols else "''")
                _evseq_sel = ("event_seq"
                              if "event_seq" in _tasks_cols else "0")
                try:
                    from src.domains.runtime.engine.binding_health import (
                        fast_fail_seconds as _ff_seconds_fn)
                    _ff_seconds = max(1, int(_ff_seconds_fn()))
                except Exception:
                    _ff_seconds = _STALE_QUEUED_THRESHOLD
                _ff_cutoff_epoch = _now.timestamp() - _ff_seconds
                _scan_cutoff = (_now - timedelta(
                    seconds=min(_STALE_QUEUED_THRESHOLD, _ff_seconds))).isoformat()
                c.execute(
                    "SELECT id, pool_engine_ids, pool_tag, repo_key, user_id, created_at, "
                    f"{_serial_sel}, {_exp_sel}, runtime_id, {_source_sel}, {_evseq_sel} FROM agent_tasks "
                    "WHERE status='queued' AND pool_engine_ids!='' AND pool_engine_ids IS NOT NULL "
                    "AND created_at <= ? ORDER BY created_at ASC LIMIT ?",
                    (_scan_cutoff, _STALE_SWEEP_MAX_TASKS))
                # 三条轨道在这里只取 id；下面的判定在各自短锁内按 id 重取整行。
                _ids_bound = [_r[0] for _r in c.fetchall()]
                c.execute(
                    "SELECT id FROM agent_tasks "
                    "WHERE status='queued' AND pool_selector IS NOT NULL AND pool_selector!='' "
                    "AND created_at <= ? ORDER BY created_at ASC LIMIT ?",
                    (cutoff, _STALE_SWEEP_MAX_TASKS))
                _ids_selector = [_r[0] for _r in c.fetchall()]
                c.execute(
                    "SELECT id FROM agent_tasks "
                    "WHERE status='queued' AND (pool_engine_ids='' OR pool_engine_ids IS NULL) "
                    "AND (pool_selector IS NULL OR pool_selector='') "
                    "AND event_type='chat' AND created_at <= ? "
                    "ORDER BY created_at ASC LIMIT ?",
                    (cutoff, _STALE_SWEEP_MAX_TASKS))
                _ids_chat = [_r[0] for _r in c.fetchall()]
                # 按 id 重取单行的取行器（阶段二在锁内调用）。
                def _fetch_bound_row(_tid):
                    c.execute(
                        "SELECT id, pool_engine_ids, pool_tag, repo_key, user_id, created_at, "
                        f"{_serial_sel}, {_exp_sel}, runtime_id, {_source_sel}, {_evseq_sel} FROM agent_tasks "
                        "WHERE id=? AND status='queued'", (_tid,))
                    return c.fetchone()

                def _fetch_selector_row(_tid):
                    c.execute(
                        "SELECT id, pool_selector, pool_tag, repo_key, user_id, created_at, "
                        f"{_serial_sel} FROM agent_tasks "
                        "WHERE id=? AND status='queued'", (_tid,))
                    return c.fetchone()

                def _fetch_chat_row(_tid):
                    c.execute(
                        "SELECT id, runtime_id, user_id FROM agent_tasks "
                        "WHERE id=? AND status='queued'", (_tid,))
                    return c.fetchone()
            import json as _json
            from src.domains.runtime.engine.health import parse_dt as _parse_dt

            def _hard_baseline_epoch(created_at, serial_wait_since):
                """硬窗口起点 = max(created_at, serial_wait_since) 的 epoch。

                ``serial_wait_since`` 是「最近一次进入 queued」的专用计时基线：回收/
                回炉/重派各路径均由 ``_queued_baseline_set_fragment`` 刷新，claim→running
                时清空；因此取两者较大值即「最近一次计时基线」，旧值不会存活。``created_at``
                仅作新建即入队（尚无专用列/未写过）的回落，不再依赖重新派发去刷新它。
                用 epoch 数值比较（parse_dt）而非 ISO 字符串，兼容 ' ' 与 'T' 混排/后端
                口径差异（Issue #9495 同款教训）。
                """
                _epochs = []
                for _v in (created_at, serial_wait_since):
                    if not _v:
                        continue
                    try:
                        _e = _parse_dt(_v)
                    except Exception:
                        _e = None
                    if _e is not None:
                        _epochs.append(_e)
                return max(_epochs) if _epochs else None

            _hard_cutoff_epoch = (datetime.now(timezone.utc)
                                  - timedelta(seconds=_STALE_QUEUED_HARD_THRESHOLD)).timestamp()
            _selector_hard_reason = (
                f"[SELECTOR_UNCLAIMED] selector 池在 {_STALE_QUEUED_HARD_THRESHOLD}s 内未被任何引擎认领"
                f"（可达但无 claimer 领取），任务停止派发（Issue #3635 排队超时安全网）")
            _sel_repo_sets: dict = {}
            if _ids_selector:
                try:
                    from src.domains.runtime.engine.engine_select import (
                        _all_engines_snapshot as _aes_snap, _repo_scope_names as _rsn_names)
                    for _m in _aes_snap():
                        if (_m.get("credential_id") or 0) and (_m.get("scope") or "").strip().lower() == "repo":
                            _rsn_names(_m.get("credential_id"), _m.get("owner_id"), _sel_repo_sets)
                except Exception as _e_rs:  # noqa: BLE001 - 预解析失败退回逐任务自建（单任务语义不变）
                    log.warning(f"_check_stale_queued_tasks: repo set presolve failed: {_e_rs}")
                    _sel_repo_sets = {}
            try:
                for _row_sel in _iter_locked_rows(_ids_selector, _fetch_selector_row):
                    (tid, psel, task_tag, task_repo, task_uid,
                     _t_created, _t_serial) = _row_sel
                    try:
                        _sel = json.loads(psel)
                    except Exception:
                        continue
                    if not isinstance(_sel, dict) or not (_sel.get("tags") or []):
                        continue
                    _holder = _session_serial_holder(c, tid)
                    if _holder is None:
                        continue
                    if _holder:
                        _mark_waiting_serialized_session(c, tid, _holder)
                        continue
                    from src.domains.runtime.engine.engine_select import selector_enqueue_failure_reason as _sefr
                    _reason = ""
                    try:
                        _reason = _sefr(_sel, task_tag or "", repo_key=task_repo or "",
                                        user_id=task_uid or 0, repo_sets=_sel_repo_sets)
                    except Exception as _re:
                        log.warning(f"_check_stale_queued_tasks: selector reason failed for {tid}: {_re}")
                    try:
                        _reachable = _check_pool_selector_reachable(
                            _sel, task_tag or "", repo_key=task_repo or "", task_user_id=task_uid or 0,
                            repo_set_cache=_sel_repo_sets)
                    except Exception as _rc:
                        log.warning(f"_check_stale_queued_tasks: selector reachable check failed for {tid}: {_rc}")
                        _reachable = False
                    _sel_baseline = _hard_baseline_epoch(_t_created, _t_serial)
                    _sel_hard_expired = (_sel_baseline is not None
                                         and _sel_baseline <= _hard_cutoff_epoch)
                    if not _reason or _reachable:
                        if not _sel_hard_expired:
                            continue
                        _gd = "disabled"
                        _sel_note = ""
                        if _reachable:
                            try:
                                _sel_bucket = _classify_selector_unclaimed_reason(
                                    c, _sel, task_tag or "", repo_key=task_repo or "",
                                    task_user_id=task_uid or 0, repo_sets=_sel_repo_sets)
                            except Exception as _bs:
                                log.warning(f"_check_stale_queued_tasks: selector bucket "
                                            f"failed for {tid}: {_bs}")
                                _sel_bucket = ""
                            if _sel_bucket == "unclaimed":
                                if _server_claim_compensation(c, tid, "selector"):
                                    continue
                                _gd = _unclaimed_grace_decision(c, tid, "selector")
                                if _gd in ("granted", "waiting"):
                                    continue
                            elif _sel_bucket == "all_busy":
                                try:
                                    _sel_ids = _selector_candidate_engine_ids(
                                        _sel, task_tag or "", repo_key=task_repo or "",
                                        task_user_id=task_uid or 0, repo_sets=_sel_repo_sets)
                                    _skip, _sel_note = _evaluate_all_busy_grace(
                                        c, tid, _sel_ids, "selector", task_tag or "")
                                except Exception as _ab:
                                    log.warning(f"_check_stale_queued_tasks: selector all_busy "
                                                f"grace decision failed for {tid}: {_ab}")
                                    _skip, _sel_note = False, ""
                                if _skip:
                                    continue
                        if _gd == "exhausted":
                            _fail_task_selector(
                                c, tid, _selector_hard_reason + "；"
                                + _UNCLAIMED_GRACE_EXHAUSTED_NOTE)
                            continue
                        if _sel_note:
                            _fail_task_selector(
                                c, tid, _selector_hard_reason + "；" + _sel_note)
                            continue
                        _fail_task_selector(c, tid, _selector_hard_reason)
                        continue
                    if _pool_tag_capability_empty(c, task_tag or ""):
                        _record_task_pool_tag_empty(
                            task_tag or "", task_repo or "", "tag_map_empty")
                        _fail_task_selector(
                            c, tid,
                            f"{_reason}；原因=池内不存在任何绑定该标签的引擎（tag_map_empty），"
                            f"任务停止派发（Issue #7400 排队超时安全网）")
                        continue
                    _fail_task_selector(c, tid, _reason)
            except Exception as _se1208:
                log.warning(f"_check_stale_queued_tasks: selector sweep failed: {_se1208}")
            try:
                from src.kernel import chat_queue_metrics as _cq_metrics_4742
                for _row_chat in _iter_locked_rows(_ids_chat, _fetch_chat_row):
                    tid, rid, tuid = _row_chat
                    _reason_4742 = ""
                    try:
                        _reason_4742 = _runtime_claimable_reason_locked(c, rid)
                    except Exception as _re4742:
                        log.warning(f"_check_stale_queued_tasks: chat claimable check "
                                    f"failed for {tid}: {_re4742}")
                    if not _reason_4742:
                        _cq_metrics_4742.record_unclaimed_once("stale_wait", tid)
                        continue
                    _fail_task_chat_unclaimed(c, tid, rid, _reason_4742,
                                             _STALE_QUEUED_THRESHOLD)
                    _cq_metrics_4742.record_unclaimed_once("stale_failed", tid)
            except Exception as _se4742:
                log.warning(f"_check_stale_queued_tasks: chat empty-binding sweep failed: {_se4742}")
            if not _ids_bound:
                return
            for _row_bound in _iter_locked_rows(_ids_bound, _fetch_bound_row):
                (tid, peids, task_tag, task_repo, task_uid,
                 task_created, task_serial, task_exp,
                 task_runtime_id, task_source, task_evseq) = _row_bound
                _holder = _session_serial_holder(c, tid)
                if _holder is None:
                    continue
                if _holder:
                    _mark_waiting_serialized_session(c, tid, _holder)
                    continue
                try:
                    _engine_ids = _json.loads(peids) if peids else []
                except Exception:
                    _engine_ids = []
                if not _engine_ids:
                    continue
                _directed = (int(task_runtime_id or 0) > 0
                             or (task_source or "") == "directed")
                _explicit_pool = (not _directed
                                  and (task_source or "") != "auto")
                _require_broadcast = not _directed
                _reach_require_broadcast = _require_broadcast and not _explicit_pool
                _baseline_epoch = _hard_baseline_epoch(task_created, task_serial)
                _created_epoch = _parse_dt(task_created)
                _stale_eligible = (_created_epoch is None
                                   or _created_epoch <= _stale_cutoff_epoch)
                _scene_id = ""
                if task_evseq:
                    try:
                        c.execute("SELECT scene_id FROM events WHERE seq=?", (task_evseq,))
                        _sr = c.fetchone()
                        _scene_id = (_sr[0] or "") if _sr else ""
                    except Exception as _se5512:
                        log.warning(f"_check_stale_queued_tasks: scene lookup failed for {tid}: {_se5512}")
                _binding_status = ""
                if _scene_id:
                    try:
                        from src.domains.runtime.engine.binding_health import (
                            UNBOUND as _UNBOUND, scene_binding_state as _sbs)
                        _bstate = _sbs(_scene_id, task_tag or "", repo_key=task_repo or "",
                                       user_id=task_uid or 0)
                        _binding_status = _bstate.get("status") or ""
                        if _binding_status == _UNBOUND:
                            if (_baseline_epoch is None
                                    or _baseline_epoch <= _ff_cutoff_epoch):
                                log.warning(f"_check_stale_queued_tasks: task {tid} scene binding unbound "
                                            f"(scene={_scene_id}, agent={task_tag}) -> fast fail (Issue #5512)")
                                _fail_task_binding_unbound(
                                    c, tid, _bstate, repo_key=task_repo or "",
                                    agent_type=task_tag or "")
                                continue
                            continue
                    except Exception as _be5512:
                        log.warning(f"_check_stale_queued_tasks: binding state check failed for {tid}: {_be5512}")
                if (_baseline_epoch is not None and _baseline_epoch <= _ff_cutoff_epoch
                        and _binding_status in ("", "bound", "partial", "no_binding")):
                    try:
                        from src.domains.runtime.engine.binding_health import (
                            unclaimed_evidence_threshold as _uet6990)
                        _bind_bucket = _classify_unclaimed_reason(
                            c, _engine_ids, task_tag or "", repo_key=task_repo or "",
                            task_user_id=task_uid or 0, require_broadcast=_require_broadcast)
                        if _bind_bucket == "unclaimed":
                            _bind_thr = _uet6990()
                            _bind_streak = _consecutive_unclaimed_streak_by_binding(
                                c, _engine_ids, task_tag or "",
                                limit=max(_bind_thr + 1, 10))
                            if _bind_streak >= _bind_thr:
                                log.warning(
                                    f"_check_stale_queued_tasks: "
                                    f"{_binding_key(_engine_ids)} agent={task_tag or '-'} "
                                    f"{_bind_streak} consecutive unclaimed (>= {_bind_thr}), "
                                    f"reason={_bind_bucket}; binding kept (Issue #6990)")
                    except Exception as _bs5512:
                        log.warning(f"_check_stale_queued_tasks: binding-never-claim check "
                                    f"failed for {tid}: {_bs5512}")
                if not _stale_eligible:
                    continue
                _reachable = _check_pool_engines_reachable(
                    _engine_ids, task_tag or "", task_repo or "", task_user_id=task_uid or 0,
                    require_broadcast=_reach_require_broadcast)
                _has_healthy = _check_pool_has_healthy(_engine_ids)
                _hard_expired = (_baseline_epoch is not None
                                 and _baseline_epoch <= _hard_cutoff_epoch)
                if _has_healthy:
                    if not _reachable:
                        if _resolve_stale_broadcast_disabled(
                                c, tid, _engine_ids, task_tag, task_repo, task_uid,
                                task_source, _require_broadcast, explicit=_explicit_pool,
                                hard_expired=_hard_expired):
                            continue
                        log.warning(f"_check_stale_queued_tasks: engine(s) {_engine_ids} healthy by score "
                                    f"but physically unreachable -> fail task {tid} (Issue #1487)")
                        _fail_task_pool_unreachable(
                            c, tid, _engine_ids, task_tag or "",
                            repo_key=task_repo or "", task_user_id=task_uid or 0,
                            note="健康分达标但物理不可达", explicit=_explicit_pool)
                        continue
                    if not _hard_expired:
                        continue
                    _bucket = _classify_unclaimed_reason(
                        c, _engine_ids, task_tag or "",
                        repo_key=task_repo or "", task_user_id=task_uid or 0,
                        require_broadcast=_require_broadcast)
                    _note = ""
                    if _bucket == "unclaimed":
                        if _server_claim_compensation(c, tid, "id"):
                            continue
                        _gd = _unclaimed_grace_decision(c, tid, "id")
                        if _gd in ("granted", "waiting"):
                            continue
                        if _gd == "exhausted":
                            _note = _UNCLAIMED_GRACE_EXHAUSTED_NOTE
                            if _scene_id:
                                try:
                                    from src.domains.runtime.engine.binding_health import (
                                        unclaimed_evidence_threshold as _uet6990)
                                    _thr = _uet6990()
                                    _streak = _consecutive_unclaimed_streak(
                                        c, _scene_id, task_tag or "",
                                        limit=max(_thr + 1, 10))
                                    if _streak >= _thr:
                                        log.warning(
                                            f"_check_stale_queued_tasks: scene={_scene_id} "
                                            f"agent={task_tag} {_streak} consecutive unclaimed "
                                            f"(>= {_thr}); binding kept (Issue #6990)")
                                except Exception as _dg5512:
                                    log.warning(f"_check_stale_queued_tasks: unclaimed evidence "
                                                f"check failed for {tid}: {_dg5512}")
                    elif _bucket == "all_busy":
                        _skip, _note = _evaluate_all_busy_grace(
                            c, tid, _engine_ids, "id", task_tag or "")
                        if _skip:
                            continue
                    log.warning(f"_check_stale_queued_tasks: task {tid} queued past hard window "
                                f"({_STALE_QUEUED_HARD_THRESHOLD}s) with reachable pool -> fail (Issue #3635)")
                    _fail_task_pool_unclaimed(c, tid, _engine_ids, task_tag or "",
                                              waited_seconds=_STALE_QUEUED_HARD_THRESHOLD,
                                              repo_key=task_repo or "",
                                              task_user_id=task_uid or 0,
                                              note=_note,
                                              explicit=_explicit_pool,
                                              require_broadcast=_require_broadcast)
                    continue
                if _reachable:
                    log.info(f"_check_stale_queued_tasks: engine(s) {_engine_ids} unhealthy but reachable, "
                             f"wait window elapsed -> fail task {tid} (grape#253)")
                    _fail_task_pool_unhealthy(c, tid, _engine_ids, _STALE_QUEUED_THRESHOLD,
                                              explicit=_explicit_pool)
                else:
                    _fail_task_pool_unreachable(
                        c, tid, _engine_ids, task_tag or "",
                        repo_key=task_repo or "", task_user_id=task_uid or 0,
                        explicit=_explicit_pool)
    except Exception as e:
        log.warning(f"_check_stale_queued_tasks failed: {e}")


try:
    _CAPACITY_PIN_RELEASE_S = float(
        os.environ.get("SANDBOX_CAPACITY_PIN_RELEASE_S", "300") or 300)
except (TypeError, ValueError):
    _CAPACITY_PIN_RELEASE_S = 300.0


def _release_capacity_pinned_tasks() -> dict:
    """把「绑定引擎 provider 容量满 + 等待超阈值」的定向任务释放回池（Issue #4814 C）。

    由末节点探活循环 ``reap_stale_runtimes`` 每轮（约 60s）调用一次。
    返回 ``{"scanned": N, "released": M}``。
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(
        seconds=max(30.0, float(_CAPACITY_PIN_RELEASE_S)))).isoformat()
    scanned = 0
    released = 0
    from src.kernel.db_registry import cursor_for as _cursor_for
    from src.domains.runtime.engine import sandbox_capacity as _sc
    try:
        with _cursor_for("runtime") as c:
            c.execute(
                "SELECT t.id, t.runtime_id, COALESCE(t.agent_type,''), "
                "COALESCE(t.pool_agent_type,''), COALESCE(r.runtime_type,''), "
                "COALESCE(r.runtime_info,'{}') "
                "FROM agent_tasks t JOIN agent_runtimes r ON r.id = t.runtime_id "
                "WHERE t.status='queued' AND t.runtime_id>0 AND t.created_at <= ?",
                (cutoff,))
            rows = c.fetchall() or []
    except Exception as _e:  # noqa: BLE001 - 老库缺列/查询失败不阻塞探活循环
        log.warning(f"release capacity-pinned tasks: scan failed: {_e}")
        return {"scanned": 0, "released": 0}
    decisions = []
    _block_cache: dict = {}
    for tid, rid, agent_type, pool_agent_type, rtype, rinfo in rows:
        scanned += 1
        _pid = _sc.provider_id_of(rinfo)
        if str(rtype or "").strip().lower() != "cloud" or not _pid:
            continue
        if _pid not in _block_cache:
            try:
                _block_cache[_pid] = _sc.claim_capacity_block(rid, rtype, rinfo)
            except Exception as _e:  # noqa: BLE001 - 判定失败 fail-open，下轮重试
                log.warning(f"release capacity-pinned tasks: capacity check failed "
                            f"for provider {_pid}: {_e}")
                _block_cache[_pid] = (False, "")
                continue
        blocked, _detail = _block_cache[_pid]
        if not blocked:
            continue
        decisions.append((tid, rid, pool_agent_type or agent_type or "", _detail))
    if not decisions:
        return {"scanned": scanned, "released": 0}
    with db_lock:
        c = _rt_db.cursor()
        for tid, rid, _fill, _detail in decisions:
            try:
                c.execute(
                    "UPDATE agent_tasks SET runtime_id=0, "
                    "pool_agent_type=CASE WHEN COALESCE(pool_agent_type,'')='' THEN ? "
                    "ELSE pool_agent_type END, "
                    "pool_tag=CASE WHEN COALESCE(pool_tag,'')='' THEN ? ELSE pool_tag END, "
                    "result_text=COALESCE(NULLIF(result_text,''), ?) "
                    "WHERE id=? AND status='queued' AND runtime_id=?",
                    (_fill, _fill, f"[released] bound engine {rid} provider capacity full "
                     f"for >{int(max(30.0, _CAPACITY_PIN_RELEASE_S))}s at "
                     f"{datetime.now(timezone.utc).isoformat()}; released to pool", tid, rid))
            except Exception as _e:  # noqa: BLE001 - 单任务写失败继续
                log.warning(f"release capacity-pinned task {tid}: update failed: {_e}")
                continue
            if c.rowcount:
                released += 1
                log.info(f"_release_capacity_pinned_tasks: task {tid} released to pool "
                         f"(engine {rid} provider capacity full: {_detail})")
        if released:
            _rt_db.commit()
    return {"scanned": scanned, "released": released}


_SESSION_TOKEN_LOCK_TIMEOUT = 10
_SESSION_TOKEN_RENEW_WINDOW: int | None = (
    int(os.environ["GRAPE_SESSION_TOKEN_RENEW_WINDOW"])
    if (os.environ.get("GRAPE_SESSION_TOKEN_RENEW_WINDOW") or "").strip()
    else None)


def _session_token_remaining(token: str) -> int | None:
    """返回会话 token 剩余有效秒数（无效/已过期/无法解析 → None）。"""
    if not token:
        return None
    try:
        from src.kernel.auth_sdk.auth_token import inspect_session_token
        state = inspect_session_token(token) or {}
        if state.get("status") != "valid":
            return None
        exp = int(state.get("expires_at") or 0)
        if not exp:
            return None
        return max(0, exp - int(time.time()))
    except Exception:
        return None
_lock_conn_state: dict = {"conn": None, "guard": threading.Lock()}

class _TaskTokenLockSkipped(Exception):
    """已存在未结束事务，无法取得 SQLite 写锁：本轮同步 fail-closed（不触碰调用方事务）。"""


def _locked_connection():
    """取复用的专用锁连接（失效则重建）。失败返回 None（调用方 fail-closed）。"""
    conn = _lock_conn_state.get("conn")
    if conn is not None:
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            return conn
        except Exception as e:
            log.warning(f"sync_task_session_token: lock conn unhealthy, reconnecting: {e}")
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - best-effort: best-effort temp/worktree cleanup
                pass
            _lock_conn_state["conn"] = None
    factory = getattr(db, "dedicated_connection", None)
    if factory is None:
        log.warning("sync_task_session_token: mysql backend without dedicated_connection; "
                    "cannot serialize cross-process token rotation")
        return None
    try:
        conn = factory()
    except Exception as e:
        log.warning(f"sync_task_session_token: dedicated lock conn failed: {e}")
        return None
    _lock_conn_state["conn"] = conn
    return conn


def _session_token_lock_name(task_id: str) -> str:
    """MySQL 命名锁名（≤64 字符）：按库名隔离，避免同一 MySQL 实例多环境互相排队。"""
    dbname = "default"
    try:
        from src.kernel.mysql_compat import mysql_config
        dbname = (mysql_config().get("database") or "default")
    except Exception:  # noqa: BLE001 - best-effort: best-effort enrichment/logging, failure already handled
        pass
    return ("grape_sess_tk_%s_%s" % (task_id, dbname))[:64]


def _acquire_task_token_lock(task_id: str):
    """在复用的池外专用连接上获取 MySQL 服务器级命名锁（跨进程串行化）。

    为什么不用 ``SELECT ... FOR UPDATE``：``src/mysql_compat.py`` 对任何 SELECT
    执行后立即 ``commit()``，行锁随即释放，多 worker 仍可并发轮换互相作废旧 token。
    GET_LOCK 是连接级、服务器级互斥，且锁连接独立于业务连接，可稳定覆盖读+轮换+回写
    整个临界区（对应 QA 建议的「分布式锁」方案）。

    返回 (locked_conn, lock_name)；获取失败返回 (None, "")，调用方必须 fail-closed。
    进程内的 guard 先串行化（同一连接重入计数会漏释放），再用 GET_LOCK 跨进程互斥。
    """
    guard = _lock_conn_state["guard"]
    if not guard.acquire(timeout=_SESSION_TOKEN_LOCK_TIMEOUT):
        log.warning("sync_task_session_token: in-process token lock busy; fail closed without rotating")
        return None, ""
    try:
        dconn = _locked_connection()
        if dconn is None:
            guard.release()
            return None, ""
        lock_name = _session_token_lock_name(task_id)
        try:
            cur = dconn.cursor()
            cur.execute("SELECT GET_LOCK(%s, %s)", (lock_name, _SESSION_TOKEN_LOCK_TIMEOUT))
            row = cur.fetchone()
            if not row or row[0] != 1:
                log.warning(f"sync_task_session_token: mysql named lock not acquired ({lock_name}); "
                            "fail closed without rotating")
                guard.release()
                return None, ""
            return dconn, lock_name
        except Exception as e:
            log.warning(f"sync_task_session_token: mysql named lock error ({lock_name}): {e}")
            _drop_locked_connection()
            guard.release()
            return None, ""
    except Exception:
        guard.release()
        raise


def apply_synced_session_token(task: dict, token: str) -> bool:
    """把 claim 时同步出的有效 token 回填到返回给执行端的任务 env 快照（Issue #6513）。

    ``claim`` 在读取任务行之后才调用 ``sync_task_session_token``；轮换会把旧 token 立即
    作废并只回写 DB，若不回填 ``task["env_extra"]``，claim 响应里仍是刚被吊销的旧值，
    执行端据此注入 shell 即报 ``Session token was revoked``。``token`` 为空（同步失败）
    时不改动，避免抹掉可能仍有效的快照值。返回是否写入。
    """
    if not isinstance(task, dict) or not token:
        return False
    env = task.get("env_extra")
    if not isinstance(env, dict):
        return False
    env["GRAPE_SESSION_TOKEN"] = token
    return True


def sync_task_session_token(task_id: str, force: bool = False,
                            renew_window: int | None = 0) -> str:
    """同步任务的会话 token：保证 shell 环境快照与运行时注入值一致（Issue #990）。

    `agent_tasks.env_extra` 是任务创建时的 shell 环境快照；运行时进程执行前会经
    `GET /tasks/{id}/env` 刷新 env。若两端各自签发 token，快照会保留旧值 → Agent 用
    旧 token 调 grape 全量 401。

    规则：
    - 快照 token 有效（session_key / repo_key / agent_type 匹配且未过期）→ 原样返回，不轮换；
    - 失效或作用域不匹配 → 在同一事务内作废旧 token、签发新 token 并回写
    - ``force=True``（人工重派）：即使快照 token 仍有效也强制轮换。重派要重新拉起
      任务，旧进程手里的 token 必须立刻失效，否则「重派成功但还用着旧 token」的
      现象会继续存在；force 只挂在重派路径上，普通执行前同步仍按有效即复用。
    - ``renew_window>0``（Issue #5248 执行期自愈）：有效但剩余 TTL 不足该秒数时主动
      轮换并回写，避免任务执行到 TTL 边界后 CLI/API 全量 401；window=0 保持旧语义。
      `agent_tasks.env_extra`，使快照与运行时注入值保持一致。

    跨进程原子性：SQLite 用 ``BEGIN IMMEDIATE`` 取库级写锁；MySQL 用池外专用连接上的
    ``GET_LOCK`` 命名锁串行化（服务端多 worker 运行，线程级 ``db_lock`` 不足以覆盖跨进程
    竞争；兼容层的 ``FOR UPDATE`` 会被 SELECT 后自动 commit 提前放锁，故不可用）。锁不可
    获取时 fail-closed 返回空串。过期、签发、快照回写共享同一事务；任一步失败即回滚并
    返回空串，绝不返回未落库的新 token。

    返回同步后的 token；任务不存在、无仓库/agent 上下文、取锁失败或持久化失败时返回空串。
    """
    if not task_id:
        return ""
    from src.kernel.auth_sdk.auth_token import verify_session_token, rotate_session_token
    from src.kernel.session_manager import _is_mysql_backend
    is_mysql = _is_mysql_backend()
    lock_conn, lock_name = (None, "")
    if is_mysql:
        lock_conn, lock_name = _acquire_task_token_lock(task_id)
        if lock_conn is None:
            return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            try:
                if is_mysql:
                    # 已持有服务器级命名锁 → 临界区内普通 SELECT 即可（无需 FOR UPDATE）。
                    row = c.execute(
                        "SELECT repo_key, agent_type, user_id, env_extra FROM agent_tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                else:
                    try:
                        c.execute("BEGIN IMMEDIATE")
                    except Exception as e:
                        if "within a transaction" in str(e).lower():
                            # 已有未结束事务：无法取得写锁，fail-closed；不回滚调用方事务。
                            raise _TaskTokenLockSkipped(str(e))
                        raise
                    row = c.execute(
                        "SELECT repo_key, agent_type, user_id, env_extra FROM agent_tasks WHERE id=?",
                        (task_id,),
                    ).fetchone()
                if not row:
                    _rt_db.commit()
                    return ""
                repo_key, agent_type = (row[0] or ""), (row[1] or "")
                try:
                    user_id = int(row[2] or 0)
                except (TypeError, ValueError):
                    user_id = 0
                _raw_env = row[3]
                try:
                    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
                    env = (decrypt_env_extra(
                        _raw_env, task_id=task_id, plaintext_policy="report",
                        agent_type=agent_type)
                           if _raw_env else {})
                except Exception as _env_e:
                    log.error(f"sync_task_session_token: env_extra 解析失败 task={task_id}: {_env_e}")
                    env = {}
                if not isinstance(env, dict):
                    env = {}
                if _raw_env and not env:
                    log.error("sync_task_session_token: env_extra 不可读（信封解密为空），"
                              f"task={task_id} 拒绝回写以免抹平任务环境快照")
                    _rt_db.commit()
                    return ""
                if not repo_key or not agent_type:
                    _rt_db.commit()
                    return ""

                snapshot_token = str(env.get("GRAPE_SESSION_TOKEN") or "")
                info = verify_session_token(snapshot_token) if snapshot_token else None
                from src.kernel.repo_key import same_repo_key as _same_rk_sync
                token_ok = bool(
                    info
                    and info.get("session_key") == task_id
                    and info.get("repo_key")
                    and _same_rk_sync(info.get("repo_key"), repo_key)
                    and info.get("agent_type") == agent_type
                )
                if token_ok and not force:
                    if renew_window and renew_window > 0:
                        _remain = _session_token_remaining(snapshot_token)
                        if _remain is not None and _remain >= int(renew_window):
                            _rt_db.commit()
                            return snapshot_token
                        log.info(f"sync_task_session_token: task {task_id} token "
                                 f"expiring in {_remain}s (< {renew_window}s), rotate")
                    else:
                        _rt_db.commit()
                        return snapshot_token

                new_token = rotate_session_token(
                    session_key=task_id, repo_key=repo_key,
                    agent_type=agent_type, user_id=user_id, commit=False)
                env["GRAPE_SESSION_TOKEN"] = new_token
                try:
                    from src.domains.runtime.engine.env_extra_security import (
                        record_env_extra_write_refused)
                    _sealed_env = _encrypt_env_extra_for_write(env)
                except Exception as _enc_e:
                    try:
                        record_env_extra_write_refused()
                    except Exception:  # noqa: BLE001 - best-effort: observability/metrics emission must not affect main path
                        pass
                    try:
                        _rt_db.rollback()
                    except Exception as _swallow_e:
                        log.warning(f"sync_task_session_token: swallowed exception: {_swallow_e}")
                        _record_swallowed("service.sync_task_session_token")
                    try:
                        from src.kernel.auth_sdk.auth_token import revoke_session_token
                        revoke_session_token(task_id)
                    except Exception as _rvk_e:
                        log.debug(f"sync_task_session_token: 撤销新签发 token 失败 task={task_id}: {_rvk_e}")
                    log.error("sync_task_session_token: env_extra 加密失败，拒绝明文回写并判定任务失败"
                              f"（已撤销本次轮换签发的 token） task={task_id}: {_enc_e}")
                    return ""
                c.execute(
                    "UPDATE agent_tasks SET env_extra=? WHERE id=?",
                    (_sealed_env, task_id),
                )
                _rt_db.commit()
                return new_token
            except _TaskTokenLockSkipped as e:
                log.warning(f"sync_task_session_token: sqlite write lock unavailable for {task_id}: {e}")
                return ""
            except Exception as e:
                try:
                    _rt_db.rollback()
                except Exception as _swallow_e:
                    log.warning(f"sync_task_session_token: swallowed exception: {_swallow_e}")
                    _record_swallowed("service.sync_task_session_token")
                log.warning(f"sync_task_session_token: sync failed for {task_id}: {e}")
                return ""
    finally:
        if lock_conn is not None:
            _release_task_token_lock(lock_conn, lock_name)


def renew_task_session_token(task_id: str, *, force: bool = True,
                             renew_window: int | None = _SESSION_TOKEN_RENEW_WINDOW) -> dict:
    """执行期续签入口（Issue #5248）：轮换任务级 tk_ 并回写 env_extra 快照。

    返回 ``{ok, task_id, token, expires_at, status}``：
    - ``ok=False`` 表示任务不存在/无仓库上下文/取锁失败/持久化失败，token 为空；
    - ``force=True``（默认）总是轮换，保证主动续签拿到新凭据；
    - ``force=False`` 时仅当快照 token 缺失/失效/剩余 TTL < ``renew_window`` 才轮换，
      仍有效则返回原快照 token（不制造未落库 token）。
    只轮换 token，不改变任务状态（续签不是重派，不重跑本节点）。
    """
    if not task_id:
        return {"ok": False, "task_id": "", "token": "", "expires_at": 0,
                "status": "", "reason": "missing_task_id"}
    token = sync_task_session_token(task_id, force=force, renew_window=renew_window)
    if not token:
        return {"ok": False, "task_id": task_id, "token": "", "expires_at": 0,
                "status": "", "reason": "sync_failed"}
    from src.kernel.auth_sdk.auth_token import inspect_session_token
    state = inspect_session_token(token) or {}
    return {"ok": True, "task_id": task_id, "token": token,
            "expires_at": int(state.get("expires_at") or 0),
            "status": str(state.get("status") or "")}
def _read_task_env_extra_for_clear(c, task_id: str, is_mysql: bool):
    """读取任务 env_extra 行（清空快照前置）。

    返回 ``(raw, repo_key, agent_type)`` 或 ``None``（行不存在）。
    SQLite 路径先 ``BEGIN IMMEDIATE``；事务嵌套时抛 ``_TaskTokenLockSkipped``。
    """
    if is_mysql:
        row = c.execute(
            "SELECT env_extra, repo_key, agent_type FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    else:
        try:
            c.execute("BEGIN IMMEDIATE")
        except Exception as e:
            if "within a transaction" in str(e).lower():
                raise _TaskTokenLockSkipped(str(e))
            raise
        row = c.execute(
            "SELECT env_extra, repo_key, agent_type FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    if not row:
        return None
    return row[0], row[1] or "", row[2] or ""
def _snapshot_token_is_valid_new(snapshot_token: str, task_id: str,
                                  task_repo_key: str, task_agent_type: str) -> bool:
    """快照 token 是否为并发路径刚补签的有效新 token（作用域全匹配）。

    与 ``sync_task_session_token`` 同款校验：session_key/repo_key/agent_type
    全部匹配才算有效新 token；作用域不符的旧 token 仍应清掉。
    """
    from src.kernel.auth_sdk.auth_token import verify_session_token
    from src.kernel.repo_key import same_repo_key as _same_rk_clear
    info = verify_session_token(snapshot_token)
    return bool(
        info
        and info.get("session_key") == task_id
        and info.get("repo_key") and task_repo_key
        and _same_rk_clear(info.get("repo_key"), task_repo_key)
        and info.get("agent_type") == task_agent_type
    )
def _cas_clear_snapshot_token(c, task_id: str, env: dict, raw) -> str:
    """原值 CAS 移除 env_extra 中的 GRAPE_SESSION_TOKEN 并回写。

    读后被并发路径改写则放弃覆盖（rowcount=0），不制造无 token 快照。
    """
    env.pop("GRAPE_SESSION_TOKEN", None)
    sealed = _encrypt_env_extra_for_write(env)
    c.execute(
        "UPDATE agent_tasks SET env_extra=? WHERE id=? AND env_extra=?",
        (sealed, task_id, raw))
    changed = (getattr(c, "rowcount", 0) or 0) > 0
    if changed:
        _rt_db.commit()
        return "cleared"
    _rt_db.rollback()
    return "not_cleared"
def _clear_task_session_token_snapshot(task_id: str) -> str:
    """清空任务 env_extra 快照里的 GRAPE_SESSION_TOKEN（重签失败时防废 token 起跑）。

    返回清空结果，供调用方如实回报，不再固定按「已清空」记账：

    - ``cleared``：快照 token 已失效，已移除并 CAS 回写；
    - ``absent``：快照本就没有 token，无需清空；
    - ``kept``：读到的是并发路径刚补签的有效新 token，保留以免覆盖自愈结果；
    - ``not_cleared``：解密失败/读为空/取锁失败/CAS 冲突，快照可能仍留旧值。

    与 ``sync_task_session_token`` 共用任务级命名锁（MySQL）与库写锁（SQLite），
    回写带原值 CAS——锁竞争时不得把并发补签的新 token 覆盖成无 token 快照。
    解密失败或读为空时拒绝回写：宁可保留旧值（执行侧还会再 sync），也不抹平整片
    环境快照。
    """
    if not task_id:
        return "not_cleared"
    from src.kernel.session_manager import _is_mysql_backend
    from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
    is_mysql = _is_mysql_backend()
    lock_conn, lock_name = (None, "")
    if is_mysql:
        lock_conn, lock_name = _acquire_task_token_lock(task_id)
        if lock_conn is None:
            log.warning(f"reissue: clear snapshot skipped (lock unavailable) task={task_id}")
            return "not_cleared"
    try:
        with db_lock:
            c = _rt_db.cursor()
            try:
                row = _read_task_env_extra_for_clear(c, task_id, is_mysql)
            except _TaskTokenLockSkipped as e:
                log.warning(f"reissue: clear snapshot lock unavailable task={task_id}: {e}")
                return "not_cleared"
            if row is None:
                _rt_db.commit()
                return "absent"
            raw, task_repo_key, task_agent_type = row
            try:
                env = decrypt_env_extra(raw, task_id=task_id, plaintext_policy="report") \
                    if raw else {}
            except Exception as e:  # noqa: BLE001 - 解不开就不回写
                log.warning(f"reissue: env_extra decrypt failed task={task_id}: {e}")
                _rt_db.commit()
                return "not_cleared"
            if not isinstance(env, dict) or not env:
                _rt_db.commit()
                return "not_cleared"
            snapshot_token = str(env.get("GRAPE_SESSION_TOKEN") or "")
            if not snapshot_token:
                _rt_db.commit()
                return "absent"
            if _snapshot_token_is_valid_new(snapshot_token, task_id,
                                             task_repo_key, task_agent_type):
                _rt_db.commit()
                return "kept"
            return _cas_clear_snapshot_token(c, task_id, env, raw)
    except Exception as e:  # noqa: BLE001 - 清理失败不阻断重派主路径
        try:
            _rt_db.rollback()
        except Exception as _swallow_e:
            log.warning(f"_clear_task_session_token_snapshot: swallowed exception: {_swallow_e}")
            _record_swallowed("service._clear_task_session_token_snapshot")
        log.warning(f"reissue: clear snapshot token failed task={task_id}: {e}")
        return "not_cleared"
    finally:
        if lock_conn is not None:
            _release_task_token_lock(lock_conn, lock_name)
def reissue_task_session_token(task_id: str, *, clear_on_failure: bool = True) -> dict:
    """重派/requeue 后强制轮换任务级 tk_（Issue #7006）。

    复用 ``sync_task_session_token(force=True)``：旧执行手里的 token 在 terminate 时
    已被即时吊销，requeue 后的新执行必须拿到回写了 env_extra 的新 token。返回
    ``{"ok", "token", "snapshot", "reason"}``：

    - 成功：``ok=True``、``token`` 为新 tk_、``snapshot="reissued"``；
    - 失败：``ok=False``、``token=""``，``snapshot`` 为快照清空结果
      （``cleared``/``absent``/``kept``/``not_cleared``），调用方据此区分
      「已清空」「无需清空」「保留并发新 token」「清空未成功」。

    失败后快照不再持已吊销 token：下一次执行前 ``sync_task_session_token`` 若上下文
    完整会补签有效 token（自愈）；上下文缺失/取锁持续失败则返回空串，执行侧不带废
    token 起跑，首个平台调用失败即由 ``runtime_blocked`` 写出归因。``clear_on_failure``
    默认 True（自动 requeue 需要移除废 token）；人工重派传 False 以保持原有语义。
    """
    if not task_id or task_id == "(new)":
        return {"ok": False, "token": "", "snapshot": "not_cleared",
                "reason": "missing_task_id"}
    try:
        token = sync_task_session_token(task_id, force=True)
    except Exception as e:
        log.warning(f"reissue: task {task_id} session token sync raised: {e}")
        if not clear_on_failure:
            return {"ok": False, "token": "", "snapshot": "skipped_clear",
                    "reason": str(e)}
        snapshot = _clear_task_session_token_snapshot(task_id)
        _persist_task_diagnostic(task_id, _token_diag_entry(
            SESSION_TOKEN_REISSUE_FAILED,
            f"session token reissue raised for task {task_id}; "
            f"snapshot={snapshot}: {e}"))
        log.warning(f"reissue: task {task_id} session token sync raised; "
                    f"snapshot token {snapshot}")
        return {"ok": False, "token": "", "snapshot": snapshot, "reason": str(e)}
    if token:
        log.info(f"reissue: task {task_id} session token reissued")
        return {"ok": True, "token": token, "snapshot": "reissued", "reason": ""}
    if not clear_on_failure:
        log.warning(f"reissue: task {task_id} session token reissue failed "
                    f"(snapshot=skipped_clear)")
        return {"ok": False, "token": "", "snapshot": "skipped_clear",
                "reason": "sync_failed"}
    snapshot = _clear_task_session_token_snapshot(task_id)
    _persist_task_diagnostic(task_id, _token_diag_entry(
        SESSION_TOKEN_REISSUE_FAILED,
        f"session token reissue returned empty after requeue for task {task_id}; "
        f"snapshot={snapshot}"))
    log.warning(f"reissue: task {task_id} session token reissue failed; "
                f"snapshot token {snapshot}")
    return {"ok": False, "token": "", "snapshot": snapshot, "reason": "sync_failed"}


def session_token_for_execution(task_id: str, *, session_key_fallback: str,
                                repo_key: str, agent_type: str,
                                user_id: int = 0) -> str:
    """direct 执行前的 token 解析：优先复用/同步任务快照，绝不制造未落库 token。

    - 有任务行：走 ``sync_task_session_token``，失败时返回空串（不另签未回写快照的 token，
      否则运行时注入值与 shell 环境快照再次漂移，正是 #990 的症状）；
    - 无任务行（如纯 direct 会话）：按 ``session_key_fallback`` 新签。
    """
    if task_id:
        token = sync_task_session_token(task_id, renew_window=_SESSION_TOKEN_RENEW_WINDOW)
        if token:
            return token
        if get_task(task_id) is not None:
            log.warning(f"session_token_for_execution: task {task_id} snapshot sync failed; "
                        "skip issuing an unpersisted token")
            return ""
        session_key = task_id
    else:
        session_key = session_key_fallback
    from src.kernel.auth_sdk.auth_token import issue_session_token
    return issue_session_token(
        session_key=session_key, repo_key=repo_key,
        agent_type=agent_type, user_id=user_id)


def reuse_or_issue_session_token(env, *, session_key, repo_key, agent_type,
                                 user_id=0, task_id="", scope="dispatch",
                                 context_log_level="warning"):
    """派发/执行前的 token 注入：#990 口径 —— 复用任务快照，不新签未落库 token。

    ``issue_and_inject_session_token`` 是「每次新签一枚」的上游口径（建任务时用）；
    派发链必须走这里：``session_token_for_execution`` 先读 ``agent_tasks.env_extra``
    快照，有效即复用、失效才在同一事务内轮换**并回写快照**。

    为什么不能继续用 issue_session_token：每次派发都把入队那枚覆盖成新 token，
    快照里留下 stale 值，靠后续 ``sync_task_session_token`` 轮换回写才能收敛，
    中间存在 401 窗口 —— 正是 #990 记录的症状（"绝不制造未落库 token"）。

    返回 None（成功注入）或诊断条目（上下文缺失 / 快照同步失败 / 签发失败）。
    """
    if not (repo_key and agent_type):
        _reason = (f"session token not issued: missing dispatch context "
                   f"(repo_key={'set' if repo_key else 'empty'}, "
                   f"agent_type={'set' if agent_type else 'empty'})")
        _entry = _token_diag_entry(SESSION_TOKEN_CONTEXT_MISSING, _reason)
        _persist_task_diagnostic(task_id, _entry)
        _log = log.error if context_log_level == "error" else log.warning
        _log(f"{scope}: {_reason} (task={task_id or '-'}); continuing without "
             "GRAPE_SESSION_TOKEN, CLI falls back to GRAPE_AUTH_FILE/config")
        return _entry
    try:
        _uid = int(user_id or 0)
    except (TypeError, ValueError):
        _uid = 0
    try:
        _token = session_token_for_execution(
            task_id, session_key_fallback=session_key, repo_key=repo_key,
            agent_type=agent_type, user_id=_uid)
    except Exception as e:
        _reason = f"session token snapshot sync failed: {type(e).__name__}: {e}"
        _entry = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, _reason)
        _persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason} (task={task_id or '-'} repo={repo_key} "
                  f"agent={agent_type}); continuing without GRAPE_SESSION_TOKEN")
        return _entry
    if not _token:
        _reason = ("session token snapshot sync returned empty "
                   f"(task={task_id or '-'} repo={repo_key} agent={agent_type})")
        _entry = _token_diag_entry(SESSION_TOKEN_ISSUE_FAILED, _reason)
        _persist_task_diagnostic(task_id, _entry)
        log.error(f"{scope}: {_reason}; continuing without GRAPE_SESSION_TOKEN")
        return _entry
    env["GRAPE_SESSION_TOKEN"] = _token
    env["GRAPE_CLI_MODE"] = "WORKER"
    return None


def reuse_or_issue_session_token_safe(env, *, log_scope, **kwargs):
    """派发链兜底封装：诊断钩子自身异常不得阻断派发（#2790 同口径）。"""
    try:
        return reuse_or_issue_session_token(env, **kwargs)
    except Exception as e:
        log.error(f"{log_scope}: session token reuse hook failed: {e}")
        return None


def _release_task_token_lock(dconn, lock_name: str):
    """释放命名锁并归还进程内 guard（连接保留复用；断链时下次自动重建）。"""
    try:
        cur = dconn.cursor()
        cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
        cur.fetchone()
    except Exception as e:
        log.warning(f"sync_task_session_token: release lock {lock_name} failed (conn drop will release): {e}")
        _drop_locked_connection()
    finally:
        try:
            _lock_conn_state["guard"].release()
        except RuntimeError:  # best-effort: best-effort enrichment/logging, failure already handled
            # 未持锁（异常路径已释放）：无需处理
            pass


def _drop_locked_connection():
    """连接出错/断链时丢弃，下次重建（连接断开即释放其上的命名锁）。"""
    conn = _lock_conn_state.get("conn")
    _lock_conn_state["conn"] = None
    if conn is not None:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"service: locked connection close failed on discard: {_e}")
