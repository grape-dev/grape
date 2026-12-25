"""LLM broker 每节点通道凭据（random-token spec §C2/C3/C2.1）。

external 形态下独立数据面进程（proxy 节点）经控制面 /resolve-token 换真 key，
需要可鉴权、可单节点吊销的身份——替代 ctrl 票复用票据密钥的旧通道。

设计要点（spec 定稿）：
- **每节点一把 bearer key**（32B 随机，show-once）：签发响应回显一次，库里
  只存 SHA-256——库泄露不产可用凭据；HMAC 签名方案需服务端存明密钥，弃。
- **机器指纹绑定**：`sha256(/etc/machine-id)`。登记时可显式填指纹；留空则
  节点凭据首次来访时把自报指纹记为「待确认候选」（SSH first-use 式），管理台
  一键采纳后才绑定，**绝不自动放行**；绑定后不符 → 403 + 审计并保留候选告警。
  指纹只防「凭据文件外流异机使用」，不防机器被攻破（边界见 spec §C3）。
- **一机一凭据**：节点分组仅为逻辑标签；吊销/轮换半径=单机。
- **迁移期降级**：`require_node_auth` 支持 `fp_exempt=1` 节点（容器无稳定
  指纹）与「凭据已配、指纹未登记」的存量节点（只验凭据，告警不阻断）。

表归 runtime 域：签发/吊销在 server（mgmt 路由调 runtime 模块），验读在
控制面端点（跑 worker）。SQL 全 SQLite 方言（仓规，B1）。
"""

from __future__ import annotations

import hashlib
import secrets
import time

from src.kernel.config import env_int, log

TABLE = "grape_t_llm_broker_nodes"

# 迁移注册号（db_setup 登记 + post_check 报错共用）。
# Version note: renumbered from 202612240004 to 202612250002 because origin/dev
# already uses 202612240004 for issue #7799 PR subscription card materialization
# (同 provider_worker_bindings_backfill 的 202612250001 先例，避免撞号导致迁移被跳过).
# Renumbered again 202612250002 -> 202612250005 on the dev rebase: dev issue #7901
# now registers its notify preference table at 202612250002 (202612250003 reserved
# by #3394). Dev 91c8f58463 then registered its audit column-width migrations at
# 202612250004/202612250005, so the table migration shifts to 202612250006 and the
# pending-fingerprint column migration takes 202612250007 (column still runs after
# the table).
MIGRATION_VERSION = "202612250006"

# 节点周期心跳与离线阈值（单一口径供就绪闸门/管理台消费）。
# 心跳周期：运维约定——每节点周期 presence 自报，30s 覆盖控制面抖动与重启窗口。
HEARTBEAT_INTERVAL_S = env_int(
    "GRAPE_LLM_BROKER_NODE_HEARTBEAT_S", 30, minimum=5, maximum=3600)
# 离线阈值：来源 <undecided: 需部署网络抖动实测>，默认 3 个心跳周期。
NODE_OFFLINE_AFTER_S = env_int(
    "GRAPE_LLM_BROKER_NODE_OFFLINE_S", HEARTBEAT_INTERVAL_S * 3,
    minimum=15, maximum=86400)

DDL = (
    "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
    "node_id TEXT PRIMARY KEY, "
    "secret_sha256 TEXT NOT NULL UNIQUE, "
    "group_label TEXT NOT NULL DEFAULT '', "
    "fp_sha256 TEXT NOT NULL DEFAULT '', "        # 机器指纹哈希；空=未绑定/免检
    "pending_fp_sha256 TEXT NOT NULL DEFAULT '', "  # 待确认候选（节点首报，管理台采纳前不生效）
    "fp_exempt INTEGER NOT NULL DEFAULT 0, "       # 1=无稳定指纹环境，跳过指纹校验
    "enabled INTEGER NOT NULL DEFAULT 1, "
    "note TEXT NOT NULL DEFAULT '', "
    "created_at TEXT NOT NULL DEFAULT (datetime('now')), "
    "revoked_at TEXT NOT NULL DEFAULT '', "
    "last_seen_at TEXT NOT NULL DEFAULT ''"
    ")"
)

