import asyncio, contextlib, fnmatch, json, os, re, shutil, tempfile, time

from src.kernel import config, db_registry
from src.kernel.config import log, CHAT_CWD_BASE

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import repogit
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES

# Chat / feishu / vod 目录 TTL（默认 3 天未活跃清理，比 issue 的 7 天更短——这些是临时会话目录）
_SWEEP_INTERVAL = int(os.environ.get("SWEEPER_INTERVAL_SECONDS", "900"))

_ZOMBIE_TTL_DAYS = int(os.environ.get("SWEEPER_ZOMBIE_TTL_DAYS", "3"))

_SESSION_DIR_TTL_DAYS = int(os.environ.get("SWEEPER_SESSION_DIR_TTL_DAYS", "3"))

# 悬空 agent_tasks 回收 TTL（sweep_stuck_agent_tasks_once，单位分钟）：
# queued 超时无人认领 / running·dispatched 所属 runtime 已离线或不存在且 started_at 超时 /
# running·dispatched 超长未收敛（worker 侧任务超时 RUNTIME_TASK_TIMEOUT=1h，6h 仍运行必为孤儿）
_QUEUED_STALE_MINUTES = int(os.environ.get("SWEEPER_QUEUED_STALE_MINUTES", "180"))
# 会话暂存目录 / 存量平铺文件 TTL（默认 2h；worker 单任务超时 1h）。
_TASK_TMPDIR_TTL_SECONDS = int(os.environ.get("SWEEPER_TASK_TMPDIR_TTL_SECONDS", "7200"))
_OPCODE_FLAT_RESIDUAL_NAMES = frozenset({
    "body.md", "req.json", "spec.md",
})
_SESSION_DIR_MARKER = ".grape-session-tmpdir"


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        log.warning(f"sweeper: invalid {name}={raw!r}, falling back to {default}")
        return default
    if value < minimum:
        log.warning(f"sweeper: {name}={raw!r} below minimum {minimum}, "
                    f"falling back to {default}")
        return default
    return value


_TMP_JANITOR_MODES = ("on", "dry", "off")


def _tmp_janitor_mode() -> str:
    raw = (os.environ.get("SWEEPER_TMP_JANITOR") or "on").strip().lower()
    if raw in _TMP_JANITOR_MODES:
        return raw
    log.warning(f"sweeper: unknown SWEEPER_TMP_JANITOR={raw!r}, "
                f"falling back to dry (统计但不删除)")
    return "dry"


# 节点 /tmp（tmpfs，占用即钉住物理内存）任务派生残留回收。
# 线上实测 1,032 项残留里绝大多数是 agent/技能自建的 qa*/pr*/verify* 等目录，既无
# 会话标记也不在既有固定前缀内 → 永不过期。这里按「前缀 + mtime TTL」扩面清理，
# 同时保留活跃任务、当前 TASK_TMPDIR、符号链接等豁免。
# QA Optional：`base*`/`rev*`/`head*` 这类裸前缀会命中 base_notes/revlog/headless 等
# 第三方目录，与「白名单外第三方文件不碰」的声明不符 → 收敛成「前缀 + 数字」或
# 「前缀-」形态（`base4350`/`rev3582` 仍命中，`baseline`/`review`/`headless` 不再命中）。
_TMP_JANITOR_DEFAULT_PATTERNS = (
    "qa[0-9]*,qa-*,pr[0-9]*,pr-*,verify[0-9]*,verify-*,base[0-9]*,rev[0-9]*,"
    "head[0-9]*,deploy-ws,venv[0-9]*,venv-*,pkg-*,wt-*"
)
# QA Optional（第二轮）：`SWEEPER_TMP_PATTERNS` 由 env 覆盖时必须过下限校验——
# 否则运维一次手误（`*`、`?*`）就把「白名单外第三方文件不碰」的边界交给运气。
# 判据：pattern 必须以 >=2 个非通配字符起头（`qa`/`qa-`/`pkg-`/`wt-` 通过，
# `*`/`?`/`[0-9]*`/`a*` 拒收）；全部被拒收则回落默认白名单。
_TMP_JANITOR_MIN_LITERAL_PREFIX = 2


def _sanitize_tmp_patterns(raw) -> tuple:
    kept = []
    for item in raw or ():
        _pat = str(item or "").strip()
        if not _pat:
            continue
        if _pat[0] in "*?[":
            log.warning(f"sweeper: reject SWEEPER_TMP_PATTERNS={_pat!r} "
                        f"(no literal prefix, too broad)")
            continue
        _prefix = re.match(r"[0-9A-Za-z_.\-]+", _pat)
        if not _prefix or len(_prefix.group(0)) < _TMP_JANITOR_MIN_LITERAL_PREFIX:
            log.warning(f"sweeper: reject SWEEPER_TMP_PATTERNS={_pat!r} "
                        f"(literal prefix shorter than "
                        f"{_TMP_JANITOR_MIN_LITERAL_PREFIX})")
            continue
        kept.append(_pat)
    if not kept:
        log.warning("sweeper: all SWEEPER_TMP_PATTERNS rejected, "
                    "falling back to the default whitelist")
        return tuple(p.strip() for p in _TMP_JANITOR_DEFAULT_PATTERNS.split(",")
                     if p.strip())
    return tuple(kept)


_TMP_JANITOR_MODE = _tmp_janitor_mode()
_TMP_JANITOR_TTL_SECONDS = _env_int("SWEEPER_TMP_TTL_SECONDS", 7200)
_TMP_JANITOR_PATTERNS = _sanitize_tmp_patterns(
    (os.environ.get(
        "SWEEPER_TMP_PATTERNS",
        _TMP_JANITOR_DEFAULT_PATTERNS,
    ) or "").split(","))
# 单轮扫描/删除上限（B2 五源）：目录异常大时避免 sweeper 被单个节点拖住（超限留
# warning，下一轮继续）。2000 条按 ~50ms/条（stat+rmtree 小目录）≈ 100s/轮，落在 15min
# sweeper 周期内；env 可调（SWEEPER_TMP_MAX_ITEMS）。单节点 /tmp 残留条目数与单轮耗时
# 未实测 → <undecided: 单节点 /tmp 残留条目数 / 单轮耗时实测>。
_TMP_JANITOR_MAX_ITEMS = _env_int("SWEEPER_TMP_MAX_ITEMS", 2000)

_tmp_janitor_items_total = 0
_tmp_janitor_bytes_total = 0

_DEAD_RUNTIME_MINUTES = int(os.environ.get("SWEEPER_DEAD_RUNTIME_MINUTES", "30"))
# 有会话但长时间没有任何执行消息的 running 任务——worker 侧任务超时（1h）
# 早该收尾，仍挂着说明 complete/fail 回报丢了（网关 504/断网）。这类僵尸按 6h 长超时回收
# 太慢，期间一直占 `_real_active_count` 并发槽；这里给一个独立的空闲阈值。
_RUNNING_IDLE_MINUTES = int(os.environ.get("SWEEPER_RUNNING_IDLE_MINUTES", "120"))

# sweeper 清理判据的对比基线。worktree 的未推送判定应以场景开发基线
# （GRAPE_WORK_BRANCH）为准，而不是恒为 origin/main——否则基线分支上的正常提交会被
# 误计为「未推送」，反复归档/拒绝删除。取值与 ensure_issue_worktree 同源：
# 进程 env（API 注入） → 本地 DB 场景配置（API 直连 MySQL 时有效）。
def _sweep_base_branch(repo_key: str) -> str:
    _wb = (os.environ.get("GRAPE_WORK_BRANCH") or "").strip()
    if _wb:
        return _wb
    try:
        return repogit._read_scene_work_branch(repo_key) or ""
    except Exception:
        return ""

def _long_running_minutes() -> int:
    _env = os.environ.get("SWEEPER_LONG_RUNNING_MINUTES", "").strip()
    if _env:
        try:
            v = int(float(_env))
            if v > 0:
                return v
        except Exception as e:  # noqa: BLE001 - 非法 env 值回落默认（显式回落语义）
            log.debug(f"sweeper: SWEEPER_LONG_RUNNING_MINUTES={_env!r} invalid, fallback default: {e}")
    from src.kernel.config import get_orphan_threshold_minutes
    return get_orphan_threshold_minutes()

_QUEUED_STALE_TXT = "中断：queued 超时无 worker 认领（sweeper 兜底回收）"

def _dead_runtime_reason(runtime_id, last_seen, last_seen_age_min: float,
                         threshold_min: int) -> str:
    return (f"中断：running/dispatched 悬空，所属 runtime #{runtime_id} 二次复核仍为 offline；"
            f"最后心跳 {last_seen or '未知'}（距今 {last_seen_age_min:.0f} 分钟，"
            f"阈值 {threshold_min} 分钟），判定依据：重启护栏外 + 二次心跳证据确认离线"
            f"（sweeper 兜底回收）")


_LONG_RUNNING_TXT = "中断：running/dispatched 超长未收敛（sweeper 兜底回收，worker 任务超时阈值 1h）"
_IDLE_RUNNING_TXT = ("中断：running 任务长时间无执行消息（complete/fail 回报丢失，"
                     "sweeper 兜底回收并归还并发槽）")

_DUAL_SIGNAL_TXT = "中断：双信号已齐（stream_ended+self_reported）但终态未收敛（sweeper 兜底回收）"

# sweeper 事件回收的两类兜底文案（原为 sweep_stuck_events_once
# 内局部变量，提升为模块常量以便降级路径与测试引用；文案逐字不变——
# agent-tasks-direct-create-binding-fix-design.md §5.4 的结果契约）。
# - 该事件在 agent_tasks 连一条记录都没有 → 极可能是 _create_direct_task/pre
# 入队失败（INSERT 绑定数错误等），结果写明真实根因，避免一律误标「running 超时」。
# - 有任务记录但非活跃（终态/缺失）→ 才是真正的 running 超时/执行中断。
_NO_TASK_TXT = "中断：running 超时无任务执行记录，且 agent_tasks 无任何关联行——疑似创建任务失败（create_direct_task/enqueue 未落行，请查服务端日志）"
_TIMEOUT_TXT = "中断：running 超时无活跃任务执行记录（sweeper 兜底回收）"

#系统时间线留痕事件类型（stall_observe / 人工重派写入，actor=grape-runtime）。
#「无任务 ⇒ 疑似创建任务失败」判死路径之外——否则创建满阈值就被改写成假原因
#并置 failed（实测 runtime_retry/runtime_stalled 全部中招，而对应任务仍在跑）。
#收敛由 _converge_timeline_events 按被引用任务的终态完成。
_TIMELINE_EVENT_TYPES = SYSTEM_TRACE_EVENT_TYPES
_TIMELINE_REF_TXT = ("时间线留痕（非执行事件）：关联任务 {tid} 终态 {st}；"
                     "本行只记录重派/停摆/阻塞/处置诊断，执行结果看该任务与原事件。")

# pending_self_report 任务的执行流活跃窗：主控重启会把「worker 还在跑」的 REMOTE 任务转成
# pending_self_report（等 worker 自报），此后任务不再属于 queued/dispatched/running。
# 事件层回收若只认这三个状态（见 sweep_stuck_events_once），就会把仍在产执行流的事件判
# failed —— 实测 2026-11-24：coding 事件 18:12 被判失败，同一任务 18:15 仍在写消息。
# 这里按 task_messages 活跃度 + 有效进展补判（：判定走 liveness.classify_progress，
# 窗口与任务侧共用 liveness 模块单一来源），避免「任务侧 600 / 事件侧被 env 改成 900」判据分叉。
# 别名保留：源级守卫（tests/runtime/test_pending_self_report_convergence.py）断言两侧同一对象。
from src.domains.runtime.engine.liveness import (  # noqa: E402,F401
    PENDING_STREAM_ACTIVE_WINDOW_SECONDS as _PENDING_STREAM_ACTIVE_WINDOW_SECONDS,
)

# 探针分片大小：单条 SQL 的 IN 绑定参数随僵尸事件规模线性增长，整批一次绑定会撞驱动上限
# （MySQL 65535 / SQLite 999），分成 ≤200 一批并在异常时只影响该批。
_PROBE_BATCH = 200

# sweeper 进程启动时刻（cleanup 在进程启动即被 import，各进程独立
# 取值，≈ 进程启动时刻）。重启会把「执行到一半被切断」的在途事件留在 running——
# 它们的 created_at 早于重启，恰是最不该在首轮巡检被一刀切回收的一批。
_PROCESS_STARTED_AT = time.time()


def _restart_grace_minutes() -> float:
    _env = (os.environ.get("SWEEPER_RESTART_GRACE_MINUTES") or "").strip()
    if _env:
        try:
            return float(_env)
        except ValueError as _e:  # noqa: BLE001 - 配置坏值回落默认，不阻断回收
            log.debug(f"sweeper: invalid SWEEPER_RESTART_GRACE_MINUTES={_env!r}, "
                      f"fallback to default 10min: {_e}")
    return 10.0

# 同一判定的「成功」方向：agent 已经自报 exit_code=0，只是主控没来得及写终态
# （tasks/complete 504、主控重启等）。这不是中断，必须收敛成 completed。
_DUAL_SIGNAL_OK_TXT = "已完成：agent 自报成功（stream_ended+self_reported，sweeper 补偿收敛）"

_GIT_AGENTS = ("vod", "issue", "coding", "qa", "sre")

# 任务终态集合——工作区回收的**唯一**放行条件（）。dispatched/running/
# pending_self_report 与 NULL/空串 status 都说明任务仍占用工作区，一律保留，且不进
# 任何回收候选清单。
# 词表由 kernel 单一来源派生（与 model_state / event_store / public 同源）：域内副本
# 会与词表分叉——kernel 新增终态（如 blocked）时本地元组把它留在「非终态」分支，
# 该状态的 cwd 恒被保留、工作区永不回收。
from src.kernel.task_states import TERMINAL_TASK_STATUSES  # noqa: E402


def _non_terminal_status_sql(column: str = "t.status") -> tuple[str, tuple]:
    """``column`` 处于非终态（含 NULL/空白串）的 SQL 谓词与占位符参数。

    返回 ``(sql, params)``：``params`` 按谓词内 ``?`` 的出现顺序给出
    ``TERMINAL_TASK_STATUSES`` 元组，调用方直接拼进自己的参数序列即可，
    不再依赖「把终态参数放在最前」的位置约定。
    """
    marks = ",".join("?" * len(TERMINAL_TASK_STATUSES))
    sql = (f"(COALESCE(TRIM({column}), '')='' "
           f"OR TRIM({column}) NOT IN ({marks}))")
    return sql, tuple(TERMINAL_TASK_STATUSES)


# SWEEPER_LOCK_MODE:
# legacy（默认，行为与改造前一致）= 进程主连接 + 进程级 db_lock；
# own = 每次扫一轮用**自己的 runtime 域连接**（autocommit），完全不占 db_lock，
# 业务侧（心跳/claim/tags）不再和批量扫描抢同一把锁。
# 判据里要求 uses_own_dsn("runtime")：单库/SQLite/测试拓扑没有分域 DSN 时必须回落 legacy，
# 否则 sqlite 单写者会被并发写打爆（database is locked）。
_SWEEPER_LOCK_MODE = (os.environ.get("SWEEPER_LOCK_MODE", "legacy") or "legacy").strip().lower()


_OWN_MODE_LOGGED = False


def _use_own_sweeper_conn() -> bool:
    global _OWN_MODE_LOGGED
    if _SWEEPER_LOCK_MODE not in ("own", "1", "true", "yes"):
        return False
    try:
        ok = bool(db_registry.uses_own_dsn("runtime"))
    except Exception:
        return False
    if ok and not _OWN_MODE_LOGGED:
        _OWN_MODE_LOGGED = True
        log.info("sweeper: SWEEPER_LOCK_MODE=own —— 使用 runtime 域独立连接，不占用进程 db_lock")
    return ok


def _log_round(scope: str, cleaned: int, elapsed: float) -> None:
    if elapsed >= 2.0:
        log.warning(f"sweeper round '{scope}' took {elapsed:.1f}s, cleaned={cleaned}")
    else:
        log.info(f"sweeper round '{scope}' done in {elapsed:.2f}s, cleaned={cleaned}")


def _commit() -> None:
    if _use_own_sweeper_conn():
        return
    try:
        with db_lock:
            db.commit()
    except Exception as e:  # noqa: BLE001
        log.debug(f"sweeper commit failed: {e}")


class _ReplicaLock:

    def __init__(self, key: str):
        self.key = key
        self._conn = None
        self._held = False

    def acquire(self) -> bool:
        if not _use_own_sweeper_conn():
            return True
        conn = None
        try:
            # 池外通道（pooled=False）：这条连接要跨整轮清扫持有 MySQL 命名锁，
            # GET_LOCK 是连接级锁，若随 close() 还进池，会话以 Sleep 驻留会把锁带进
            # 后续请求，其它副本 GET_LOCK(name, 0) 恒返回 0 → 清扫静默跳过。
            conn = db_registry.new_connection("runtime", autocommit=True, pooled=False)
            cur = conn.cursor()
            cur.execute("SELECT GET_LOCK(?, 0)", (self.key,))
            row = cur.fetchone()
            if row and row[0] == 1:
                self._conn, self._held = conn, True
                return True
            try:
                conn.close()
            except Exception:
                log.debug("sweeper: 关闭独立连接失败（忽略）")
            return False
        except Exception as e:  # noqa: BLE001 - 锁不可用不阻断清扫
            log.debug(f"sweeper lock unavailable ({self.key}): {e}")
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug("sweeper: 关闭独立连接失败（忽略）")
            return True

    def release(self) -> None:
        if self._conn is None:
            return
        try:
            if self._held:
                self._conn.cursor().execute("SELECT RELEASE_LOCK(?)", (self.key,))
        except Exception as e:  # noqa: BLE001
            log.debug(f"sweeper release failed ({self.key}): {e}")
        finally:
            try:
                self._conn.close()
            except Exception:
                log.debug("sweeper: 关闭独立连接失败（忽略）")
            self._conn, self._held = None, False


def replica_lock(key: str) -> _ReplicaLock:
    """跨副本命名锁的公开入口：sweeper 之外的调用方不必依赖私有类。"""
    return _ReplicaLock(key)


_CHAT_STATUS_IDX_READY = False


def _ensure_chat_status_index(conn) -> None:
    global _CHAT_STATUS_IDX_READY
    if _CHAT_STATUS_IDX_READY:
        return
    _CHAT_STATUS_IDX_READY = True
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name='chat_conversations' "
            "AND index_name='idx_chat_conv_status'")
        row = cur.fetchone()
        if row and row[0]:
            return
        cur.execute("CREATE INDEX idx_chat_conv_status ON chat_conversations(status(191))")
        log.info("sweeper: created index idx_chat_conv_status on chat_conversations(status)")
    except Exception as e:  # noqa: BLE001 - 建索引失败不影响清扫
        log.debug(f"sweeper: chat_conversations(status) index ensure skipped: {e}")


@contextlib.contextmanager
def _sweep_mgmt_cursor():
    if _use_own_sweeper_conn() and db_registry.uses_own_dsn("mgmt"):
        conn = db_registry.new_connection("mgmt", autocommit=True)
        try:
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"sweeper mgmt 连接关闭失败: {_ce}")
        return
    with db_lock:
        yield db.cursor()


