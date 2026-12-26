"""机器健康度评估模块（Issue #134 / #133 / #135 Spec）。

基于任务中心 DB 的历史执行记录，按滑动窗口（近 7 天）计算 per-machine：
- 总任务数、失败数、失败率
- 连续失败次数（consecutive_failures）
- 健康分（0-100，越高越健康）

健康分 = round(100 * (1 - failure_rate * 0.5)) - consecutive_failure_penalty
  - failure_rate = failed / total（total=0 且心跳正常时返回满分 100）
    （失败率权重 0.5：给引擎试错空间）
  - consecutive_failure_penalty = consecutive_failures * 15（每次扣 15，不设上限，
    小于 0 时整体 clamp 为 0；连挂 3 次即到 30 分临界、5 次归 0）
  - 最终 clamp 到 [0, 100]

Issue #135 心跳因素（优先于失败率计算）：
  - 引擎最近无心跳（agent_runtimes.last_seen_at 超时或为 NULL）→ 健康分 = 0
  - 心跳正常 → 按原失败率公式计算
  - 心跳阈值 _HEARTBEAT_STALE_SECONDS（默认 300s，env HEALTH_HEARTBEAT_STALE_SECONDS 可调）

设计决策：
- DB 持久化（runtime_health_scores 表）+ 内存缓存（60s TTL）
- 派发链路作为增强层调用 get_health_scores / filter_healthy / best_fallback
- 不改变广播协议/任务分发语义/A2A 事件流转

及时性保障（Issue #85）：
- 即时登记：任务终态时 record_task_completion 立刻重新计算并写入 DB（不等定时刷新）
- 定时刷新：后台线程每 5 分钟对所有引擎 force_refresh，覆盖离线引擎无任务事件触发的场景
- 双重机制确保失联引擎的健康分在 5 分钟内从 100 降至 0
"""
import json
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import NamedTuple

from src.kernel.config import log
from src.kernel.lock_instrument import lock_owner
from src.domains.runtime.engine.finish_reason import counts_as_success
# Issue #4888 / PR #2481 复审（Nit）：沙箱平台 probe 证据口径的单一来源。
# sandbox_resource 模块级只依赖 kernel.config（对 health_scorer 的引用在函数内惰性
# 导入），因此这里方向不构成模块级环（check-arch R5）。
from src.domains.runtime.engine.sandbox_resource import (
    PROBE_EVIDENCE_TTL_SECONDS as PROBE_EVIDENCE_TTL_SECONDS_SHARED,
)
# Issue #7470：并发占用的唯一判据与状态值登记在 health，健康分级只引用，不另持字面量。
from src.domains.runtime.engine.health import (
    PROBE_CONCURRENT_STATUS as _PROBE_CONCURRENT_STATUS,
    is_concurrent_occupied as _is_concurrent_occupied,
)
from src.domains.runtime.engine import obs_counter as _obs_counter_mod

# ===== 配置（可环境变量调优）=====

# Issue #6831：统计口径单一来源。machine_health_detail 要把「窗口/计入终态/
# 排除类别」原样回带给调用方，路由不得另写字面量；快照 SQL 与聚合也引用这里。
_COUNTED_STATUSES = ("completed", "failed", "cancelled", "timeout_failed")
_EXCLUDED_FAILURE_CATEGORIES = ("sandbox_resource",)

_WINDOW_DAYS = int(os.environ.get("HEALTH_WINDOW_DAYS", "7"))
_CACHE_TTL = int(os.environ.get("HEALTH_CACHE_TTL", "60"))
# 健康分硬阈值：低于此值的机器在派发候选筛选阶段被过滤
_HEALTH_THRESHOLD = int(os.environ.get("HEALTH_SCORE_THRESHOLD", "30"))
# 连续失败上限：超过此值直接视为不健康（无需等失败率累积）
_MAX_CONSECUTIVE_FAILURES = int(os.environ.get("HEALTH_MAX_CONSECUTIVE_FAILURES", "5"))
# 心跳超时阈值（秒）：last_seen_at 超过此值或为 NULL → 引擎失联，健康分强制 0。
# 与 engine_select._RUNTIME_STALE_SECONDS / health.py 5min 判定保持一致。
_HEARTBEAT_STALE_SECONDS = int(os.environ.get("HEALTH_HEARTBEAT_STALE_SECONDS", "100"))
# Issue #3969：显式「连续 ≥N 个心跳间隔才判离线」口径。worker 心跳默认 15s（env
# RUNTIME_HEARTBEAT_INTERVAL）；单次 502 会被客户端退避重试覆盖，不应判离线，只有
# 连续错过 N 个间隔才算失联。实际阈值 = max(静态阈值, interval × N)，默认
# max(100, 15×3)=100 保持现网行为不变。
_HEARTBEAT_INTERVAL_SECONDS = float(os.environ.get("RUNTIME_HEARTBEAT_INTERVAL", "15"))
_HEARTBEAT_MISSES_THRESHOLD = int(os.environ.get("HEALTH_HEARTBEAT_MISSES_THRESHOLD", "3"))
# Issue #7470：探活单次/瞬时失败（启动并发占用、一次超时）不等于引擎不可用。
# probe_fail_count 未达此数时只标 degraded 并保留原分；达到后视为结构性失败置 0。
# 默认 2 与心跳落库 probe_fail_count+1>=2 → healthy=0 同尺。
_HEARTBEAT_PROBE_TRANSIENT_FAILS = int(os.environ.get(
    "HEALTH_PROBE_TRANSIENT_FAILS", "2"))


def _heartbeat_stale_threshold() -> int:
    """心跳失联阈值（秒）：`max(HEALTH_HEARTBEAT_STALE_SECONDS, interval × misses)`。

    每次调用读取 env，便于测试与按部署调参；默认 100s 与 engine_select / health.py
    的 `RUNTIME_STALE_SECONDS=100` 对齐。
    """
    try:
        stale = int(os.environ.get("HEALTH_HEARTBEAT_STALE_SECONDS", str(_HEARTBEAT_STALE_SECONDS)))
    except (TypeError, ValueError):
        stale = _HEARTBEAT_STALE_SECONDS
    try:
        interval = float(os.environ.get("RUNTIME_HEARTBEAT_INTERVAL", str(_HEARTBEAT_INTERVAL_SECONDS)))
    except (TypeError, ValueError):
        interval = _HEARTBEAT_INTERVAL_SECONDS
    try:
        misses = int(os.environ.get("HEALTH_HEARTBEAT_MISSES_THRESHOLD", str(_HEARTBEAT_MISSES_THRESHOLD)))
    except (TypeError, ValueError):
        misses = _HEARTBEAT_MISSES_THRESHOLD
    return int(max(stale, interval * max(1, misses)))
# 小样本保护阈值（issue #439）：窗口内任务总数 < N 时豁免连败惩罚、失败率按
# failed/N 稀释——低样本引擎单次失败不再打入拒派区（旧逻辑 total=1/failed=1
# → 0 分 → claim_by_tag 拒派死锁）。
_MIN_SAMPLES = int(os.environ.get("HEALTH_MIN_SAMPLES", "5"))
# 失败衰减窗口（小时，Issue #498）：窗口内无新失败时 consecutive_failures 清零、
# 失败不再计入健康分有效口径（failed_effective）——探活/心跳正常 + 无新失败 →
# 异常标记自动消除、健康分回升（自愈）。默认 72h，env HEALTH_FAILURE_DECAY_HOURS 可调。
_FAILURE_DECAY_HOURS = float(os.environ.get("HEALTH_FAILURE_DECAY_HOURS", "72"))

_SNAPSHOT_PAGE_SIZE = int(os.environ.get("HEALTH_SNAPSHOT_PAGE_SIZE", "500"))

# ===== 内存缓存 =====

_cache: dict = {}  # {runtime_id: {"score": int, "data": dict, "expires": float}}
_cache_lock = threading.Lock()


def _db():
    """本表域（agent_runtimes / agent_tasks 归 runtime）：分库模式走 runtime owner 连接。"""
    from src.kernel.owner_db import owner_db
    return owner_db("runtime")


def _score_db():
    """健康分表 runtime_health_scores 归 insight 域。"""
    from src.kernel.owner_db import owner_db
    return owner_db("insight")


def _lock():
    from src.kernel.owner_db import owner_lock
    return owner_lock("runtime")


# ===== Issue #6808：runtime_health_scores 缺列告警去重（进程内每列只发一次）=====
# 缺列态下 read_score 每请求抛 1054，若无条件 WARNING 会每请求刷一条（mgmt 实测
# 3087 条/1h、覆盖 199 个 runtime）；改为按 (table, column) 去重，读路径一条 ERROR、
# 写路径降级分支一条 WARNING，其余重复失败只 log.debug。
_HEALTH_SCORES_TABLE = "runtime_health_scores"
# read_score SELECT / _persist_score INSERT 引用的表列（只探清单内列，不做全库扫描）。
_HEALTH_SCORES_COLUMNS = (
    "health_score", "total_tasks", "failed_tasks", "completed_tasks",
    "consecutive_failures", "failure_rate", "last_status", "window_days",
    "updated_at", "failed_tasks_effective", "last_failure_at", "zero_delivery_tasks",
)
_COLUMN_ALARM_REMEDIATION = (
    "确认迁移 202612150004 已盖章（grape_t_schema_migrations）"
    "并执行 python3 scripts/domain_view_freshness.py --repair 重建跨域视图")
_column_alarms: set[tuple[str, str]] = set()
_column_alarm_lock = threading.Lock()


def _reset_column_alarm() -> None:
    """清空缺列告警去重态（供单测断言「两次失败 → 只 1 条日志」）。"""
    global _legacy_read_until
    with _column_alarm_lock:
        _column_alarms.clear()
    with _legacy_read_lock:
        _legacy_read_until = 0.0


def _alarm_missing_columns(level: str, context: str) -> list:
    """逐列定位缺失列并按列名只告警一次；返回缺失列清单（空 = 异常另有原因）。"""
    from src.domains.runtime import schema_probe

    try:
        c = _db().cursor()
        missing = [col for col in _HEALTH_SCORES_COLUMNS
                   if not schema_probe.column_exists(c, _HEALTH_SCORES_TABLE, col)]
    except Exception as e:
        log.debug(f"health_scorer: 缺列探测失败（{context}）: {e}")
        return []
    for col in missing:
        key = (_HEALTH_SCORES_TABLE, col)
        with _column_alarm_lock:
            if key in _column_alarms:
                log.debug(f"health_scorer: {_HEALTH_SCORES_TABLE} 缺列 {col}（已告警，仍降级: {context}）")
                continue
            _column_alarms.add(key)
        getattr(log, level)(
            f"health_scorer: {_HEALTH_SCORES_TABLE} 缺列 {col}，{context}"
            f"（remediation: {_COLUMN_ALARM_REMEDIATION}）")
    return missing


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _window_start() -> str:
    """滑动窗口起始时间（ISO 格式，近 N 天）。"""
    return (_utcnow() - timedelta(days=_WINDOW_DAYS)).isoformat()