def _pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def compute_fingerprint(machine_id: str = "") -> str:
    """节点侧指纹：sha256(/etc/machine-id)。供 CLI/部署脚本与测试复用。"""
    mid = machine_id
    if not mid:
        try:
            with open("/etc/machine-id", "rb") as f:
                mid = f.read().decode("utf-8", "replace").strip()
        except Exception:
            return ""
    return hashlib.sha256(mid.encode()).hexdigest() if mid else ""


def _utc_now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def is_node_online(last_seen_at: str, now: "float | None" = None) -> bool:
    """按心跳离线阈值判活性（UTC 字串与写入侧同口径，字典序可比）。"""
    raw = str(last_seen_at or "").strip()
    if not raw:
        return False
    cut = time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.gmtime((time.time() if now is None else now) - NODE_OFFLINE_AFTER_S))
    return raw[:19] >= cut


def ensure_table(conn=None) -> bool:
    """建表（幂等）。单行种子不需要——节点语义是「有行=已登记节点」，空表=无节点。

    无 conn 时走 `_pair()`——直调 `domain_db()` 在无 DSN 拓扑返回 None，
    建表自身先炸（架构守护 B1 同族修复）。
    """
    if conn is not None:
        conn.cursor().execute(DDL)
        conn.commit()
        return True
    conn, lock = _pair()
    with lock:
        conn.cursor().execute(DDL)
        conn.commit()
    return True


def ensure_pending_fp_column(conn=None) -> bool:
    """给存量节点表补 pending_fp_sha256 列（幂等；迁移 202612250007 用）。"""
    from src.api import db_setup as ds

    if conn is None:
        conn, lock = _pair()
        with lock:
            c = conn.cursor()
            return ds._ensure_column(c, TABLE, "pending_fp_sha256",
                                     "TEXT NOT NULL DEFAULT ''", strict=True)
    c = conn.cursor()
    return ds._ensure_column(c, TABLE, "pending_fp_sha256",
                             "TEXT NOT NULL DEFAULT ''", strict=True)


def _check_table(c) -> None:
    c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛："
                           f"{TABLE} 缺表（不盖章，下次启动重试）")


def ensure_table_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        conn.cursor().execute(DDL)
        conn.commit()


def verify_table_migration() -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        _check_table(conn.cursor())


def create_node(node_id: str, group_label: str = "", fp_sha256: str = "",
                fp_exempt: bool = False, note: str = "") -> "tuple[str, str]":
    """签发节点凭据：生成 show-once secret，落指纹绑定。返回 (node_id, secret)。

    secret 仅在本返回值出现一次（调用方=管理台/CLI 负责转交运维写入 proxy
    侧 600 文件）；库里只有 hash。重复 node_id 抛 ValueError。
    """
    if not node_id:
        raise ValueError("create_node requires node_id")
    secret = secrets.token_urlsafe(32)
    # fp_sha256 留空 且未勾免检 = 进入「待首次采集」态：节点首次带凭据来访时
    # 只记录候选指纹（pending_fp_sha256），管理台一键采纳后才正式绑定。
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT 1 FROM {TABLE} WHERE node_id=?", (node_id,))
        if c.fetchone():
            raise ValueError(f"node {node_id} already exists (rotate instead)")
        c.execute(
            f"INSERT INTO {TABLE} (node_id, secret_sha256, group_label, fp_sha256, "
            f"fp_exempt, enabled, note) VALUES (?, ?, ?, ?, ?, 1, ?)",
            (node_id, hash_secret(secret), group_label or "",
             fp_sha256 or "", 1 if fp_exempt else 0, note or ""))
        conn.commit()
    _fp_state = ("bound" if fp_sha256 else
                 ("exempt" if fp_exempt else "pending"))
    log.info(f"llm-broker node created id={node_id} fp={_fp_state}")
    return node_id, secret


