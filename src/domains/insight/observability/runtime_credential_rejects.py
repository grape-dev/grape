"""runtime 凭据拒绝事实（`grape_t_obs_runtime_credential_rejects`）——Issue #3751。

背景：未注册主机 `124.243.148.211` 用失效 `rta_` 凭据每 ~70 秒重试一次（48–52 次/小时），
`runtime credential rejected` 只有一行 WARNING（prefix + ip）：既没法按窗口做速率统计，
也没法区分是哪个动作被拒（claim / heartbeat / env / whoami）。且 `_require_credential_ctx`
的 401 完全不落日志，whoami/env/sandbox 路径被拒时服务端零痕迹。

四条硬约束（Issue #3751 验收口径）：

1. **只存 sha256 短指纹**：`token_fp = sha256:<12>`（复用 `webhook_rejects.token_fingerprint`
   的唯一实现），绝不存明文 token 及任意长度前缀（#860 脱敏口径）。
2. **维度 = (指纹, 来源 IP)**：凭据拒绝发生在鉴权层、没有仓库上下文；这两个值正是运维定位
   「哪个残留 worker / 哪份失效凭据在重试」的最小维度。
3. **写入不阻塞 401 返回**：有界队列 + daemon 线程攒批落库（`bounded_writer` 共用实现），
   队满丢弃并计数，任何异常都不上抛——401 语义优先。
4. **能回落**：维度存在期（30 分钟）> 统计窗口（10 分钟），拒绝停掉后指标归 0 且维度仍在
   求值集合里，已 firing 的事件才能走到 `resolved`（#3750 踩过的坑）。

表归 insight 域（DDL 见 `src/domains/insight/schema_ddl.py::_OBS_RUNTIME_CREDENTIAL_REJECTS_DDL`），
速率告警的维度展开在 `alerts._platform_dim_metrics`（本模块提供窗口计数原语）。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log
from src.domains.insight.observability.bounded_writer import (
    QUEUE_MAXSIZE,
    BoundedRowWriter,
    writer_mode,
)
from src.domains.insight.observability.webhook_rejects import token_fingerprint

#: 拒绝行留存期（与 obs_log / obs_webhook_rejects 的 14 天对齐）
RETENTION_DAYS = 14
#: 清理最多每小时一次（由采样循环调用 maybe_cleanup）
CLEANUP_INTERVAL_SEC = 3600

#: 写入模式：`1`（默认）= 有界队列 + 后台线程；`sync` = 同步落库（测试/无后台线程环境）；
#: `0` = 整体关闭（只留日志）。
_DB_ENABLED, _SYNC_MODE = writer_mode("OBS_RUNTIME_CRED_REJECTS")

#: 拒绝原因取值：
#:   bad_prefix = 请求没带 rta_ 前缀（客户端把别的 token 打到 runtime 端点）
#:   not_found  = token_hash 在凭据表里查不到（凭据已删除 / 明文写错 / 从没签发）
#:   inactive   = 行存在但 status != active（已吊销但明文 token 仍留在旧主机镜像/配置里）
REASONS = ("bad_prefix", "not_found", "inactive")
#: path 列上限（防异常长 URL 撑爆行）
MAX_PATH_LEN = 200
#: ip 列 / 维度键上限：`X-Forwarded-For` 首段由请求方任意构造，必须截断防行放大
MAX_IP_LEN = 64
#: 同一 (指纹, IP) 维度的台账/日志采样窗口：每窗口最多 1 行 + 1 条 WARNING，
#: 其余只推进 `RUNTIME_CREDENTIAL_REJECTED_TOTAL`（指标按 reason 低基数，速率观测不受影响）。
SAMPLE_WINDOW_SEC = 60
#: 采样状态表上限：维度键由请求方可控，必须封顶防内存放大
MAX_SAMPLE_KEYS = 4096

_INSERT_SQL = ("INSERT INTO grape_t_obs_runtime_credential_rejects "
               "(id, token_fp, ip, method, path, reason, credential_id, credential_status, created_at) "
               "VALUES (?,?,?,?,?,?,?,?,?)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _iso_before(seconds: float = 0, days: float = 0) -> str:
    delta = timedelta(seconds=seconds, days=days)
    return (datetime.now(timezone.utc) - delta).isoformat(timespec="microseconds")


def dim_key(token_fp: str, ip: str) -> str:
    """告警维度键：`cred:<sha256:12>@ip:<ip>`（指纹或 IP 缺失时用 `-` 占位）。"""
    return f"cred:{token_fp or '-'}@ip:{ip or '-'}"


def clean_path(path: Any) -> str:
    """路径归一：去掉 query（防御把 token 写进 query 的客户端）并截断。"""
    p = str(path or "").split("?", 1)[0].split("#", 1)[0]
    return p[:MAX_PATH_LEN]


def clean_ip(ip: Any) -> str:
    """IP 归一：`X-Forwarded-For` 首段由请求方任意构造，截断到 `MAX_IP_LEN`。"""
    return str(ip or "").strip()[:MAX_IP_LEN]


def _row(token_fp: str, ip: str, method: str, path: str, reason: str,
         credential_id: int, credential_status: str) -> tuple:
    return (token_fp or "", clean_ip(ip), (method or "").upper()[:16], clean_path(path),
            reason or "not_found", int(credential_id or 0), credential_status or "", _now_iso())


# ---------------------------------------------------------------- 同维度采样
#: 台账采样状态：`dim_key -> 上次落行时刻`（每 `SAMPLE_WINDOW_SEC` 最多 1 行）
_ledger_sample_seen: Dict[str, float] = {}
_ledger_sample_lock = threading.Lock()
#: WARNING 采样状态：与台账各自独立（日志降采样不因落库开关而失效）
_log_sample_seen: Dict[str, float] = {}
_log_sample_lock = threading.Lock()


def _sample_accept(seen: Dict[str, float], lock: threading.Lock, token_fp: str, ip: str,
                   window_sec: float = SAMPLE_WINDOW_SEC) -> bool:
    now = time.time()
    # 采样键必须与落库维度同口径：先用 `clean_ip` 截断，否则同一 64 字符前缀下的
    # 不同长尾会各自成键，未认证请求仍可通过变造 XFF 放大台账行与 WARNING。
    key = dim_key(token_fp, clean_ip(ip))
    with lock:
        last = seen.get(key)
        if last is not None and now - last < float(window_sec):
            return False
        seen[key] = now
        if len(seen) > MAX_SAMPLE_KEYS:
            # 先清出窗口外的旧键；仍超限则按插入顺序裁掉最旧的一半（dict 保序）
            stale_cutoff = now - max(float(window_sec), 1.0) * 2
            for _k in [k for k, v in seen.items() if v < stale_cutoff]:
                seen.pop(_k, None)
            if len(seen) > MAX_SAMPLE_KEYS:
                for _k in list(seen)[:len(seen) - MAX_SAMPLE_KEYS]:
                    seen.pop(_k, None)
        return True


def accept_log_sample(token_fp: str, ip: str,
                      window_sec: float = SAMPLE_WINDOW_SEC) -> bool:
    """同一 (指纹, IP) 维度的 WARNING 是否需要输出（每窗口最多 1 条，防日志放大）。"""
    return _sample_accept(_log_sample_seen, _log_sample_lock, token_fp, ip, window_sec)


def reset_sampling() -> None:
    """清空台账/日志采样状态（测试与配置热更新用）。"""
    with _ledger_sample_lock:
        _ledger_sample_seen.clear()
    with _log_sample_lock:
        _log_sample_seen.clear()


_WRITER = BoundedRowWriter(label="obs runtime credential rejects", insert_sql=_INSERT_SQL,
                          thread_name="obs-runtime-cred-reject-writer", uuid_id=True)


class _RejectRecorder(BoundedRowWriter):
    """拒绝事实记录器（有界队列 + 后台攒批落库，实现见 `bounded_writer`）。"""

    def __init__(self, maxsize: int = QUEUE_MAXSIZE) -> None:
        super().__init__(label="obs runtime credential rejects", insert_sql=_INSERT_SQL,
                         maxsize=maxsize, thread_name="obs-runtime-cred-reject-writer",
                         uuid_id=True)

    def record(self, token_fp: str, ip: str = "", method: str = "", path: str = "",
               reason: str = "not_found", credential_id: int = 0,
               credential_status: str = "") -> bool:
        """入队一条拒绝事实；返回是否入队成功（队满/关闭 → False，绝不抛）。"""
        return self.enqueue(_row(token_fp, ip, method, path, reason,
                                 credential_id, credential_status))


_recorder: Optional[_RejectRecorder] = None
_recorder_lock = threading.Lock()


def _get_recorder() -> _RejectRecorder:
    global _recorder
    if _recorder is None:
        with _recorder_lock:
            if _recorder is None:
                _recorder = _RejectRecorder()
                _recorder.start()
    return _recorder


def record_reject(token: Any, ip: str = "", method: str = "", path: str = "",
                  reason: str = "not_found", credential_id: int = 0,
                  credential_status: str = "") -> bool:
    """记录一次 runtime 凭据拒绝（Issue #3751 的唯一写入入口）。

    指纹由本函数计算（调用方只传原始 token，避免日志口径与落库口径各算一套）。
    `OBS_RUNTIME_CRED_REJECTS=0` 时整体跳过（只保留调用方日志）。

    采样：**计数器每次都自增**（速率观测不受采样影响），但同一 (指纹, IP) 维度每
    `SAMPLE_WINDOW_SEC` 最多落 1 行台账，其余只计数——未认证请求可公网直达本端点，
    行数与单行体积不能由请求方任意放大。返回是否真的落了行（采样淘汰/队满/关闭 → False）。
    """
    # 计数器先于台账开关自增：`OBS_RUNTIME_CRED_REJECTS=0` 只关台账，不能连带让
    # `deploy/alerts.yml` 的 GrapeRuntimeCredentialRejectByReason 失明。
    try:
        from src.domains.insight.observability import RUNTIME_CREDENTIAL_REJECTED_TOTAL
        RUNTIME_CREDENTIAL_REJECTED_TOTAL.labels(reason=reason or "not_found").inc()
    except Exception as e:  # noqa: BLE001 - 指标不可用不影响落库（只记 DEBUG，别把拒绝打挂）
        log.debug(f"obs runtime credential reject counter unavailable: {e}")
    if not _DB_ENABLED:
        return False
    token_fp = token_fingerprint(token)
    if not _sample_accept(_ledger_sample_seen, _ledger_sample_lock, token_fp, ip):
        return False
    if _SYNC_MODE:
        # sync 模式：无后台线程、直接落库（测试与不允许长驻线程的环境）
        return _WRITER.write_rows([_row(token_fp, ip, method, path, reason,
                                        credential_id, credential_status)])
    try:
        return _get_recorder().record(token_fp, ip, method, path, reason,
                                      credential_id, credential_status)
    except Exception as e:  # noqa: BLE001 - 任何异常都不得影响 401 返回
        log.debug(f"obs runtime credential reject record failed: {e}")
        return False


def flush(timeout: float = 2.0) -> None:
    """把队列刷盘（测试与优雅关闭用）。"""
    if _recorder is not None:
        _recorder.flush(timeout)


def stats() -> Dict[str, int]:
    return _recorder.stats() if _recorder is not None else {
        "queued": 0, "written": 0, "dropped": 0, "failed": 0}


def count_recent_split(cursor, window_sec: float = 600.0,
                       presence_sec: float = 1800.0) -> Dict[str, int]:
    """近 `presence_sec` 秒内有拒绝的 (指纹, IP) → 其在近 `window_sec` 秒内的计数。

    **一条 SQL 同时回答两个问题**：「哪些维度仍处于存在期内」与「各自窗口内多少次」。
    存在期内但窗口内为 0 的维度同样出现在结果里（value=0）：告警求值据此走 resolved
    分支，而不是把维度从本轮集合里摘掉（摘掉后已 firing 的事件永远等不到恢复）。

    存在期必须 ≥ 统计窗口（`alerts.RUNTIME_CRED_REJECT_PRESENCE_SEC` 1800s > 窗口 600s）。
    时间比较用 ISO 字符串（写入方统一 ISO(UTC)）。返回键为 `dim_key(token_fp, ip)`。
    """
    window_cutoff = _iso_before(seconds=window_sec)
    presence_cutoff = _iso_before(seconds=presence_sec)
    cursor.execute("SELECT token_fp, ip,"
                   " SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END)"
                   " FROM grape_t_obs_runtime_credential_rejects"
                   " WHERE created_at >= ? GROUP BY token_fp, ip",
                   (window_cutoff, presence_cutoff))
    out: Dict[str, int] = {}
    for row in cursor.fetchall() or []:
        # SUM/COUNT 是整型聚合：row[2] 只可能是 int/None，无需防御性异常分支
        out[dim_key(str(row[0] or ""), str(row[1] or ""))] = int(row[2] or 0)
    return out


def count_recent(cursor, window_sec: float = 600.0) -> Dict[str, int]:
    """近 `window_sec` 秒内按维度的拒绝计数（窗口即存在期，退化形态）。"""
    return count_recent_split(cursor, window_sec=window_sec, presence_sec=window_sec)


_last_cleanup = 0.0


def maybe_cleanup(interval: int = CLEANUP_INTERVAL_SEC, days: int = RETENTION_DAYS) -> int:
    """按留存期删除过期拒绝行（最多每 `interval` 秒执行一次），返回删除行数。"""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < float(interval or 0):
        return 0
    _last_cleanup = now
    cutoff = _iso_before(days=days)
    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("insight", write=True) as c:
            c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects WHERE created_at != ''"
                      " AND created_at < ?", (cutoff,))
            n = int(c.rowcount or 0)
        if n:
            log.info(f"obs runtime credential rejects cleanup: removed {n} rows older than {days}d")
        return n
    except Exception as e:  # noqa: BLE001 - 清理失败不影响主链路
        log.warning(f"obs runtime credential rejects cleanup failed: {e}")
        return 0

# ===== 迁移实现（Issue #3751）：建表 + (created_at, token_fp, ip) 时间窗索引 =====
# 为什么在这里：表归 insight 域（DDL 见 `schema_ddl._OBS_RUNTIME_CREDENTIAL_REJECTS_DDL`），
# 建表/建索引语句若写在 `src/api/db_setup.py` 会被 tests/arch/test_foreign_table_refs.py
# 判成 api 层新增跨域引用；注册（register_migration）仍由 db_setup 做，本模块只导出实现。
# 存量库不跑 `_create_tables()`（PR #2157 复审 C2 的教训）：注册式迁移自己建，才盖得上章。

TABLE = "grape_t_obs_runtime_credential_rejects"
TIME_INDEX = "idx_grape_t_obs_runtime_credential_rejects_time_dim"
#: MySQL 索引前缀长度：token_fp / ip / created_at 是 TEXT，不带前缀会 1170。
_MYSQL_INDEX_PREFIX = 191


def _migration_conn():
    """迁移专用连接（三库模式切 insight 域，单库回落进程库）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)