def _decay_start() -> str:
    """Issue #498: 失败衰减窗口起点（T 格式纯 UTC 字面量，近 N 小时）。

    与 agent_tasks.completed_at（TEXT，Python isoformat 写入的 T 格式存量）
    同格式字符串比较，复用 _to_sql_utc 的口径（见其注释中的两次实测踩坑）。
    """
    return _to_sql_utc((_utcnow() - timedelta(hours=_FAILURE_DECAY_HOURS)).isoformat())


def _effective_window_start(runtime_id: int) -> str:
    """Issue-P2: 实际统计窗口起点 = max(健康分重置时间戳, 7天前)。

    管理员通过 health-reset 接口写入 agent_runtimes.health_reset_at 赦免点：
    - 重置时间戳晚于 7 天前 → 从重置点开始统计（重置前的 failed 被赦免）
    - 重置时间戳早于 7 天前（重置已滚出窗口）→ 回到普通 7 天窗口，赦免自动失效
    - 从未重置 → 普通 7 天窗口
    交集语义：两个区间取更晚的起点，无需任何清理逻辑。
    """
    window = _window_start()
    reset_at = ""
    try:
        with _lock():
            c = _db().cursor()
            c.execute("SELECT health_reset_at FROM agent_runtimes WHERE id=?",
                      (runtime_id,))
            row = c.fetchone()
            reset_at = (row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"health_scorer: fetch health_reset_at failed for runtime={runtime_id}: {e}")
        return window
    if not reset_at:
        return window
    # 与 7 天窗口起点按「时间」比较（不再按字符串比较：精度/格式差异会误判，
    # 例如 '...:42+00:00' vs '...:42.916425+00:00' 的字典序会把同秒判反）
    try:
        ts = datetime.fromisoformat(reset_at)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        win_dt = datetime.fromisoformat(window)
        if win_dt.tzinfo is None:
            win_dt = win_dt.replace(tzinfo=timezone.utc)
        return ts.isoformat() if ts > win_dt else window
    except Exception:
        return window


_SQL_DT_FMT = "%Y-%m-%dT%H:%M:%S"


def _to_sql_utc(ts) -> str:
    """把时间戳规范成与 agent_tasks 时间列存量一致的 T 分隔字面量（UTC、秒精度，
    'YYYY-MM-DDTHH:MM:SS'）。

    格式演进（两次实测踩坑，Issue #428）：
    1. 最初：直接传带时区偏移的 ISO 串（...T07:49:24+00:00）。MySQL 把该串按
       「会话时区」解释，实测被抬高 8 小时（CAST('2026-10-21T07:49:24+00:00' AS
       DATETIME) = 2026-10-21 15:49:25）→ 窗口起点落到未来，重置后 8 小时内的
       新失败全部落在窗口之外 → 赦免期退化成"免疫期"。2026-10-21 修复引入秒级
       纯 UTC 规范，方向正确。
    2. 但当时输出成了空格分隔（'YYYY-MM-DD HH:MM:SS'）。agent_tasks.created_at /
       completed_at 是 **TEXT 列**，由 Python `datetime.now(timezone.utc).isoformat()`
       写入，存量全是 T 分隔 ISO（'2026-10-22T05:52:42.090948+00:00'）。SQL
       `created_at >= ?` 是逐字节字符串比较：日期前 10 位相同时第 11 位
       T(0x54) > 空格(0x20) → **重置点同日的旧失败被误判入窗，赦免失效**
       （MySQL 实测 '2026-10-22T05:52:42' >= '2026-10-22 06:21:32' 为真）。
       首次重置生效（当时无同日旧失败）、二次失效的现象即由此而来。
    3. 本修复（Issue #428）：输出改为 T 分隔纯 UTC 'YYYY-MM-DDTHH:MM:SS'——
       与存量数据同格式，字符串比较/排序两侧自然对齐；无时区偏移后缀，不会再被
       MySQL 按会话时区抬高。治本方案（时间列迁移 DATETIME）另行评估。

    性能：只在每次统计前转换一次（两次查询共用一个常量参数），
    **不在 SQL 里对列做任何函数运算** → idx_tasks_runtime_status(runtime_id,status)
    照旧可用；快路径是纯字符串切片，无 datetime 解析开销。

    精度语义：窗口取秒精度；与重置点同一秒内产生的失败（存量带微秒/偏移后缀，
    前缀相同串更长 → 字典序更大）按"发生在重置之后"计入（保守方向——宁可计
    失败，也不制造免疫期）。
    """
    if isinstance(ts, datetime):
        dt = ts
    else:
        s = (ts or "").strip()
        if not s:
            return ""
        body = s
        if body.endswith("Z"):
            body = body[:-1]
        elif body.endswith(("+00:00", "-00:00")):
            body = body[:-6]
        # 快路径：'YYYY-MM-DDTHH:MM:SS' 或带小数秒（偏移已剥掉）→ 直接切片（保留 T）
        if len(body) >= 19 and body[10] == "T":
            tail = body[19:]
            if tail == "" or tail.startswith("."):
                return body[:19]
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime(_SQL_DT_FMT)


# ===== 核心计算 =====

def _consecutive_failure_penalty(consecutive_failures: "int | Decimal | None") -> int:
    """连续失败惩罚（2026-10-23 试错友好口径）：每次 -15，不设上限（由整体 clamp 到 0 兜底）。

    配合失败率权重 0.5（基础分最高 75）：连挂 3 次即到 30 分临界，
    连挂 5 次归 0；失败率越低的引擎基础分越高，能扛更多次连续失败。

    入口归一化（2026-10-23 Decimal 崩溃修复）：MySQL 后端 SUM()/COUNT(*) 返回
    decimal.Decimal，先 int(or 0) 归一，None 语义保留为 0。
    """
    n = int(consecutive_failures or 0)
    if n <= 0:
        return 0
    return n * 15


def _compute_health_score(total: "int | Decimal | None", failed: "int | Decimal | None",
                          consecutive_failures: "int | Decimal | None") -> int:
    """根据任务统计计算健康分（0-100）。

    - total=0 → 100（无历史数据，默认健康）
    - failure_rate = failed / total
    - 健康分 = round(100 * (1 - failure_rate * 0.5)) - consecutive_failures * 15
      （失败率权重 0.5：给引擎试错空间——挂掉一半任务仍有 50 基础分；
       连续失败惩罚每次 -15、不设上限：连挂 3 次即到 30 分临界、
       5 次归 0；总分小于 0 时 clamp 为 0）
    - clamp [0, 100]

    issue #439 小样本保护：0 < total < _MIN_SAMPLES 时——
    - 失败率稀释为 failed / _MIN_SAMPLES 再按 0.5 权重计分
      （单次失败 total=1 → 90 分，不再直接打入低分区）
    - 连败惩罚豁免（样本不足时连败不构成统计显著性）
    样本数达到 N 后恢复原公式（原行为不回归）。

    入口归一化（2026-10-23 Decimal 崩溃修复）：本函数被多处调用（健康分重置、
    管理台展示等），调用方可能直接传 MySQL SUM()/COUNT() 返回的 Decimal 或
    None——本函数自身容错（而非只靠 _fetch_task_stats 一处归一化）才是结构性
    修法。归一化放在 total<=0 提前返回之后，提前返回分支自己兜 None。
    """
    if int(total or 0) <= 0:
        return 100
    total = int(total or 0)
    failed = int(failed or 0)
    consecutive_failures = int(consecutive_failures or 0)
    if total < _MIN_SAMPLES:
        failure_rate = failed / _MIN_SAMPLES
        penalty = 0
    else:
        failure_rate = failed / total if total > 0 else 0.0
        penalty = _consecutive_failure_penalty(consecutive_failures)
    base_score = round(100 * (1 - failure_rate * 0.5))
    score = base_score - penalty
    return max(0, min(100, score))


def _snapshot_read_lock():
    """快照读的锁选择：MySQL 每线程连接可无锁读；SQLite 单连接仍需串行。

    Issue #3927：refactor 后聚合在锁外，快照 SELECT 在 MySQL 亦可脱离进程级锁，
    从而把 refresh 的单引擎临界区压到健康分写回的一次短 UPDATE。
    """
    try:
        from src.kernel.session_manager import _is_mysql_backend
        if _is_mysql_backend():
            from contextlib import nullcontext
            return nullcontext()
    except Exception as _e:  # noqa: BLE001 - 探测失败按 SQLite 保守处理
        log.debug(f"health_scorer: mysql backend probe failed, fall back to sqlite: {_e}")
    return _lock()


class _TaskStatsRow(NamedTuple):
    status: object
    completed_at: object
    exit_code: object = None
    failure_category: str = ""
    task_id: object = ""
    result_text: object = ""
    errors: object = None


def _normalize_task_row(raw) -> _TaskStatsRow:
    if isinstance(raw, _TaskStatsRow):
        return raw
    it = iter(raw)
    status = next(it, "")
    completed_at = next(it, "")
    exit_code = next(it, None)
    category = next(it, "")
    task_id = next(it, "")
    result_text = next(it, "")
    errors = next(it, None)
    return _TaskStatsRow(
        status=status,
        completed_at=completed_at,
        exit_code=exit_code,
        failure_category=str(category or ""),
        task_id=task_id if task_id is not None else "",
        result_text=result_text if result_text is not None else "",
        errors=errors,
    )


def _task_row_from_mapping(data: dict) -> _TaskStatsRow:
    return _TaskStatsRow(
        status=data.get("status"),
        completed_at=data.get("completed_at"),
        exit_code=data.get("exit_code"),
        failure_category=data.get("failure_category") or "",
        task_id=(data.get("id") if data.get("id") is not None else ""),
        result_text=(data.get("result_text")
                     if data.get("result_text") is not None else ""),
        errors=data.get("errors"),
    )


def _snapshot_index_hint() -> str:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        if _is_mysql_backend():
            return " FORCE INDEX (idx_tasks_status_completed_id)"
    except Exception:
        return ""
    return ""


def _query_snapshot_page(cols: list, runtime_id: int, window: str, status: str,
                         cursor, null_phase: bool) -> list:
    where = "WHERE status=? AND runtime_id=? AND created_at >= ? "
    params: list = [status, runtime_id, window]
    if null_phase:
        where += "AND completed_at IS NULL "
        if cursor is not None:
            where += "AND id < ? "
            params.append(cursor[1])
        order = "ORDER BY id DESC LIMIT ?"
    else:
        where += "AND completed_at IS NOT NULL "
        if cursor is not None:
            where += ("AND (completed_at < ? OR (completed_at = ? AND id < ?)) ")
            params.extend([cursor[0], cursor[0], cursor[1]])
        order = "ORDER BY completed_at DESC, id DESC LIMIT ?"
    params.append(_SNAPSHOT_PAGE_SIZE)
    sql = ("SELECT " + ", ".join(cols) + " FROM agent_tasks" +
           _snapshot_index_hint() + " " + where + order)
    with _snapshot_read_lock():
        c = _db().cursor()
        c.execute(sql, params)
        return [_task_row_from_mapping(dict(zip(cols, row)))
                for row in list(c.fetchall() or [])]


def _collect_status_rows(cols: list, runtime_id: int, window: str,
                         status: str) -> list:
    collected: list = []
    for null_phase in (False, True):
        cursor = None
        while True:
            page = _query_snapshot_page(cols, runtime_id, window, status,
                                        cursor, null_phase)
            collected.extend(page)
            if len(page) < _SNAPSHOT_PAGE_SIZE:
                break
            last = page[-1]
            cursor = (last.completed_at, last.task_id)
    return collected