def rotate_node(node_id: str, actor: str = "") -> "tuple[str, str] | None":
    """轮换：签新 secret 换掉旧 hash（保留指纹/分组），旧凭据即刻失效。
    返回 (node_id, 新 secret)（show-once）；节点不存在返回 None。"""
    secret = secrets.token_urlsafe(32)
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT 1 FROM {TABLE} WHERE node_id=?", (node_id,))
        if not c.fetchone():
            return None
        c.execute(f"UPDATE {TABLE} SET secret_sha256=? WHERE node_id=?",
                  (hash_secret(secret), node_id))
        conn.commit()
    log.info(f"llm-broker node rotated id={node_id} actor={actor or '?'}")
    return node_id, secret


def set_enabled(node_id: str, enabled: bool, actor: str = "") -> bool:
    """吊销/恢复（管理台动作）。返回是否命中行。"""
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"UPDATE {TABLE} SET enabled=?, revoked_at=CASE WHEN ?=0 THEN "
            f"datetime('now') ELSE '' END WHERE node_id=?",
            (1 if enabled else 0, 1 if enabled else 0, node_id))
        n = c.rowcount
        conn.commit()
    if n:
        log.info(f"llm-broker node {'enabled' if enabled else 'revoked'} "
                 f"id={node_id} actor={actor or '?'}")
    return bool(n)


def bind_fingerprint(node_id: str, fp_sha256: str, actor: str = "") -> bool:
    """指纹确认绑定（mismatch 待确认后的管理员动作）：绑新指纹，旧的作废。
    返回是否命中行。"""
    if not fp_sha256:
        raise ValueError("bind_fingerprint requires fp_sha256")
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET fp_sha256=?, fp_exempt=0, "
                  f"pending_fp_sha256='' WHERE node_id=?", (fp_sha256, node_id))
        n = c.rowcount
        conn.commit()
    if n:
        log.info(f"llm-broker node fingerprint bound id={node_id} actor={actor or '?'}")
    return bool(n)


def mark_fp_exempt(node_id: str, actor: str = "") -> bool:
    """标记无稳定指纹环境（容器）：跳过指纹校验，凭据仍鉴权。"""
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET fp_exempt=1, fp_sha256='', "
                  f"pending_fp_sha256='' WHERE node_id=?", (node_id,))
        n = c.rowcount
        conn.commit()
    return bool(n)


_AUTH_FAIL = {"node": "unknown_or_disabled", "fingerprint": "fingerprint_mismatch",
              "fingerprint_pending": "fingerprint_pending"}


_NODE_COLUMNS = ("node_id", "group_label", "fp_sha256", "pending_fp_sha256",
                 "fp_exempt", "enabled", "note", "created_at", "revoked_at",
                 "last_seen_at")


def list_nodes() -> "list[dict]":
    """节点全量行（管理台列表）：连接与表 SQL 留在 runtime 域内。"""
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"SELECT {', '.join(_NODE_COLUMNS)} FROM {TABLE} ORDER BY node_id")
        return [dict(zip(_NODE_COLUMNS, r)) for r in c.fetchall()]


def has_enabled_node() -> bool:
    """是否至少登记了一个 enabled 节点（管理台状态行用，只回布尔不回凭据）。"""
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"SELECT 1 FROM {TABLE} WHERE enabled=1 LIMIT 1")
        return bool(c.fetchone())


def is_node_ready(row: dict) -> bool:
    """逐行就绪判据（单一来源）：启用 + 指纹已确认/免检 + 心跳未过期。

    签票闸门聚合（node_readiness_counts）与管理台节点列表共用本函数；
    就绪条件演进时只改这里，两侧不各写各的判据。
    """
    return bool(row.get("enabled")
                and (row.get("fp_exempt") or row.get("fp_sha256"))
                and is_node_online(row.get("last_seen_at")))


