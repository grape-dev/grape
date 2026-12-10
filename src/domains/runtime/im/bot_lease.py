
import secrets, socket, time

from src.kernel.config import (log, BOT_LEASE_TTL, BOT_LEASE_RENEW_INTERVAL,
                               BOT_LEASE_SWEEP_INTERVAL)

# 渠道租约/安装表归 mgmt 域：语句在该域 public（三库独立后进程库 ≠ mgmt 库）
from src.domains.mgmt import public as _mgmt_lease

from src.kernel.owner_db import db_pair

# global_im_bot_config / grape_im_instance 是 runtime 基表：本模块由 mgmt 进程里的
# IM 引擎调用，必须走 runtime owner 连接（单库拓扑自动回落 session_manager.db）。
db, db_lock = db_pair("runtime")

def generate_instance_id() -> str:
    hostname = socket.gethostname() or "unknown"
    return f"{hostname}-{secrets.token_hex(4)}"

def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())

def _future(seconds: int):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + seconds))

class BotLeaseStore:
    # 心跳"未来值"容差（秒）：晚于 now+该值的心跳一律不算活（覆盖主机时钟漂移；
    # 历史 CST 写法落在 UTC 未来 +8h，远超此容差 → 被排除，见 _heartbeat_window）
    FUTURE_TOLERANCE_SEC = 60.0

    def __init__(self, instance_id: str, ttl: int = BOT_LEASE_TTL,
                 renew_interval: int = BOT_LEASE_RENEW_INTERVAL,
                 sweep_interval: int = BOT_LEASE_SWEEP_INTERVAL):
        self.instance_id = instance_id
        self.ttl = ttl
        self.renew_interval = renew_interval
        self.sweep_interval = sweep_interval
        self._disabled = False

    def try_acquire(self, key: str, steal_after: int = 60,
                    instance_timeout: float = 45.0) -> str | None:
        token = secrets.token_hex(16)
        from src.kernel.domain_read import runtime_lib as _rt_lib_soon
        _rt_soon = _rt_lib_soon()
        if _rt_soon is not None:
            _ct, _inst = split_lease_key(key)
            if not self._installation_active(_inst):
                return None
            return token if _rt_soon.acquire_channel_lease(
                key, token, self.instance_id, self.ttl) else None
        expires_at = _future(self.ttl)
        channel_type, installation_id = split_lease_key(key)
        try:
            if not self._installation_active(installation_id):
                return None
            # 接管保护（cluster-im-lease-stability-design.md §2.3）：
            # lease 虽过期，但旧 owner 心跳存活且刚过期（≤ steal_after）→ 不抢（防活体误抢）；
            # 超过 steal_after 才允许从存活实例强制接管（防 owner 假死卡住）。
            try:
                info = self.lease_owner_info(key)
                owner = info.get("owner") or ""
                if owner and owner != self.instance_id and self.is_owner_alive(owner, instance_timeout):
                    exp = (info.get("expires_at") or "").strip()
                    if exp:
                        from datetime import datetime, timezone
                        try:
                            exp_dt = datetime.strptime(exp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                            if (datetime.now(timezone.utc) - exp_dt).total_seconds() <= steal_after:
                                return None
                        except ValueError:
                            pass
            except Exception as e:
                log.warning(f"[lease] owner-alive precheck error {key}: {e}")
            # 时钟口径统一（#869）：写入（_future=Python UTC）与比较（_now=Python UTC）
            # 同钟 —— 不用数据库时间函数（MySQL NOW() 是服务器本地 CST，与 UTC 写入差 8h）。
            now = _now()
            if _mgmt_lease.lease_acquire_row(key, channel_type, installation_id, token,
                                             self.instance_id, expires_at, now):
                return token
            return None
        except Exception as e:
            self._disabled = True
            log.error(f"[lease] acquire error: {e}")
            return None

    def _installation_active(self, installation_id: str) -> bool:
        try:
            _status = _mgmt_lease.installation_status(installation_id)
            if _status is not None:
                return str(_status) == "active"
        except Exception as e:
            log.warning(f"[lease] installation check error {installation_id}: {e}")
        return True

    def renew(self, key: str, token: str) -> bool | None:
        expires_at = _future(self.ttl)
        try:
            return _mgmt_lease.lease_renew_expiry(key, token, expires_at, _now()) > 0
        except Exception as e:
            log.warning(f"[lease] renew error: {e}")
            return None

    def release(self, key: str, token: str) -> None:
        try:
            _mgmt_lease.release_channel_lease(key, token)
        except Exception as e:
            log.warning(f"[lease] release error: {e}")

    def release_all(self, held_bots: dict[str, str]) -> None:
        from src.kernel.domain_read import runtime_lib as _rt_lib_soon
        _rt_soon = _rt_lib_soon()
        if _rt_soon is not None:
            _rt_soon.release_all_leases(list((held_bots or {}).items()))
            return
        for key, token in held_bots.items():
            self.release(key, token)

    def list_expired_or_unheld(self, cursor: str = "", limit: int = 500) -> list[dict]:
        try:
            now = _now()
            # 安装清单与有效租约集合都在 owner 域取（安装表 + 租约表同属 mgmt）
            rows = _mgmt_lease.installation_active_rows(cursor, limit)
            leased = _mgmt_lease.lease_keys_valid(now)
            return [
                {"installation_id": r[0], "channel_type": r[1] or ""}
                for r in rows
                if f"{r[1] or ''}:{r[0]}" not in leased
            ]
        except Exception as e:
            log.warning(f"[lease] list_expired error: {e}")
            return []

    def batch_renew(self, held_bots: dict[str, str]) -> dict[str, bool]:
        if not held_bots:
            return {}
        results = {}
        expires_at = _future(self.ttl)
        try:
            _mgmt_lease.lease_renew_all_by_owner(self.instance_id, expires_at, _now())
            db_tokens = _mgmt_lease.lease_tokens_by_keys(list(held_bots.keys()))
            for app_id, my_token in held_bots.items():
                db_token = db_tokens.get(app_id)
                if db_token is None:
                    results[app_id] = False
                elif db_token != my_token:
                    results[app_id] = False
                else:
                    results[app_id] = True
            return results
        except Exception as e:
            log.warning(f"[lease] batch_renew error: {e}")
            for app_id in held_bots:
                results[app_id] = True
            return results

    def check_inactive_bots(self, held_bots: dict[str, str]) -> list[str]:
        if not held_bots:
            return []
        inactive = []
        try:
            app_ids = list(held_bots.keys())
            ph = ",".join(["?"] * len(app_ids))
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"SELECT bot_app_id FROM global_im_bot_config "
                    f"WHERE bot_app_id IN ({ph}) AND is_active = 0", app_ids,
                )
                inactive = [r[0] for r in c.fetchall()]
        except Exception as e:
            log.warning(f"[lease] check_inactive error: {e}")
        return inactive

    def get_lease_status(self, app_ids: list[str]) -> dict[str, dict]:
        if not app_ids:
            return {}
        try:
            ph = ",".join(["?"] * len(app_ids))
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"SELECT bot_app_id, lease_owner, lease_expires_at, lease_acquired_at "
                    f"FROM global_im_bot_config WHERE bot_app_id IN ({ph})", app_ids,
                )
                return {
                    r[0]: {"lease_owner": r[1] or "", "lease_expires_at": str(r[2]) if r[2] else "",
                           "lease_acquired_at": str(r[3]) if r[3] else ""}
                    for r in c.fetchall()
                }
        except Exception as e:
            log.warning(f"[lease] get_status error: {e}")
            return {}

    # ── 实例注册表 / 心跳（cluster-im-lease-stability-design.md §2.1）──

    def heartbeat(self, hostname: str = "", ip: str = "") -> None:
        from src.kernel.domain_read import runtime_lib as _rt_lib_soon
        _rt_soon = _rt_lib_soon()
        if _rt_soon is not None:
            _rt_soon.heartbeat_instance(self.instance_id, hostname, ip)
            return
        """上报本实例心跳（UPSERT grape_im_instance），供环 owner 计算与接管判定。

        **时间基准必须与读侧一致**：`list_active_instances` 用 Python 的 UTC 计算 cutoff，
        所以这里两个后端都写 **UTC**。历史上 MySQL 分支用 `NOW()`（服务器本地时间，CST=UTC+8），
        导致存进去的值比读侧 cutoff 领先 8 小时 → 所有历史实例行永远"存活" → 一致性哈希环
        被幽灵实例占满 → 真正在跑的实例永远算不到归属、**bot 永远不连接**（IM 与告警通知全哑）。
        改回 UTC 后两个后端与读侧统一。
        """
        try:
            from datetime import datetime, timezone

            _ts = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
            with db_lock:
                c = db.cursor()
                from src.kernel.session_manager import _is_mysql_backend
                if _is_mysql_backend():
                    c.execute(
                        "INSERT INTO grape_im_instance (instance_id, hostname, ip, im_enabled, last_heartbeat) "
                        "VALUES (?,?,?,1,?) "
                        "ON DUPLICATE KEY UPDATE "
                        "last_heartbeat=VALUES(last_heartbeat), hostname=COALESCE(VALUES(hostname), hostname), "
                        "ip=COALESCE(VALUES(ip), ip), im_enabled=1",
                        (self.instance_id, hostname, ip, _ts),
                    )
                else:
                    c.execute(
                        "INSERT INTO grape_im_instance (instance_id, hostname, ip, im_enabled, last_heartbeat) "
                        "VALUES (?,?,?,1,?) "
                        "ON CONFLICT(instance_id) DO UPDATE SET "
                        "last_heartbeat=excluded.last_heartbeat, hostname=COALESCE(excluded.hostname, hostname), "
                        "ip=COALESCE(excluded.ip, ip), im_enabled=1",
                        (self.instance_id, hostname, ip, _ts),
                    )
                db.commit()
        except Exception as e:
            log.warning(f"[lease] heartbeat error: {e}")

    def _heartbeat_window(self, timeout: float, now_dt=None):
        from datetime import datetime, timezone, timedelta
        now = (now_dt or datetime.now(timezone.utc)).replace(tzinfo=None)
        low = (now - timedelta(seconds=timeout)).strftime("%Y-%m-%d %H:%M:%S")
        high = (now + timedelta(seconds=self.FUTURE_TOLERANCE_SEC)).strftime("%Y-%m-%d %H:%M:%S")
        return low, high

    def list_active_instances(self, timeout: float = 45.0, now_dt=None) -> list[str]:
        from src.kernel.domain_read import runtime_lib as _rt_lib_soon
        _rt_soon = _rt_lib_soon()
        if _rt_soon is not None:
            return _rt_soon.list_active_instances(timeout)
        """返回心跳存活（last_heartbeat 距今 < timeout）且 im_enabled=1 的实例 id 列表。

        上下界都要判：下界=失联超时，上界=忽略"未来时间"的心跳（CST 口径脏行/未修实例）。
        """
        try:
            with db_lock:
                c = db.cursor()
                # 各后端时间函数统一用 python 侧计算阈值（sqlite datetime / mysql datetime 均兼容）
                _low, _high = self._heartbeat_window(timeout, now_dt)
                c.execute(
                    "SELECT COUNT(*) FROM grape_im_instance WHERE im_enabled=1 AND last_heartbeat > ?",
                    (_high,),
                )
                _future = (c.fetchone() or [0])[0]
                if _future:
                    log.info(f"[lease] 忽略 {_future} 行\"未来时间\"心跳（未修实例写 CST / 历史脏行）")
                c.execute(
                    "SELECT instance_id FROM grape_im_instance "
                    "WHERE im_enabled=1 AND last_heartbeat >= ? AND last_heartbeat <= ?",
                    (_low, _high),
                )
                return [r[0] for r in c.fetchall()]
        except Exception as e:
            log.warning(f"[lease] list_active_instances error: {e}")
            return []

    def lease_owner_info(self, key: str) -> dict:
        try:
            r = _mgmt_lease.lease_owner_info(key)
            return {"owner": (r[0] or "") if r else "", "token": (r[1] or "") if r else "",
                    "expires_at": str(r[2]) if r and r[2] else ""}
        except Exception as e:
            log.warning(f"[lease] owner_info error: {e}")
            return {"owner": "", "token": "", "expires_at": ""}

    def is_owner_alive(self, owner: str, timeout: float = 45.0) -> bool:
        if not owner:
            return False
        try:
            _low, _high = self._heartbeat_window(timeout)
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT 1 FROM grape_im_instance WHERE instance_id=? AND im_enabled=1"
                    " AND last_heartbeat >= ? AND last_heartbeat <= ? LIMIT 1",
                    (owner, _low, _high),
                )
                return c.fetchone() is not None
        except Exception as e:
            log.warning(f"[lease] is_owner_alive error: {e}")
            return False