def ensure_table(conn: Any = None) -> bool:
    """建表（缺失才建；幂等）。返回 True=本次新建，False=已在位。

    不依赖 `_create_tables()`（存量库不跑）——注册式迁移自己建，才盖得上章。
    """
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import _OBS_RUNTIME_CREDENTIAL_REJECTS_DDL

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if ds._table_present(c, TABLE):
        return False
    c.execute(_OBS_RUNTIME_CREDENTIAL_REJECTS_DDL)
    target.commit()
    return True


def verify_table(conn: Any = None) -> None:
    """后置校验：表在位才揭章；缺失 raise（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"202611260006 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"202611260006 post_check 通过：{TABLE} 在位")


def ensure_time_index(conn: Any = None) -> bool:
    """补 `(created_at, token_fp, ip)` 时间窗索引（幂等）。返回 True=本次新建。

    速率告警求值 + 14 天留存清理都是 `WHERE created_at >= ?` / `< ?` 且不带维度等值，
    故 created_at 必须在前；维度列作覆盖列供 GROUP BY。
    """
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    ensure_table(target)
    c = target.cursor()
    if ds._index_present(c, TABLE, TIME_INDEX):
        return False
    if ds._mysql_backend():
        ddl = (f"CREATE INDEX {TIME_INDEX} ON {TABLE}"
               f"(created_at({_MYSQL_INDEX_PREFIX}), token_fp({_MYSQL_INDEX_PREFIX}), ip({_MYSQL_INDEX_PREFIX}))")
    else:
        ddl = f"CREATE INDEX {TIME_INDEX} ON {TABLE}(created_at, token_fp, ip)"
    try:
        c.execute(ddl)
    except Exception as e:  # noqa: BLE001 - 1061 = 并发建好，视为建成
        if "1061" in str(e) or "already exists" in str(e).lower():
            log.info(f"{TIME_INDEX} 已存在（1061），视为建成")
        else:
            target.rollback()
            raise
    target.commit()
    return True


def verify_time_index(conn: Any = None) -> None:
    """后置校验：表 + 时间窗索引都在位才盖章。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if not ds._table_present(c, TABLE):
        raise RuntimeError(f"202611260007 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    if not ds._index_present(c, TABLE, TIME_INDEX):
        raise RuntimeError(
            f"202611260007 post_check 未收敛：{TIME_INDEX} 缺失（索引未建成，不盖章，下次启动重试）")
    log.info(f"202611260007 post_check 通过：{TIME_INDEX} 在位")