@contextlib.contextmanager
def _sweep_cursor():
    if db_registry.uses_own_dsn("runtime"):
        conn = db_registry.new_connection("runtime", autocommit=True)
        try:
            _ensure_chat_status_index(conn)
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"sweeper 独立连接关闭失败: {_ce}")
        return
    with db_lock:
        yield db.cursor()

def _second_sweep_cursor(c):
    if isinstance(c, db_registry._CompatCursor):
        return db_registry._CompatCursor(c.connection.cursor())
    return db.cursor()

def _done_issues() -> list[tuple[str, str]]:
    with _sweep_cursor() as c:
        rows = c.execute("SELECT repo_key, issue_number FROM issue WHERE stage='done'").fetchall()
        return [(r[0], f"#{r[1]}") for r in rows]

def _issue_pr_numbers(repo_key: str, issue_num) -> list[str]:
    from src.domains.runtime.engine import repogit
    from src.kernel.pr_scope import normalize_pr_number
    issue_root = os.path.dirname(repogit.issue_dir_for(repo_key, "coding", issue_num))
    try:
        names = os.listdir(issue_root)
    except Exception:
        return []
    out = []
    for name in names:
        if not name.startswith("pr-"):
            continue
        _pr = normalize_pr_number(name[3:])
        if _pr:
            out.append(_pr)
    return out


def _query_active_issue_sessions(where: str = "", params: tuple = ()) -> list:
    """未到终态任务的会话行（终态集合是唯一放行条件）。

    终态 = ``TERMINAL_TASK_STATUSES``。其余状态都视为任务仍占用工作区：
    主控重启会把执行中的 REMOTE 任务转成 pending_self_report，此时工作区仍在被使用，
    不得判成无活跃任务而回收。``status`` 为 NULL 或空串/空白的异常行同样按活跃处理
    （fail-closed，宁保留工作区）——空串曾是「非活跃」口径，使这类行的工作区在
    终态清扫里被当作无主目录回收（Issue #6875）。

    ``_active_issue_sessions`` / ``_active_issue_sibling_tasks`` 共用同一条 task↔session
    关联查询；``where`` 只追加调用方专属过滤（repo/agent/自身任务），由 SQL 下推，
    建树热路径不拉全库回内存。
    """
    with _sweep_cursor() as c:
        status_sql, status_params = _non_terminal_status_sql("t.status")
        c.execute(
            "SELECT DISTINCT t.id, s.repo_key, s.agent_type, s.issue_id "
            "FROM agent_tasks t JOIN issue_agent_session s "
            "ON s.id=t.issue_session_id "
            f"WHERE {status_sql} "
            "AND t.issue_session_id!=''" + (where or ""),
            status_params + tuple(params or ()))
        return c.fetchall()


def _active_issue_sessions_full() -> set[tuple[str, str, str, str]]:
    """有未到终态任务的 (repo_key, agent_type, issue_num, pr_number) 集合。"""
    from src.api.session_store import split_issue_session_key
    from src.kernel.pr_scope import normalize_pr_number
    active = set()
    for _tid, rk, ag, iid in _query_active_issue_sessions():
        _issue_id, _pr = split_issue_session_key(iid or "")
        active.add((rk, ag, str(_issue_id).lstrip("#"),
                    normalize_pr_number(_pr)))
    return active


def _active_task_workdirs(exclude_task_id: str = "") -> set[str]:
    """未终态任务的工作目录全集（真实路径）——保护白名单的路径判据。

    会话集合按 (repo_key, agent_type, issue) 保护，直接/免会话任务
    （``agent_tasks.issue_session_id`` 为空）与租约已被清理改写的现场不在其中；任务
    行自身未终态即证明该 ``cwd`` 仍被使用，据此按路径保住工作区（Issue #6875）。

    两个调用面对「自身」与「谁算占用」的口径不同，由 ``exclude_task_id`` 区分：

    - 回收/扫描面（不传）：全量非终态任务，含 NULL/空白 status——扫描方不属于任何
      在飞任务，任务行即证据，一律保留。
    - 复用面（传 ``exclude_task_id``）：排除该任务自身，且只认 dispatched/running。
      建树/终态重置时当前任务行本身已是非终态（running）且 cwd 就是待复用/待删的
      工位，不排除即把「自己占用」判成「别人在写」，复用闸门自锁 WORKSPACE_REUSE_BUSY
      并拒绝存档重建；queued 尚未落盘、pending_self_report 已结束执行，二者不阻塞复用，
      口径与 ``_active_issue_sibling_tasks`` 一致。

    探测失败只丢这一条附加判据（记 warning）：同一次扫描里会话探测与服务端 DB 同源，
    DB 不可用时它会先一步 fail-closed 保留全部现场。
    """
    tid = str(exclude_task_id or "").strip()
    status_sql, status_params = _non_terminal_status_sql("status")
    sql = "SELECT cwd FROM agent_tasks WHERE " + status_sql
    params = list(status_params)
    if tid:
        sql += " AND id!=? AND status IN ('dispatched','running')"
        params.append(tid)
    try:
        with _sweep_cursor() as c:
            rows = c.execute(sql, tuple(params)).fetchall()
    except Exception as e:
        log.warning(f"sweeper active task workdir probe failed: {e}")
        return set()
    out = set()
    for row in rows:
        cwd = str(row[0] or "").strip()
        if cwd:
            out.add(os.path.realpath(cwd))
    return out


def _active_issue_sessions() -> set[tuple[str, str, str]]:
    """有未到终态任务的 (repo_key, agent_type, issue_num) 集合（不清理）。"""
    return {(rk, ag, issue) for rk, ag, issue, _pr in _active_issue_sessions_full()}

def _active_issue_sibling_tasks(repo_key: str, agent_type: str, issue_num,
                                task_id: str, pr_number="") -> set | None:
    """**当前 PR 工位**（Issue+PR）上但**不属于当前任务**的在飞任务 id 集合。

    Issue #6118：建树前判断「是否另有任务正在写此工位」时必须排除当前任务自身
    （当前任务在 ensure 阶段已是 running，``_active_issue_sessions`` 会把它算在内）。
    工位按 PR 隔离（``issues/<n>/pr-<p>/<agent>``），因此兄弟口径也必须带 PR：
    复用 ``pr-3087`` 工位时，``pr-3086`` 上的在飞任务不能判它忙。无 PR 工位
    （pr_number 空）只匹配无 PR 会话，避免不同工位互相误伤。

    并发写者只算 dispatched/running：queued 尚未落盘、pending_self_report 已结束执行，
    二者由回收闸门 ``_active_issue_sessions`` 保护工作区不被清除，但不阻塞复用检出
    （否则仅排队/待自报的兄弟会让正常复用误判 WORKSPACE_REUSE_BUSY）。

    DB 不可用 / 查询异常 → None（未知，调用方 fail-closed 视为有在飞任务）。
    """
    tid = str(task_id or "")
    if not tid:
        return None
    from src.api.session_store import split_issue_session_key
    from src.kernel.pr_scope import normalize_pr_number
    try:
        rows = _query_active_issue_sessions(
            " AND t.id!=? AND s.repo_key=? AND s.agent_type=? "
            "AND t.status IN ('dispatched','running')",
            (tid, str(repo_key or ""), str(agent_type or "")))
    except Exception as e:
        log.debug(f"active issue sibling probe skipped: {e}")
        return None
    want_issue = str(issue_num or "").lstrip("#")
    want_pr = normalize_pr_number(pr_number)
    out = set()
    for row in rows:
        rid, _rk, _ag, iid = row[0], row[1], row[2], row[3]
        _issue_id, _pr = split_issue_session_key(iid or "")
        if (str(_issue_id).lstrip("#") == want_issue
                and normalize_pr_number(_pr) == want_pr):
            out.add(str(rid))
    return out


def _resolve_repo_git_token(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).bot_token or ""
    except Exception as e:
        log.warning(f"sweeper git token resolve failed {repo_key}: {e}")
        return ""


def _clear_deferred_reset_for_removed_workdir(path: str) -> None:
    """僵尸 TTL 真正删除工作树后，清掉该工位的推迟记录（Issue #6508）。

    推迟记录声称「重置将在占用者终态后执行」；若 successor 崩溃未走终态清理、Issue
    未 done，TTL 兜底直接删目录却不清理记录，会留下一条永不兑现的待执行重置，误导
    运维/agent 判断。只在目录确已移除后调用，删除失败保留记录以待下轮。
    """
    try:
        from src.domains.runtime.engine.worktree_guard import (
            clear_deferred_reset_for_workdir,
        )
        clear_deferred_reset_for_workdir(path)
    except Exception as e:
        log.debug(f"sweeper deferred reset record clear skipped {path}: {e}")


def _zombie_issue_dirs(ttl: float) -> list[str]:
    """超期工作区的回收候选清单（僵尸 TTL 兜底）。

    候选池只收「过闸」目录：未终态任务、租约、存活子进程任一命中即不进池，也不占
    任何回收配额（Issue #6875）。判据全部 fail-closed——探测异常按在飞处理。
    """
    out = []
    now = time.time()
    # 僵尸 TTL 是「超期兜底」，绝不能碰执行态工作区。三道判据：
    # ① 执行态租约未过期；② DB 有 dispatched/running 任务；③ 未终态任务占用的 cwd。
    # 任一命中 → 跳过。
    try:
        _active = _active_issue_sessions()
    except Exception as _ae:
        log.debug(f"sweeper zombie active-session probe skipped: {_ae}")
        _active = None
    _task_dirs = _active_task_workdirs()
    from src.domains.runtime.engine import repogit as _rg

    def _in_flight(p: str) -> bool:
        # 与 patrol 共用同一谓词（租约 + DB 活跃集合 + 任务 cwd），异常统一 fail-closed。
        try:
            from src.domains.runtime.engine.worktree_guard import parse_issue_workdir
            rk, num, ag = parse_issue_workdir(p)
            return _rg.workspace_in_flight(p, rk, num, ag, active=_active,
                                           active_workdirs=_task_dirs)
        except Exception:
            return True

    def _check(p: str):
        if not os.path.isdir(p):
            return
        if _in_flight(p):
            return
        try:
            mtime = os.path.getmtime(p)
        except Exception:
            return
        if now - mtime > ttl:
            out.append(p)

    def _scan_repo_dir(repo_dir: str):
        if not os.path.isdir(repo_dir):
            return
        issues_root = os.path.join(repo_dir, "issues")
        if os.path.isdir(issues_root):
            for num in os.listdir(issues_root):
                issue_dir = os.path.join(issues_root, num)
                if not os.path.isdir(issue_dir):
                    continue
                for agent in _GIT_AGENTS:
                    _check(os.path.join(issue_dir, agent))
                for sub in os.listdir(issue_dir):
                    if not sub.startswith("pr-"):
                        continue
                    pr_dir = os.path.join(issue_dir, sub)
                    if not os.path.isdir(pr_dir):
                        continue
                    for agent in _GIT_AGENTS:
                        _check(os.path.join(pr_dir, agent))
        prs_root = os.path.join(repo_dir, "prs")
        if os.path.isdir(prs_root):
            for pr in os.listdir(prs_root):
                pr_dir = os.path.join(prs_root, pr)
                if not os.path.isdir(pr_dir):
                    continue
                for agent in _GIT_AGENTS:
                    _check(os.path.join(pr_dir, agent))
        # 过渡期旧结构：{repo}/{agent}/issues/{n}/（仅兜底，新代码不写入）
        for agent in _GIT_AGENTS:
            issues = os.path.join(repo_dir, agent, "issues")
            if not os.path.isdir(issues):
                continue
            for num in os.listdir(issues):
                _check(os.path.join(issues, num))

    try:
        _ws = config.WORKSPACE_DIR
        if not os.path.isdir(_ws):
            return out
        for entry1 in os.listdir(_ws):
            d1 = os.path.join(_ws, entry1)
            if not os.path.isdir(d1):
                continue
            for entry2 in os.listdir(d1):
                d2 = os.path.join(d1, entry2)
                if not os.path.isdir(d2):
                    continue
                if (os.path.isdir(os.path.join(d2, "issues"))
                        or os.path.isdir(os.path.join(d2, "prs"))):
                    _scan_repo_dir(d2)
                for entry3 in os.listdir(d2):
                    d3 = os.path.join(d2, entry3)
                    if os.path.isdir(d3) and (
                            os.path.isdir(os.path.join(d3, "issues"))
                            or os.path.isdir(os.path.join(d3, "prs"))):
                        _scan_repo_dir(d3)
    except Exception as e:
        log.warning(f"sweeper zombie scan failed: {e}")
    return out

def _active_chat_conv_ids() -> set[str]:
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT id FROM chat_conversations WHERE status='active'")
            return {r[0] for r in c.fetchall()}
    except Exception:
        return set()

def _stale_session_dirs(ttl: float) -> list[str]:
    out = []
    now = time.time()

    def _check_dir(p: str):
        if not os.path.isdir(p):
            return
        try:
            mtime = os.path.getmtime(p)
        except Exception:
            return
        if now - mtime > ttl:
            out.append(p)

    try:
        active_convs = _active_chat_conv_ids()
        chat_base = os.path.join(CHAT_CWD_BASE, "chat")
        if os.path.isdir(chat_base):
            for user_dir in os.listdir(chat_base):
                user_path = os.path.join(chat_base, user_dir)
                if not os.path.isdir(user_path):
                    continue
                for conv_dir in os.listdir(user_path):
                    conv_path = os.path.join(user_path, conv_dir)
                    if not os.path.isdir(conv_path):
                        continue
                    if conv_dir in active_convs:
                        continue
                    _check_dir(conv_path)
    except Exception as e:
        log.warning(f"sweeper chat dir scan failed: {e}")

    # --- chat 旧残留目录（WORKSPACE_DIR/chat/）---
    # 2026-08-27 修复前 chat.py/tasks.py 曾误用 WORKSPACE_DIR 而非 CHAT_CWD_BASE，
    # 导致部分 chat 目录创建在 {WORKSPACE_DIR}/chat/ 下。新代码不再写入此路径，
    # 但 sweeper 需扫描兜底清理，否则孤儿目录永久堆积。
    try:
        legacy_chat_base = os.path.join(config.WORKSPACE_DIR, "chat")
        if os.path.isdir(legacy_chat_base):
            for user_dir in os.listdir(legacy_chat_base):
                user_path = os.path.join(legacy_chat_base, user_dir)
                if not os.path.isdir(user_path):
                    continue
                for conv_dir in os.listdir(user_path):
                    conv_path = os.path.join(user_path, conv_dir)
                    if not os.path.isdir(conv_path):
                        continue
                    _check_dir(conv_path)
            try:
                if not os.listdir(legacy_chat_base):
                    os.rmdir(legacy_chat_base)
            except Exception as e:  # noqa: BLE001 - 空目录残留清理 best-effort
                log.debug(f"sweeper: legacy chat dir cleanup skipped {legacy_chat_base!r}: {e}")
    except Exception as e:
        log.warning(f"sweeper legacy chat dir scan failed: {e}")

    try:
        feishu_base = os.path.join(config.WORKSPACE_DIR, "feishu")
        if os.path.isdir(feishu_base):
            for repo_dir in os.listdir(feishu_base):
                repo_path = os.path.join(feishu_base, repo_dir)
                if not os.path.isdir(repo_path):
                    continue
                for sess_dir in os.listdir(repo_path):
                    _check_dir(os.path.join(repo_path, sess_dir))
    except Exception as e:
        log.warning(f"sweeper feishu dir scan failed: {e}")

    try:
        vod_base = os.path.join(config.WORKSPACE_DIR, "vod")
        if os.path.isdir(vod_base):
            for entry in os.listdir(vod_base):
                entry_path = os.path.join(vod_base, entry)
                if not os.path.isdir(entry_path):
                    continue
                has_subdirs = any(os.path.isdir(os.path.join(entry_path, d))
                                  for d in os.listdir(entry_path))
                if has_subdirs:
                    for repo_dir in os.listdir(entry_path):
                        _check_dir(os.path.join(entry_path, repo_dir))
                else:
                    _check_dir(entry_path)
    except Exception as e:
        log.warning(f"sweeper vod dir scan failed: {e}")

    try:
        hist_base = os.path.join(config.WORKSPACE_DIR, "history")
        if os.path.isdir(hist_base):
            for account_dir in os.listdir(hist_base):
                account_path = os.path.join(hist_base, account_dir)
                if not os.path.isdir(account_path):
                    continue
                for entry in os.listdir(account_path):
                    entry_path = os.path.join(account_path, entry)
                    if not os.path.isdir(entry_path):
                        continue
                    has_subdirs = any(os.path.isdir(os.path.join(entry_path, d))
                                      for d in os.listdir(entry_path))
                    if has_subdirs:
                        for repo_dir in os.listdir(entry_path):
                            _check_dir(os.path.join(entry_path, repo_dir))
                    else:
                        _check_dir(entry_path)
    except Exception as e:
        log.warning(f"sweeper history dir scan failed: {e}")

    return out