def _snapshot_order_key(row: _TaskStatsRow) -> tuple:
    return (row.completed_at is not None,
            str(row.completed_at or ""),
            str(row.task_id or ""))


def _snapshot_task_rows(runtime_id: int, window: str) -> tuple[list, str, int]:
    """Issue #3927：短锁快照读——只取行，不做聚合。

    取窗口内终态行 + 最近一条状态 + 零有效交付计数（Issue #6405 独立维度），
    聚合计算在 `_aggregate_task_rows` 里锁外完成，避免 COUNT/SUM 大扫描 +
    逐行判断占用进程级 `_lock()`。MySQL 下快照读整体不持进程锁。
    异常时返回空快照。

    Issue #6818：终态行按单 status 走既有 idx_tasks_status_completed_id
    (status, completed_at, id) 键集分页（completed_at 非空键集 + 空值按 id 键集），
    每页独立进出快照锁（SQLite 单连接串行段按页截断），不引入新索引；聚合口径不变，
    `_aggregate_task_rows` 逐行判断不动。
    """
    rows: list = []
    last_status = ""
    zero_delivery = 0
    try:
        from src.domains.runtime.engine.result_validity import zero_delivery_categories
        zero_categories = zero_delivery_categories()
        base_cols = ("status", "completed_at", "exit_code")
        optional_cols = ("failure_category", "id", "result_text", "errors")
        from src.domains.runtime.schema_probe import available_columns
        with lock_owner(f"health:stats:{runtime_id}"):
            with _snapshot_read_lock():
                probe_cursor = _db().cursor()
                cols = list(base_cols) + available_columns(
                    probe_cursor, "agent_tasks", optional_cols)
            for status in _COUNTED_STATUSES:
                rows.extend(_collect_status_rows(cols, runtime_id, window, status))
            rows.sort(key=_snapshot_order_key, reverse=True)
            with _snapshot_read_lock():
                c = _db().cursor()
                c.execute(
                    "SELECT status FROM agent_tasks "
                    "WHERE runtime_id=? ORDER BY completed_at DESC LIMIT 1",
                    (runtime_id,))
                last = c.fetchone()
                if last:
                    last_status = last[0] or ""
                try:
                    placeholders = ",".join("?" for _ in zero_categories)
                    c.execute(
                        "SELECT COUNT(*) FROM agent_tasks "
                        "WHERE runtime_id=? AND created_at >= ? "
                        f"AND failure_category IN ({placeholders})",
                        (runtime_id, window, *zero_categories))
                    row = c.fetchone()
                    zero_delivery = int(row[0] or 0) if row else 0
                except Exception:
                    zero_delivery = 0
    except Exception as e:
        log.warning(f"health_scorer: snapshot_task_rows failed for runtime={runtime_id}: {e}")
        return [], "", 0
    return rows, last_status, zero_delivery


def _aggregate_task_rows(rows: list, decay: str, last_status: str = "",
                         zero_delivery: int = 0) -> dict:
    """Issue #3927：锁外聚合（纯函数，便于单测/无锁调用）。

    口径与原 SQL 聚合一致：
    - total/failed/completed 来自窗口内终态行；
    - failed_effective 按 completed_at ≥ 衰减窗口起点（None 不计）；
    - consecutive_failures 从最近一条终态倒序，遇到非 failed 即停；最近失败
      已滚出衰减窗口 → 清零（Issue #498 自愈）。
    - Issue #4848：平台侧拒绝行（failure_category='sandbox_resource'，由 #4888 在
      失败入口/历史订正处标记）单列 failed_platform 计数——既不计入引擎失败预算，
      也保持「平台拒绝 vs 引擎自因」可观测；last_self_failure_at 供沙箱引擎自动
      复位判定「近 N 分钟无自因失败」。
    """
    total = 0
    failed = 0
    completed = 0
    failed_effective = 0
    failed_platform = 0
    failed_platform_effective = 0
    consec = 0
    last_failure_at = ""
    last_failure_task_id = ""
    last_self_failure_at = ""

    def _is_failed(row):
        if row.status in ("failed", "timeout_failed"):
            return True
        if row.status == "completed":
            failure_info = ({"finish_reason": row.failure_category}
                            if row.failure_category else None)
            return not counts_as_success(
                status=row.status, exit_code=row.exit_code, errors=row.errors,
                result=row.result_text or "", failure_info=failure_info)
        return False

    from src.domains.runtime.engine.health import parse_dt
    _rows = []
    for raw in rows:
        row = _normalize_task_row(raw)
        _rows.append(row)
        if row.failure_category in _EXCLUDED_FAILURE_CATEGORIES:
            failed_platform += 1
            if row.completed_at and row.completed_at >= decay:
                failed_platform_effective += 1
            continue
        total += 1
        if _is_failed(row):
            failed += 1
            if row.completed_at and row.completed_at >= decay:
                failed_effective += 1
            if row.completed_at:
                _ca_ts = parse_dt(row.completed_at)
                _ls_ts = parse_dt(last_self_failure_at) if last_self_failure_at else None
                if _ca_ts is not None and (_ls_ts is None or _ca_ts > _ls_ts):
                    last_self_failure_at = row.completed_at
        elif row.status == "completed":
            completed += 1
    for idx, row in enumerate(_rows):
        if idx >= 50:
            break
        if row.failure_category in _EXCLUDED_FAILURE_CATEGORIES:
            continue
        if _is_failed(row):
            if not last_failure_at and row.completed_at:
                last_failure_at = row.completed_at
                last_failure_task_id = row.task_id
            consec += 1
        else:
            break
    if last_failure_at:
        from src.domains.runtime.engine.health import parse_dt
        ts = parse_dt(last_failure_at)
        if ts is not None and (time.time() - ts) > _FAILURE_DECAY_HOURS * 3600:
            consec = 0
    return {
        "total": total,
        "failed": failed,
        "completed": completed,
        "failed_effective": failed_effective,
        # Issue #4848：平台侧拒绝（沙箱限流/资源）单独计数，不混入 failed。
        "failed_platform": failed_platform,
        "failed_platform_effective": failed_platform_effective,
        "consecutive_failures": consec,
        "last_failure_at": last_failure_at,
        "last_failure_task_id": last_failure_task_id,
        "last_self_failure_at": last_self_failure_at,
        "last_status": last_status or "",
        # Issue #6405：零有效交付计数（独立维度，不参与健康分公式）。
        "zero_delivery": int(zero_delivery or 0),
    }


def _fetch_task_stats(runtime_id: int) -> dict:
    """从 agent_tasks 表查询近 N 天的任务执行统计。

    返回 {total, failed, completed, consecutive_failures, last_status}
    Issue-P2: 窗口起点走 _effective_window_start（含健康分重置赦免，交集语义）。
    2026-10-21 修复：窗口起点先经 _to_sql_utc 规范成纯 UTC 字面量再参与比较
    （带时区偏移的 ISO 串会被 MySQL 按会话时区误解释、抬高 8 小时，见 _to_sql_utc 注释）。
    2026-10-22 修复（Issue #428）：窗口字面量为 T 分隔 'YYYY-MM-DDTHH:MM:SS'，
    与 agent_tasks 时间列（TEXT，Python isoformat 写入的 T 格式 ISO 存量）同格式——
    `created_at >= ?` 字符串比较与 `ORDER BY completed_at DESC` 排序两侧口径一致
    （空格格式会在同日第 11 位 T(0x54) vs 空格(0x20) 上误判，赦免失效）。

    Issue #3927：改为「短锁快照读 + 锁外聚合」，单引擎临界区只覆盖快照 SELECT，
    聚合（COUNT/SUM 等价计算）移出进程级全局锁，避免与 complete 终态写互堵。

    Issue #498 失败衰减（自愈）：
    - failed_effective：completed_at ≥ 衰减窗口起点的失败数（老失败不计入健康分）
    - last_failure_at：最近一次失败时间（排障透出）
    - 最近失败已滚出衰减窗口 → consecutive_failures 清零（无新失败不长期判异常）

    Issue #4848：failed_platform（平台侧拒绝，failure_category='sandbox_resource'）
    与 last_self_failure_at（最近一次自因失败）随统计返回，供自动复位与双维度展示。
    """
    window = _to_sql_utc(_effective_window_start(runtime_id))
    decay = _decay_start()
    rows, last_status, zero_delivery = _snapshot_task_rows(runtime_id, window)
    stats = _aggregate_task_rows(rows, decay, last_status=last_status,
                                 zero_delivery=zero_delivery)
    # Issue #6831：透出本次实际使用的统计窗口起点（含重置赦免），供详情回带口径。
    stats["window_start"] = window
    return stats


