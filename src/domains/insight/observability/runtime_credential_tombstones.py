"""runtime 凭据撤销墓碑（`grape_t_obs_runtime_credential_tombstones`）——Issue #7375。

背景：「吊销=物理删除凭据行」（2026-08-17 用户裁定）后，残留 worker 拿旧 token 继续心跳，
401 路径 `_credential_row_by_hash` 查不到行 → `diag` 恒为 `unknown`，凭据归因断链；burst
聚合告警只有 per-master 进程内存态，三台 master 同秒各出一条（06:27:06/07 实证）。

四条硬约束（Issue #7375 验收口径）：

1. **写入口在 revoke 删行前**（mgmt `_revoke_runtime_credential_impl`）：行还在时捕获
   token_hash/name/device_name/owner_name 快照；写入 best-effort，任何失败只告警、
   绝不阻断吊销主链路。
2. **读入口在 401 路径**（runtime `_reject_credential`）：`row=None` 时按 sha256(token)
   全量 hex 精确反查；查询走锁外只读连接（复用 `_credential_row_by_hash` 模式），
   失败静默回落 `unknown`，**绝不改变 401 返回**。
3. **24h 跨 master 抑制靠 DB 行内 CAS**：`last_burst_alarm_at` 单条 UPDATE 比较并交换，
   rowcount=1 才出声——多 master 并发只有单赢家，时钟偏差不影响单赢家语义。
   抑制键只对墓碑命中 hash 生效（revoke 由登录态触发，键空间有界，公网 token
   洪泛无法借抑制键放大表写入）。
4. **只存 hash 族**：token_hash 是 sha256 全量 hex、token_fp 是 `sha256:<12>`——
   绝不存明文 token / 任意长度前缀（#860 脱敏口径，#3750/#3751 同族）。

表归 insight 域（DDL 见 `src/domains/insight/schema_ddl.py::
_OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL`），存量库建表由注册式迁移 202612170003
完成（fn=ensure_table / post_check=verify_table，本模块导出实现）。
行增长有界（一次吊销一行，登录态低频动作），不做留存清理。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str

#: 跨 master burst 聚合抑制窗口（秒）：同 hash 全局一条聚合 ERROR。
#: 与 (ip,hash8) 10 分钟内存窗口（runtime 侧 `_cred_reject_window`）分层：
#: 本层只对墓碑命中 hash 生效，覆盖「三台 master 各自过内存窗口」的重复上报。
BURST_ALARM_WINDOW_SEC = 86400.0

#: 「需重新签发」待办的拒绝活动窗口（秒）：墓碑命中且窗口内仍有拒绝 = 风暴未收口。
REISSUE_WINDOW_SEC = 3600.0

TABLE = "grape_t_obs_runtime_credential_tombstones"

#: token_hash / device_name 等文本列截断上限（防异常长值撑爆行）
_MAX_TEXT = 191

_INSERT_SQL = ("INSERT INTO grape_t_obs_runtime_credential_tombstones "
               "(id, credential_id, token_hash, token_fp, name, device_name, owner_name, "
               "revoked_at, last_burst_alarm_at) VALUES (?,?,?,?,?,?,?,?,?)")

_BURST_CAS_SQL = ("UPDATE grape_t_obs_runtime_credential_tombstones "
                  "SET last_burst_alarm_at=? WHERE token_hash=? "
                  "AND (last_burst_alarm_at='' OR last_burst_alarm_at IS NULL "
                  "OR last_burst_alarm_at<?)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _iso_before(seconds: float) -> str:
    from datetime import timedelta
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


def write_tombstone(credential_id: int, token_hash: str, name: str = "",
                    device_name: str = "", owner_name: str = "") -> bool:
    """吊销删行前写墓碑（幂等 upsert，键 = token_hash）。返回是否落库。

    同一 token_hash 重复吊销（理论不可达：行已删）→ 覆盖快照但**保留**
    `last_burst_alarm_at`（抑制状态属于观测事实，不属于凭据快照）。
    任何异常只告警不上抛——吊销主链路优先。
    """
    th = _clean(token_hash, 64)
    if not th:
        return False
    row_id = uuid7_str()
    snap = (int(credential_id or 0), th, token_fp_of(th), _clean(name),
            _clean(device_name), _clean(owner_name))
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("insight", write=True) as c:
            cur = c.execute(
                "UPDATE grape_t_obs_runtime_credential_tombstones SET credential_id=?, "
                "token_fp=?, name=?, device_name=?, owner_name=?, revoked_at=? "
                "WHERE token_hash=?", (snap[0], snap[2], snap[3], snap[4], snap[5],
                                       _now_iso(), th))
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                c.execute(_INSERT_SQL, (row_id, *snap, _now_iso(), ""))
        return True
    except Exception as e:  # noqa: BLE001 - 墓碑失败绝不阻断吊销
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
    except Exception as e:  # noqa: BLE001 - 反查失败 = 无墓碑，401 照常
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
    except Exception as e:  # noqa: BLE001 - 抑制失败不得吞告警
        log.debug(f"obs runtime credential tombstone burst accept skipped: {e}")
        return True


def _row_exists(c, token_hash: str) -> bool:
    c.execute("SELECT 1 FROM grape_t_obs_runtime_credential_tombstones "
              "WHERE token_hash=?", (token_hash,))
    return c.fetchone() is not None


def reissue_todos(window_sec: float = REISSUE_WINDOW_SEC) -> List[Dict[str, Any]]:
    """「需重新签发」待办：墓碑命中且近窗口内拒绝台账仍有活动的凭据。

    拒绝活动按 `token_fp`（两表同源指纹，见 `token_fp_of`）对表
    `grape_t_obs_runtime_credential_rejects`；窗口外无活动 → 风暴已收口，不出待办。
    查询失败 → 空列表（管理台待办是派生观测，缺了不影响列表主响应）。
    """
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("insight") as c:
            c.execute("SELECT credential_id, token_hash, name, device_name, owner_name, "
                      "revoked_at FROM grape_t_obs_runtime_credential_tombstones "
                      "WHERE token_hash!='' ORDER BY credential_id")
            rows = c.fetchall() or []
            if not rows:
                return []
            cutoff = _iso_before(float(window_sec))
            marks = ",".join("?" for _ in rows)
            c.execute("SELECT token_fp, COUNT(*), MAX(created_at) FROM "
                      "grape_t_obs_runtime_credential_rejects WHERE created_at>=? "
                      "AND token_fp IN (" + marks + ") GROUP BY token_fp",
                      (cutoff, *[token_fp_of(r[1]) for r in rows]))
            act = {str(r[0] or ""): (int(r[1] or 0), str(r[2] or ""))
                   for r in c.fetchall() or []}
        todos: List[Dict[str, Any]] = []
        for cid, th, name, device, owner, revoked_at in rows:
            hit = act.get(token_fp_of(th))
            if not hit or hit[0] <= 0:
                continue
            todos.append({"credential_id": int(cid or 0), "hash8": th[:8],
                          "name": str(name or ""), "device_name": str(device or ""),
                          "owner_name": str(owner or ""),
                          "revoked_at": str(revoked_at or ""),
                          "rejects_in_window": hit[0], "last_reject_at": hit[1]})
        return todos
    except Exception as e:  # noqa: BLE001 - 待办缺失不影响列表主响应
        log.debug(f"obs runtime credential reissue todos skipped: {e}")
        return []


# ===== 迁移实现（Issue #7375）：存量库建表 =====
# 与 runtime_credential_rejects（#3751）同一形态：`_NEW_TABLES` 只在新装库首跑，
# 存量库（已盖 legacy-stamp）不跑老轨 → 表必须由注册式迁移自己建（幂等：缺失才建），
# 注册（register_migration）在 src/api/db_setup.py（version=202612170003）。

def ensure_table(conn: Any = None) -> bool:
    """建表（缺失才建；幂等）。返回 True=本次新建，False=已在位。"""
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import _OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    if ds._table_present(c, TABLE):
        return False
    c.execute(_OBS_RUNTIME_CREDENTIAL_TOMBSTONES_DDL)
    target.commit()
    return True


def verify_table(conn: Any = None) -> None:
    """后置校验：表在位才揭章；缺失 raise（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"202612170003 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"202612170003 post_check 通过：{TABLE} 在位")


def _migration_conn():
    """迁移专用连接（三库模式切 insight 域，单库回落进程库）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)