def _pending_self_report_live_seqs(cursor, seqs, batch: int | None = None) -> set:
    if not seqs:
        return set()
    _batch = int(batch or _PROBE_BATCH)
    from datetime import datetime, timezone

    from src.domains.runtime.engine import liveness as _lv
    from src.domains.runtime.engine.health import parse_dt
    now_ts = datetime.now(timezone.utc).timestamp()
    out = set()
    pend = []
    for i in range(0, len(seqs), _batch):
        chunk = list(seqs)[i:i + _batch]
        ph = ",".join("?" * len(chunk))
        try:
            cursor.execute(
                f"SELECT event_seq, id, started_at, created_at, pending_since "
                f"FROM agent_tasks WHERE event_seq IN ({ph}) "
                "AND status='pending_self_report'", chunk)
            for _row in cursor.fetchall() or []:
                if _row[0] is None:
                    continue
                _since = None
                for _raw in (_row[2], _row[3], _row[4]):
                    if not str(_raw or "").strip():
                        continue
                    try:
                        _e = parse_dt(str(_raw))
                    except Exception:
                        _e = None
                    if _e is not None:
                        _since = float(_e)
                        break
                pend.append((_row[0], _row[1], _since))
        except Exception as e:
            log.error(f"sweeper: pending task probe failed for {len(chunk)} event seq(s), "
                      f"treat as not exempt: {e}")
    if not pend:
        return out
    # ② 任务 → 四类时间戳（一次分片查询，按 id DESC 取每类最新一条即可早停）
    ids = list(dict.fromkeys(r[1] for r in pend))
    stamps = {}
    # ②b 任务 → 最近一条结构化心跳（type='heartbeat'）——「进程存活」信号，与四类
    # 时间戳双轨独立（：executor 周期写 heartbeat 行，只证明进程活着、不算进展）。
    # 事件侧与任务侧同口径（scheduler._sweep_no_progress_tasks 的双轨判活：
    # 「无有效进展」且「无新心跳」才判死）——heartbeat-only 任务（长构建/静默期）事件侧
    # 必须同样豁免，否则任务侧不回炉、事件侧被回收，两侧分叉（/ 误判形态）。
    hb_latest = {}
    from src.domains.runtime.engine.timeout_policy import (
        DEFAULT_SILENT_WINDOW_SECONDS as _HB_SILENT,
        derive_heartbeat_interval as _derive_hb_interval,
        derive_stale_window as _derive_stale_window,
    )

    def _hb_stale_window() -> float:
        _iv = _derive_hb_interval(_HB_SILENT, os.environ.get("RUNTIME_HEARTBEAT_INTERVAL"))
        _stale = None
        try:
            from src.domains.runtime.engine.timeout_policy import _positive_float
            _stale = _positive_float(os.environ.get("RUNTIME_STALE_WINDOW"))
        except Exception:
            _stale = None
        return _stale if _stale is not None else _derive_stale_window(_iv)
    for i in range(0, len(ids), _batch):
        chunk = ids[i:i + _batch]
        # CS4-13：一条批量 IN 查询取各任务最新 heartbeat（替代逐 task 单查的 N+1 形态，
        # 与下方消息查询同批次口径）。ORDER BY id DESC + 首见即取 = 每任务最新一条。
        try:
            ph_hb = ",".join("?" * len(chunk))
            cursor.execute(
                f"SELECT task_id, created_at FROM task_messages "
                f"WHERE task_id IN ({ph_hb}) AND type='heartbeat' ORDER BY id DESC", chunk)
            for tid, created_at in cursor.fetchall() or []:
                if tid in hb_latest:
                    continue
                try:
                    _hb = parse_dt(str(created_at or ""))
                except Exception:
                    _hb = None
                if _hb is not None:
                    hb_latest[tid] = float(_hb)
        except Exception as e:
            log.error(f"sweeper: heartbeat probe failed for {len(chunk)} task(s), "
                      f"treat as no heartbeat: {e}")
    for i in range(0, len(ids), _batch):
        chunk = ids[i:i + _batch]
        ph_ids = ",".join("?" * len(chunk))
        try:
            cursor.execute(
                f"SELECT task_id, type, created_at FROM task_messages "
                f"WHERE task_id IN ({ph_ids}) ORDER BY id DESC", chunk)
            for tid, mtype, created_at in cursor.fetchall() or []:
                try:
                    _e = parse_dt(str(created_at or ""))
                except Exception:
                    _e = None
                if _e is None:
                    continue
                _d = stamps.setdefault(tid, {})
                if len(_d) >= 5:
                    continue
                _kind = _lv.classify_event(mtype)
                if _kind == "unknown":
                    continue
                _d.setdefault("last_activity_at", float(_e))
                if _kind == "tool_call":
                    _d.setdefault("last_tool_call_at", float(_e))
                    _d.setdefault("last_effective_progress_at", float(_e))
                    if "tool_open_since" not in _d:
                        _d["tool_open_since"] = (
                            float(_e) if str(mtype or "").strip().lower()
                            in _lv.TOOL_USE_EVENT_TYPES else None)
                elif _kind == "progress":
                    _d.setdefault("last_effective_progress_at", float(_e))
                elif _kind == "reasoning":
                    _d.setdefault("last_reasoning_at", float(_e))
        except Exception as e:
            log.error(f"sweeper: message probe failed for {len(chunk)} pending task(s), "
                      f"treat as not exempt: {e}")
    for seq, tid, since in pend:
        _d = stamps.get(tid) or {}
        if not _d:
            continue
        # Issue #7159：执法到期判据与任务侧同源（liveness.enforcement_due）——未判
        # stalled（含工具在飞、reasoning 豁免窗内的真长推理）一律算活跃；判 stalled 后
        # 心跳存活只在**判据未到期**时豁免，不再是无条件豁免。
        # 确认轮次不跨侧继承：本侧面对的是 pending_self_report（执行权在 worker，可能
        # 正在重启），拿运行期旧计数直接判死会重演 #1071「活着却被判死」，故只认时间下限。
        _judge = _lv.enforcement_due(
            now_epoch=now_ts, since_epoch=since,
            threshold=_lv.progress_stall_window_seconds(),
            last_activity_at=_d.get("last_activity_at"),
            last_tool_call_at=_d.get("last_tool_call_at"),
            last_reasoning_at=_d.get("last_reasoning_at"),
            last_effective_progress_at=_d.get("last_effective_progress_at"),
            tool_open_since=_d.get("tool_open_since"))
        if _judge["progress_verdict"] != _lv.PROGRESS_VERDICT_STALLED:
            out.add(seq)
            continue
        # 双轨判活（与任务侧 scheduler / 同口径）：无有效进展但心跳仍在
        # stale 窗口内（3× 心跳周期，timeout_policy 单一来源）→ 进程还活着，豁免；
        # 心跳也停了（或从未有过）→ 判死照旧回收。
        _hb = hb_latest.get(tid)
        _hb_alive = _hb is not None and (now_ts - _hb) <= _hb_stale_window()
        if _hb_alive and not _judge["due"]:
            out.add(seq)
    return out


_ACTIVE_EVENT_STATUSES = ("pending", "running", "dispatched")


def event_seqs_with_active_tasks(cursor, seqs) -> set:
    """seqs 中仍有在途任务的集合。

    「在途」= 任务仍占执行权（queued/dispatched/running），或处于 pending_self_report
    且执行流仍活跃（``_pending_self_report_live_seqs`` 的四类时间戳 + 心跳双轨判活）。
    事件回收（``sweep_stuck_events_once``）与单条在途超时巡检（Issue #7435）共用本
    定义，避免「扫到的」与「判死的」两处口径分叉。
    """
    if not seqs:
        return set()
    seqs = list(seqs)
    ph = ",".join("?" * len(seqs))
    cursor.execute(
        f"SELECT DISTINCT event_seq FROM agent_tasks WHERE event_seq IN ({ph}) "
        "AND status IN ('queued','dispatched','running')", seqs)
    live = {r[0] for r in cursor.fetchall()}
    live |= _pending_self_report_live_seqs(cursor, seqs)
    return live


def _event_active(cursor, seq) -> bool:
    try:
        cursor.execute("SELECT status FROM events WHERE seq=?", (seq,))
        row = cursor.fetchone()
        return bool(row) and (row[0] or "") in _ACTIVE_EVENT_STATUSES
    except Exception:  # noqa: BLE001 - 读不出按仍活跃处理（宁可降级重试）
        return True


_RESULT_CODE_RE = None


def _result_has_code_prefix(result) -> bool:
    global _RESULT_CODE_RE
    if _RESULT_CODE_RE is None:
        import re as _re
        _RESULT_CODE_RE = _re.compile(r"^\[[A-Za-z0-9_.-]+\]")
    return bool(_RESULT_CODE_RE.match(str(result or "").strip()))


def _read_event_attribution(cursor, seq) -> dict:
    row = None
    try:
        cursor.execute(
            "SELECT result, payload, failure_info FROM events WHERE seq=?", (seq,))
        row = cursor.fetchone()
    except Exception:
        try:
            cursor.execute("SELECT result, payload FROM events WHERE seq=?", (seq,))
            _r = cursor.fetchone()
            row = (_r[0], _r[1], None) if _r else None
        except Exception:
            row = None
    if not row:
        return {"result": "", "error_code": "", "diag_code": "",
                "attributed": False}
    import json as _json
    _result, _payload_raw, _fi_raw = row[0], row[1], row[2]
    _error_code = ""
    if _fi_raw:
        try:
            _fi = _json.loads(_fi_raw) if isinstance(_fi_raw, str) else _fi_raw
            if isinstance(_fi, dict):
                _error_code = str(_fi.get("error_code") or "").strip()
        except Exception:
            pass
    _diag_code = ""
    if _payload_raw:
        try:
            _payload = _json.loads(_payload_raw) if isinstance(_payload_raw, str) else _payload_raw
            if isinstance(_payload, dict) and isinstance(_payload.get("_fail_diag"), dict):
                _diag_code = str(_payload["_fail_diag"].get("code") or "").strip()
        except Exception:
            pass
    _attributed = bool(_result_has_code_prefix(_result) or _error_code or _diag_code)
    return {"result": str(_result or ""), "error_code": _error_code,
            "diag_code": _diag_code, "attributed": _attributed}


_EVENTS_FAILURE_INFO_SUPPORTED = None


def _events_supports_failure_info(cursor) -> bool:
    global _EVENTS_FAILURE_INFO_SUPPORTED
    if _EVENTS_FAILURE_INFO_SUPPORTED is None:
        try:
            cursor.execute("SELECT failure_info FROM events WHERE 1=0")
            _EVENTS_FAILURE_INFO_SUPPORTED = True
        except Exception:
            _EVENTS_FAILURE_INFO_SUPPORTED = False
    return _EVENTS_FAILURE_INFO_SUPPORTED


def _derive_attributed_result(attr: dict, fallback_txt: str) -> str:
    _code = str((attr or {}).get("error_code") or (attr or {}).get("diag_code") or "").strip()
    return f"[{_code}] {fallback_txt}" if _code else fallback_txt


def _recover_one_stuck_event(cursor, seq, now_iso: str, *, has_task_row: bool) -> int:
    _txt = _TIMEOUT_TXT if has_task_row else _NO_TASK_TXT
    _attr = _read_event_attribution(cursor, seq) or {}
    if _attr.get("attributed"):
        _result_now = str(_attr.get("result") or "").strip()
        _derived = _result_now or _derive_attributed_result(_attr, _txt)
        cursor.execute(
            "UPDATE events SET status='failed', exit_code=COALESCE(exit_code, 1), "
            "completed_at=CASE WHEN completed_at IS NULL OR completed_at='' "
            "THEN ? ELSE completed_at END, "
            "result=CASE WHEN result IS NULL OR result='' THEN ? ELSE result END "
            "WHERE seq=? AND status IN ('pending','running')",
            (now_iso, _derived, seq))
        return cursor.rowcount
    _fi_json = None
    _error_code = "" if has_task_row else "NO_TASK_ROW"
    try:
        from src.domains.runtime.agents.failure_info import (
            build_failure_info, failure_info_json,
        )
        _fi = build_failure_info(
            error_type="TaskRowMissing" if not has_task_row else "TaskTimeout",
            phase="dispatch" if not has_task_row else "timeout",
            message=_txt, exit_code=1, error_code=_error_code)
        _fi_json = failure_info_json(_fi)
    except Exception as _fe:
        log.warning(f"sweeper: build failure_info failed for seq={seq}: {_fe}")
    if _fi_json is not None and _events_supports_failure_info(cursor):
        cursor.execute(
            "UPDATE events SET status='failed', exit_code=1, completed_at=?, result=?, "
            "failure_info=? WHERE seq=? AND status IN ('pending','running') "
            "AND (result IS NULL OR result='')",
            (now_iso, _txt, _fi_json, seq))
    else:
        cursor.execute(
            "UPDATE events SET status='failed', exit_code=1, completed_at=?, result=? "
            "WHERE seq=? AND status IN ('pending','running') "
            "AND (result IS NULL OR result='')",
            (now_iso, _txt, seq))
    return cursor.rowcount


def _recover_stuck_events(dead: list, terminal_by_seq: dict, now_iso: str) -> int:
    from src.domains.runtime.engine import cascade as _cascade
    from src.domains.runtime.engine.service import (
        CASCADE_SKIPPED, _cascade_event_terminal, _cascade_retry_decision,
        _cascade_retry_sleep)
    fixed = 0
    failed_seqs: list = []
    with _sweep_cursor() as _c:
        _with_task_rows = set()
        try:
            _ph = ",".join("?" * len(dead))
            _c.execute(f"SELECT DISTINCT event_seq FROM agent_tasks WHERE event_seq IN ({_ph})", dead)
            _with_task_rows = {r[0] for r in _c.fetchall()}
        except Exception as _we:
            log.warning(f"sweeper: with-task lookup failed: {_we}")
        _c2 = _second_sweep_cursor(_c)
        for s in dead:
            try:
                if s in terminal_by_seq:
                    # 任务已终态 → 级联到任务终态（探活收敛，幂等）
                    _st, _ec, _tid = terminal_by_seq[s]
                    _out = _cascade_event_terminal(
                        _c2, s, _st, exit_code=_ec, task_id=_tid,
                        triggered_by=_cascade.TRIGGER_SWEEPER)
                    if _out is CASCADE_SKIPPED:
                        # 复审 R1 / ：退避跳过或让位活跃主控 ≠ 写失败。
                        # 只打 debug 且不进 failed_seqs——否则每轮固定 warning+error 两行，
                        # 恒定失败场景净日志量反而高于修复前；也不触发同轮降级重试。
                        log.debug(f"sweeper: seq={s} cascade skipped (backoff or active "
                                  f"controller still owns convergence), retry next round")
                        continue
                    if _out:
                        fixed += 1
                        continue
                    # 级联未收敛：事件已终态则本就无需处理；仍活跃说明写路径
                    # 出了问题（级联内部异常被吞），归入降级重试，不静默。
                    if _event_active(_c2, s):
                        log.warning(
                            f"sweeper: per-seq cascade did not converge for seq={s}, "
                            f"degrading to per-seq retry")
                        failed_seqs.append(s)
                    continue
                fixed += _recover_one_stuck_event(
                    _c2, s, now_iso, has_task_row=s in _with_task_rows)
            except Exception as _se:
                log.warning(f"sweeper: per-seq recovery failed for seq={s}: {_se}")
                failed_seqs.append(s)
        _commit()
    if not failed_seqs:
        return fixed
    # ② 逐条降级：换新游标重读该 seq 的 agent_tasks 终态，能级联则级联，
    # 确实无法级联才写 _NO_TASK_TXT/_TIMEOUT_TXT。
    _bulk_seqs: list = []
    for s in failed_seqs:
        # Issue #6869：与 update_task_status / converge_event_to_task 同一口径——行锁类
        # 失败按墙钟预算同轮再试；退避在游标（及其 db_lock）关闭之后 sleep，不延长持锁。
        _attempt = 0
        _lock_deadline = 0.0
        while True:
            _attempt += 1
            # 级联结果：None = 写路径异常（已降级到 bulk），CASCADE_SKIPPED = 让位退避，
            # True/False = 级联是否收敛（布尔语义不与哨兵混用）。
            _outcome = None
            try:
                with _sweep_cursor() as _fc:
                    _fc.execute(
                        "SELECT status, exit_code, id FROM agent_tasks WHERE event_seq=? "
                        "AND status IN ('completed','failed','cancelled') "
                        "ORDER BY created_at ASC", (s,))
                    _rows = _fc.fetchall()
                    if not _rows:
                        _fc.execute("SELECT 1 FROM agent_tasks WHERE event_seq=? LIMIT 1", (s,))
                        fixed += _recover_one_stuck_event(
                            _fc, s, now_iso, has_task_row=bool(_fc.fetchone()))
                        break
                    # 任务已终态：只级联；级联再失败保留 running 下一轮重试，
                    # 绝不写兜底文案（completed/cancelled 被标 failed 即
                    # 一刀切事故的复现）。
                    # 复审 R2： 的「换新游标同轮重试」必须穿透
                    # 主路径刚才写入的退避窗口，否则同一秒内必被 ≥60s 短路，
                    # 连接/游标级瞬时故障无法同轮恢复，恢复设计实际失效。
                    _outcome = _cascade_event_terminal(
                        _fc, s, _rows[-1][0], exit_code=_rows[-1][1],
                        task_id=_rows[-1][2], ignore_backoff=True,
                        triggered_by=_cascade.TRIGGER_SWEEPER)
                if _outcome is CASCADE_SKIPPED:
                    # 退避让位：同事件仍有活跃主控，让位语义下重试无意义。
                    log.debug(f"sweeper: seq={s} cascade skipped, retry next round")
                    break
                if _outcome:
                    fixed += 1
                    break
            except Exception as _de:
                log.error(f"sweeper: degraded per-seq recovery failed for seq={s}: {_de}")
                _bulk_seqs.append(s)
                break
            _can_retry, _retry_delay, _lock_deadline = _cascade_retry_decision(
                s, _attempt, _lock_deadline, 1)
            if not _can_retry:
                # 复审 R1：impl 自身已按 reason+异常类名去重打结构化 ERROR +
                # 指标；此处每轮重复 ERROR 只会把恒定失败告警量翻倍，降 debug。
                log.debug(f"sweeper: cascade retry failed for terminal "
                          f"task of seq={s}, leave running for next round")
                break
            _cascade_retry_sleep(s, _attempt, _retry_delay, what="sweeper")
    # ③ 最后手段 bulk：降级也失败的 seq 才整批 UPDATE（占位符绑定文案，
    # 不再 f-string 直拼 `result='{...}'`——文案含 ' 即崩），并显式告警；
    # bulk 也失败则保留事件原状（下一轮巡检重试），不吞异常误标。
    if _bulk_seqs:
        _ph3 = ",".join("?" * len(_bulk_seqs))
        try:
            with _sweep_cursor() as _bc:
                _bc.execute(
                    f"UPDATE events SET status='failed', exit_code=1, completed_at=?, "
                    f"result=? WHERE seq IN ({_ph3}) AND status IN ('pending','running')",
                    (now_iso, _TIMEOUT_TXT, *_bulk_seqs))
                fixed += _bc.rowcount
                _commit()
            log.error(f"sweeper: last-resort bulk recovery hit {len(_bulk_seqs)} "
                      f"seq(s) after per-seq degradation failed (check DB health): "
                      f"{_bulk_seqs}")
        except Exception as _be:
            log.error(f"sweeper: last-resort bulk recovery failed for seq(s) "
                      f"{_bulk_seqs}: {_be}")
    return fixed


def _recover_dead_events(dead: list) -> int:
    """把已判定无在途任务的 running 事件回收为终态，返回回收行数。

    任务已终态（completed/failed/cancelled）→ 级联到该终态（Issue #587 探活收敛，
    保留业务结论语义）；无终态任务 → 按有无 agent_tasks 行区分「创建任务失败」与
    「running 超时」文案。逐条精收 + 逐条降级，末段 bulk 只兜降级也失败的 seq
    （占位符不经适配直送驱动会抛 TypeError，见 #4303/#4350）。
    """
    from datetime import datetime, timezone
    if not dead:
        return 0
    ph = ",".join("?" * len(dead))
    now_iso = datetime.now(timezone.utc).isoformat()
    _terminal_by_seq = {}
    try:
        with _sweep_cursor() as _tc:
            _tc.execute(
                f"SELECT event_seq, status, exit_code, id FROM agent_tasks "
                f"WHERE event_seq IN ({ph}) AND status IN ('completed','failed','cancelled') "
                f"ORDER BY created_at ASC", dead)
            for _s, _st, _ec, _tid in _tc.fetchall():
                _terminal_by_seq[_s] = (_st, _ec, _tid)
    except Exception as _te:
        log.warning(f"sweeper: terminal task lookup failed: {_te}")
    fixed = _recover_stuck_events(dead, _terminal_by_seq, now_iso)
    if fixed:
        log.info(f"sweeper: recovered {fixed} stuck running event(s): {dead}")
    try:
        from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
        for _seq in dead:
            cancel_direct_task(_seq)
    except Exception as e:
        log.warning(f"sweeper: cancel_direct_task failed: {e}")
    return fixed