def _heartbeat_state(runtime_id: int) -> dict:
    """查询 agent_runtimes 的可达性分级（心跳 + 状态 + 探活；Issue #135 / #5126 / #7470）。

    返回 {"alive": bool, "state": "online"|"degraded"|"offline", "reason": str}：
    - `heartbeat_expired`：远端 last_seen 超过阈值（默认 max(100s, 15s×3)）→ 真离线，健康分置 0。
    - `probe_transient`：心跳新鲜、探活单次失败（probe_fail_count 未达阈值）→ 瞬时不可达，
      alive=True 保留原分。
    - `concurrent_occupied`：探活失败原因是启动期并发占用 → 降级保留原分。
    - `heartbeat_lost` / `probe_failed`：status 非在线、healthy≠1 或结构性探活失败 → 离线。
    - `online`：可达。

    本机 direct 引擎（credential_id=0）的 last_seen_at 只由 local probe 每 600s 刷新，
    不按远端心跳阈值判死；6 列以上行按 installed+healthy 真值判定（探活瞬时失败降级），
    3 列旧库回退保留 status==online 口径。远端沿用 `health.is_engine_reachable` 的
    status/healthy/last_seen 口径，并把探活失败按瞬时/结构性分流。
    """
    from src.domains.runtime.engine.health import (
        PROBE_FAILURE_STATUSES,
        parse_dt,
    )
    try:
        with _lock():
            c = _db().cursor()
            try:
                c.execute(
                    "SELECT credential_id, status, last_seen_at, healthy, installed, "
                    "probe_status, COALESCE(probe_fail_count,0), "
                    "COALESCE(probe_reason,''), COALESCE(probe_error,'') "
                    "FROM agent_runtimes WHERE id=?",
                    (runtime_id,))
            except Exception:
                try:
                    c.execute(
                        "SELECT credential_id, status, last_seen_at, healthy, installed, "
                        "probe_status FROM agent_runtimes WHERE id=?",
                        (runtime_id,))
                except Exception:
                    c.execute(
                        "SELECT credential_id, status, last_seen_at "
                        "FROM agent_runtimes WHERE id=?",
                        (runtime_id,))
            row = c.fetchone()
        if not row:
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        credential_id = row[0] or 0
        status = (row[1] or "") if row[1] is not None else ""
        last_seen_at = row[2]
        if len(row) > 3:
            healthy = row[3]
            installed = row[4] if len(row) > 4 else None
            probe_status = row[5] if len(row) > 5 else None
        else:
            healthy, installed, probe_status = 1, None, None
        # 探活失败计数/原因：旧库或缺列 → None 表示「不可知」，按结构性失败处理，
        # 保持 #5126 的「探活失败优先于心跳」语义不被旧库降级悄悄放宽。
        probe_fail_count = row[6] if len(row) > 6 else None
        probe_reason = (row[7] or "") if len(row) > 7 else ""
        probe_error = (row[8] or "") if len(row) > 8 else ""
        probe_status_norm = (probe_status or "").strip().lower()
        concurrent = _is_concurrent_occupied(probe_status_norm, probe_reason, probe_error)
        probe_failed = probe_status_norm in PROBE_FAILURE_STATUSES or concurrent
        if probe_fail_count is None:
            transient = False
        else:
            transient = (probe_failed and not concurrent
                         and int(probe_fail_count) < _HEARTBEAT_PROBE_TRANSIENT_FAILS)

        def _degraded(reason: str) -> dict:
            return {"alive": True, "state": "degraded", "reason": reason}

        if credential_id == 0:
            # 本机直连：status 由 local probe 维护（失败也写 online），真值看 installed/healthy。
            if len(row) <= 3:
                ok = status == "online"
                return {"alive": ok, "state": "online" if ok else "offline",
                        "reason": "" if ok else "heartbeat_lost"}
            if installed is not None and not installed:
                return {"alive": False, "state": "offline", "reason": "probe_failed"}
            if (healthy if healthy is not None else 0) != 1:
                return {"alive": False, "state": "offline", "reason": "probe_failed"}
            if probe_failed:
                if concurrent:
                    return _degraded(_PROBE_CONCURRENT_STATUS)
                if transient:
                    return _degraded("probe_transient")
                return {"alive": False, "state": "offline", "reason": "probe_failed"}
            return {"alive": True, "state": "online", "reason": ""}

        # 远端 worker：status/healthy/心跳新鲜度是真离线判据。
        if status not in ("online", "active"):
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        if (healthy if healthy is not None else 0) != 1:
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        ts = parse_dt(last_seen_at or "")
        if ts is None:
            return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}
        if (_utcnow().timestamp() - ts) > _heartbeat_stale_threshold():
            return {"alive": False, "state": "offline", "reason": "heartbeat_expired"}
        if probe_failed:
            if concurrent:
                return _degraded(_PROBE_CONCURRENT_STATUS)
            if transient:
                return _degraded("probe_transient")
            return {"alive": False, "state": "offline", "reason": "probe_failed"}
        return {"alive": True, "state": "online", "reason": ""}
    except Exception as e:
        log.warning(f"health_scorer: fetch_heartbeat failed for runtime={runtime_id}: {e}")
        return {"alive": False, "state": "offline", "reason": "heartbeat_lost"}


def _fetch_heartbeat(runtime_id: int) -> bool:
    """可达性布尔结果（分级判定见 `_heartbeat_state`）。

    瞬时探活失败 / 并发占用属 degraded：alive=True，保留原分。
    """
    return bool(_heartbeat_state(runtime_id).get("alive"))


def _derive_health_flag(data: dict) -> dict:
    """Issue #498: 统一「健康异常」判定口径（后端单一事实源，前端/接口透出复用）。

    判定顺序（与 is_healthy 拒派口径一致）：
    1. 心跳失联（heartbeat_alive=False）→ heartbeat_lost
    2. 连续失败超限且非小样本（total ≥ _MIN_SAMPLES 时 cf ≥ _MAX_CONSECUTIVE_FAILURES）
       → consecutive_failures（小样本豁免：单次偶发失败不判异常，#439/#498）
    3. 健康分 < _HEALTH_THRESHOLD → low_score
    4. 否则健康（abnormal=False, reason=''）
    """
    if data.get("heartbeat_alive") is False:
        return {"health_abnormal": True, "health_reason": "heartbeat_lost"}
    total = data.get("total_tasks")
    cf = int(data.get("consecutive_failures") or 0)
    if (total is None or int(total) >= _MIN_SAMPLES) and cf >= _MAX_CONSECUTIVE_FAILURES:
        return {"health_abnormal": True, "health_reason": "consecutive_failures"}
    if int(data.get("health_score") or 0) < _HEALTH_THRESHOLD:
        return {"health_abnormal": True, "health_reason": "low_score"}
    return {"health_abnormal": False, "health_reason": ""}


# Issue #4888：云端沙箱引擎的 probe 证据来自「心跳 + 模板探测成功」。模板探测结果由
# sandbox-provider-report 写入 agent_runtimes.probe_last/probe_ok_streak；本函数额外
# 要求该证据在 TTL 内新鲜，平台恢复后 10 分钟窗口内即可消除异常，而非等 72h 衰减。
# PR #2481 复审（Nit）：TTL 的 env 读取由 sandbox_resource 单一入口给出，这里只引用
# 常量——cloud_worker 的证据刷新节拍与这里的判定必须同源，否则两处各读一份 env 会漂移。
_PROBE_EVIDENCE_TTL_SECONDS = PROBE_EVIDENCE_TTL_SECONDS_SHARED