def purge_stale_instances(older_than_hours: float = 24.0) -> int:
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc).replace(tzinfo=None)
              - timedelta(hours=older_than_hours)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_im_instance WHERE last_heartbeat < ?", (cutoff,))
            n = c.rowcount if isinstance(c.rowcount, int) and c.rowcount > 0 else 0
            db.commit()
        if n:
            log.info(f"[lease] purge {n} 行过期实例心跳（早于 {cutoff}）")
        return n
    except Exception as e:
        _msg = str(e)
        if "no such table" in _msg or "doesn't exist" in _msg:
            log.debug(f"[lease] purge_stale_instances skipped（无此表）: {_msg}")
        else:
            log.warning(f"[lease] purge_stale_instances error: {_msg}")
        return 0

def split_lease_key(key: str) -> tuple[str, str]:
    if ":" in key:
        channel_type, installation_id = key.split(":", 1)
        return channel_type, installation_id
    return "", key

"""安装级 Lease 分布式锁——保证同一（渠道 + 安装）同一时刻只有一个实例建连。

A2 M3：锁从 legacy 表 `global_im_bot_config` 迁到独立表 `grape_t_channel_lease`，
键为 lease_key = "<channel_type>:<installation_id>"（不再翻译成 bot_app_id）。

基于 CAS（lease_token + lease_expires_at，Python UTC 字符串比较）。

参数（config.py）：
  BOT_LEASE_TTL=60             lease 存活时间（秒）
  BOT_LEASE_RENEW_INTERVAL=20  续约间隔（秒）
  BOT_LEASE_SWEEP_INTERVAL=10  sweep 扫描间隔（秒）
"""