def _converge_timeline_events(no_start_minutes: int = 10) -> int:
    from datetime import datetime, timezone
    fixed = 0
    try:
        now_local = datetime.now()
        cut = (now_local - timedelta(minutes=no_start_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        ph = ",".join("?" * len(_TIMELINE_EVENT_TYPES))
        with _sweep_cursor() as c:
            c.execute(
                "SELECT seq, event_type, payload, result FROM events "
                "WHERE status IN ('pending','running') AND event_type IN (" + ph + ") "
                "AND (started_at IS NULL OR started_at='') AND created_at < ?",
                (*_TIMELINE_EVENT_TYPES, cut))
            rows = c.fetchall()
        if not rows:
            return 0
        _terminal = ("completed", "failed", "cancelled", "timeout", "timeout_failed")
        now_iso = datetime.now(timezone.utc).isoformat()
        for seq, _etype, payload, result in rows:
            ref_task, ref_seq, st = "", 0, ""
            try:
                _p = json.loads(payload or "{}")
                if isinstance(_p, dict):
                    ref_task = str(_p.get("task_id") or "")
                    ref_seq = int(_p.get("event_seq") or 0)
            except Exception as _pe:  # noqa: BLE001 - 坏 payload 按无引用处理
                log.debug(f"sweeper: timeline payload unparsable seq={seq}: {_pe}")
            try:
                with _sweep_cursor() as c:
                    if ref_task:
                        c.execute("SELECT status FROM agent_tasks WHERE id=?", (ref_task,))
                        _r = c.fetchone()
                        st = str((_r[0] if _r else "") or "")
                    if not st and ref_seq:
                        c.execute("SELECT status FROM events WHERE seq=?", (int(ref_seq),))
                        _r = c.fetchone()
                        st = str((_r[0] if _r else "") or "")
                    if st not in _terminal:
                        continue
                    if st == "timeout_failed":
                        st = "timeout"
                    _txt = result or _TIMELINE_REF_TXT.format(tid=ref_task or f"seq={ref_seq}",
                                                              st=st)
                    c.execute(
                        "UPDATE events SET status=?, completed_at=?, result=? "
                        "WHERE seq=? AND status IN ('pending','running')",
                        (st, now_iso, _txt, seq))
                    fixed += c.rowcount if c.rowcount and c.rowcount > 0 else 0
            except Exception as e:  # noqa: BLE001 - 单条失败不影响整轮
                log.warning(f"sweeper: timeline converge failed seq={seq}: {e}")
        if fixed:
            _commit()
    except Exception as e:  # noqa: BLE001
        log.warning(f"sweeper: timeline converge scan failed: {e}")
    return fixed


def sweep_stuck_events_once(no_start_minutes: int = 10, stale_minutes: int = 30) -> int:
    from datetime import datetime, timezone, timedelta
    fixed = 0
    try:
        _grace_min = _restart_grace_minutes()
        if _grace_min > 0 and (time.time() - _PROCESS_STARTED_AT) < _grace_min * 60:
            log.info(
                f"sweeper: restart grace window active "
                f"({time.time() - _PROCESS_STARTED_AT:.0f}s since process start "
                f"< {_grace_min:.0f}min) — skip stuck-event recovery this round")
            return 0
        now_local = datetime.now()
        no_start_cut = (now_local - timedelta(minutes=no_start_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        now_utc = datetime.now(timezone.utc)
        stale_cut = (now_utc - timedelta(minutes=stale_minutes)).isoformat()
        # 系统时间线留痕事件（重派/停摆/阻塞）先按被引用任务的终态收敛，
        # 且不进入下面的「无活跃任务 ⇒ 判死」查询（见 _TIMELINE_EVENT_TYPES）。
        fixed += _converge_timeline_events(no_start_minutes)
        _tl = _TIMELINE_EVENT_TYPES
        _tl_ph = ",".join("?" * len(_tl))
        with _sweep_cursor() as c:
            # 方案 E：入队为 pending，功能上等同旧的"未开始 running"——超时无活跃任务同样回收
            c.execute(
                "SELECT seq FROM events WHERE status IN ('pending','running') AND "
                "(started_at IS NULL OR started_at='') AND created_at < ? "
                "AND event_type NOT IN (" + _tl_ph + ")",
                (no_start_cut, *_tl))
            seqs = [r[0] for r in c.fetchall()]
            c.execute(
                "SELECT seq FROM events WHERE status IN ('pending','running') AND started_at != '' "
                "AND started_at IS NOT NULL AND started_at < ? "
                "AND event_type NOT IN (" + _tl_ph + ")",
                (stale_cut, *_tl))
            seqs += [r[0] for r in c.fetchall()]
        seqs = list(dict.fromkeys(seqs))
        if not seqs:
            # 本轮没有别的待回收事件：已收敛的留痕事件数不能丢（只影响 cleaned 计数/日志）
            return fixed
        with _sweep_cursor() as c:
            live = event_seqs_with_active_tasks(c, seqs)
        dead = [s for s in seqs if s not in live]
        if dead:
            ph2 = ",".join("?" * len(dead))
            now_iso = now_utc.isoformat()
            # 文案区分「创建任务失败」（_NO_TASK_TXT）与「running 超时」（_TIMEOUT_TXT）
            # 见模块常量注释 / agent-tasks-direct-create-binding-fix-design.md §5.4。
            # 超时探活收敛——最近任务已终态时按任务终态映射收敛
            # （cancelled 任务 → 事件 cancelled，不再是 failed；保留业务结论语义），
            # 而非一律标 failed。
            _terminal_by_seq = {}
            try:
                with _sweep_cursor() as _tc:
                    _tc.execute(
                        f"SELECT event_seq, status, exit_code, id FROM agent_tasks "
                        f"WHERE event_seq IN ({ph2}) AND status IN ('completed','failed','cancelled') "
                        f"ORDER BY created_at ASC", dead)
                    for _s, _st, _ec, _tid in _tc.fetchall():
                        # 同一 event_seq 多条重试任务时以最新任务为准（结论回填须限定任务 id）
                        _terminal_by_seq[_s] = (_st, _ec, _tid)
            except Exception as _te:
                log.warning(f"sweeper: terminal task lookup failed: {_te}")
            # 按 seq 逐条精收 + 逐条降级，失败不再整段回落 bulk。
            # 合并 arch-weekly-11-ljt 时保留本实现：基线侧的批量移植把此处换回了
            # 裸游标 + _recover_orphan_event_terminal 的旧路径（? 直送驱动必抛
            # TypeError，正是 / 修掉的缺陷），本 PR 语义以逐条精收为准。
            fixed += _recover_stuck_events(dead, _terminal_by_seq, now_iso)
            if fixed:
                log.info(f"sweeper: recovered {fixed} stuck running event(s): {dead}")
            try:
                from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task
                for _seq in dead:
                    cancel_direct_task(_seq)
            except Exception as e:
                log.warning(f"sweeper: cancel_direct_task failed: {e}")
    except Exception as e:
        log.warning(f"sweeper event recovery failed: {e}")
    return fixed


def recover_stale_running_events(seqs) -> int:
    """把指定 running 事件按既有清扫器路径回收为终态（Issue #7435）。

    调用方（``event_store.detect_stale_running_events``）已完成「无在途任务」判定，
    这里不再重复探测，回收一律走 ``_recover_dead_events``——与
    ``sweep_stuck_events_once`` 同一份实现，``failure_info``/结果文案/条件 UPDATE
    幂等口径不出现第二套。返回实际回收行数。
    """
    return _recover_dead_events(list(dict.fromkeys(seqs)))
# _dt_age_minutes 统一定义在 delivery_verify.py（CS1-14 去重），本模块导入复用。
from src.domains.runtime.engine.delivery_verify import _dt_age_minutes

def _task_idle_minutes(c, task_id, now: float) -> float | None:
    try:
        row = c.execute("SELECT MAX(created_at) FROM task_messages WHERE task_id=?",
                        (task_id,)).fetchone()
    except Exception as _e:  # noqa: BLE001
        log.debug(f"sweeper: task {task_id} message idle probe failed: {_e}")
        return None
    ts = row[0] if row else None
    return _dt_age_minutes(ts, now) if ts else None


def sweep_stuck_agent_tasks_once(queued_stale_minutes: int | None = None,
                                 dead_runtime_minutes: int | None = None,
                                 long_running_minutes: int | None = None,
                                 idle_running_minutes: int | None = None) -> int:
    from datetime import datetime, timezone, timedelta
    now = time.time()
    q_stale = _QUEUED_STALE_MINUTES if queued_stale_minutes is None else int(queued_stale_minutes)
    d_stale = _DEAD_RUNTIME_MINUTES if dead_runtime_minutes is None else int(dead_runtime_minutes)
    l_stale = _long_running_minutes() if long_running_minutes is None else int(long_running_minutes)
    i_stale = _RUNNING_IDLE_MINUTES if idle_running_minutes is None else int(idle_running_minutes)
    if l_stale <= d_stale:
        l_stale = d_stale

    _grace_min = _restart_grace_minutes()
    _grace_active = (_grace_min > 0
                     and (time.time() - _PROCESS_STARTED_AT) < _grace_min * 60)
    if _grace_active:
        log.info(f"sweeper: restart grace window active "
                 f"({time.time() - _PROCESS_STARTED_AT:.0f}s since process start "
                 f"< {_grace_min:.0f}min) — skip dead-runtime task judgement this round")

    online: set = set()
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT id FROM agent_runtimes WHERE status='online'")
            online = {r[0] for r in c.fetchall()}
    except Exception as e:
        log.warning(f"sweeper agent_tasks runtime scan failed: {e}")
        return 0

    dead: list = []
    dead_runtime_candidates: list = []
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT id, event_seq, runtime_id, created_at, started_at, status, "
                      "stream_ended, self_reported, exit_code, runtime_session_id "
                      "FROM agent_tasks WHERE status IN ('queued','dispatched','running')")
            for tid, event_seq, rid, created_at, started_at, status, stream_ended, self_reported, exit_code, rt_session in c.fetchall():
                if stream_ended == 1 and self_reported == 1:
                    # 双信号齐 ≠ 失败：agent 已经跑完并自报终态，sweeper 只是补写主控漏掉的那一次
                    # 收敛。按它自报的 exit_code 决定方向，否则「跑完且成功」会被打成失败
                    # （2026-11-15 seq=9762：qa 任务 742 条消息、结论齐全，仍被判中断）。
                    if int(exit_code or 0) == 0:
                        dead.append((tid, event_seq, _DUAL_SIGNAL_OK_TXT, rid, True))
                    else:
                        dead.append((tid, event_seq, _DUAL_SIGNAL_TXT, rid, False))
                elif status == "queued":
                    age = _dt_age_minutes(created_at, now)
                    if age is not None and age >= q_stale:
                        dead.append((tid, event_seq, _QUEUED_STALE_TXT, rid, False))
                elif status in ("dispatched", "running"):
                    # started_at=null 且**无会话**的 general 任务仍保守跳过
                    # （不误杀本机 direct 自执行）；云沙箱「started_at=null + 沙箱陈旧」的
                    # 卡死另由 sandbox_orphan_sweep 的沙箱侧双条件对账兜底。有会话的任务
                    # 在下方 idle 分支回退 created_at 计龄（见 修复）。
                    age = _dt_age_minutes(started_at, now)
                    if age is not None and age >= l_stale:
                        dead.append((tid, event_seq, _LONG_RUNNING_TXT, rid, False))
                    elif (rid and rid != 0 and rid not in online
                          and age is not None and age >= d_stale):
                        if not _grace_active:
                            dead_runtime_candidates.append((tid, event_seq, rid, age))
                        # 命中 dead-runtime 候选即保留原优先级：护栏窗口/待复查期间不再走
                        # idle 分支，避免同一任务被另一条判据在本轮直接置终态。
                    elif str(rt_session or "").strip():
                        # 有会话但长时间没有执行消息 —— 引擎在跑却不再产出，
                        # 典型是 complete/fail 回报丢了（网关 504/断网），必须回收槽位。
                        # started_at=null（建箱后未回填）时回退 created_at 计龄，
                        # 否则 age=None 恒跳过 → 任务卡 running 超 1h（silent timeout 现场）。
                        _age = age if age is not None else _dt_age_minutes(created_at, now)
                        if _age is not None:
                            _idle = _task_idle_minutes(c, tid, now)
                            if _idle is None:
                                _idle = _age   # 建会话后一条消息都没有 → 用任务年龄保守兜底
                            if _idle >= i_stale:
                                dead.append((tid, event_seq, _IDLE_RUNNING_TXT, rid, False))
    except Exception as e:
        log.warning(f"sweeper agent_tasks scan failed: {e}")
        return 0

    if dead_runtime_candidates:
        _runtime_ids = sorted({int(_rid) for _, _, _rid, _ in dead_runtime_candidates})
        _evidence: dict = {}
        try:
            with _sweep_cursor() as c:
                for _i in range(0, len(_runtime_ids), _PROBE_BATCH):
                    _batch = _runtime_ids[_i:_i + _PROBE_BATCH]
                    _ph = ",".join("?" * len(_batch))
                    c.execute(f"SELECT id, status, last_seen_at FROM agent_runtimes "
                              f"WHERE id IN ({_ph})", _batch)
                    for _rid, _status, _last_seen in c.fetchall():
                        _evidence[_rid] = (_status or "", _last_seen)
        except Exception as e:  # noqa: BLE001 - 二次复核失败按证据不足处理
            log.warning(f"sweeper dead-runtime second-pass probe failed: {e}")

        # 二次复核：只有「二次查询仍 offline + last_seen_at 也超阈值」才算确认死亡。
        # 任一证据不足（记录缺失 / 状态非 offline / last_seen 缺失 / 最近有心跳）一律
        # 说明：agent_tasks 的 claim 只消费 status='queued'（见 claim FIFO 候选查询），
        # 直接置 pending 会永不被认领而悬空，故本仓以「保持 running/dispatched 非终态 +
        _confirmed: list = []
        _confirmed_runtime_ids: set = set()
        for tid, event_seq, rid, _age in dead_runtime_candidates:
            _ev = _evidence.get(int(rid))
            if not _ev:
                log.info(f"sweeper: defer task {tid} (runtime #{rid} record missing on "
                         f"second check, evidence insufficient)")
                continue
            _rt_status, _last_seen = _ev
            if str(_rt_status).strip().lower() != "offline":
                log.info(f"sweeper: defer task {tid} (runtime #{rid} second check status="
                         f"{_rt_status!r}, not confirmed offline)")
                continue
            _ls_age = _dt_age_minutes(_last_seen, now)
            if _ls_age is None:
                log.info(f"sweeper: defer task {tid} (runtime #{rid} last_seen_at missing, "
                         f"evidence insufficient)")
                continue
            if _ls_age < d_stale:
                log.info(f"sweeper: defer task {tid} (runtime #{rid} last heartbeat "
                         f"{_ls_age:.0f}min ago < {d_stale}min, recent activity)")
                continue
            _confirmed.append((tid, event_seq, rid, _last_seen, _ls_age))
            _confirmed_runtime_ids.add(int(rid))

        # 批量告警以「二次复核确认离线」的 runtime 数计数（而非首轮候选数），日志口径
        # 如实标注 confirmed offline。真实离线任务仍按确认结果回收（否则只能等 6h
        # 长超时兜底，违背「真实离线超阈值 → failed 且原因明确」）；未确认的候选保持
        # 非终态转下轮，控制面抖动不再批量误杀（期望改动 3）。
        _batch_threshold = _sweeper_env_int("SWEEPER_DEAD_RUNTIME_BATCH_THRESHOLD", 3, minimum=0)
        if _batch_threshold > 0 and len(_confirmed_runtime_ids) >= _batch_threshold:
            _summary = ", ".join(
                f"#{_rid}:{(_evidence.get(_rid) or ('?', '?'))[1] or 'never'}"
                for _rid in sorted(_confirmed_runtime_ids))
            log.error(
                f"sweeper: dead-runtime batch alert — {len(_confirmed_runtime_ids)} runtime(s) "
                f"confirmed offline in one round (>= {_batch_threshold}); recycling "
                f"{len(_confirmed)} confirmed dead task(s), deferring "
                f"{len(dead_runtime_candidates) - len(_confirmed)} unconfirmed candidate(s); "
                f"runtimes={_summary}")
        for tid, event_seq, rid, _last_seen, _ls_age in _confirmed:
            dead.append((tid, event_seq,
                         _dead_runtime_reason(rid, _last_seen, _ls_age, d_stale),
                         rid, False))

    if not dead:
        return 0
    fixed = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with _sweep_cursor() as c:
            for tid, event_seq, txt, rid, _ok in dead:
                try:
                    _final = "completed" if _ok else "failed"
                    _code = 0 if _ok else 1
                    if event_seq:
                        c.execute("UPDATE events SET status=?, exit_code=?, completed_at=?, result=? "
                                  "WHERE seq=? AND status IN ('pending','running')",
                                  (_final, _code, now_iso, txt, event_seq))
                    c.execute("UPDATE agent_tasks SET status=?, exit_code=?, completed_at=?, "
                              "errors=?, result_text=? WHERE id=? "
                              "AND status IN ('queued','dispatched','running')",
                              (_final, _code, now_iso, txt, txt, tid))
                    # L2（2026-10-17）：回收时若任务原占用引擎槽（running/dispatched 且有 runtime_id），
                    # 同步释放 busy_slots，防僵尸计数（local-engine-busy-slots-zombie-fix-design.md §九）。
                    # queued（runtime_id=0）任务未占槽，不释放。
                    if c.rowcount > 0 and rid and rid != 0:
                        try:
                            from src.domains.runtime.engine.service import release_busy_slot
                            release_busy_slot(rid, cursor=c)
                        except Exception as _le:
                            log.warning(f"sweeper agent_tasks release busy slot {tid} failed: {_le}")
                    fixed += c.rowcount
                except Exception as e:
                    log.warning(f"sweeper agent_tasks recycle {tid} failed: {e}")
            _commit()
    except Exception as e:
        log.warning(f"sweeper agent_tasks recycle commit failed: {e}")
    if fixed:
        log.info(f"sweeper: recycled {fixed} stuck agent_task(s): "
                 f"{[(t, 'completed' if ok else 'failed') for t, _, _, _, ok in dead]}")
    return fixed

# ===== bundle / 构建缓存保留上限与清理失败摘流 =====
# 只回收「归档副本 / 可重建缓存」，绝不触碰未推送 worktree（worktree 清理仍走
# worktree_guard 保全闸）。任一轮清理失败 → 本节点凭据置 disk_pressure_state=
# cleanup_failed，claim 守卫据此摘流；恢复由下一次成功清理或运维手动清除。

_DEFAULT_BUNDLE_MAX_BYTES = 2 * 1024 ** 3
_DEFAULT_BUILD_CACHE_MAX_BYTES = 2 * 1024 ** 3


def _sweeper_env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(float(raw)))
    except (TypeError, ValueError):
        return default


def _path_size_bytes(path: str) -> int:
    """目录/文件体积（canonical 实现在 ``worktree_guard.path_size_bytes``）。

    Issue #5263 QA Dedupe：与归档回收侧共用同一实现，不再各写一份。
    """
    from src.domains.runtime.engine import worktree_guard
    return worktree_guard.path_size_bytes(path)


def _iter_reset_archives(workspace: str | None = None):
    root = workspace or config.WORKSPACE_DIR
    if not os.path.isdir(root):
        return

    def _subdirs(path: str) -> list:
        try:
            return sorted(n for n in os.listdir(path)
                          if os.path.isdir(os.path.join(path, n)))
        except OSError:
            return []

    def _has_grape(path: str) -> bool:
        return os.path.isdir(os.path.join(path, ".grape"))

    repo_dirs: list = []
    for l1 in _subdirs(root):
        p1 = os.path.join(root, l1)
        if _has_grape(p1):
            repo_dirs.append(p1)
            continue
        for l2 in _subdirs(p1):
            p2 = os.path.join(p1, l2)
            if _has_grape(p2):
                repo_dirs.append(p2)
                continue
            for l3 in _subdirs(p2):
                p3 = os.path.join(p2, l3)
                if _has_grape(p3):
                    repo_dirs.append(p3)
    for repo_dir in repo_dirs:
        archive_root = os.path.join(repo_dir, ".grape", "archive")
        for issue_name in _subdirs(archive_root):
            issue_dir = os.path.join(archive_root, issue_name)
            yield issue_dir, [os.path.join(issue_dir, d) for d in _subdirs(issue_dir)]


def _prune_bundle_retention(workspace: str | None = None) -> tuple[int, int]:
    max_bytes = _sweeper_env_int("SWEEPER_BUNDLE_MAX_BYTES",
                                 _DEFAULT_BUNDLE_MAX_BYTES)
    cleaned = 0
    failed = 0
    from src.domains.runtime.engine import worktree_guard
    entries: list[tuple[float, str, bool]] = []
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        try:
            cleaned += worktree_guard._prune_archive_snapshots(issue_dir)
            cleaned += worktree_guard.prune_wip_snapshots(issue_dir)
        except Exception as e:  # noqa: BLE001 - canonical 侧异常不阻断字节回收
            failed += 1
            log.warning(f"sweeper bundle keep prune failed {issue_dir}: {e}")
        snapshots = worktree_guard.archive_snapshot_dirs(issue_dir)
        if not snapshots:
            continue
        try:
            newest = max(snapshots, key=os.path.getmtime)
        except OSError:
            newest = snapshots[-1]
        for path in snapshots:
            try:
                ts = os.path.getmtime(path)
            except OSError:
                ts = 0.0
            entries.append((ts, path, path == newest))
    if max_bytes > 0 and entries:
        total = sum(_path_size_bytes(p) for _ts, p, _keep in entries)
        for _ts, path, protected in sorted(entries, key=lambda t: t[0]):
            if total <= max_bytes:
                break
            if protected:
                continue
            size = _path_size_bytes(path)
            try:
                shutil.rmtree(path, ignore_errors=False)
                total -= size
                cleaned += 1
            except Exception as e:  # noqa: BLE001
                failed += 1
                log.warning(f"sweeper bundle max-bytes prune failed {path}: {e}")
        if total > max_bytes:
            log.info(f"sweeper bundle retention stops at per-issue floor: "
                     f"{total}B > max {max_bytes}B (newest bundle per issue is kept)")
    if cleaned:
        log.info(f"sweeper bundle retention cleaned {cleaned} archive snapshot(s) "
                 f"(max={max_bytes}B)")
    return cleaned, failed


def _prune_issue_archive_retention(workspace: str | None = None,
                                   now: float | None = None) -> dict:
    """worktree 归档跨 issue 回收（Issue #5263）：per-issue 段 + 整目录段两段统计。

    复用 canonical 实现（``worktree_guard``），sweeper 不另立口径：

    - **per-issue 段**：``_prune_archive_snapshots``（每 issue 保留最新 N 份，
      ``GRAPE_WORKTREE_ARCHIVE_KEEP``，语义不变）；
    - **整目录段**：``archive_recycle_once``（超 TTL 整目录删除 +
      ``shutil.disk_usage`` 比例容量兜底，删除前三重活性校验——无活跃任务 /
      未被 /proc/*/cwd 引用 / mtime 未回写）。

    返回 ``{"per_issue_dirs", "per_issue_bytes", "issue_dirs", "issue_bytes",
    "ttl_dirs", "ttl_bytes", "cap_dirs", "cap_bytes", "skipped_active",
    "skipped_in_use", "skipped_touched", "failed", "active_probe_ok"}``：两段字节数
    真实回传（不再手算/漏赋），跳过/失败计数与活跃探测结果同样回传，调用方按两段
    打印回收量（不再恒输出 0MB）。
    """
    res = {"per_issue_dirs": 0, "per_issue_bytes": 0, "issue_dirs": 0,
           "issue_bytes": 0, "ttl_dirs": 0, "ttl_bytes": 0, "cap_dirs": 0,
           "cap_bytes": 0, "skipped_active": 0, "skipped_in_use": 0,
           "skipped_touched": 0, "failed": 0, "active_probe_ok": True}
    from src.domains.runtime.engine import worktree_guard
    roots: set = set()
    for issue_dir, _dirs in _iter_reset_archives(workspace):
        roots.add(os.path.dirname(issue_dir))   # archive root（多 issue 去重）
        try:
            snap = worktree_guard._prune_archive_snapshots_stats(issue_dir)
        except Exception as e:  # noqa: BLE001 - 单目录失败不阻断其余回收
            res["failed"] += 1
            log.warning(f"sweeper archive keep prune failed {issue_dir}: {e}")
            continue
        res["per_issue_dirs"] += snap.get("dirs", 0)
        res["per_issue_bytes"] += snap.get("bytes", 0)
        res["failed"] += snap.get("failed", 0)
    if roots:
        # 整目录段一次传入全部 root：容量兜底按文件系统汇总（多仓共享盘合计口径）
        try:
            stats = worktree_guard.archive_recycle_roots(sorted(roots), now=now)
        except Exception as e:  # noqa: BLE001 - 失败不阻断其余回收
            res["failed"] += 1
            res["active_probe_ok"] = False
            log.warning(f"sweeper archive recycle failed "
                        f"roots={len(roots)}: {e}")
        else:
            res["ttl_dirs"] += stats.get("ttl_dirs", 0)
            res["ttl_bytes"] += stats.get("ttl_bytes", 0)
            res["cap_dirs"] += stats.get("cap_dirs", 0)
            res["cap_bytes"] += stats.get("cap_bytes", 0)
            for key in ("skipped_active", "skipped_in_use", "skipped_touched",
                        "failed"):
                res[key] += stats.get(key, 0)
            res["active_probe_ok"] = bool(
                res["active_probe_ok"] and stats.get("active_probe_ok", True))
    res["issue_dirs"] = res["ttl_dirs"] + res["cap_dirs"]
    res["issue_bytes"] = res["ttl_bytes"] + res["cap_bytes"]
    if res["per_issue_dirs"] or res["per_issue_bytes"]:
        log.info(f"sweeper archive per-issue snapshots pruned "
                 f"{res['per_issue_dirs']} snapshot(s) "
                 f"{res['per_issue_bytes']}B")
    if res["issue_dirs"] or not res["active_probe_ok"] or res["failed"]:
        log.info(f"sweeper archive issue dirs pruned {res['issue_dirs']} "
                 f"dir(s) {res['issue_bytes']}B "
                 f"(ttl={res['ttl_dirs']} capacity={res['cap_dirs']}) "
                 f"skipped_active={res['skipped_active']} "
                 f"skipped_in_use={res['skipped_in_use']} "
                 f"skipped_touched={res['skipped_touched']} "
                 f"failed={res['failed']} "
                 f"active_probe_ok={res['active_probe_ok']}")
    return res


def _build_cache_root() -> str:
    env = (os.environ.get("SWEEPER_BUILD_CACHE_ROOT") or "").strip()
    if env:
        return env
    try:
        from src.domains.runtime.engine.os_adapter import bun_cache_dir
        return bun_cache_dir()
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".cache", "grape", "bun-compile")


def _prune_build_cache_retention(root: str | None = None) -> tuple[int, int]:
    max_bytes = _sweeper_env_int("SWEEPER_BUILD_CACHE_MAX_BYTES",
                                 _DEFAULT_BUILD_CACHE_MAX_BYTES)
    root = root or _build_cache_root()
    if max_bytes <= 0 or not os.path.isdir(root):
        return 0, 0
    entries: list[tuple[float, str, int]] = []
    try:
        names = os.listdir(root)
    except OSError as e:
        log.warning(f"sweeper build cache scan failed {root}: {e}")
        return 0, 1
    for name in names:
        path = os.path.join(root, name)
        try:
            entries.append((os.path.getmtime(path), path, _path_size_bytes(path)))
        except OSError:
            continue
    entries.sort(key=lambda t: t[0])
    total = sum(e[2] for e in entries)
    cleaned = failed = 0
    for _ts, path, size in entries:
        if total <= max_bytes:
            break
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=False)
            else:
                os.remove(path)
            total -= size
            cleaned += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            log.warning(f"sweeper build cache prune failed {path}: {e}")
    if cleaned:
        log.info(f"sweeper build cache retention cleaned {cleaned} entrie(s) "
                 f"under {root} (max={max_bytes}B)")
    return cleaned, failed