def _probe_evidence_streak(runtime_id: int) -> int:
    """可用作「引擎本身可用」独立证据的连续探测次数。

    - 本机直连引擎（credential_id=0）：沿用 probe_ok_streak（local probe 维护）；
    - 云端沙箱引擎（credential_id>0）：要求 probe_last 在 TTL 内——心跳正常不代表沙箱
      能建能跑，模板探测成功（建箱 + 引擎 --version）才是可执行证据。
    """
    try:
        from src.domains.runtime.engine.health import parse_dt
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            row = c.execute(
                "SELECT COALESCE(probe_ok_streak,0), probe_last, credential_id "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        if not row:
            return 0
        streak = int(row[0] or 0)
        if streak < 1:
            return 0
        try:
            credential_id = int(row[2] or 0)
        except (TypeError, ValueError):
            credential_id = 0
        if credential_id == 0:
            return streak
        last = parse_dt(row[1]) if row[1] else None
        if last is None:
            return 0
        if (time.time() - last) <= _PROBE_EVIDENCE_TTL_SECONDS:
            return streak
        return 0
    except Exception as e:  # noqa: BLE001 - 证据读取失败按无证据处理
        log.debug(f"health: read probe evidence failed for {runtime_id}: {e}")
        return 0


def _stall_stats(runtime_id: int) -> dict:
    """Issue #5222：无进展（NO_PROGRESS_*）任务的「有效进展」维度（观测字段）。

    健康分只透出、不参与计分：`health_score` / `is_healthy` 是派发过滤的依据，判死口径
    变更会直接影响调度，风险面远超本单范围。这里把「近窗口内被无进展判据命中的任务数」
    与健康分同源窗口一起透出，运维可在同一视图里看到引擎的「有效进展」健康度：

    - `stall_requeues_recent`：窗口内出现过 `NO_PROGRESS_REQUEUE` 的任务数（重派过）；
    - `stall_finalized_recent`：窗口内被 `NO_PROGRESS_FAILED` / `NO_PROGRESS_EXHAUSTED`
      收口的任务数（重派耗尽后判死）。

    异常/旧库缺列 → 全 0（fail-open，不阻断健康分主链路）。
    """
    out = {"stall_requeues_recent": 0, "stall_finalized_recent": 0}
    try:
        from src.domains.runtime.engine.transient_retry import parse_task_errors
        window = _to_sql_utc(_effective_window_start(runtime_id))
        with lock_owner(f"health:stall:{runtime_id}"):
            with _snapshot_read_lock():
                c = _db().cursor()
                # CS4-15：不在 SQL 里做 `LIKE '%NO_PROGRESS%'` 前导通配（索引失效，
                # 全窗口全表形态扫描）——按 runtime_id + created_at 走索引取窗口行
                # （该 runtime 窗口内任务数本就有限），error_code 判定在 Python 侧
                # 结构化解析（与 scheduler 写入口径同一 JSON 载体）。
                c.execute(
                    "SELECT errors FROM agent_tasks "
                    "WHERE runtime_id=? AND created_at >= ?",
                    (runtime_id, window))
                rows = list(c.fetchall() or [])
        for (raw,) in rows:
            codes = {e.get("error_code") for e in parse_task_errors(raw) if isinstance(e, dict)}
            if not any(str(_c or "").startswith("NO_PROGRESS") for _c in codes):
                continue
            if "NO_PROGRESS_REQUEUE" in codes:
                out["stall_requeues_recent"] += 1
            if codes & {"NO_PROGRESS_FAILED", "NO_PROGRESS_EXHAUSTED"}:
                out["stall_finalized_recent"] += 1
    except Exception as e:  # noqa: BLE001 - 观测字段缺失不得阻断健康分主链路
        log.debug(f"health_scorer: stall stats unavailable for runtime={runtime_id}: {e}")
    return out


def _session_fields(runtime_id: int) -> dict:
    """Issue #4346：session 层指标（失败计数/熔断态/provider 校验）透出。

    独立于既有任务层 `ENGINE_OFFLINE` 计分：session 熔断只影响调度候选与观测，
    不改写 `health_score` / `is_healthy` 语义。异常 → 空 dict（fail-open）。
    """
    try:
        from src.domains.runtime.engine import session_guard
        return session_guard.session_state(runtime_id)
    except Exception as e:  # noqa: BLE001 - 观测字段缺失不得阻断健康分主链路
        log.debug(f"health_scorer: session state unavailable for runtime={runtime_id}: {e}")
        return {}


# ===== Issue #4848：沙箱引擎健康分自动复位（自愈）=====
# 沙箱引擎生命周期短于 72h 失败衰减窗口：分数一旦被压到阈值下 → claim 拒派 →
# 永远拿不到任务成功回补 → 自锁。这里在「沙箱类引擎 + 心跳在线 + 近 N 分钟无自因
# 失败 + 当前确会被拒派」等同源判据下复用 health_reset_at 的赦免语义自动复位
# （与人工 reset_health 同一口径，零 schema 变更）；人工重置入口保持不变。

# Issue #4848 QA（架构 B2）：默认静默窗口 30 分钟是产品决策值，不是拍脑袋常量。
# 依据：#4848 给定沙箱引擎「生命周期短于 72h 衰减窗口」的业务前提，复验口径要求
# 「近 30 分钟无自因失败 + 距上次复位 30 分钟」才允许赦免；窗口过短会形成
# 「复位→派发→再失败」的派发抖动，过长则短生命周期引擎在 72h 窗口内持续自锁。
# 该值是产品默认（服务端可 env 覆盖），换口径需同时改 spec 与用例。
_SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES = 30.0
try:
    _SANDBOX_AUTO_RESET_QUIET_MINUTES = float(os.environ.get(
        "HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES",
        str(_SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES)))
except (TypeError, ValueError):
    # 坏值只回落默认，不在导入期炸掉整个健康分模块（env 可被部署侧手改错）。
    _SANDBOX_AUTO_RESET_QUIET_MINUTES = _SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES

# Issue #4848 QA（架构 A13）：自愈是会改变派发资格的生产写操作，必须可观测。
# 注册失败降级 None（worker 包无 prometheus_client），不阻断健康分主链路。
_sandbox_auto_reset_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from prometheus_client import Counter as _PC_AUTO_RESET
    from src.domains.insight import public as _obs_public_auto_reset
    _sandbox_auto_reset_total = _PC_AUTO_RESET(
        "grape_runtime_sandbox_health_auto_reset_total",
        "sandbox engine health auto-reset events by health reason (issue #4848)",
        ["reason"], registry=_obs_public_auto_reset.prometheus_registry())
except Exception as _e:  # noqa: BLE001
    _sandbox_auto_reset_total = None
    log.warning(f"sandbox health auto-reset counter unavailable: {type(_e).__name__}: {_e}")


# Issue #7470 QA（架构 A13）：健康态跃迁与强制重算都是会改变派发资格的生产事件，
# 只有结构化日志时无法按事件/原因做速率与告警；这里补 Counter 可聚合序列。
# 注册失败降级 None（worker 包无 prometheus_client），不阻断健康分主链路；
# 重导入经 registry 锚点复用同一实例，避免 DuplicateTimeseries。
_HEALTH_TRANSITION_ANCHOR = "_grape_runtime_health_transition_total"
_RECALC_ANCHOR = "_grape_runtime_machine_health_recalc_total"
_health_transition_total = None
_health_recalc_total = None


try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _health_transition_total = _obs_counter_mod.register(
        _HEALTH_TRANSITION_ANCHOR,
        "grape_runtime_health_transition_total",
        "runtime health score/degraded transitions by event and reason (issue #7470)",
        ["event", "reason"])
except Exception as _e:  # noqa: BLE001
    _health_transition_total = None
    log.warning(f"health transition counter unavailable: {type(_e).__name__}: {_e}")

try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _health_recalc_total = _obs_counter_mod.register(
        _RECALC_ANCHOR,
        "grape_runtime_machine_health_recalc_total",
        "forced runtime health recalc calls by outcome (issue #7470)",
        ["outcome"])
except Exception as _e:  # noqa: BLE001
    _health_recalc_total = None
    log.warning(f"machine health recalc counter unavailable: {type(_e).__name__}: {_e}")


def metrics_health_transition(event: str, reason: str) -> None:
    """健康跃迁计数（event=health_zeroed/health_recovered/...，reason=原因码）。"""
    _obs_counter_mod.increment(
        _health_transition_total, event=event, reason=reason or "unknown")


def metrics_machine_health_recalc(outcome: str) -> None:
    """强制重算入口调用计数（outcome=ok/not_found）。"""
    _obs_counter_mod.increment(_health_recalc_total, outcome=outcome or "unknown")


def _sandbox_auto_reset_enabled() -> bool:
    """自愈总开关（HEALTH_SANDBOX_AUTO_RESET，默认开；0/false/off/no 关闭）。"""
    _v = str(os.environ.get("HEALTH_SANDBOX_AUTO_RESET", "1")).strip().lower()
    return _v not in ("0", "false", "off", "no")


def _sandbox_auto_reset_quiet_seconds() -> float:
    """自动复位静默窗口（秒）：近 N 分钟无自因失败才允许复位；env 可调。

    非法值（<=0 / 非数值）一律回落默认 30 分钟——0 会让静默窗口坍塌为
    「每轮刷新都洗白」，正是本单要防的掩盖真实故障形态（QA R3）。
    """
    try:
        minutes = float(os.environ.get(
            "HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES",
            str(_SANDBOX_AUTO_RESET_QUIET_MINUTES)))
    except (TypeError, ValueError):
        minutes = _SANDBOX_AUTO_RESET_QUIET_MINUTES
    if minutes <= 0:
        minutes = _SANDBOX_AUTO_RESET_QUIET_DEFAULT_MINUTES
    return minutes * 60.0


def _is_sandbox_runtime(runtime_id: int) -> bool:
    """引擎是否沙箱类（runtime_type=sandbox/cloud 或 runtime_info 带平台路由键）。"""
    try:
        with _lock():
            c = _db().cursor()
            c.execute(
                "SELECT COALESCE(runtime_type,''), COALESCE(runtime_info,'') "
                "FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
    except Exception as e:  # noqa: BLE001 - 判定失败按非沙箱处理（不自动复位）
        log.warning(f"health_scorer: sandbox type read failed for {runtime_id}: {e}")
        return False
    if not row:
        return False
    if str(row[0] or "").strip().lower() in ("sandbox", "cloud"):
        return True
    raw = row[1]
    info = raw
    if isinstance(raw, str):
        try:
            info = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return False
    if not isinstance(info, dict):
        return False
    return bool(info.get("provider_id") or info.get("platform") or info.get("template_id"))


def _sandbox_auto_reset_gate(runtime_id: int, stats: dict, heartbeat_alive: bool,
                             blocked: bool) -> bool:
    """复位的纯判据（零写入）：心跳在线 ∧ 会被拒派 ∧ 沙箱类 ∧ 近 N 分钟无自因失败。

    自因失败新鲜度读 ``stats["last_self_failure_at"]``（平台侧拒绝行
    category=sandbox_resource 不计入该字段）。上一复位窗口检查属写入侧
    check-then-act，不在此判。
    """
    if not heartbeat_alive or not blocked:
        return False
    if not _sandbox_auto_reset_enabled():
        return False
    if not _is_sandbox_runtime(runtime_id):
        return False
    quiet = _sandbox_auto_reset_quiet_seconds()
    now = time.time()
    from src.domains.runtime.engine.health import parse_dt
    _last_self_raw = stats.get("last_self_failure_at") or ""
    _last_self = parse_dt(_last_self_raw) if _last_self_raw else None
    if _last_self is not None and (now - _last_self) < quiet:
        return False
    return True


def _write_auto_reset(runtime_id: int, stats: dict, score: int,
                      probe_streak: int, reason: str) -> str:
    """复位的写入侧：分布式锁内 check-then-act 写赦免点 + 审计行 + 指标。

    距上次复位的窗口检查在锁内重复执行（多副本下进程内锁不够，必须以
    ``lock_owner`` 串行，否则 N 个副本同时通过检查写 N 次）。审计失败
    fail-open，写入失败回滚并返回空串。
    """
    quiet = _sandbox_auto_reset_quiet_seconds()
    now = time.time()
    from src.domains.runtime.engine.health import parse_dt
    _last_self_raw = stats.get("last_self_failure_at") or ""
    reset_at = _utcnow().isoformat()
    prev = ""
    name = ""
    try:
        # 多副本下进程内 _lock() 不够：复位是跨进程写，必须用分布式锁串行，
        # 否则 N 个副本会同时通过「距上次复位」检查，写 N 次赦免点与审计。
        with lock_owner(f"health:auto_reset:{runtime_id}"):
            with _lock():
                c = _db().cursor()
                c.execute("SELECT COALESCE(health_reset_at,''), COALESCE(name,'') "
                          "FROM agent_runtimes WHERE id=?", (runtime_id,))
                row = c.fetchone()
                if not row:
                    return ""
                prev, name = str(row[0] or ""), str(row[1] or "")
                _prev_ts = parse_dt(prev) if prev else None
                if _prev_ts is not None and (now - _prev_ts) < quiet:
                    return ""
                c.execute("UPDATE agent_runtimes SET health_reset_at=? WHERE id=?",
                          (reset_at, runtime_id))
                try:
                    c.execute(
                        "INSERT INTO grape_t_engine_lifecycle_audit "
                        "(runtime_id, runtime_name, kind, scene_row_id, node_tag, detail, created_at) "
                        "VALUES (?,?,?,0,'',?,?)",
                        (runtime_id, name, "health_auto_reset",
                         json.dumps({
                             "reason": reason,
                             "health_score": int(score),
                             "threshold": _HEALTH_THRESHOLD,
                             "quiet_seconds": int(quiet),
                             "probe_ok_streak": int(probe_streak),
                             "last_self_failure_at": _last_self_raw,
                             "previous_reset_at": prev,
                         }, ensure_ascii=False),
                         reset_at))
                except Exception as _ae:  # noqa: BLE001 - 审计失败 fail-open，不阻断复位
                    log.warning("health_scorer: sandbox auto reset audit insert failed "
                                f"runtime={runtime_id}: {_ae}")
                _db().commit()
    except Exception as e:  # noqa: BLE001 - 自愈写入失败不得阻断健康分主链路
        try:
            _db().rollback()
        except Exception as _re:  # noqa: BLE001 - 回滚失败只影响本条连接，继续降级
            log.debug(f"health_scorer: rollback after sandbox auto reset failure failed: {_re}")
        log.warning(f"health_scorer: sandbox auto reset write failed for runtime={runtime_id}: {e}")
        return ""
    if _sandbox_auto_reset_total is not None:
        try:
            _sandbox_auto_reset_total.labels(reason=reason or "unknown").inc()
        except Exception as _me:  # noqa: BLE001 - 指标失败不影响复位
            log.warning(f"health_scorer: sandbox auto reset metric failed: {_me}")
    log.info(f"[SANDBOX_AUTO_RESET] health_scorer: runtime={runtime_id} auto-reset "
             f"health_reset_at={reset_at} (score={score} < threshold={_HEALTH_THRESHOLD}, "
             f"reason={reason or 'unknown'}, quiet={int(quiet)}s, "
             f"probe_ok_streak={int(probe_streak)}, last_self_failure_at={_last_self_raw or '-'})")
    return reset_at


def _maybe_auto_reset_sandbox(runtime_id: int, stats: dict, heartbeat_alive: bool,
                              score: int, blocked: bool, probe_streak: int,
                              reason: str) -> str:
    """Issue #4848 复位入口：``_sandbox_auto_reset_gate`` 判据通过才进
    ``_write_auto_reset``（写入侧锁内再做复位窗口 check-then-act）。

    probe 证据（probe_ok_streak）不作为门槛：它若新鲜，连败已按 0 计、分数下限 50，
    is_healthy 必然为真——再要求它作门槛会让本通道永远不可达。它只作为审计线索。
    判定顺序按成本从低到高：健康检查零 DB 查询，只有确实会被拒派的引擎才继续
    做类型/复位窗口查询（QA R4）。
    """
    if not _sandbox_auto_reset_gate(runtime_id, stats, heartbeat_alive, blocked):
        return ""
    return _write_auto_reset(runtime_id, stats, score, probe_streak, reason)


def _stats_caliber_fields(window_start: str = "") -> dict:
    """Issue #6831：统计口径字段——窗口天数/实际起点、计入终态集合、整行排除的失败类别。

    与 `_snapshot_task_rows` / `_aggregate_task_rows` 引用同一组常量，
    详情路由只透传，不另立字面量。`window_start` 取本次快照实际使用的 SQL 窗口
    （含健康分重置赦免），调用方不能据 `stats_window_days` 反推。
    """
    return {
        "stats_window_days": _WINDOW_DAYS,
        "stats_window_start": window_start or _to_sql_utc(_window_start()),
        "counted_statuses": list(_COUNTED_STATUSES),
        "excluded_failure_categories": list(_EXCLUDED_FAILURE_CATEGORIES),
    }


def _log_health_transition(runtime_id: int, data: dict) -> None:
    """健康度跃迁写结构化日志（Issue #7470）。

    只记录非 0↔0 的跃迁与 degraded 状态变化，打上原因码（heartbeat_expired /
    probe_transient / concurrent_occupied 等），供重连与误清零排障检索。
    """
    with _cache_lock:
        prev = dict(_cache.get(runtime_id, {}).get("data") or {})
    if not prev:
        return
    try:
        prev_score = int(prev.get("health_score") or 0)
        new_score = int(data.get("health_score") or 0)
        prev_degraded = bool(prev.get("health_degraded"))
        new_degraded = bool(data.get("health_degraded"))
    except (TypeError, ValueError):
        return
    if prev_score > 0 and new_score == 0:
        event = "health_zeroed"
    elif prev_score == 0 and new_score > 0:
        event = "health_recovered"
    elif prev_degraded != new_degraded:
        event = "health_degraded" if new_degraded else "health_degraded_cleared"
    else:
        return
    _reason = (data.get("health_degrade_reason")
               or data.get("health_reason") or "")
    # A13：一次健康跃迁在 Tempo 是一条可检索 span，在 Pyroscope 按 feature 归因；
    # OTel/Pyroscope 未启用时两者都是零开销空上下文。
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.health.transition", {
            "runtime_id": runtime_id,
            "event": event,
            "reason": _reason or "unknown",
            "prev_score": prev_score,
            "new_score": new_score,
    }), feature_profile({"feature": "runtime.health", "operation": "transition"}):
        log.warning("runtime_health_transition: " + json.dumps({
            "event": event,
            "runtime_id": runtime_id,
            "prev_score": prev_score,
            "new_score": new_score,
            "reason": _reason,
            "heartbeat_alive": bool(data.get("heartbeat_alive")),
        }, ensure_ascii=False))
        metrics_health_transition(event, _reason)


