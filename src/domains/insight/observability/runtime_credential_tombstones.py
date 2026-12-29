"""runtime 凭据撤销墓碑（`grape_t_obs_runtime_credential_tombstones`）。

吊销即物理删除凭据行，删除后 401 归因只能靠删除前落库的快照——本表在 revoke 删行前
捕获、删行提交后写入一行 hash 快照（token_hash / token_fp + 设备、归属与可见性快照）。

不变量：

- **快照先于删除、写入后于删除**：字段在行还在时读取，墓碑在删行提交后写入——删除
  回滚不会留下「活跃凭据的墓碑」。写入 best-effort，任何失败只告警，绝不阻断吊销主链路。
- **读入口在 401 路径**（runtime `_reject_credential`）：`row=None` 时按 sha256(token)
  全量 hex 精确反查；查询失败静默回落 `unknown`，**绝不改变 401 返回**。
- **跨 master 抑制靠行内 CAS**：`last_burst_alarm_at` 单条 UPDATE 比较并交换，
  rowcount=1 才出声——多 master 并发只有单赢家，时钟偏差不影响单赢家语义。抑制只对
  墓碑命中 hash 生效（revoke 由登录态触发，键空间有界）。
- **只存 hash 族**：token_hash 是 sha256 全量 hex、token_fp 是 `sha256:<12>`——绝不存
  明文 token / 任意长度前缀（#860 脱敏口径）。
- **可见性快照**：org_id / scope / owner_id / repo_key 记录吊销归属；「需重新签发」
  待办按调用方当前身份收窄后才下发，墓碑本身不提供跨租户读取。

表归 insight 域（DDL 见 `src/domains/insight/schema_ddl.py::_OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL`），
存量库的建表与补列由注册式迁移调用本模块的 ensure_* / verify_* 完成。

数值来源（Issue #4921 B2 台账；均可经环境变量覆盖，非法值回落默认；无实测项登记待决策占位）：
- BURST_ALARM_WINDOW_SEC 默认 86400s：来源=五源登记：<undecided: 缺拒签突发统计窗口业务口径测量>；待决策占位，非最终策略值；env GRAPE_OBS_CRED_TOMBSTONE_BURST_WINDOW_SEC；
- REISSUE_WINDOW_SEC 默认 3600s：来源=五源登记：<undecided: 缺重签观察期人工重绑与复验周期测量>；待决策占位，非最终策略值；env GRAPE_OBS_CRED_TOMBSTONE_REISSUE_WINDOW_SEC；
- REISSUE_TODOS_MAX 默认 50：来源=五源登记：<undecided: 缺人工跟进待办规模实测>；待决策占位，非最终策略值；env GRAPE_OBS_CRED_TOMBSTONE_REISSUE_TODOS_MAX。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from typing import Any, Dict, List, Optional

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str


def _env_window_sec(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _env_int_positive(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


BURST_ALARM_WINDOW_SEC = _env_window_sec(
    "GRAPE_OBS_CRED_TOMBSTONE_BURST_WINDOW_SEC", 86400.0)

REISSUE_WINDOW_SEC = _env_window_sec(
    "GRAPE_OBS_CRED_TOMBSTONE_REISSUE_WINDOW_SEC", 3600.0)

REISSUE_TODOS_MAX = _env_int_positive(
    "GRAPE_OBS_CRED_TOMBSTONE_REISSUE_TODOS_MAX", 50)

TABLE = "grape_t_obs_runtime_credential_tombstones"

_MAX_TEXT = 191

_SCOPE_COLUMNS = (
    ("org_id", "TEXT NOT NULL DEFAULT ''"),
    ("scope", "TEXT NOT NULL DEFAULT ''"),
    ("owner_id", "TEXT NOT NULL DEFAULT ''"),
    ("repo_key", "TEXT NOT NULL DEFAULT ''"),
)

_UPDATE_SQL = ("UPDATE grape_t_obs_runtime_credential_tombstones SET credential_id=?, "
               "token_fp=?, name=?, device_name=?, owner_name=?, org_id=?, scope=?, "
               "owner_id=?, repo_key=?, revoked_at=? WHERE token_hash=?")

_INSERT_SQL = ("INSERT INTO grape_t_obs_runtime_credential_tombstones "
               "(id, credential_id, token_hash, token_fp, name, device_name, owner_name, "
               "org_id, scope, owner_id, repo_key, revoked_at, last_burst_alarm_at) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")

_BURST_CAS_SQL = ("UPDATE grape_t_obs_runtime_credential_tombstones "
                  "SET last_burst_alarm_at=? WHERE token_hash=? "
                  "AND (last_burst_alarm_at='' OR last_burst_alarm_at IS NULL "
                  "OR last_burst_alarm_at<?)")

_REISSUE_SQL = (
    "SELECT t.credential_id, t.token_hash, t.name, t.device_name, t.owner_name, "
    "t.revoked_at, t.org_id, t.scope, t.owner_id, t.repo_key, a.n, a.last_at "
    "FROM grape_t_obs_runtime_credential_tombstones t "
    "JOIN (SELECT token_fp, COUNT(*) AS n, MAX(created_at) AS last_at "
    "      FROM grape_t_obs_runtime_credential_rejects WHERE created_at>=? "
    "      GROUP BY token_fp) a ON a.token_fp = t.token_fp "
    "WHERE t.token_hash!='' ORDER BY a.last_at DESC LIMIT ?")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _iso_before(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)) \
        .isoformat(timespec="microseconds")


def _clean(value: Any, limit: int = _MAX_TEXT) -> str:
    return ("" if value is None else str(value))[:limit]


def token_fp_of(token_hash: str) -> str:
    """由 sha256 全量 hex 派生台账口径指纹 `sha256:<12>`（token_fp 唯一实现的同口径）。

    `webhook_rejects.token_fingerprint` 对明文 token 做 sha256；本表只有 hash 形态
    （吊销时行里就是 token_hash，没有明文），sha256 幂等 → 前 12 位 hex 同值，
    两侧口径天然重合，可与 `grape_t_obs_runtime_credential_rejects.token_fp` 对表。
    """
    h = str(token_hash or "").strip().lower()
    return ("sha256:" + h[:12]) if h else ""


def write_tombstone(credential_id: int, token_hash: str, *, name: str = "",
                    device_name: str = "", owner_name: str = "", org_id: Any = "",
                    scope: str = "", owner_id: Any = "", repo_key: str = "") -> bool:
    """吊销删行后写墓碑（幂等 upsert，键 = token_hash）。返回是否落库。

    同一 token_hash 重写墓碑覆盖快照但**保留** `last_burst_alarm_at`（抑制状态属于观测
    事实，不属于凭据快照）。任何异常只告警不上抛——吊销主链路优先。
    """
    th = _clean(token_hash, 64)
    if not th:
        return False
    snap = {
        "credential_id": int(credential_id or 0),
        "token_fp": token_fp_of(th),
        "name": _clean(name),
        "device_name": _clean(device_name),
        "owner_name": _clean(owner_name),
        "org_id": _clean(org_id),
        "scope": _clean(scope, 16),
        "owner_id": _clean(owner_id),
        "repo_key": _clean(repo_key),
    }
    values = (snap["credential_id"], snap["token_fp"], snap["name"], snap["device_name"],
              snap["owner_name"], snap["org_id"], snap["scope"], snap["owner_id"],
              snap["repo_key"])
    try:
        from src.kernel.db_registry import cursor_for
        _now = _now_iso()
        with cursor_for("insight", write=True) as c:
            cur = c.execute(_UPDATE_SQL, (*values, _now, th))
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                c.execute(_INSERT_SQL, (uuid7_str(), values[0], th, *values[1:], _now, ""))
        return True
    except Exception as e:
        log.warning(f"obs runtime credential tombstone write failed "
                    f"(credential_id={credential_id}): {e}")
        return False


def lookup_tombstone(token_hash: str) -> Optional[Dict[str, Any]]:
    """按 sha256(token) 全量 hex 精确反查墓碑；无命中/查询失败 → None（回落 unknown）。

    401 路径调用：走锁外只读连接（`db_lock_held` 时回落 cursor_for，
    与 `_credential_row_by_hash` 同一降级口径），异常静默。
    """
    th = _clean(token_hash, 64)
    if not th:
        return None
    try:
        from src.kernel import db_registry
        if db_registry.db_lock_held():
            ctx = db_registry.cursor_for("insight")
        else:
            ctx = db_registry.read_cursor_for("insight")
        with ctx as c:
            c.execute("SELECT credential_id, name, device_name, owner_name, revoked_at "
                      "FROM grape_t_obs_runtime_credential_tombstones WHERE token_hash=?",
                      (th,))
            row = c.fetchone()
    except Exception as e:
        log.debug(f"obs runtime credential tombstone lookup skipped: {e}")
        return None
    if not row:
        return None
    return {"credential_id": int(row[0] or 0), "name": str(row[1] or ""),
            "device_name": str(row[2] or ""), "owner_name": str(row[3] or ""),
            "revoked_at": str(row[4] or "")}


def burst_alarm_accept(token_hash: str,
                       window_sec: float = BURST_ALARM_WINDOW_SEC) -> bool:
    """同 hash 跨 master 24h 聚合抑制：本次 burst 告警是否放行（单赢家 CAS）。

    单条 UPDATE 比较并交换 `last_burst_alarm_at`（ISO(UTC) 字符串比较即时间比较）：
    rowcount=1 → 本 master 抢到、放行；rowcount=0 → 已有 24h 内的告警或行不存在 →
    抑制。行不存在（未撤销/非墓碑 hash）按放行处理（本层只约束墓碑命中 hash，
    调用方也只在 diag=revoked_deleted 时才进来）。异常按放行处理——观测失败
    不得吞掉告警（红线方向：宁可多一条，不可静默失明）。
    """
    th = _clean(token_hash, 64)
    if not th:
        return True
    now = _now_iso()
    cutoff = _iso_before(float(window_sec))
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("insight", write=True) as c:
            cur = c.execute(_BURST_CAS_SQL, (now, th, cutoff))
            return int(getattr(cur, "rowcount", 0) or 0) > 0 or not _row_exists(c, th)
    except Exception as e:
        log.debug(f"obs runtime credential tombstone burst accept skipped: {e}")
        return True


def _row_exists(c, token_hash: str) -> bool:
    c.execute("SELECT 1 FROM grape_t_obs_runtime_credential_tombstones "
              "WHERE token_hash=?", (token_hash,))
    return c.fetchone() is not None


def reissue_todos(window_sec: float = REISSUE_WINDOW_SEC,
                  limit: int = REISSUE_TODOS_MAX) -> List[Dict[str, Any]]:
    """「需重新签发」待办：墓碑命中且近窗口内拒绝台账仍有活动的凭据。

    拒绝活动按 `token_fp`（两表同源指纹，见 `token_fp_of`）在拒绝窗口内聚合后 JOIN
    墓碑，按最近拒绝时间倒序取前 `limit` 条。返回行含吊销时的可见性快照
    （org_id/scope/owner_id/repo_key），调用方须按当前登录身份收窄后才可下发。
    查询失败 → 空列表（管理台待办是派生观测，缺了不影响列表主响应）。
    """
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("insight") as c:
            c.execute(_REISSUE_SQL, (_iso_before(float(window_sec)), int(limit)))
            rows = c.fetchall() or []
    except Exception as e:
        log.debug(f"obs runtime credential reissue todos skipped: {e}")
        return []
    todos: List[Dict[str, Any]] = []
    for row in rows:
        todos.append({
            "credential_id": int(row[0] or 0),
            "hash8": str(row[1] or "")[:8],
            "name": str(row[2] or ""),
            "device_name": str(row[3] or ""),
            "owner_name": str(row[4] or ""),
            "revoked_at": str(row[5] or ""),
            "org_id": str(row[6] or ""),
            "scope": str(row[7] or ""),
            "owner_id": str(row[8] or ""),
            "repo_key": str(row[9] or ""),
            "rejects_in_window": int(row[10] or 0),
            "last_reject_at": str(row[11] or ""),
        })
    return todos



def _close_tombstone_cursor(c: Any) -> None:
    try:
        c.close()
    except Exception as _ce:
        log.debug(f"tombstones: cursor close failed: {_ce}")


def ensure_table(conn: Any = None) -> bool:
    """建表（缺失才建；幂等）。返回 True=本次新建，False=已在位。"""
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import _OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    try:
        if ds._table_present(c, TABLE):
            return False
        c.execute(_OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL)
        target.commit()
        return True
    finally:
        _close_tombstone_cursor(c)


def verify_table(conn: Any = None) -> None:
    """后置校验：表在位才揭章；缺失 raise（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    try:
        if not ds._table_present(c, TABLE):
            raise RuntimeError(f"202612170003 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    finally:
        _close_tombstone_cursor(c)
    log.info(f"202612170003 post_check 通过：{TABLE} 在位")


def ensure_scope_columns(conn: Any = None) -> None:
    """存量库补可见性快照列（幂等；非本库基表跳过，等本域 owner 库补齐）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    try:
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612180001: {TABLE} 在本库非基表，快照列由 insight owner 库补齐")
            return
        for _col, _ddl in _SCOPE_COLUMNS:
            ds._ensure_column(c, TABLE, _col, _ddl, strict=True, force=True)
        target.commit()
    finally:
        _close_tombstone_cursor(c)


def verify_scope_columns(conn: Any = None) -> None:
    """后置校验：快照列齐全才揭章；缺失 raise（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    try:
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        _missing = [_col for _col, _ddl in _SCOPE_COLUMNS if not ds._uc_has_column(c, TABLE, _col)]
        if _missing:
            raise RuntimeError(f"202612180001 post_check 未收敛：{TABLE} 缺列 {_missing}"
                               f"（不盖章，下次启动重试）")
    finally:
        _close_tombstone_cursor(c)
    log.info(f"202612180001 post_check 通过：{TABLE} 快照列在位")


def _migration_conn():
    """迁移专用连接（三库模式切 insight 域，单库回落进程库）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)