def _local_device_name() -> str:
    name = (os.environ.get("RUNTIME_DEVICE_NAME") or "").strip()
    if name:
        return name
    try:
        from src.domains.runtime.engine.os_adapter import hostname
        return (hostname() or "").strip()
    except Exception:
        return ""


def _mark_local_disk_pressure(state: str) -> int:
    device = _local_device_name()
    if not device:
        return 0
    try:
        with _sweep_cursor() as c:
            c.execute("UPDATE runtime_credentials SET disk_pressure_state=? "
                      "WHERE device_name=? AND status != 'revoked'",
                      (state, device))
            return c.rowcount or 0
    except Exception as e:  # noqa: BLE001 - 非 worker 库/缺列时静默降级
        log.debug(f"sweeper disk pressure state update skipped: {e}")
        return 0


# ===== codearts per-task 数据目录残留回收 =====
# per-task 目录（/var/cache/codearts-tasks/<task>/cli-data）正常由任务 dispose 删除，
# kill/重启/超时路径不触发 → 存量已出现残留；per-task 目录真正生效后会开始产生
# opencode.db/日志/checkpoint，不清理会持续累积。这里按 mtime TTL（默认 3 天）兜底回收。
#
# 残留指标通路（第 4 轮复审 F1 整改）：worker 最小依赖不含 prometheus_client
# （）、agent 进程无 /metrics 端点——进程内 Gauge 在真实拓扑永不暴露。

# 现改为 （tmp janitor）同型：最近一轮扫描值存进程内快照，经
# state_db_maintenance 心跳指标快照随 /api/runtime/heartbeat 上报，控制面落
# runtime_credentials.codearts_tasks_residual_*（迁移 202612030001），
# insight 按 host 采样转 grape_node_codearts_tasks_residual_*{host} 序列
# （告警 GrapeCodeartsTasksResidualHigh 用该序列）。
#
# 最近一轮扫描结果（worker 端唯一真源；单测/巡检可直接读）
_codearts_residual_snapshot = {"codearts_tasks_residual_dirs": 0,
                               "codearts_tasks_residual_bytes": 0}


def codearts_tasks_metrics_snapshot() -> dict:
    return dict(_codearts_residual_snapshot)


def _codearts_tasks_base() -> str:
    return (os.environ.get("CODEARTS_TASKS_DIR") or "").strip() or "/var/cache/codearts-tasks"


def _codearts_dir_size(path: str) -> int:
    try:
        return int(_tmp_janitor_size(path))
    except Exception:  # noqa: BLE001 - 体积统计失败不影响回收
        return 0


def _reclaim_codearts_dir(path: str, ttl: float, now: float) -> bool:
    import shutil as _shutil
    try:
        if now - os.path.getmtime(path) < ttl:
            return False
        _shutil.rmtree(path, ignore_errors=True)
        if os.path.exists(path):
            log.warning(f"sweeper codearts task dir not fully removed: {path}")
            return False
    except Exception as e:  # noqa: BLE001 - 单目录失败不影响其它目录
        log.warning(f"sweeper codearts task dir cleanup failed {path}: {e}")
        return False
    return True


def _sweep_codearts_task_dirs(now: float | None = None, roots=None, probe=None) -> int:
    ttl_days = _sweeper_env_int("SWEEPER_CODEARTS_TASKS_TTL_DAYS", 3, minimum=1)
    ttl = ttl_days * 86400
    _now = time.time() if now is None else float(now)
    bases = list(roots) if roots is not None else [_codearts_tasks_base()]
    _lookup_ok, active = probe if probe is not None else _query_active_task_ids()
    cleaned = 0
    residual_dirs = 0
    residual_bytes = 0
    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError as e:
            log.warning(f"sweeper codearts tasks scan failed {base}: {e}")
            continue
        for name in names:
            path = os.path.join(base, name)
            try:
                if os.path.islink(path) or not os.path.isdir(path):
                    continue
            except OSError:
                continue
            size = _codearts_dir_size(path)
            # QA Optional：活跃任务目录不计入 residual 残留指标——
            # 告警语义是「残留」（应被回收的堆积），活跃目录属正常在场，计入会让
            # 忙节点提前触达 >50 目录 / >20GiB 阈值。探测故障（_lookup_ok=False）
            # 无法区分活跃与否，保持计入（fail-closed：查不到 ≠ 没有活跃任务）。
            if _lookup_ok and name in active:
                continue
            residual_dirs += 1
            residual_bytes += size
            if not _lookup_ok:
                continue
            if _reclaim_codearts_dir(path, ttl, _now):
                cleaned += 1
                residual_dirs -= 1
                residual_bytes -= size
    _codearts_residual_snapshot["codearts_tasks_residual_dirs"] = residual_dirs
    _codearts_residual_snapshot["codearts_tasks_residual_bytes"] = residual_bytes
    if cleaned or residual_dirs:
        log.info(f"sweeper: codearts task dirs reclaimed={cleaned} "
                 f"residual={residual_dirs} bytes={residual_bytes} ttl={ttl_days}d")
    return cleaned


def _sweep_opencode_state_db() -> dict:
    """Issue #6708：opencode 共享状态库保留/回收（失败显式上报、不摘流）。"""
    from src.domains.runtime.engine import opencode_state_maintenance as _oc
    result = _oc.check_state_db_size()
    cleaned = 1 if result.result == "ok" and result.freed_bytes > 0 else 0
    return {"cleaned": cleaned, "result": result.result, "reason": result.reason,
            "freed_bytes": result.freed_bytes}


def _archive_retention_counts() -> tuple:
    """``_prune_issue_archive_retention`` 的 dict 结果折算成 (cleaned, failed)。"""
    res = _prune_issue_archive_retention()
    cleaned = int(res.get("per_issue_dirs", 0)) + int(res.get("issue_dirs", 0))
    return cleaned, int(res.get("failed", 0))

def _worker_log_files() -> list[str]:
    """待 copytruncate 的重定向日志（无进程内 handler 持有）。

    两类重定向目标：安装脚本写入的 ``<repo>/data/worker.log`` 与 nohup 托管写入的
    ``~/grape-logs/*.log``。``LOG_DIR`` 内的文件由进程内 handler 持有滚动（滚动
    offset 在进程手里），copytruncate 会与 handler 冲突 → 一律排除。
    """
    files: list[str] = [os.path.join(os.path.dirname(config.LOG_DIR), "worker.log")]
    gl = os.path.expanduser("~/grape-logs")
    try:
        if os.path.isdir(gl):
            files.extend(os.path.join(gl, n) for n in os.listdir(gl) if n.endswith(".log"))
    except OSError:
        pass
    seen = set()
    out = []
    for f in files:
        key = os.path.abspath(f)
        if key in seen:
            continue
        seen.add(key)
        if os.path.dirname(os.path.abspath(f)) == os.path.abspath(config.LOG_DIR):
            continue
        out.append(f)
    return out


def _sweep_worker_logs() -> None:
    """Issue #6708：重定向写入的 worker 日志按 maxBytes/backupCount copytruncate 轮转。"""
    from src.kernel.worker_log_rotation import rotate_copytruncate
    for path in _worker_log_files():
        if rotate_copytruncate(path):
            log.info(f"sweeper rotated oversized worker log: {path}")


def sweep_disk_retention_once() -> dict:
    cleaned = failed = 0
    for name, fn in (("bundle", _prune_bundle_retention),
                     ("build_cache", _prune_build_cache_retention),
                     ("issue_archive", _archive_retention_counts)):
        try:
            _c, _f = fn()
            cleaned += _c
            failed += _f
        except Exception as e:  # noqa: BLE001 - 单类失败不影响另一类，但要摘流
            failed += 1
            log.warning(f"sweeper {name} retention failed: {e}")
    # codearts per-task 目录 TTL 回收（本节点每轮照跑）。失败只告警，
    # 计入 cleaned，不计入 failed——第三方目录清理失败不得把节点摘流（cleanup_failed）。
    try:
        cleaned += _sweep_codearts_task_dirs()
    except Exception as e:  # noqa: BLE001
        log.warning(f"sweeper codearts tasks sweep failed: {e}")
    try:
        _oc = _sweep_opencode_state_db()
        cleaned += int(_oc.get("cleaned") or 0)
    except Exception as e:
        log.warning(f"sweeper opencode state.db retention failed: {e}")
    _sweep_worker_logs()
    state = "cleanup_failed" if failed else ""
    try:
        _mark_local_disk_pressure(state)
    except Exception as e:  # noqa: BLE001
        log.warning(f"sweeper disk pressure mark failed: {e}")
    if failed:
        log.error(f"sweeper disk retention failed ({failed} item(s)) -> node "
                  f"marked cleanup_failed, claim guard will skip dispatch")
    return {"cleaned": cleaned, "failed": failed, "state": state}


def _sweep_local_disk_once() -> dict:
    try:
        return sweep_disk_retention_once()
    except Exception as e:  # noqa: BLE001 - 本机回收失败不得打断 sweeper 循环
        log.warning(f"sweeper local disk retention skipped: {e}")
        return {"cleaned": 0, "failed": 0, "state": ""}


def _flush_deferred_terminal_writes_once() -> dict:
    """Replay terminal writes deferred while the DB was write-locked (Issue #6784).

    执行器进程退出后无法再用内存重试恢复终态，补写记录落在库文件旁由 sweeper
    在锁释放后幂等重放；锁仍存在则保留到下一轮。
    """
    try:
        from src.domains.runtime.engine.service import flush_deferred_terminal_writes
        stats = flush_deferred_terminal_writes()
    except Exception as e:
        log.warning(f"sweeper terminal-writeback flush failed: {e}")
        return {}
    if stats.get("replayed") or stats.get("blocked"):
        log.info(f"sweeper terminal-writeback: replayed={stats.get('replayed', 0)} "
                 f"blocked={stats.get('blocked', 0)} failed={stats.get('failed', 0)}")
    return stats


# 交付核实超时只把任务降级为「待复核」，PR 可见性恢复后必须有人重跑
# 查询，否则待复核记录永久停在 agent_tasks.errors。单轮限量是为了把上游查询的墙钟
# 开销钉在清扫预算内；窗口外的记录保留为历史（任务的 PR 可见性仍可在详情里查）。
# 五源：① 代码默认 ② 环境变量 ③ 配置文件（未接入）④ CLI flag（未接入）⑤ 运行时覆盖（未接入）
# <undecided: 需要 单次反查耗时 P95 + 清扫轮预算 + 待复核结案时延分布（PR 可见性恢复滞后 P50/P95）>
_PENDING_RECHECK_SWEEP_LIMIT = _env_int("GRAPE_PENDING_RECHECK_SWEEP_LIMIT", 5)
_PENDING_RECHECK_WINDOW_HOURS = _env_int("GRAPE_PENDING_RECHECK_WINDOW_HOURS", 72)
_PENDING_RECHECK_SCAN_LIMIT = _env_int("GRAPE_PENDING_RECHECK_SCAN_LIMIT", 200)