def _compute_and_persist(runtime_id: int) -> dict:
    """健康分重算的一次性 span/profile 包装（A13）；未启用时零开销。"""
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.health.compute", {"runtime_id": runtime_id}), \
            feature_profile({"feature": "runtime.health", "operation": "compute"}):
        return _compute_and_persist_impl(runtime_id)


def _compute_and_persist_impl(runtime_id: int) -> dict:
    """计算健康分并持久化到 DB + 更新内存缓存。返回健康度数据 dict。

    Issue #135: 心跳判定优先于失败率计算。
    - 引擎失联（last_seen_at 超时 / NULL / 不存在）→ score=0
    - 心跳正常 → 原失败率公式（total=0 → 100）
    total/failed 仍保留便于排障。

    Issue #498 自愈：健康分按 failed_effective（衰减窗口内的失败数）计算——
    探活/心跳正常 + 衰减窗口内无新失败 → 分数回升至满分口径、连败清零；
    failed_tasks 保留 7 天窗口信息口径便于排障对比。

    Issue #4848：沙箱类引擎在心跳在线且近 N 分钟无自因失败、当前确会被拒派时，
    复用 health_reset_at 赦免语义自动复位（见 _maybe_auto_reset_sandbox），复位后
    当轮按新窗口重算；平台侧拒绝（failed_platform）单列透出，不计入失败预算。
    """
    stats = _fetch_task_stats(runtime_id)
    # Issue #7470：分级与计分共用同一次心跳读取。两次读会让 heartbeat_alive 与
    # health_degraded 来自不同观测瞬间，data 内字段可自相矛盾。
    _hb_state = _heartbeat_state(runtime_id)
    heartbeat_alive = bool(_hb_state.get("alive"))
    # 自锁解除：consecutive_failures 是任务层面的连败，惩罚 + 拒领组合起来会形成死结 ——
    # 引擎因数次失败被判 unhealthy → claim 拒绝它 → 它永远拿不到任务 → 永远无法"成功一次"
    # 来清零连败。本机探测（probe）成功是引擎可用性的独立强证据：CLI 起得来、版本答得出。
    # 因此 probe 证据 >= 1 即把任务连败按 0 计（原始值仍保留在返回字段里可观测）。
    # Issue #4888：云端引擎要求模板探测证据新鲜（见 _probe_evidence_streak）。
    _probe_streak = 0
    try:
        _probe_streak = _probe_evidence_streak(runtime_id)
        if _probe_streak >= 1 and int(stats.get("consecutive_failures") or 0) > 0:
            _orig = int(stats.get("consecutive_failures") or 0)
            stats["consecutive_failures"] = 0
            stats["consecutive_failures_raw"] = _orig
            log.info(f"health: runtime={runtime_id} probe_ok_streak={_probe_streak} "
                     f"→ task-level consecutive_failures {_orig} treated as 0 (claim deadlock breaker)")
    except Exception as _pe:
        log.warning(f"health_scorer: probe streak override skipped for {runtime_id}: {_pe}")
    # 旧 mock/旧档无 failed_effective 字段 → 回退 failed（兼容）
    failed_effective = stats.get("failed_effective")
    if failed_effective is None:
        failed_effective = stats["failed"]
    if heartbeat_alive:
        score = _compute_health_score(
            stats["total"], failed_effective, stats["consecutive_failures"])
    else:
        score = 0  # 失联强制 0，优先于失败率
    # Issue #4848 QA（设备 F1）：自愈判据必须与 is_healthy/_derive_health_flag 同源，
    # 并在 probe 证据豁免之后再计算——已被 probe 证据判定健康的引擎不写赦免点。
    _flag = _derive_health_flag({
        "heartbeat_alive": heartbeat_alive,
        "total_tasks": stats["total"],
        "consecutive_failures": stats["consecutive_failures"],
        "health_score": score,
    })
    # Issue #4848：沙箱引擎自愈。复位成功后必须重读统计（赦免窗口已前移）。
    _auto_reset_at = ""
    try:
        _auto_reset_at = _maybe_auto_reset_sandbox(
            runtime_id, stats, heartbeat_alive, score,
            bool(_flag.get("health_abnormal")), _probe_streak,
            str(_flag.get("health_reason") or ""))
    except Exception as _ae:  # noqa: BLE001 - 自愈失败不得阻断健康分主链路
        log.warning(f"health: sandbox auto reset skipped for {runtime_id}: {_ae}")
    if _auto_reset_at:
        stats = _fetch_task_stats(runtime_id)
        # probe 证据仍新鲜：复位后重读到的历史连败继续按 0 计（与赦免语义一致）。
        if _probe_streak >= 1 and int(stats.get("consecutive_failures") or 0) > 0:
            _orig = int(stats.get("consecutive_failures") or 0)
            stats["consecutive_failures"] = 0
            stats["consecutive_failures_raw"] = _orig
        failed_effective = stats.get("failed_effective")
        if failed_effective is None:
            failed_effective = stats["failed"]
        if heartbeat_alive:
            score = _compute_health_score(
                stats["total"], failed_effective, stats["consecutive_failures"])
        else:
            score = 0
    data = {
        "runtime_id": runtime_id,
        "health_score": score,
        "total_tasks": stats["total"],
        "failed_tasks": stats["failed"],
        "failed_tasks_effective": int(failed_effective),
        # Issue #4848：平台侧拒绝（沙箱限流/资源）单列——不计入失败预算，但可观测。
        "failed_platform_tasks": int(stats.get("failed_platform") or 0),
        "failed_platform_tasks_effective": int(stats.get("failed_platform_effective") or 0),
        "last_self_failure_at": stats.get("last_self_failure_at", ""),
        "health_auto_reset_at": _auto_reset_at,
        "completed_tasks": stats["completed"],
        "zero_delivery_tasks": int(stats.get("zero_delivery") or 0),
        "consecutive_failures": stats["consecutive_failures"],
        "failure_rate": round(stats["failed"] / stats["total"], 4) if stats["total"] > 0 else 0.0,
        "last_status": stats["last_status"],
        "last_failure_at": stats.get("last_failure_at", ""),
        # Issue #6831：连败链首个失败行 id，供 last_failure_at 回溯到可枚举任务行。
        "last_failure_task_id": stats.get("last_failure_task_id", ""),
        "heartbeat_alive": heartbeat_alive,
        "window_days": _WINDOW_DAYS,
        "failure_decay_hours": _FAILURE_DECAY_HOURS,
        "updated_at": _utcnow().isoformat(),
    }
    data.update(_stats_caliber_fields(stats.get("window_start", "")))
    data.update(_derive_health_flag(data))
    data["health_degraded"] = _hb_state.get("state") == "degraded"
    data["health_degrade_reason"] = _hb_state.get("reason", "") if data["health_degraded"] else ""
    data.update(_session_fields(runtime_id))
    _log_health_transition(runtime_id, data)
    # 平台侧拒绝计数变化时留一条可检索日志（不逐轮刷屏：值未变不再打）。
    _plat = int(stats.get("failed_platform") or 0)
    if _plat > 0:
        with _cache_lock:
            _prev_plat = (_cache.get(runtime_id, {}).get("data") or {}).get(
                "failed_platform_tasks")
        if _prev_plat != _plat:
            log.info(f"health_scorer: runtime={runtime_id} platform-side failures excluded={_plat} "
                     f"(effective={data['failed_platform_tasks_effective']}), "
                     f"self_failures_effective={failed_effective}")
    # Issue #5222：无进展（有效进展维度）观测字段——只透出，不改写 health_score 语义。
    data.update(_stall_stats(runtime_id))
    # 内存缓存
    with _cache_lock:
        _cache[runtime_id] = {
            "score": score,
            "data": data,
            "expires": time.time() + _CACHE_TTL,
        }
    # DB 持久化（upsert）
    _persist_score(data)
    return data


def _persist_score(data: dict):
    """将健康分写入 runtime_health_scores 表（upsert）。

    Issue #498 新列：failed_tasks_effective / last_failure_at
    （db_setup 幂等迁移补列；列缺失时降级为旧列集写入，不抛错）。
    """
    try:
        with lock_owner(f"health:persist:{data['runtime_id']}"):
            with _lock():
                c = _db().cursor()
                try:
                    c.execute(
                        "INSERT OR REPLACE INTO runtime_health_scores "
                        "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                        "consecutive_failures, failure_rate, last_status, window_days, updated_at, "
                        "failed_tasks_effective, last_failure_at, zero_delivery_tasks) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (data["runtime_id"], data["health_score"], data["total_tasks"],
                         data["failed_tasks"], data["completed_tasks"],
                         data["consecutive_failures"], data["failure_rate"],
                         data["last_status"], data["window_days"], data["updated_at"],
                         data.get("failed_tasks_effective", 0),
                         data.get("last_failure_at", ""),
                         int(data.get("zero_delivery_tasks") or 0)))
                except Exception:
                    # 旧库未迁移（新列缺失）→ 降级旧列集写入；缺列按列名只告警一次（Issue #6808）
                    _alarm_missing_columns("warning", "写路径降级为旧列集写入")
                    c.execute(
                        "INSERT OR REPLACE INTO runtime_health_scores "
                        "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                        "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (data["runtime_id"], data["health_score"], data["total_tasks"],
                         data["failed_tasks"], data["completed_tasks"],
                         data["consecutive_failures"], data["failure_rate"],
                         data["last_status"], data["window_days"], data["updated_at"]))
                _db().commit()
    except Exception as e:
        log.warning(f"health_scorer: persist_score failed for runtime={data['runtime_id']}: {e}")


# ===== 公共接口 =====