def node_readiness_counts() -> dict:
    """节点就绪度（签票闸门/管理台提示用）：ready=启用、指纹已确认（绑定或免检）
    且 last_seen_at 在离线阈值内；pending=启用但指纹未确认（待首次采集/待采纳）。
    已确认指纹但心跳过期（离线）的节点不计 ready。"""
    rows = list_nodes()
    total = len(rows)
    ready = sum(1 for r in rows if is_node_ready(r))
    pending = sum(1 for r in rows
                  if r.get("enabled") and not r.get("fp_exempt")
                  and not r.get("fp_sha256"))
    return {"total": total, "ready": ready, "pending": pending}


def has_ready_node() -> bool:
    """是否至少一个「就绪」节点（启用 + 指纹已确认/免检 + last_seen_at 在
    离线阈值内——在线心跳是就绪判据之一，见 node_readiness_counts）。
    签票闸门用：未就绪时 external 不得签票，避免流量先行流向未确认/离线机器。"""
    return node_readiness_counts()["ready"] > 0


def require_node_auth(node_id: str, secret: str, fp: str = "") -> "tuple[bool, str]":
    """控制面通道鉴权（/resolve-token、/usage 调用）：凭据 + 指纹双重判定。

    返回 (ok, fail_reason)；ok=True 时顺带更新 last_seen_at（不新建心跳——
    真实请求即活性）。判定序：
      1. node_id 行存在且 enabled=1，secret hash 常数时间比对；
      2. 非 fp_exempt 节点：请求指纹与绑定指纹必须一致（缺指纹头=不符——
         首绑显式的反面就是「没带指纹不算通过」）；
    任一失败返回 False + 原因（调用方审计/403），**不区分「节点不存在」与
    「凭据错」**（anti-enumeration），指纹不符单独报（那是待确认信号）。
    查库故障 raise——调用方 fail-closed 5xx，绝不回退放行。
    """
    if not node_id or not secret:
        return False, _AUTH_FAIL["node"]
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"SELECT secret_sha256, fp_sha256, fp_exempt, enabled FROM {TABLE} "
            f"WHERE node_id=?", (node_id,))
        row = c.fetchone()
        if not row or not row[3]:
            return False, _AUTH_FAIL["node"]
        import hmac as _hmac
        if not _hmac.compare_digest(str(row[0]), hash_secret(secret)):
            return False, _AUTH_FAIL["node"]
        bound_fp, exempt = str(row[1] or ""), bool(row[2])
        _seen = _utc_now_str()
        if exempt:
            c.execute(f"UPDATE {TABLE} SET last_seen_at=? WHERE node_id=?",
                      (_seen, node_id))
            conn.commit()
            return True, ""
        if not fp:
            return False, _AUTH_FAIL["fingerprint"]
        if bound_fp:
            if not _hmac.compare_digest(bound_fp, fp):
                return False, _AUTH_FAIL["fingerprint"]
            c.execute(f"UPDATE {TABLE} SET last_seen_at=? WHERE node_id=?",
                      (_seen, node_id))
            conn.commit()
            return True, ""
        # 尚未绑定指纹（登记时留空）：把本次自报指纹记为「待确认候选」，
        # SSH first-use 式——管理员在管理台一键采纳后才生效；本次仍拒（403）。
        c.execute(
            f"UPDATE {TABLE} SET pending_fp_sha256=?, last_seen_at=? "
            f"WHERE node_id=? AND fp_sha256=''", (fp, _seen, node_id))
        conn.commit()
        log.info(f"llm-broker node pending fingerprint captured id={node_id} "
                 f"(awaiting admin confirm)")
        return False, _AUTH_FAIL["fingerprint_pending"]