def sweep_once() -> int:
    cleaned = 0
    try:
        _has_db_tables = True
        try:
            with _sweep_cursor() as c:
                # 不能用 sqlite_master：MySQL 后端下它必然抛异常，于是 _has_db_tables
                # 被判 False，**下面所有事件/任务回收整段被跳过**，卡在 running 的事件
                # 和 failed 的任务再没人收敛（2026-11-15 实测：5 个 issue 永久「处理中」，
                # 其中 3 个的 agent_tasks 早已 failed）。改成后端无关的存在性探测。
                c.execute("SELECT 1 FROM issue_state LIMIT 1")
                c.fetchall()
                _has_db_tables = True
        except Exception:
            _has_db_tables = False

        # 兜底回收卡 running 僵尸事件（入队/执行失败未更新终态的历史遗留）
        if _has_db_tables:
            try:
                _rev = _reconverge_terminal_gaps_once()
                cleaned += int((_rev or {}).get("converged") or 0)
            except Exception as e:
                log.warning(f"sweeper terminal-gap reconverge skipped: {e}")
            try:
                cleaned += sweep_stuck_events_once()
            except Exception as e:
                log.warning(f"sweeper stuck-event sweep failed: {e}")
            # 兜底回收悬空 agent_tasks（queued 无 worker 认领 / runtime 已死的 running·dispatched），
            # 否则需求中心 is_running=true 雷达动画永久亮（sweep_stuck_agent_tasks_once 见 佐证）
            # 「认领了但引擎会话从未建立」的任务：原先只由 agent 主动调 recover-orphans 处理，
            # agent 一旦卡住任务就永远 running（/ 永久「处理中」的直接原因）。
            try:
                from src.domains.runtime.engine.sweep_no_session import sweep_claim_without_session_once
                cleaned += sweep_claim_without_session_once()
            except Exception as e:
                log.warning(f"sweeper claim-without-session sweep failed: {e}")
            # 先补写被写锁挡下的终态，再判断僵死任务——避免把已 exit=0
            # 只是没写回的任务误判为 failed（进而在别处被重派）。
            _flush_deferred_terminal_writes_once()
            try:
                cleaned += sweep_stuck_agent_tasks_once()
            except Exception as e:
                log.warning(f"sweeper stuck-task sweep failed: {e}")
            # 待复核的交付核实记录在此调度重跑，命中关联 PR 即结案。
            try:
                from src.domains.runtime.engine.delivery_verify import (
                    recheck_pending_deliveries_once)
                cleaned += recheck_pending_deliveries_once(
                    cursor_factory=_sweep_cursor, commit=_commit,
                    limit=_PENDING_RECHECK_SWEEP_LIMIT,
                    window_hours=_PENDING_RECHECK_WINDOW_HOURS,
                    scan_limit=_PENDING_RECHECK_SCAN_LIMIT)
            except Exception as e:
                log.warning(f"sweeper pending-delivery recheck failed: {e}")
        # IM 实例心跳表只增不减（每次重启留一行）→ 周期清理 24h 前的行；
        # 实例靠心跳 UPSERT 自愈（≤10s 重建），见 bot_lease.purge_stale_instances。
        # sqlite_master，MySQL 后端恒为 False，钩子会被整块跳过（实测踩过）。
            pass
        try:
            from src.domains.runtime.im.bot_lease import purge_stale_instances
            cleaned += purge_stale_instances(older_than_hours=24)
        except Exception as e:
            log.debug(f"sweeper im-instance purge skipped: {e}")

        # R9：分支守卫状态表只增不减（每分支一行），按 updated_at 做 TTL 清理。
        cleaned += _sweep_branch_guard_state()
        # A7/F4：IM 只增表（去重/入站流水/卡片台账）TTL 清理
        cleaned += _sweep_im_tables()

        from src.kernel.repo_key import split_owner_repo
        from src.domains.runtime.engine import repogit
        # 未推送判定需远端事实复核（ls-remote 鉴权）；单次 sweep 内
        # 每仓只解析一次 token，失败降级空串（判定回退本地 ref 链）。
        _tok_cache: dict = {}

        def _tok(key: str) -> str:
            if key not in _tok_cache:
                _tok_cache[key] = _resolve_repo_git_token(key)
            return _tok_cache[key]

        if _has_db_tables:
            from src.domains.runtime.engine import repogit
            active = _active_issue_sessions()
            # 未终态任务的 cwd 一轮探测一次，逐目录删除前比对（免会话
            # 任务也能保住工作区），避免每个候选目录各查一次 DB。
            _task_dirs = _active_task_workdirs()
            for repo_key, issue_id in _done_issues():
                num = str(issue_id or "").lstrip("#")
                if not num or num == "0":
                    continue
                for agent_type in _GIT_AGENTS:
                    if (repo_key, agent_type, num) in active:
                        continue
                    issue_dir = repogit.issue_dir_for(repo_key, agent_type, num)
                    if os.path.isdir(issue_dir):
                        try:
                            # 删除前过保全守卫（未推送/脏 → 先归档），
                            # 守卫拒绝（归档失败）→ 返回 False，不计数（目录保留）。
                            if repogit.cleanup_issue_worktree(repo_key, agent_type, num,
                                                              token=_tok(repo_key),
                                                              base_branch=_sweep_base_branch(repo_key),
                                                              reason="sweep_done_issue",
                                                              active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {issue_dir}: {e}")
                    # 同 Issue 多 PR 工位（issues/<n>/pr-<p>）逐个回收，
                    # 不再只依赖 zombie TTL 兜底。
                    for _pr in _issue_pr_numbers(repo_key, num):
                        _pr_dir = repogit.issue_dir_for(repo_key, agent_type, num,
                                                        pr_number=_pr)
                        if not os.path.isdir(_pr_dir):
                            continue
                        try:
                            if repogit.cleanup_issue_worktree(
                                    repo_key, agent_type, num,
                                    token=_tok(repo_key),
                                    base_branch=_sweep_base_branch(repo_key),
                                    reason="sweep_done_issue", pr_number=_pr,
                                    active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {_pr_dir}: {e}")
        # 僵尸兜底
        ttl = _ZOMBIE_TTL_DAYS * 86400
        for p in _zombie_issue_dirs(ttl):
            try:
                # workdir 删除前过保全闸（未推送/脏 → 先归档，
                # 归档失败拒绝删除，目录保留待下轮重试）；非 worktree 残留照旧清理。
                from src.domains.runtime.engine.worktree_guard import (
                    guard_issue_workdir_removal, parse_issue_workdir)
                _zrk, _znum, _zag = parse_issue_workdir(p)
                if not guard_issue_workdir_removal(p, reason="zombie_ttl",
                                                   token=_tok(_zrk),
                                                   skip_if_dirty=True):
                    continue
                shutil.rmtree(p, ignore_errors=True)
                cleaned += 1
                if not os.path.exists(p):
                    _clear_deferred_reset_for_removed_workdir(p)
            except Exception as e:
                log.warning(f"sweeper zombie cleanup failed {p}: {e}")
        # chat / feishu / vod / history 目录 TTL 清理
        session_ttl = _SESSION_DIR_TTL_DAYS * 86400
        session_cleaned = 0
        for p in _stale_session_dirs(session_ttl):
            try:
                shutil.rmtree(p, ignore_errors=True)
                session_cleaned += 1
            except Exception as e:
                log.warning(f"sweeper session dir cleanup failed {p}: {e}")
        if session_cleaned:
            log.info(f"sweeper cleaned {session_cleaned} stale session dir(s)")
            cleaned += session_cleaned
        # /tmp 全局兜底清理（2026-08-29 修复）：
        # worker /tmp 是 tmpfs（3.7G），被 hermes-acp-*/hermes-results/hermes-iso-*/
        # pytest-of-root/pip-unpack-* 等残留堆积撑满 → curl ENOSPC → 静默安装失败。
        # hermes 隔离目录已迁移到 ~/.cache，此处同步扫描新路径。
        # _cleanup_task_tmp 在任务完成时清理已知的 agent 工作产物，但异常退出/进程被杀
        # 时残留不被清理。这里在 sweeper 周期（15min）兜底扫描清理过期文件。
        tmp_cleaned = _sweep_tmp_residuals()
        if tmp_cleaned:
            log.info(f"sweeper cleaned {tmp_cleaned} /tmp residual dir(s)/file(s)")
            cleaned += tmp_cleaned
        # workspace repo 级别清理：project-info/codebase 目录在不活跃 repo 上堆积严重
        # （单个 project-info 可达 496M，多个 repo 合计 GB 级）
        ws_cleaned = _sweep_stale_workspace_repos()
        if ws_cleaned:
            log.info(f"sweeper cleaned {ws_cleaned} stale workspace repo dir(s)")
            cleaned += ws_cleaned
        # bundle / 构建缓存保留上限 + 清理失败摘流（本节点）。
        # 持锁分支与未持锁分支共用 _sweep_local_disk_once（见 sweep_loop）。
        cleaned += int((_sweep_local_disk_once() or {}).get("cleaned") or 0)
        # 进程级 orphan 巡检不在这里跑：它逐候选等宽限期，挂在持锁路径上会把副本互斥锁的
        # 持有期拉成候选数的倍数；由 sweep_loop 在释放锁之后单独调（本节点每轮一次）。
        if cleaned:
            log.info(f"sweeper cleaned {cleaned} issue workdir(s)")
        return cleaned
    except Exception as e:
        log.warning(f"sweep_once failed: {e}")
        return 0


def _opencode_staging_roots() -> set:
    bases = set()
    try:
        from src.domains.runtime.engine.session_tmpdir import staging_base
        bases.add(staging_base())
    except Exception as e:
        log.warning(f"sweeper opencode staging root resolve failed: {e}")
    bases.add(os.path.join(tempfile.gettempdir(), "opencode"))
    bases.add("/tmp/opencode")
    return bases


def _active_task_status_sql() -> tuple[str, tuple]:
    """活跃态集合的 SQL 占位符与入参：词表派生自 kernel 的 ``ACTIVE_TASK_STATUSES``。

    域内手抄字面量在词表新增状态时会静默漏掉（``pending_self_report`` 即此类：远端任务
    进程在 worker 上活着等自报，手抄集合漏掉它就把在跑的任务当孤儿回收）。
    """
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    return ",".join("?" for _ in ACTIVE_TASK_STATUSES), tuple(ACTIVE_TASK_STATUSES)


def _query_active_task_ids() -> tuple[bool, set]:
    """(探测是否成功, queued/dispatched/running 的 task_id 集合)。

    实现委托 canonical 共用原语 ``worktree_guard.query_active_task_column("id")``
    （Issue #5263 QA Dedupe：与归档回收侧 issue_id 查询同一套 bulk_read/
    missing_schema/fail-closed 口径）：

    - **缺表/缺列**（``missing_schema``）：worker 本地库无 agent_tasks 表 = 本机
      没有活跃任务概念（非故障）→ ``(True, set())``，继续按 TTL 清理；
    - **其它异常**（连接/权限/锁超时）：真故障 → ``(False, set())``，调用方本轮
      不删任何东西（fail-closed）。
    """
    from src.domains.runtime.engine import worktree_guard
    return worktree_guard.query_active_task_column("id")


def _sweep_opencode_tmpdirs(now: float, roots=None, probe=None) -> int:
    import shutil as _shutil
    cleaned = 0
    bases = list(roots) if roots is not None else sorted(_opencode_staging_roots())
    if probe is None:
        probe = _query_active_task_ids()
    _probe_ok, active = probe
    if not _probe_ok:
        log.warning("sweeper opencode: active-task lookup failed, session dirs kept "
                    "this round (fail-closed, flat residuals still cleaned)")
    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            for name in os.listdir(base):
                p = os.path.join(base, name)
                try:
                    if now - os.path.getmtime(p) < _TASK_TMPDIR_TTL_SECONDS:
                        continue
                    if os.path.isdir(p) and not os.path.islink(p):
                        if not _probe_ok:
                            continue
                        if name in active:
                            continue
                        if not os.path.isfile(os.path.join(p, _SESSION_DIR_MARKER)):
                            continue
                        _shutil.rmtree(p, ignore_errors=True)
                        cleaned += 1
                    elif os.path.isfile(p) or os.path.islink(p):
                        if name not in _OPCODE_FLAT_RESIDUAL_NAMES:
                            continue
                        os.remove(p)
                        cleaned += 1
                except Exception as e:
                    log.warning(f"sweeper opencode residual cleanup failed {p}: {e}")
        except Exception as e:
            log.warning(f"sweeper opencode residual scan failed {base}: {e}")
    return cleaned


def _sweep_tmp_residuals() -> int:
    import glob as _glob
    import time as _time

    _TMP_TTL_SECONDS = 3600
    _now = _time.time()
    cleaned = 0

    # 目录类清理（按前缀 glob + mtime 判断）
    # hermes 隔离目录已迁移到 ~/.cache（），同时保留 /tmp 旧路径兜底
    # 注意：~/.cache/hermes-acp-homes 是 ACP 模式持久化目录（state.db 续传），不清理；
    # 只清理 hermes-iso-*（executor 临时隔离目录，异常退出时残留）。
    _cache_home = os.path.expanduser("~/.cache")
    _dir_prefixes = [
        f"{_cache_home}/hermes-iso-*",
        f"{_cache_home}/hermes-sandbox-*",
        f"{_cache_home}/hermes-snap-*",
        "/tmp/hermes-acp-*",
        "/tmp/hermes-iso-*",
        "/tmp/hermes-sandbox-*",
        "/tmp/hermes-snap-*",
        "/tmp/tf-deploy-*",
        "/tmp/tf-sys-xhy*",
        "/tmp/blog-build-*",
        "/tmp/blog-deploy*",
        "/tmp/blog-gen*",
        "/tmp/blog-publish-*",
        "/tmp/pip-unpack-*",
        "/tmp/pip-metadata-*",
        "/tmp/pytest-of-root",
        "/tmp/tirith-install-*",
        "/tmp/scene_sync_zip_*",
    ]
    for pattern in _dir_prefixes:
        for path in _glob.glob(pattern):
            try:
                mtime = os.path.getmtime(path)
                if _now - mtime < _TMP_TTL_SECONDS:
                    continue
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                    cleaned += 1
                elif os.path.isfile(path):
                    os.remove(path)
                    cleaned += 1
            except Exception:
                pass

    # / ：两条本机 /tmp 清理共用同一次活跃任务探测（口径统一）
    _active_probe = _query_active_task_ids()
    # /tmp/opencode 治理（平铺固定名文件 + 超 TTL 会话子目录）
    cleaned += _sweep_opencode_tmpdirs(_now, probe=_active_probe)
    # /tmp 任务派生残留扩面回收（qa*/pr*/verify* 等无标记目录）
    cleaned += _sweep_tmp_task_residuals(_now, probe=_active_probe)

    _file_targets = [
        "/tmp/hermes-results",
        "/tmp/tf-state-backup.json",
        "/tmp/inventory_state.json",
        "/tmp/inventory*.json",
        "/tmp/blog-sys-*.tar.gz",
        "/tmp/.*.so",
    ]
    for pattern in _file_targets:
        for path in _glob.glob(pattern):
            try:
                if os.path.isdir(path):
                    # 目录内逐文件清理（保留目录本身）
                    for f in os.listdir(path):
                        fp = os.path.join(path, f)
                        try:
                            mtime = os.path.getmtime(fp)
                            if _now - mtime < _TMP_TTL_SECONDS:
                                continue
                            if os.path.isfile(fp):
                                os.remove(fp)
                                cleaned += 1
                        except Exception:
                            pass
                elif os.path.isfile(path):
                    mtime = os.path.getmtime(path)
                    if _now - mtime < _TMP_TTL_SECONDS:
                        continue
                    os.remove(path)
                    cleaned += 1
            except Exception:
                pass

    return cleaned

def tmp_janitor_metrics_snapshot() -> dict:
    snap = {
        "tmp_janitor_removed_items_total": int(_tmp_janitor_items_total),
        "tmp_janitor_removed_bytes_total": float(_tmp_janitor_bytes_total),
    }
    # 会话临时根的空间前置探测与既有 /tmp janitor 指标同口径暴露——
    # 回退/高占用/fail-fast 都是 /tmp 水位问题的前兆，巡检在一个 snapshot 里看全。
    from src.domains.runtime.engine.session_tmpdir import (
        session_tmpdir_metrics_snapshot,
    )
    snap.update(session_tmpdir_metrics_snapshot())
    return snap


def _tmp_janitor_match(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in _TMP_JANITOR_PATTERNS)


def _tmp_janitor_protected_paths() -> set:
    protected = set()
    for key in ("TASK_TMPDIR", "SESSION_DIR"):
        value = (os.environ.get(key) or "").strip()
        if value:
            protected.add(os.path.realpath(value))
    try:
        protected.update(os.path.realpath(p) for p in _opencode_staging_roots())
    except Exception:
        pass
    return protected


def _tmp_janitor_size(path: str) -> int:
    try:
        if os.path.islink(path):
            return 0
        if os.path.isfile(path):
            return int(os.lstat(path).st_size)
        total = 0
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    total += int(os.lstat(os.path.join(root, name)).st_size)
                except OSError:
                    pass
            # 目录项自身（尤其是空目录）也计入，避免「删了不少目录但 bytes=0」
            for name in dirs:
                try:
                    total += int(os.lstat(os.path.join(root, name)).st_size)
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _tmp_janitor_owned_by_active(name: str, active_ids: set) -> bool:
    if not active_ids or not name:
        return False
    if name in active_ids:
        return True
    segments = [seg for seg in re.split(r"[^0-9A-Za-z]+", name) if seg]
    for seg in segments:
        if seg in active_ids:
            return True
        # `pr1839-head`（task_id 紧贴前缀、无分隔符）与 `qa_1839_backup` 这类形态：
        # 段的前后缀命中活跃 id 即视为归属（偏保守，命中即跳过删除）。
        for tid in active_ids:
            if tid and (seg.startswith(tid) or seg.endswith(tid)):
                return True
    for tid in active_ids:
        if tid and (name.startswith(tid) or name.endswith(tid)):
            return True
    return False


def _sweep_tmp_task_residuals(now: float | None = None, roots=None, probe=None) -> int:
    global _tmp_janitor_items_total, _tmp_janitor_bytes_total
    if _TMP_JANITOR_MODE == "off" or not _TMP_JANITOR_PATTERNS:
        return 0
    _now = time.time() if now is None else float(now)
    bases = list(roots) if roots is not None else [tempfile.gettempdir()]
    _lookup_ok, active_ids = probe if probe is not None else _query_active_task_ids()
    if not _lookup_ok:
        log.warning("tmp janitor: active-task lookup failed, skipping this round "
                    "(fail-closed, no deletion)")
        return 0
    # OPS-1（复审）：worker 侧本进程库可能「表在但无 controller 侧任务行」
    # （独立 SQLite / 非 owner 库），此时空活跃集不代表没有在跑的任务。空集时把 TTL
    # 抬到 6h 下限并降级告警——仍在运行但 2h 未写盘的 qa*/pr* 目录因此不会被当残留删。
    _ttl = _TMP_JANITOR_TTL_SECONDS
    if not active_ids:
        _degraded_ttl = max(_ttl, 6 * 3600)
        if _degraded_ttl != _ttl:
            log.warning("tmp janitor: active-task set empty (worker-local DB may not "
                        f"carry controller rows); degrading TTL {_ttl}s → {_degraded_ttl}s")
        _ttl = _degraded_ttl
    protected = {os.path.realpath(p) for p in _tmp_janitor_protected_paths()}
    items = 0
    freed = 0
    skipped = 0

    def _is_protected(p: str) -> bool:
        real = os.path.realpath(p)
        if real in protected:
            return True
        return any(real.startswith(base + os.sep) for base in protected)

    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            names = os.listdir(base)
        except OSError as e:
            log.warning(f"tmp janitor: scan failed {base}: {e}")
            continue
        for name in names:
            if items >= _TMP_JANITOR_MAX_ITEMS:
                log.warning(f"tmp janitor: item cap {_TMP_JANITOR_MAX_ITEMS} reached, "
                            f"stop this round")
                break
            if not _tmp_janitor_match(name):
                continue
            p = os.path.join(base, name)
            try:
                if os.path.islink(p):
                    skipped += 1
                    continue
                if _is_protected(p):
                    skipped += 1
                    continue
                if os.path.isdir(p) and _tmp_janitor_owned_by_active(name, active_ids):
                    skipped += 1
                    continue
                if _now - os.path.getmtime(p) < _ttl:
                    continue
                size = _tmp_janitor_size(p)
                if _TMP_JANITOR_MODE == "dry":
                    items += 1
                    freed += size
                    continue
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
                items += 1
                freed += size
            except OSError as e:
                log.warning(f"tmp janitor: cleanup failed {p}: {e}")
    if _TMP_JANITOR_MODE == "dry":
        # dry-run 只报告不删：不得累加累计清理量（否则「清理量在增长」的告警/看板
        # 会因演练对象而假阳性）。日志用 would remove 明确语义。
        log.info(f"tmp janitor(dry-run): would remove {items} items, "
                 f"would free {freed} bytes, skipped {skipped}(active/protected)")
        return items
    if items:
        _tmp_janitor_items_total += items
        _tmp_janitor_bytes_total += freed
    log.info(f"tmp janitor: removed {items} items, freed {freed} bytes, "
             f"skipped {skipped}(active/protected)")
    return items


def _sweep_local_tmp_once(now: float | None = None, roots=None) -> int:
    _now = time.time() if now is None else float(now)
    cleaned = 0
    # QA 第二轮 Optional：两条本机清理共用同一次活跃任务探测——口径统一（探测真失败
    # 时 opencode 会话目录同样保留），也少一次 DB 查询。
    probe = _query_active_task_ids()
    try:
        cleaned += _sweep_opencode_tmpdirs(_now, roots=roots, probe=probe)
    except Exception as e:
        log.warning(f"local sweeper: opencode tmp sweep failed: {e}")
    try:
        cleaned += _sweep_tmp_task_residuals(_now, roots=roots, probe=probe)
    except Exception as e:
        log.warning(f"local sweeper: tmp janitor failed: {e}")
    return cleaned


def _sweep_stale_workspace_repos() -> int:
    import time as _time
    _REPO_TTL = 3 * 86400
    _now = _time.time()
    cleaned = 0

    active_repos = set()
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT DISTINCT repo_key FROM agent_tasks WHERE status IN ('dispatched','running')")
            active_repos = {r[0] for r in c.fetchall()}
    except Exception:
        pass

    workspace = config.WORKSPACE_DIR
    if not os.path.isdir(workspace):
        return 0

    try:
        for owner in os.listdir(workspace):
            owner_dir = os.path.join(workspace, owner)
            if not os.path.isdir(owner_dir):
                continue
            for repo_name in os.listdir(owner_dir):
                repo_dir = os.path.join(owner_dir, repo_name)
                if not os.path.isdir(repo_dir):
                    continue
                _base_key = f"{owner}/{repo_name}"
                from src.kernel.repo_key import repo_key_candidates
                if any(_rk in active_repos for _rk in repo_key_candidates(_base_key)):
                    continue
                issues_root = os.path.join(repo_dir, "issues")
                has_active_issue = False
                if os.path.isdir(issues_root):
                    for num in os.listdir(issues_root):
                        issue_dir = os.path.join(issues_root, num)
                        if not os.path.isdir(issue_dir):
                            continue
                        try:
                            mtime = os.path.getmtime(issue_dir)
                            if _now - mtime < _REPO_TTL:
                                has_active_issue = True
                                break
                        except Exception:
                            pass
                if has_active_issue:
                    continue
                for subdir in ("project-info", "codebase"):
                    target = os.path.join(repo_dir, subdir)
                    if not os.path.isdir(target):
                        continue
                    try:
                        mtime = os.path.getmtime(target)
                        if _now - mtime < _REPO_TTL:
                            continue
                        shutil.rmtree(target, ignore_errors=True)
                        cleaned += 1
                        log.info(f"sweeper cleaned stale workspace dir: {target}")
                    except Exception as e:
                        log.warning(f"sweeper workspace cleanup failed {target}: {e}")
    except Exception as e:
        log.warning(f"sweeper workspace repo scan failed: {e}")
    return cleaned

# ── 进程级 orphan 巡检 ──
# 任务被打断后 node/server 子进程留在工作区继续跑，目录清了进程还在。归属判据与 executor
# 收尾同源（os_adapter.dir_within 的 cwd 判据），SIGTERM→SIGKILL 的宽限期取
# os_adapter.TERM_GRACE_SECONDS，两处升级节奏不分裂。
# 进程回收不进 `cleaned`（那是目录/文件口径）；计数单独出，经 proc_orphan_metrics_snapshot
# 随心跳上报。
# 巡检挂在本节点循环里、**不持副本锁**：逐候选要等一个宽限期，持锁跑会把副本互斥锁的
# 持有期拉成候选数的倍数。
_PROC_ORPHAN_MODES = ("on", "dry", "off")


def _proc_orphan_mode() -> str:
    """回收模式：off 不扫；dry 只统计不杀（先观察一轮再转 on）；取值非法按 dry。"""
    raw = (os.environ.get("SWEEPER_PROC_ORPHAN_MODE") or "on").strip().lower()
    if raw in _PROC_ORPHAN_MODES:
        return raw
    log.warning(f"sweeper: unknown SWEEPER_PROC_ORPHAN_MODE={raw!r}, "
                "falling back to dry (统计但不回收)")
    return "dry"


_PROC_ORPHAN_MODE = _proc_orphan_mode()
# 刚被 reparent 的进程可能正处在收尾途中，存活未满阈值的一律保留。
# 默认 300 为暂定值，无来源：<undecided: 收尾/取消路径 SIGTERM→进程退出的 P99 实测>。
_PROC_ORPHAN_MIN_AGE_SECONDS = _env_int("SWEEPER_PROC_ORPHAN_MIN_AGE_SECONDS", 300)
# 单轮回收上限：每个候选要等一个宽限期，上限把一轮巡检的时长封在
# SWEEPER_PROC_ORPHAN_MAX_PER_ROUND × (宽限 + 单候选扫描) 内，其余候选留到下一轮。
# 20 为策略性初值，无来源：<undecided: 单轮候选数分布 P95 + 单轮巡检时长预算实测>。
_PROC_ORPHAN_MAX_PER_ROUND = _env_int("SWEEPER_PROC_ORPHAN_MAX_PER_ROUND", 20)

# 最近一轮巡检结果（worker 端唯一真源；心跳快照与单测直接读）
_PROC_ORPHAN_SNAPSHOT = {
    "proc_orphan_removed_total": 0,
    "proc_orphan_kept_total": 0,
    "proc_orphan_escalated_total": 0,
    "proc_orphan_failed_total": 0,
}


def proc_orphan_metrics_snapshot() -> dict:
    """最近一轮巡检计数（dry 模式的「本应回收」同样计入 removed，观察期才有信号）。"""
    return dict(_PROC_ORPHAN_SNAPSHOT)


def _query_active_task_cwds() -> tuple[bool, set]:
    """活跃任务的 cwd 集合：落在其中的进程属正在跑的任务，巡检不得回收。"""
    cwds: set = set()
    try:
        from src.kernel.bulk_read import reader
        placeholders, statuses = _active_task_status_sql()
        with reader() as c:
            c.execute(f"SELECT cwd FROM agent_tasks WHERE status IN ({placeholders})", statuses)
            for row in c.fetchall():
                if row and row[0]:
                    cwds.add(os.path.realpath(str(row[0])).rstrip(os.sep))
        return True, cwds
    except Exception as e:
        # 探测失败一律 fail-closed(含 missing_schema: worker 本地库 schema 滞后是常态,
        # 捷径放行会让唯一保护活跃任务的闸门整轮失效且 probe_failed 仍为 false)
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.warning("sweeper proc-orphan active-task lookup failed (schema lag): %s", e)
        else:
            log.warning(f"sweeper proc-orphan active-task lookup failed: {e}")
        return False, cwds


def _sweep_orphan_processes_once(workspace: str | None = None) -> dict:
    """进程级 orphan 巡检：回收任务工作区内被遗弃的执行器/测试进程。

    返回 {"removed", "kept", "escalated", "failed", "deferred", "kept_by_reason",
    "probe_failed"}：removed 只含信号确实送达的进程（dry 模式下为本应回收数）；kept 按
    保留原因分列，deferred 是本轮上限之外留到下一轮的候选，probe_failed 表示活跃任务
    探测失败、当轮未回收任何进程。归属判据之外还要命令行佐证，是因为父进程已退出的进程
    只剩「在同一目录跑过」这一条线索，同目录里人工开的 shell 与任务无关。宿主服务自身
    进程树与工作区外的进程不进候选集。
    """
    result = _proc_orphan_round(workspace)
    # 原子发布: 整树重建新 dict 一次性替换引用
    global _PROC_ORPHAN_SNAPSHOT
    _PROC_ORPHAN_SNAPSHOT = {
        "proc_orphan_removed_total": int(result["removed"]),
        "proc_orphan_kept_total": int(result["kept"]),
        "proc_orphan_escalated_total": int(result["escalated"]),
        "proc_orphan_failed_total": int(result["failed"]),
    }
    return result


def _proc_orphan_round(workspace: str | None = None) -> dict:
    result = {"removed": 0, "kept": 0, "escalated": 0, "failed": 0, "deferred": 0,
              "kept_by_reason": {}, "probe_failed": False}

    def _keep(reason: str) -> None:
        result["kept"] += 1
        result["kept_by_reason"][reason] = result["kept_by_reason"].get(reason, 0) + 1

    if _PROC_ORPHAN_MODE == "off":
        return result
    from src.domains.runtime.engine import os_adapter
    if os_adapter.is_windows():
        return result
    root = workspace or config.WORKSPACE_DIR
    if not root or not os.path.isdir(root):
        return result
    probe_ok, active_cwds = _query_active_task_cwds()
    if not probe_ok:
        # 探测失败时无从判断谁在跑，当轮全部保留（fail-closed）。
        result["probe_failed"] = True
        log.warning("sweeper proc-orphan: active-task lookup failed, all candidates kept "
                    "this round (fail-closed)")
        return result
    procs = os_adapter.task_workspace_processes(
        root, exclude=os_adapter.ancestor_pids(os.getpid()))
    # dry 树计数按需惰性取快照(on 路径不付 /proc 二次扫描的代价)。
    _snap = None
    _counted: set = set()
    for pid, info in procs.items():
        ppid = info.get("ppid") or 0
        age = info.get("age")
        if ppid > 1 and os_adapter.proc_alive(ppid):
            _keep("parent_alive")
            continue
        if age is not None and age < _PROC_ORPHAN_MIN_AGE_SECONDS:
            _keep("young")
            continue
        if not os_adapter.cmdline_has_task_marker(info.get("cmdline") or ""):
            _keep("no_task_marker")
            continue
        if any(os_adapter.dir_within(info.get("cwd") or "", base) for base in active_cwds):
            _keep("active_task")
            continue
        if result["removed"] >= _PROC_ORPHAN_MAX_PER_ROUND:
            result["deferred"] += 1
            continue
        if _PROC_ORPHAN_MODE == "dry":
            # dry 与 on 同量纲: 按共享快照递归数「本应回收的进程树成员数」
            # (on 的 killed = pid + 递归逃逸 + cwd 反查, dry 用递归后代近似, 数字
            # 观察期偏保守但同口径可比较)。快照惰性构建且单轮只取一次。
            if _snap is None:
                _snap = {q["pid"]: q for q in os_adapter.proc_snapshot()}
            if pid in _counted:
                # on 语义里它已被先前候选的整树回收带走(killpg 先收走),
                # dry 同样只计一次——去重后与 on 的实际回收集合同量纲。
                continue
            _counted_before = set(_counted)
            _seen = set(_counted)  # 先前已回收的不再入树(它们已死, 非本候选新收)
            _stack = [pid]
            _seen.add(pid)  # 候选本人也入树
            while _stack:
                _cur = _stack.pop()
                for _q, _qinfo in _snap.items():
                    if _q not in _seen and _qinfo.get("ppid") == _cur:
                        _seen.add(_q)
                        _stack.append(_q)
            _counted |= _seen
            _tree = len(_seen) - len(_counted_before)  # 本候选新收数
            result["removed"] += _tree
            log.info(f"proc-orphan(dry-run): would remove pid={pid} tree~{_tree} "
                     f"cwd={info.get('cwd')} cmdline={(info.get('cmdline') or '')[:120]}")
            continue
        try:
            # on 路径与 dry 同口径：单轮只取一次 /proc 快照，逐候选传入
            # terminate_process_tree 复用，不再每候选付一次全机扫描。
            if _snap is None:
                _snap = {q["pid"]: q for q in os_adapter.proc_snapshot()}
            facts = os_adapter.terminate_process_tree(
                pid, grace_seconds=os_adapter.TERM_GRACE_SECONDS, workspace=info.get("cwd"),
                snapshot=_snap)
        except Exception as e:
            result["failed"] += 1
            log.warning(f"sweeper proc-orphan: terminate failed pid={pid}: {e}")
            continue
        if facts.get("escalated"):
            result["escalated"] += 1
        result["removed"] += len(facts.get("killed") or ())
        result["failed"] += len(facts.get("failed") or ())
    log.info(f"proc-orphan(mode={_PROC_ORPHAN_MODE}): removed {result['removed']} "
             f"kept {result['kept']} escalated {result['escalated']} "
             f"failed {result['failed']} deferred {result['deferred']}")
    return result


async def sweep_loop():
    import asyncio as _aio
    while True:
        _lock = _ReplicaLock("grape:sweeper:merged")
        if not await _aio.to_thread(_lock.acquire):
            # QA Optional + 第四轮 R1：节点本地资源治理
            # （/tmp janitor、bundle/构建缓存保留与 cleanup_failed 摘流）不依赖集群锁。
            # SWEEPER_LOCK_MODE=own 时每轮只有一台节点拿到 `grape:sweeper:merged`，
            # 其余节点若只在本函数内跑，频率就降为 15min×N、摘流信号也只在轮到它持锁
            # 时才置位；本机治理与「谁扫 DB/worktree」无关，未持锁也照跑。
            try:
                _local = await _aio.to_thread(_sweep_local_tmp_once)
                if _local:
                    log.info(f"sweeper(local): reclaimed {_local} local /tmp entries "
                             f"while another replica holds the merge lock")
            except Exception as e:
                log.warning(f"sweeper(local) tmp sweep failed: {e}")
            try:
                _disk = await _aio.to_thread(_sweep_local_disk_once)
                if _disk.get("cleaned"):
                    log.info(f"sweeper(local): reclaimed "
                             f"{_disk.get('cleaned')} local disk entries while "
                             f"another replica holds the merge lock")
            except Exception as e:
                log.warning(f"sweeper(local) disk retention failed: {e}")
            log.debug("sweeper(merged): 另一副本正在清扫，本轮跳过")
        else:
            _t0 = time.time()
            try:
                _n = await _aio.to_thread(sweep_once)
                _el = time.time() - _t0
                _log_round("merged", _n, _el)
            except Exception as e:
                log.warning(f"sweeper loop error: {e}")
            finally:
                await _aio.to_thread(_lock.release)
        # 进程级 orphan 巡检：本节点治理，逐候选等宽限期，放在副本锁之外跑——持锁跑会把
        # 互相排斥的副本等成候选数的倍数。单轮候选上限见 _PROC_ORPHAN_MAX_PER_ROUND。
        try:
            await _aio.to_thread(_sweep_orphan_processes_once)
        except Exception as e:
            log.warning(f"sweeper(local) proc-orphan sweep failed: {e}")
        await _aio.sleep(_SWEEP_INTERVAL)


def _reconcile_failed_issue_statuses_once() -> dict:
    from src.domains.runtime.issues_center import reconcile_failed_issue_statuses
    with _sweep_cursor() as c:
        return reconcile_failed_issue_statuses(cursor=c)


def _reconverge_terminal_gaps_once() -> dict:
    """任务已终态、事件仍活跃（回报丢失）→ 收敛事件并补跑完成钩子。"""
    from src.domains.runtime.engine.service import reconverge_terminal_gaps
    return reconverge_terminal_gaps()


async def sweep_events_loop() -> None:
    import asyncio as _aio
    while True:
        _lock = _ReplicaLock("grape:sweeper:events")
        if not await _aio.to_thread(_lock.acquire):
            log.debug("Event sweeper: 另一副本正在清扫，本轮跳过")
            await _aio.sleep(_SWEEP_INTERVAL)
            continue
        _t0 = time.time()
        try:
            cleaned = 0
            # 全部同步工作（pymysql 查询 / git 子进程 / ls-remote）必须进线程池：
            # 直接在事件循环里跑会把整个 loop 卡住（health 无响应、Grape 心跳停发 →
            # 引擎被判失联 → 健康分强制 0；py-spy 实证 MainThread 停在
            # sweep_stuck_events_once 的 SSLSocket.read）。
            # /：先收敛「任务终态 + 事件活跃」的回报丢失缺口。
            # 必须早于 stuck-event 判死：/converge 路径会按任务真实状态收敛并补跑
            # auto-advance（A2A 交棒/需求收口），而不是等超时后一律判死。
            try:
                _rev = await _aio.to_thread(_reconverge_terminal_gaps_once)
                cleaned += int((_rev or {}).get("converged") or 0)
            except Exception as e:
                log.warning(f"Event sweeper terminal-gap reconverge skipped: {e}")
            try:
                cleaned += await _aio.to_thread(sweep_stuck_events_once)
            except Exception as e:
                log.warning(f"Event sweeper stuck-event sweep failed: {e}")
            # 发布校验——无原始错误的合成补偿仍出现即告警（不再只靠
            # 人工 grep 日志判断修复是否生效）。被审计的是窗口内已存在记录，不是本轮
            # 清理项，只度量/告警，不并入 cleaned（否则 cleaned 口径失真）。
            try:
                from src.domains.runtime.engine.service import (
                    audit_sourceless_cascade_compensations as _audit_cascade)
                await _aio.to_thread(_audit_cascade)
            except Exception as e:
                log.warning(f"Event sweeper cascade release check failed: {e}")
            # 失败终态存量自愈——把「最新流水线事件已 failed、无在跑节点、
            # 但 issue.status 仍 active/processing」的卡片回填为 failed，使列表/详情同源。
            try:
                _rec = await _aio.to_thread(_reconcile_failed_issue_statuses_once)
                cleaned += int((_rec or {}).get("updated") or 0)
            except Exception as e:
                log.warning(f"Event sweeper failed-status reconcile skipped: {e}")
            try:
                from src.domains.runtime.im.bot_lease import purge_stale_instances
                cleaned += await _aio.to_thread(purge_stale_instances, older_than_hours=24)
            except Exception as e:
                log.debug(f"Event sweeper im-instance purge skipped: {e}")

            active = await _aio.to_thread(_active_issue_sessions)
            # 未终态任务 cwd 一轮探测一次，供逐目录删除前比对。
            _task_dirs = await _aio.to_thread(_active_task_workdirs)
            _tok_cache: dict = {}

            async def _tok(key: str) -> str:
                if key not in _tok_cache:
                    _tok_cache[key] = await _aio.to_thread(_resolve_repo_git_token, key)
                return _tok_cache[key]

            for repo_key, issue_id in await _aio.to_thread(_done_issues):
                num = str(issue_id or "").lstrip("#")
                if not num or num == "0":
                    continue
                for agent_type in _GIT_AGENTS:
                    if (repo_key, agent_type, num) in active:
                        continue
                    issue_dir = repogit.issue_dir_for(repo_key, agent_type, num)
                    if os.path.isdir(issue_dir):
                        try:
                            # 同 sweep_once——守卫拒绝时不计数（目录保留）。
                            # cleanup_issue_worktree 内含 git 子进程与 ls-remote，必须入线程池。
                            # 未推送判定以场景开发基线（GRAPE_WORK_BRANCH）为对比 ref。
                            _gone = await _aio.to_thread(
                                repogit.cleanup_issue_worktree, repo_key, agent_type, num,
                                token=await _tok(repo_key),
                                base_branch=_sweep_base_branch(repo_key),
                                reason="event_sweep_done_issue",
                                active_workdirs=_task_dirs)
                            if _gone:
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"Event sweeper cleanup failed {issue_dir}: {e}")
                    # 同 Issue 多 PR 工位逐个回收（不再等 zombie TTL）。
                    for _pr in await _aio.to_thread(_issue_pr_numbers, repo_key, num):
                        _pr_dir = repogit.issue_dir_for(repo_key, agent_type, num,
                                                        pr_number=_pr)
                        if not os.path.isdir(_pr_dir):
                            continue
                        try:
                            _gone = await _aio.to_thread(
                                repogit.cleanup_issue_worktree,
                                repo_key, agent_type, num,
                                token=await _tok(repo_key),
                                base_branch=_sweep_base_branch(repo_key),
                                reason="event_sweep_done_issue", pr_number=_pr,
                                active_workdirs=_task_dirs)
                            if _gone:
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"Event sweeper cleanup failed {_pr_dir}: {e}")
            if cleaned:
                log.info(f"Event sweeper: cleaned {cleaned} items")
            _log_round("events", cleaned, time.time() - _t0)
        except Exception as e:
            log.warning(f"Event sweeper error: {e}")
        finally:
            await _aio.to_thread(_lock.release)
        await _aio.sleep(_SWEEP_INTERVAL)