# ===== Issue #6864 审查整改（CS1-14 / CS3-02 / CS3-01）=====
# 读档列集单点定义：主查询与缺列降级查询共用一份，新增列只改这里，
# 避免「主查询加列、降级路径漏改」再次 1054 落回现算风暴。
_SCORE_READ_COLS = (
    "health_score", "total_tasks", "failed_tasks", "completed_tasks",
    "consecutive_failures", "failure_rate", "last_status", "window_days",
    "updated_at", "failed_tasks_effective", "last_failure_at",
    "zero_delivery_tasks",
)
# 存量库未迁移（Issue #498 之前的列集）。显式列名而非主列集位置切片：主列集中间
# 插列时，切片会静默改变降级列集（读错列或再次 1054），显式清单不受主列集顺序影响。
_SCORE_READ_COLS_LEGACY = (
    "health_score", "total_tasks", "failed_tasks", "completed_tasks",
    "consecutive_failures", "failure_rate", "last_status", "window_days",
    "updated_at",
)
# 缺列判定缓存：命中一次就短期直读旧列集，不再每次读都先打一条注定 1054 的 SELECT。
# 取 300s：迁移落库通常几分钟内完成，过期后自动回到主列集，不会永久停留在降级态。
_LEGACY_READ_TTL_SECONDS = 300
_legacy_read_until = 0.0
_legacy_read_lock = threading.Lock()


def _is_missing_column_error(e: BaseException) -> bool:
    """仅缺列错误走降级读（MySQL 1054 Unknown column / SQLite no such column）。"""
    args = getattr(e, "args", None)
    if args and isinstance(args[0], int) and args[0] == 1054:
        return True
    text = str(e).lower()
    return "unknown column" in text or "no such column" in text


def _legacy_read_active() -> bool:
    with _legacy_read_lock:
        return time.time() < _legacy_read_until


def _mark_legacy_read(reason: str) -> None:
    """登记缺列降级窗口，并按 TTL 限频打一条 WARNING（每窗口最多一条）。"""
    global _legacy_read_until
    with _legacy_read_lock:
        if time.time() < _legacy_read_until:
            return
        _legacy_read_until = time.time() + _LEGACY_READ_TTL_SECONDS
    log.warning(
        f"health_scorer: runtime_health_scores missing column, degrade to legacy "
        f"column set for {_LEGACY_READ_TTL_SECONDS}s ({reason})")


def _score_row_to_dict(runtime_id: int, row, cols=_SCORE_READ_COLS,
                       session: dict | None = None) -> dict:
    """按列集把一行映射成读档 dict；旧列集缺的新列取 0/空（与写侧降级同口径）。

    ``session`` 非空时用调用方批量预取的 session 态，不再逐行读 agent_runtimes
    （Issue #6864：列表批量读路径已一次 IN 取回）；缺该 id（无行/批量失败）传
    ``None``，回落单条 _session_fields。传空 dict 等同于缺该 id，不得吞掉 session 键。
    """
    raw = dict(zip(cols, row))
    data = {
        "runtime_id": runtime_id,
        "health_score": raw.get("health_score"),
        "total_tasks": raw.get("total_tasks"),
        "failed_tasks": raw.get("failed_tasks"),
        "completed_tasks": raw.get("completed_tasks"),
        "consecutive_failures": raw.get("consecutive_failures"),
        "failure_rate": raw.get("failure_rate"),
        "last_status": raw.get("last_status") or "",
        "heartbeat_alive": None,   # 读档不含实时心跳；失联判定由定时扫描落表
        "window_days": raw.get("window_days"),
        "updated_at": raw.get("updated_at") or "",
        "failed_tasks_effective": int(raw.get("failed_tasks_effective") or 0),
        "last_failure_at": raw.get("last_failure_at") or "",
        # Issue #6831：读档未持久化任务 id（详情走 force_refresh 现算回带）。
        "last_failure_task_id": "",
        "zero_delivery_tasks": int(raw.get("zero_delivery_tasks") or 0),
    }
    data.update(_stats_caliber_fields())
    data.update(_derive_health_flag(data))
    data.update(session if session else _session_fields(runtime_id))
    return data


def get_health_score(runtime_id: int, force_refresh: bool = False,
                     allow_compute: bool = True) -> dict | None:
    """获取单个引擎的健康度数据。

    Issue-P2: 读路径改为读 runtime_health_scores 表（表即缓存）——
    双主天然一致，写路径（任务终态触发 / 5min 定时扫描）负责现算落表。
    force_refresh=True 仍强制现算（管理端详情查询用）。
    表中无记录（全新引擎 / 服务刚迁移）→ 现算一条落表。
    allow_compute=False：只读查询路径（如 GET engine-status）——无档时返回 None，
    不触发 _compute_and_persist 的现算落表副作用（Issue #3508 复审）。
    返回 dict：{runtime_id, health_score, total_tasks, failed_tasks,
               completed_tasks, consecutive_failures, failure_rate,
               last_status, heartbeat_alive, window_days, updated_at}

    Issue #135: health_score=0 当且仅当引擎失联（heartbeat_alive=False）。
    """
    if not runtime_id:
        return _empty_score(0)
    if not force_refresh:
        # 缺列降级窗口内直接读旧列集：不再每次都先打一条注定 1054 的主查询
        # （Issue #6864 审查 CS3-01：读放大一倍 + 缺列状态被静默长期化）。
        _use_legacy = _legacy_read_active()
        _cols = _SCORE_READ_COLS_LEGACY if _use_legacy else _SCORE_READ_COLS
        try:
            with _lock():
                c = _db().cursor()
                c.execute(
                    "SELECT " + ", ".join(_cols) +
                    " FROM runtime_health_scores WHERE runtime_id=?",
                    (runtime_id,))
                row = c.fetchone()
            if row:
                return _score_row_to_dict(runtime_id, row, _cols)
        except Exception as e:
            # Issue #6864 审查 CS3-02：只有「缺列」才走降级。DB busy / 连接异常等
            # 真实故障不得被降级读掩盖成「读到旧档」——维持原路径（记警告后回落现算）。
            # Issue #6808：缺列态不再每请求刷 WARNING——先逐列定位缺列，按列名只告警
            # 一次（ERROR + remediation）；无缺列（异常另有原因）才保留原 WARNING。
            if _is_missing_column_error(e):
                if _use_legacy:
                    log.warning(f"health_scorer: legacy read_score failed for "
                                f"runtime={runtime_id}: {e}")
                elif _alarm_missing_columns("error", "读路径降级为旧列集读档"):
                    _mark_legacy_read(f"runtime={runtime_id}: {e}")
                    try:
                        with _lock():
                            c = _db().cursor()
                            c.execute(
                                "SELECT " + ", ".join(_SCORE_READ_COLS_LEGACY) +
                                " FROM runtime_health_scores WHERE runtime_id=?",
                                (runtime_id,))
                            _old_row = c.fetchone()
                        if _old_row:
                            return _score_row_to_dict(
                                runtime_id, _old_row, _SCORE_READ_COLS_LEGACY)
                    except Exception as e2:  # noqa: BLE001 - 降级读也失败时维持原路径
                        log.warning(f"health_scorer: legacy read_score failed for "
                                    f"runtime={runtime_id}: {e2}")
                else:
                    log.warning(f"health_scorer: read_score failed for runtime={runtime_id}: {e}")
            else:
                log.warning(f"health_scorer: read_score failed for runtime={runtime_id}: {e}")
        # 无记录/旧档列缺失 → 落到现算路径
    if not allow_compute:
        # Issue #3508 复审：GET 查询路径禁止现算落表（避免健康查询写入脏行）
        return None
    return _compute_and_persist(runtime_id)


def get_health_scores(runtime_ids: list[int], force_refresh: bool = False) -> dict[int, dict]:
    """批量获取多个引擎的健康度。返回 {runtime_id: health_data}。

    Issue #6864：列表/总览路径（如 get_all_health_scores、引擎列表）逐台调
    get_health_score 会把 N 次 runtime_health_scores 读 + N 次 session 态读
    全排进全局 db_lock（实测 340 台 → 340 次/请求）。这里一次 IN 取档、
    一次 session_states 批量取 session 态；无行/读失败的 id 回落单条路径，
    返回口径与逐台调用完全一致。force_refresh 维持逐台现算。
    """
    from src.domains.runtime.engine.session_guard import (
        normalize_runtime_ids, session_states,
    )

    ids = normalize_runtime_ids(runtime_ids)
    if not ids:
        return {}
    if force_refresh:
        return {rid: get_health_score(rid, force_refresh=True) for rid in ids}
    # session 态批量取（一次 IN）；失败时留空 dict，逐行 _score_row_to_dict 回落单条
    session_map = {}
    try:
        session_map = session_states(ids) or {}
    except Exception as e:  # noqa: BLE001 - 观测字段缺失不得阻断健康度主链路
        log.warning(f"health_scorer: bulk session read skipped for {len(ids)} ids: {e}")

    _use_legacy = _legacy_read_active()
    cols = _SCORE_READ_COLS_LEGACY if _use_legacy else _SCORE_READ_COLS
    marks = ",".join("?" * len(ids))

    def _fetch(use_cols):
        q = ("SELECT runtime_id, " + ", ".join(use_cols) +
             " FROM runtime_health_scores WHERE runtime_id IN (" + marks + ")")
        with _lock():
            c = _db().cursor()
            c.execute(q, tuple(ids))
            return {int(r[0]): tuple(r[1:]) for r in (c.fetchall() or [])}

    rows = {}
    try:
        rows = _fetch(cols)
    except Exception as e:
        if _is_missing_column_error(e):
            if _use_legacy:
                log.warning(f"health_scorer: legacy bulk read failed: {e}")
            else:
                _mark_legacy_read(f"bulk health read: {e}")
                cols = _SCORE_READ_COLS_LEGACY
                try:
                    rows = _fetch(cols)
                except Exception as e2:  # noqa: BLE001 - 降级读也失败时逐台回落
                    log.warning(f"health_scorer: legacy bulk read failed: {e2}")
        else:
            log.warning(f"health_scorer: bulk read failed: {e}")

    result = {}
    for rid in ids:
        row = rows.get(rid)
        if row is None:
            # 无读档/读失败 → 单条路径兜底（含现算），保证与逐台调用同结果
            result[rid] = get_health_score(rid) or _empty_score(rid)
            continue
        sess = session_map.get(rid) if isinstance(session_map, dict) else None
        result[rid] = _score_row_to_dict(rid, row, cols,
                                         session=sess if isinstance(sess, dict) else None)
    return result