async def sweep_tasks_loop() -> None:
    import asyncio as _aio
    while True:
        _lock = _ReplicaLock("grape:sweeper:tasks")
        if not await _aio.to_thread(_lock.acquire):
            log.debug("Task sweeper: 另一副本正在清扫，本轮跳过")
            await _aio.sleep(_SWEEP_INTERVAL)
            continue
        _t0 = time.time()
        try:
            # 同 sweep_events_loop：同步 pymysql 回收必须入线程池，否则把 worker 的
            # 事件循环卡住 → 心跳停发 → 引擎被判失联（健康分强制 0）。
            # 先补写被写锁挡下的终态，再判断僵死任务——避免本轮的
            # 僵死回收把一个已 exit=0 只是没写回的任务误判为 failed。
            await _aio.to_thread(_flush_deferred_terminal_writes_once)
            cleaned = await _aio.to_thread(sweep_stuck_agent_tasks_once)
            if cleaned:
                log.info(f"Task sweeper: cleaned {cleaned} stuck tasks")
            # 云沙箱双向对账——任务状态错位收敛 + 孤儿沙箱回收（杀箱+归还槽位）。
            # 兜住 worker 崩溃/网络分区导致终态上报层自身失效的场景（silent timeout 现场）。
            try:
                from src.domains.runtime.engine.sandbox_orphan_sweep import (
                    sweep_sandbox_orphans_once,
                )
                _orphan = await _aio.to_thread(
                    sweep_sandbox_orphans_once,
                    cursor_factory=_sweep_cursor, commit=_commit)
                if any(_orphan.values()):
                    log.info(f"Task sweeper: orphan reconcile {_orphan}")
                    cleaned += (_orphan.get("task_desync", 0)
                                + _orphan.get("orphan_sandbox", 0))
            except Exception as e:
                log.warning(f"Task sweeper orphan reconcile failed: {e}")
            # 排队饿死收敛——queued ∧ runtime_id=0 的任务超软阈值告警一次
            # （WARN + 指标）、超硬阈值自动 cancelled，结构性空候选立即 failed；
            # 否则「无引擎可认领」的池任务只会在队列里静默堆积（生产实测 2h53m 零日志）。
            try:
                from src.domains.runtime.engine.queue_starve import sweep_queue_starved_once
                _starved = await _aio.to_thread(sweep_queue_starved_once,
                                               cursor_factory=_sweep_cursor,
                                               commit=_commit)
                if _starved:
                    log.info(f"Task sweeper: converged {_starved} starved queued task(s)")
                cleaned += _starved
            except Exception as e:
                log.warning(f"Task sweeper starved sweep failed: {e}")
            # Issue #7405：上游不可达仓的任务兜底收敛——warn 档只按仓汇总告警，
            # enforce 档经 fail_task 置 failed 并通知归属人；已终态任务不匹配（幂等）。
            try:
                from src.domains.runtime.vcs.unreachable_task_convergence import (
                    sweep_unreachable_repo_tasks_once)
                _unreach = await _aio.to_thread(sweep_unreachable_repo_tasks_once)
                if _unreach.get("failed"):
                    cleaned += int(_unreach.get("failed") or 0)
            except Exception as e:
                log.warning(f"Task sweeper unreachable-repo convergence failed: {e}")
            # Issue #6917：交付核验超时落下的待复核记录按周期复核——查到关联 PR 即结案，
            # 避免「待复核」只有写入没有闭合路径。
            try:
                from src.domains.runtime.engine.delivery_verify import (
                    recheck_pending_deliveries_once)
                _rc = await _aio.to_thread(
                    recheck_pending_deliveries_once,
                    cursor_factory=_sweep_cursor, commit=_commit,
                    limit=_PENDING_RECHECK_SWEEP_LIMIT,
                    window_hours=_PENDING_RECHECK_WINDOW_HOURS,
                    scan_limit=_PENDING_RECHECK_SCAN_LIMIT)
                if _rc:
                    log.info(f"Task sweeper: resolved {_rc} pending delivery recheck(s)")
            except Exception as e:
                log.warning(f"Task sweeper pending delivery recheck failed: {e}")
            # 等待段信号——「已派发未认领」(>900s) / 「已认领未建会话」(>600s)
            # 只告警不判死（WAITING_CLAIM_FAIL_ENABLED 默认关）；同会话串行占槽只留痕。
            try:
                from src.domains.runtime.engine.waiting_claim import sweep_waiting_claim_once
                _waiting = await _aio.to_thread(sweep_waiting_claim_once,
                                                cursor_factory=_sweep_cursor,
                                                commit=_commit)
                if _waiting:
                    log.info(f"Task sweeper: emitted {_waiting} waiting-claim signal(s)")
            except Exception as e:
                log.warning(f"Task sweeper waiting-claim sweep failed: {e}")
            _log_round("tasks", cleaned, time.time() - _t0)
        except Exception as e:
            log.warning(f"Task sweeper error: {e}")
        finally:
            await _aio.to_thread(_lock.release)
        await _aio.sleep(_SWEEP_INTERVAL)

# ── Issue 产物（docs/issue-N/*）清理预检 ─────────────────────────
# 由 weekly-10 迁入（原实现 src/domains/runtime/engine/cleanup.py）；守卫命中时保守跳过，绝不绕过。
from dataclasses import dataclass as _dc

@_dc(frozen=True)
class ArtifactScope:
    repo_key: str
    ref: str
    issue_number: object
    token: str = ""
    provider: str = ""

def precheck_issue_artifacts(scope: ArtifactScope, *,
                             targets: list | None = None,
                             scripts: dict | None = None) -> dict:
    from src.domains.runtime.vcs.guard_impact import assess_guard_impact, list_issue_artifacts

    resolved = list(targets) if targets is not None else list_issue_artifacts(
        scope.repo_key, scope.ref, scope.issue_number,
        token=scope.token, provider=scope.provider)
    if not resolved:
        return {"targets": [], "paths": [], "guard_impact": None}

    paths = [t.get("path") if isinstance(t, dict) else str(t) for t in resolved]
    impact = assess_guard_impact(scope.repo_key, scope.ref, paths,
                                 token=scope.token, provider=scope.provider,
                                 scripts=scripts)
    return {"targets": resolved, "paths": paths, "guard_impact": impact}

def clean_issue_artifacts(scope: ArtifactScope, *,
                          targets: list | None = None,
                          scripts: dict | None = None,
                          remover=None) -> dict:
    pre = precheck_issue_artifacts(scope, targets=targets, scripts=scripts)
    paths = pre["paths"]
    if not paths:
        return {"deleted": [], "skipped": []}

    impact = pre.get("guard_impact") or {}
    if impact.get("breaking"):
        log.warning(f"artifact cleanup skipped: guard scripts reference target paths "
                    f"repo={scope.repo_key} ref={scope.ref} issue={scope.issue_number} "
                    f"scripts={impact.get('scripts')}")
        return {"deleted": [], "skipped": paths, "guard_impact": impact}
    if remover is None:
        log.warning(f"artifact cleanup skipped: no remover injected "
                    f"repo={scope.repo_key} ref={scope.ref} issue={scope.issue_number}")
        return {"deleted": [], "skipped": paths, "noop": True}
    try:
        remover(pre["targets"])
    except Exception as e:
        log.warning(f"artifact cleanup remover failed repo={scope.repo_key}: {e}")
        return {"deleted": [], "skipped": paths, "error": str(e)[:200]}
    return {"deleted": paths, "skipped": []}

from dataclasses import dataclass

from datetime import datetime, timedelta, timezone

def _sweep_im_tables() -> int:
    cleaned = 0
    specs = (
        ("grape_t_channel_inbound_dedup", "created_at", 24),
        ("grape_t_channel_inbound_message", "created_at", 24),
        ("grape_t_channel_outbound_card", "created_at", 24 * 7),
    )
    now = datetime.now(timezone.utc)
    try:
        from src.kernel.session_manager import db, db_lock
        for table, col, hours in specs:
            try:
                cutoff = (now - timedelta(hours=int(hours))).strftime("%Y-%m-%d %H:%M:%S")
                with _sweep_mgmt_cursor() as c:
                    c.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))
                    n = c.rowcount or 0
                    _commit()
                cleaned += n
                if n:
                    log.info(f"sweeper: purged {n} rows from {table} (older than {hours}h)")
            except Exception as e:
                from src.kernel.db_errors import missing_schema
                if missing_schema(e):
                    log.debug(f"sweeper im-table purge skipped ({table}, no local table): {e}")
                else:
                    log.warning(f"sweeper im-table purge failed ({table}): {e}")
    except Exception as e:
        from src.kernel.db_errors import missing_schema
        if missing_schema(e):
            log.debug(f"sweeper im-table purge skipped (no local tables): {e}")
        else:
            log.warning(f"sweeper im-table purge failed: {e}")
    return cleaned

def _sweep_branch_guard_state() -> int:
    try:
        from src.domains.runtime.engine.branch_guard import prune_guard_state
        return prune_guard_state()
    except Exception as e:
        log.debug(f"sweeper branch-guard prune skipped: {e}")
        return 0

def _has_issue_state_tables() -> bool:
    try:
        with _sweep_cursor() as c:
            c.execute("SELECT 1 FROM issue_state LIMIT 1")
            c.fetchall()
            return True
    except Exception:
        return False

def sweep_events_once() -> int:
    cleaned = 0
    try:
        _has_db_tables = _has_issue_state_tables()
        # 兜底回收卡 running 僵尸事件（入队/执行失败未更新终态的历史遗留）
        if _has_db_tables:
            try:
                _rev = _reconverge_terminal_gaps_once()
                cleaned += int((_rev or {}).get("converged") or 0)
            except Exception as e:
                log.warning(f"sweeper terminal-gap reconverge skipped: {e}")
            try:
                cleaned += sweep_stuck_events_once()
            except Exception as e:
                log.warning(f"sweeper stuck-event sweep failed: {e}")
        # IM 实例心跳表只增不减（每次重启留一行）→ 周期清理 24h 前的行；
        # 注意不能放进 _has_db_tables 块（MySQL 后端该检测恒 False，实测踩过）。
        try:
            from src.domains.runtime.im.bot_lease import purge_stale_instances
            cleaned += purge_stale_instances(older_than_hours=24)
        except Exception as e:
            log.debug(f"sweeper im-instance purge skipped: {e}")
        # R9：分支守卫状态表只增不减（每分支一行），按 updated_at 做 TTL 清理。
        cleaned += _sweep_branch_guard_state()
        # A7/F4：IM 只增表（去重/入站流水/卡片台账）TTL 清理
        cleaned += _sweep_im_tables()

        from src.domains.runtime.engine import repogit
        if _has_db_tables:
            active = _active_issue_sessions()
            # 未终态任务的 cwd 一轮探测一次，逐目录删除前比对（免会话
            # 任务也能保住工作区），避免每个候选目录各查一次 DB。
            _task_dirs = _active_task_workdirs()
            # 与 sweep_once / sweep_events_loop 同口径——清理前过
            # worktree_guard 保全闸，且未推送判定以场景开发基线为对比 ref。
            _tok_cache: dict = {}

            def _tok(key: str) -> str:
                if key not in _tok_cache:
                    _tok_cache[key] = _resolve_repo_git_token(key)
                return _tok_cache[key]

            for repo_key, issue_id in _done_issues():
                num = str(issue_id or "").lstrip("#")
                if not num or num == "0":
                    continue
                for agent_type in _GIT_AGENTS:
                    if (repo_key, agent_type, num) in active:
                        continue
                    issue_dir = repogit.issue_dir_for(repo_key, agent_type, num)
                    if os.path.isdir(issue_dir):
                        try:
                            if repogit.cleanup_issue_worktree(
                                    repo_key, agent_type, num,
                                    token=_tok(repo_key),
                                    base_branch=_sweep_base_branch(repo_key),
                                    reason="event_sweep_done_issue",
                                    active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {issue_dir}: {e}")
                    # 同 Issue 多 PR 工位逐个回收（不再等 zombie TTL）。
                    for _pr in _issue_pr_numbers(repo_key, num):
                        _pr_dir = repogit.issue_dir_for(repo_key, agent_type, num,
                                                        pr_number=_pr)
                        if not os.path.isdir(_pr_dir):
                            continue
                        try:
                            if repogit.cleanup_issue_worktree(
                                    repo_key, agent_type, num,
                                    token=_tok(repo_key),
                                    base_branch=_sweep_base_branch(repo_key),
                                    reason="event_sweep_done_issue", pr_number=_pr,
                                    active_workdirs=_task_dirs):
                                cleaned += 1
                        except Exception as e:
                            log.warning(f"sweeper cleanup failed {_pr_dir}: {e}")
        # 僵尸兜底
        ttl = _ZOMBIE_TTL_DAYS * 86400
        for p in _zombie_issue_dirs(ttl):
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    guard_issue_workdir_removal, parse_issue_workdir)
                _zrk, _znum, _zag = parse_issue_workdir(p)
                if not guard_issue_workdir_removal(p, reason="zombie_ttl",
                                                   token=_resolve_repo_git_token(_zrk),
                                                   skip_if_dirty=True):
                    continue
                shutil.rmtree(p, ignore_errors=True)
                cleaned += 1
                if not os.path.exists(p):
                    _clear_deferred_reset_for_removed_workdir(p)
            except Exception as e:
                log.warning(f"sweeper zombie cleanup failed {p}: {e}")
        # chat / feishu / vod / history 目录 TTL 清理
        session_ttl = _SESSION_DIR_TTL_DAYS * 86400
        session_cleaned = 0
        for p in _stale_session_dirs(session_ttl):
            try:
                shutil.rmtree(p, ignore_errors=True)
                session_cleaned += 1
            except Exception as e:
                log.warning(f"sweeper session dir cleanup failed {p}: {e}")
        if session_cleaned:
            log.info(f"sweeper cleaned {session_cleaned} stale session dir(s)")
            cleaned += session_cleaned
        # /tmp 全局兜底清理（见 sweep_once 注释）
        tmp_cleaned = _sweep_tmp_residuals()
        if tmp_cleaned:
            log.info(f"sweeper cleaned {tmp_cleaned} /tmp residual dir(s)/file(s)")
            cleaned += tmp_cleaned
        # workspace repo 级别清理：project-info/codebase 目录堆积
        ws_cleaned = _sweep_stale_workspace_repos()
        if ws_cleaned:
            log.info(f"sweeper cleaned {ws_cleaned} stale workspace repo dir(s)")
            cleaned += ws_cleaned
        if cleaned:
            log.info(f"event sweeper cleaned {cleaned} item(s)")
        return cleaned
    except Exception as e:
        log.warning(f"sweep_events_once failed: {e}")
        return 0

def sweep_tasks_once() -> int:
    cleaned = 0
    # 僵死回收前先补写被写锁挡下的终态。
    _flush_deferred_terminal_writes_once()
    try:
        cleaned += sweep_stuck_agent_tasks_once()
    except Exception as e:
        log.warning(f"sweeper stuck-task sweep failed: {e}")
    # 排队饿死收敛（与 sweep_tasks_loop 同口径，供单次调用方复用）
    try:
        from src.domains.runtime.engine.queue_starve import sweep_queue_starved_once
        cleaned += sweep_queue_starved_once(cursor_factory=_sweep_cursor, commit=_commit)
    except Exception as e:
        log.warning(f"sweeper starved-task sweep failed: {e}")
    # Issue #7405：上游不可达仓的任务兜底收敛（与 sweep_tasks_loop 同口径）。
    try:
        from src.domains.runtime.vcs.unreachable_task_convergence import (
            sweep_unreachable_repo_tasks_once)
        cleaned += int(sweep_unreachable_repo_tasks_once().get("failed") or 0)
    except Exception as e:
        log.warning(f"sweeper unreachable-repo convergence failed: {e}")
    # Issue #6917：待复核记录周期复核结案（与 sweep_tasks_loop 同口径）。
    try:
        from src.domains.runtime.engine.delivery_verify import (
            recheck_pending_deliveries_once)
        cleaned += recheck_pending_deliveries_once(
            cursor_factory=_sweep_cursor, commit=_commit,
            limit=_PENDING_RECHECK_SWEEP_LIMIT,
            window_hours=_PENDING_RECHECK_WINDOW_HOURS,
            scan_limit=_PENDING_RECHECK_SCAN_LIMIT)
    except Exception as e:
        log.warning(f"sweeper pending delivery recheck failed: {e}")
    # 等待段信号（waiting_claim / claimed_no_session），只告警不判死。
    try:
        from src.domains.runtime.engine.waiting_claim import sweep_waiting_claim_once
        _waiting = sweep_waiting_claim_once(cursor_factory=_sweep_cursor, commit=_commit)
        if _waiting:
            log.info(f"sweeper emitted {_waiting} waiting-claim signal(s)")
    except Exception as e:
        log.warning(f"sweeper waiting-claim sweep failed: {e}")
    return cleaned