def is_healthy(runtime_id: int, threshold: int | None = None,
               force_refresh: bool = False) -> bool:
    """判断单个引擎是否健康（健康分 >= threshold）。

    threshold 默认 _HEALTH_THRESHOLD（可环境变量调优）。
    连续失败超过 _MAX_CONSECUTIVE_FAILURES 也视为不健康。

    issue #439 小样本保护：窗口任务总数 < _MIN_SAMPLES 时连败拒派豁免
    （单次/少量失败不把低样本引擎打入拒派区，避免 claim_by_tag 拒派死锁）；
    total_tasks 未知（旧档/兼容 mock）时维持原判定。

    Issue #6475：候可用性 = **实时心跳存活 AND 健康分达阈值**。读档路径
    （get_health_score 非现算）不携带实时心跳（heartbeat_alive=None），且写档
    可能是「曾经心跳失联导致分数被强制 0」留下的旧值——若只看旧分，在线引擎会
    在上一次瞬时失联后长期被判不可用（seq=202435 根因）。这里在含读档标记时
    补查实时心跳；心跳已存活且**健康档已过期**但旧分不达标时现算一次再判定，
    既不以过期 0 分拒派在线引擎，也尊重写侧新鲜落表的不健康结论。
    """
    if not runtime_id:
        return True  # runtime_id=0（广播/未绑定）不参与健康过滤
    _thr = threshold if threshold is not None else _HEALTH_THRESHOLD
    data = get_health_score(runtime_id, force_refresh=force_refresh)
    if not isinstance(data, dict):
        return True  # 读不到健康档时 fail-open（不阻塞派发）
    # 仅读档路径（显式带 heartbeat_alive 键但为 None）才补查实时心跳；现算档
    # 已含判定结果，测试/兼容 mock 无该键时维持原分数口径（不引入额外查询）。
    if "heartbeat_alive" in data and data.get("heartbeat_alive") is None:
        alive = _fetch_heartbeat(runtime_id)
        if not alive:
            return False
        if int(data.get("health_score") or 0) < _thr and _score_row_stale(
                data.get("updated_at")):
            # 心跳已存活且档已过期（刷新调度未覆盖本进程）→ 现算一次再判。
            fresh = get_health_score(runtime_id, force_refresh=True)
            if isinstance(fresh, dict):
                data = fresh
            if not data.get("heartbeat_alive"):
                return False
    _total = data.get("total_tasks")
    if _total is None or _total >= _MIN_SAMPLES:
        if int(data.get("consecutive_failures") or 0) >= _MAX_CONSECUTIVE_FAILURES:
            return False
    return int(data.get("health_score") or 0) >= _thr


def _score_row_stale(updated_at) -> bool:
    """健康档是否已过期（超过心跳失联阈值未刷新）。

    过期档可能停在「上次心跳失联时被强制 0」的旧值；新鲜档则视为写侧刚落的
    真实结论（例如任务终态即时重算），不得因心跳在线而推翻。
    """
    from src.domains.runtime.engine.health import parse_dt
    ts = parse_dt(updated_at) if updated_at else None
    if ts is None:
        return True
    try:
        return (time.time() - ts) > _heartbeat_stale_threshold()
    except (TypeError, ValueError, OverflowError):
        return True


def filter_healthy(runtime_ids: list[int], threshold: int | None = None,
                   force_refresh: bool = False) -> list[int]:
    """从候选引擎列表中过滤出健康的引擎。

    全部不健康时返回空列表（调用方应调 best_fallback 降级兜底）。
    """
    if not runtime_ids:
        return list(runtime_ids)
    healthy = [rid for rid in runtime_ids if is_healthy(rid, threshold, force_refresh)]
    return healthy


def best_fallback(runtime_ids: list[int], force_refresh: bool = False) -> int | None:
    """全部不健康时的降级兜底：返回健康分最高的引擎。

    无候选返回 None。
    """
    if not runtime_ids:
        return None
    scores = get_health_scores(runtime_ids, force_refresh=force_refresh)
    if not scores:
        return None
    best_rid = max(scores.keys(), key=lambda rid: scores[rid]["health_score"])
    return best_rid


def filter_or_fallback(runtime_ids: list[int], threshold: int | None = None,
                       force_refresh: bool = False) -> list[int]:
    """派发链路增强层入口：先过滤健康的，全部不健康时降级取最优。

    始终返回非空列表（只要输入非空），保证派发不会因健康度过滤而无机器可用。
    """
    if not runtime_ids:
        return list(runtime_ids)
    healthy = filter_healthy(runtime_ids, threshold, force_refresh)
    if healthy:
        return healthy
    # 全部不健康 → 降级兜底取健康分最高的
    best_rid = best_fallback(runtime_ids, force_refresh=force_refresh)
    if best_rid is not None:
        log.info(f"health_scorer: all candidates unhealthy, fallback to best={best_rid}")
        return [best_rid]
    return list(runtime_ids)  # 兜底失败时返回原列表（不阻塞派发）


def invalidate_cache(runtime_id: int = 0):
    """清除缓存（任务终态后可调，强制下次重新计算）。"""
    with _cache_lock:
        if runtime_id:
            _cache.pop(runtime_id, None)
        else:
            _cache.clear()


def reset_health(runtime_id: int) -> dict | None:
    """重置单个引擎的健康分（Issue #394）。

    管理员/仓库成员/个人设备 owner 通过 health-reset 管理接口调用：
    写入 agent_runtimes.health_reset_at = 当前 UTC 时间作为赦免点，
    随后清缓存并强制重算——统计窗口从重置点重新开始（见 _effective_window_start），
    此前误降级/历史故障导致的低分被赦免，引擎可恢复参与调度。

    返回重置后的健康度数据 dict；runtime_id 非法（0）时返回 None，不做写入。
    """
    if not runtime_id:
        return None
    reset_at = _utcnow().isoformat()
    try:
        with _lock():
            c = _db().cursor()
            c.execute(
                "UPDATE agent_runtimes SET health_reset_at=? WHERE id=?",
                (reset_at, runtime_id))
            _db().commit()
    except Exception as e:
        log.warning(f"health_scorer: reset_health failed for runtime={runtime_id}: {e}")
        return None
    invalidate_cache(runtime_id)
    log.info(f"health_scorer: health reset for runtime={runtime_id} reset_at={reset_at}")
    data = get_health_score(runtime_id, force_refresh=True)
    if data:
        data["health_reset_at"] = reset_at
    return data


def _empty_score(runtime_id: int) -> dict:
    """空健康度数据（runtime_id=0 或无效时）。"""
    data = {
        "runtime_id": runtime_id,
        "health_score": 100,
        "total_tasks": 0,
        "failed_tasks": 0,
        "failed_tasks_effective": 0,
        "completed_tasks": 0,
        "zero_delivery_tasks": 0,
        "consecutive_failures": 0,
        "failure_rate": 0.0,
        "last_status": "",
        "last_failure_at": "",
        "heartbeat_alive": True,  # runtime_id=0（广播）不参与心跳判定
        "window_days": _WINDOW_DAYS,
        "failure_decay_hours": _FAILURE_DECAY_HOURS,
        "updated_at": _utcnow().isoformat(),
    }
    data.update(_stats_caliber_fields())
    data.update(_derive_health_flag(data))
    data.update(_session_fields(runtime_id))
    return data


def record_task_completion(runtime_id: int, status: str):
    """任务终态后调用，即时计算并持久化健康度到 DB + 刷新缓存。

    Issue #85: 改为即时模式——任务完成时立刻重新计算健康分并写入
    runtime_health_scores 表，增强健康度分析的及时性。
    不改变广播/分发语义——仅在任务终态后异步刷新。

    Issue #4346（复审 R1）：session 熔断/半开的收口**不在这里**。它必须覆盖全部终态
    （取消 / exit!=0 业务失败 / 超时判死），而本函数只拿得到「是 completed 就复位」这
    一半语义；收口点已统一到 `service.update_task_status` 终态事务内的
    `session_guard.note_claim_outcome(c, runtime_id, status)`（方案 §4 的
    note_claim_outcome 落点）。这里只做健康分重算，避免两处口径再分叉。
    ``status`` 保留形参仅供调用方兼容（健康分只看终态事实，不再据此改 session 状态）。
    """
    if runtime_id:
        try:
            _compute_and_persist(runtime_id)
        except Exception as e:
            log.warning(f"health_scorer: record_task_completion failed for runtime={runtime_id}: {e}")
            invalidate_cache(runtime_id)


# ===== 健康度汇总（供 API 查询 / 分析脚本）=====

def get_all_health_scores(force_refresh: bool = False) -> list[dict]:
    """获取所有已注册引擎的健康度（供 API 查询 / 前端展示）。

    从 agent_runtimes 表读所有引擎 id，走 get_health_scores 批量读档 + 批量
    session 态（Issue #6864：逐台调会把 N 次读排进全局 db_lock，列表/概览
    接口每请求 N 次，实测 340 台 → 340 次/请求）。
    """
    try:
        with _lock():
            c = _db().cursor()
            c.execute("SELECT id FROM agent_runtimes ORDER BY id")
            rids = [r[0] for r in c.fetchall()]
    except Exception as e:
        log.warning(f"health_scorer: get_all_health_scores failed: {e}")
        return []
    scores = get_health_scores(rids, force_refresh=force_refresh)
    return [scores[rid] for rid in rids if rid in scores]


# ===== Issue #85: 定时刷新调度器 =====

_REFRESH_INTERVAL = int(os.environ.get("HEALTH_REFRESH_INTERVAL", "60"))  # 默认 1 分钟
# 周期从 300s 收到 60s：心跳/失联是秒级事实，5 分钟的刷新间隔会让「心跳已恢复」
# 与「分数还是 0」并存好几分钟（用户侧看到的就是「接入引擎健康分全是 0」）。
# 7~20 个引擎的量级下每分钟一轮的查询成本可以忽略。
_refresh_thread: threading.Thread | None = None
_refresh_stop = threading.Event()


def _refresh_all_loop():
    """后台循环：定期对所有引擎强制刷新健康分并持久化到 DB。

    覆盖场景：
    - 引擎离线后无任务事件 → record_task_completion 不会被触发，需定时刷新
    - 引擎心跳超时 → _fetch_heartbeat 判定失联，score 降为 0
    - 服务重启后缓存清空 → 首次查询走 DB 旧值，定时刷新纠正
    """
    log.info(f"health_scorer: refresh loop started (interval={_REFRESH_INTERVAL}s)")
    while not _refresh_stop.is_set():
        if _refresh_stop.wait(_REFRESH_INTERVAL):
            break  # stop 信号
        try:
            with lock_owner("health:refresh:ids"):
                with _lock():
                    c = _db().cursor()
                    c.execute("SELECT id FROM agent_runtimes ORDER BY id")
                    rids = [r[0] for r in c.fetchall()]
            stale = 0
            for rid in rids:
                try:
                    with _cache_lock:
                        old = _cache.get(rid, {}).get("data", {}).get("health_score")
                    data = _compute_and_persist(rid)
                    if old is not None and data["health_score"] != old:
                        log.info(f"health_scorer: refresh rid={rid} score {old} -> {data['health_score']}")
                    if data["health_score"] == 0 and data["heartbeat_alive"] is False:
                        stale += 1
                except Exception as e:
                    log.warning(f"health_scorer: refresh failed for rid={rid}: {e}")
            if stale:
                log.info(f"health_scorer: refresh loop done, {stale}/{len(rids)} engine(s) offline")
        except Exception as e:
            log.warning(f"health_scorer: refresh loop error: {e}")
    log.info("health_scorer: refresh loop stopped")


def start_health_refresh_scheduler():
    """启动后台定时刷新线程（幂等，重复调用不创建多个线程）。"""
    global _refresh_thread
    if _refresh_thread and _refresh_thread.is_alive():
        return
    _refresh_stop.clear()
    _refresh_thread = threading.Thread(target=_refresh_all_loop, daemon=True)
    _refresh_thread.start()


def stop_health_refresh_scheduler():
    """停止定时刷新线程（服务关闭时调用）。"""
    _refresh_stop.set()
    if _refresh_thread:
        _refresh_thread.join(timeout=5)
