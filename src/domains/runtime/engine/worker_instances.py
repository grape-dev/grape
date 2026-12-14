"""Active worker instances and same-credential identity conflict diagnosis (Issue #6759).

A worker credential is a stable identity: every Worker started with the same token
registers the same credential, derives the same engine uid and writes the same
``agent_runtimes`` rows. Two Workers sharing one credential therefore overwrite each
other's device name and engine columns, and nothing in the register reply tells the
operator that two processes are competing for one identity.

This module records every registering Worker process as an *instance* with a lease,
so a credential can own several instances and the server can name them when they
conflict. An instance is keyed by its stable location (host + working directory, or an
explicit ``instance_id`` supplied by the Worker). The lease is refreshed by register
and heartbeat; instances whose lease expired are pruned and no longer count as active.

Callers pass a cursor that already belongs to the runtime domain connection. The
functions never import database internals, so the register/heartbeat routes stay the
single place that decides what a conflict means for the user.
"""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timezone

from src.domains.runtime.engine.takeover import TAKEOVER_LEASE_TTL
from src.kernel.config import log

TABLE = "grape_t_worker_instances"

# 租约过期窗口沿用运行时域既有口径：takeover 的 TAKEOVER_LEASE_TTL（默认 900s）就是
# 同域「多久没有信号即视为实例消失」的默认窗口。同域两个互不解释的过期窗口会让运维
# 在同一故障里看到两套时间线，故 Worker 实例租约直接复用该常量而不是另取数值。
# Worker 心跳远密于该窗口，活实例靠心跳续租；实例退出后最多一个窗口即退出冲突面。
DEFAULT_LEASE_TTL_SECONDS = TAKEOVER_LEASE_TTL
_LEASE_TTL_ENV = "RUNTIME_WORKER_INSTANCE_LEASE_TTL"

GUIDANCE = "处置建议：停用重复实例，或为独立 Worker 配置独立凭据。"


def _lease_ttl_seconds() -> int:
    """Lease TTL in seconds: env override when it parses as a positive integer.

    No range clamping: an operator-set window is either usable or rejected, and a
    silently clamped value would report a lease length the operator never chose.
    """
    raw = (os.environ.get(_LEASE_TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_LEASE_TTL_SECONDS
    try:
        ttl = int(raw)
    except ValueError:
        ttl = 0
    if ttl > 0:
        return ttl
    log.warning(
        f"{_LEASE_TTL_ENV} 非法值 '{raw}'（应为正整数秒），回退默认 "
        f"{DEFAULT_LEASE_TTL_SECONDS}s")
    return DEFAULT_LEASE_TTL_SECONDS


# A13 观测接入：台账写入/续租与冲突判定的仅日志形态在生产无法被发现（迁移未生效或
# SQL 方言不符时注册主链路照常 200），故按 binding_health.py 的 registry 锚点模式挂
# 计数器；重导入经锚点复用同一实例，避免 DuplicateTimeseries。
_ANCHOR = "_grape_runtime_worker_instances_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception:  # noqa: BLE001
        pass
    return _counter


_instances_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _instances_total = _obs_counter(
        _ANCHOR,
        "grape_runtime_worker_instances_total",
        "worker instance ledger outcomes (issue #6759): registered/renewed/renew_missed/"
        "conflict/ledger_failed",
        ["outcome"])
except Exception as _e:  # noqa: BLE001
    _instances_total = None
    log.warning(f"worker instance counter unavailable: {type(_e).__name__}: {_e}")


def metrics_instance(outcome: str) -> None:
    if _instances_total is not None:
        try:
            _instances_total.labels(outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


def _norm(value) -> str:
    return str(value or "").strip()


def derive_instance_key(instance_id: str = "", host_name: str = "",
                        workdir: str = "", device_name: str = "") -> str:
    """Stable key for one Worker process / installation.

    Prefer an explicit ``instance_id`` from the Worker. Otherwise a host + working
    directory pair keeps the key stable across a device rename: the same installation
    stays one instance, while a second Worker in another directory gets its own key.
    Device name alone is the last resort for old Workers that only report it.
    """
    iid = _norm(instance_id)
    if iid:
        seed = "id|" + iid
    else:
        host = _norm(host_name).lower()
        wd = _norm(workdir)
        if host or wd:
            seed = f"loc|{host}|{wd}"
        else:
            seed = "dev|" + _norm(device_name).lower()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def local_instance_identity() -> dict:
    """Identity payload a Worker sends with register/heartbeat.

    The host/directory pair is stable for the life of the installation and does not
    change when the device name is edited, so two Workers in different working
    directories are told apart while a rename does not look like a new instance.
    """
    import socket

    host = _norm(os.environ.get("GRAPE_HOSTNAME")) or socket.gethostname()
    workdir = os.getcwd()
    return {
        "instance_id": derive_instance_key(host_name=host, workdir=workdir),  # uid-guard: allow derived instance key (host+workdir hash string), not a numeric id
        "host_name": host,
        "workdir": workdir,
        "pid": os.getpid(),
    }


def _now_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def record_instance(c, credential_uid: str, *, instance_key: str,
                    device_name: str = "", host_name: str = "",
                    workdir: str = "", pid: int = 0,
                    now_epoch: int | None = None,
                    lease_ttl: int | None = None) -> None:
    """Upsert this instance and refresh its lease, then prune expired siblings."""
    now = int(now_epoch if now_epoch is not None else time.time())
    ttl = lease_ttl if lease_ttl is not None else _lease_ttl_seconds()
    expires = now + max(1, ttl)
    stamp = _now_iso(now)
    row = c.execute(
        f"SELECT first_seen_at FROM {TABLE} WHERE credential_uid=? AND instance_key=?",
        (credential_uid, instance_key)).fetchone()
    if row:
        c.execute(
            f"UPDATE {TABLE} SET device_name=?, host_name=?, workdir=?, pid=?, "
            "last_seen_at=?, lease_expires_at=? "
            "WHERE credential_uid=? AND instance_key=?",
            (device_name, host_name, workdir, int(pid or 0), stamp, expires,
             credential_uid, instance_key))
    else:
        c.execute(
            f"INSERT INTO {TABLE} (credential_uid, instance_key, device_name, host_name, "
            "workdir, pid, first_seen_at, last_seen_at, lease_expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (credential_uid, instance_key, device_name, host_name, workdir,
             int(pid or 0), stamp, stamp, expires))
    c.execute(f"DELETE FROM {TABLE} WHERE credential_uid=? AND lease_expires_at<?",
              (credential_uid, now))


def renew_instance(c, credential_uid: str, *, instance_id: str = "",
                   device_name: str = "", host_name: str = "",
                   workdir: str = "", pid: int = 0,
                   now_epoch: int | None = None) -> bool:
    """Refresh an existing instance lease; a missing row is not recreated here.

    Returns whether a row was hit. ``rowcount == -1`` means the driver does not
    report it; that case counts as renewed so a healthy backend is not reported as
    a missing instance.
    """
    key = derive_instance_key(instance_id, host_name, workdir, device_name)
    now = int(now_epoch if now_epoch is not None else time.time())
    expires = now + max(1, _lease_ttl_seconds())
    try:
        c.execute(
            f"UPDATE {TABLE} SET last_seen_at=?, lease_expires_at=?, "
            "device_name=CASE WHEN ?<>'' THEN ? ELSE device_name END, "
            "host_name=CASE WHEN ?<>'' THEN ? ELSE host_name END, "
            "workdir=CASE WHEN ?<>'' THEN ? ELSE workdir END, "
            "pid=CASE WHEN ?>0 THEN ? ELSE pid END "
            "WHERE credential_uid=? AND instance_key=?",
            (_now_iso(now), expires, device_name, device_name,
             host_name, host_name, workdir, workdir, int(pid or 0), int(pid or 0),
             credential_uid, key))
    except Exception:  # noqa: BLE001 - 心跳不阻断主链路，失败必须可观测
        metrics_instance("ledger_failed")
        raise
    rows = getattr(c, "rowcount", -1)
    hit = rows != 0
    metrics_instance("renewed" if hit else "renew_missed")
    return hit


def active_instances(c, credential_uid: str, now_epoch: int | None = None) -> list[dict]:
    now = int(now_epoch if now_epoch is not None else time.time())
    rows = c.execute(
        f"SELECT instance_key, device_name, host_name, workdir, pid, "
        "first_seen_at, last_seen_at, lease_expires_at "
        f"FROM {TABLE} WHERE credential_uid=? AND lease_expires_at>=? "
        "ORDER BY first_seen_at",
        (credential_uid, now)).fetchall() or []
    return [{
        "instance_key": r[0],
        "device_name": r[1] or "",
        "host_name": r[2] or "",
        "workdir": r[3] or "",
        "pid": r[4] or 0,
        "first_seen_at": r[5] or "",
        "last_seen_at": r[6] or "",
        "lease_expires_at": r[7] or 0,
    } for r in rows]


def _describe(instance: dict) -> str:
    parts = []
    if instance.get("device_name"):
        parts.append(f"device={instance['device_name']}")
    if instance.get("host_name"):
        parts.append(f"host={instance['host_name']}")
    if instance.get("workdir"):
        parts.append(f"workdir={instance['workdir']}")
    if instance.get("pid"):
        parts.append(f"pid={instance['pid']}")
    return ", ".join(parts) or f"instance={instance.get('instance_key', '')}"


def build_conflict(credential_uid: str, credential_name: str,
                   credential_id: int, instances: list[dict],
                   current_key: str) -> dict | None:
    """Return the diagnostic payload when more than one instance is active.

    ``current_key`` lets the message name the caller's own instance separately from
    the ones it competes with; an empty key means the current request is untracked.
    """
    if len(instances) <= 1:
        return None
    lines = []
    for idx, inst in enumerate(instances, 1):
        marker = " (this instance)" if inst["instance_key"] == current_key else ""
        lines.append(f"  {idx}. {_describe(inst)}{marker}")
    message = (
        f"Worker 身份冲突：凭据 '{credential_name}'（uid={credential_uid}）当前被 "
        f"{len(instances)} 个活跃 Worker 实例共用，设备名称与引擎注册会相互覆盖。\n"
        + "\n".join(lines)
        + f"\n{GUIDANCE}"
    )
    return {
        "conflict": True,
        "credential_uid": credential_uid,
        "credential_name": credential_name,
        "current_instance_key": current_key,
        "active_instances": instances,
        "message": message,
        "guidance": GUIDANCE,
    }


def record_registration(c, credential_uid: str, credential_name: str, *,
                        credential_id: int = 0, instance_id: str = "",
                        device_name: str = "", host_name: str = "",
                        workdir: str = "", pid: int = 0,
                        now_epoch: int | None = None) -> dict:
    """Record a register as this instance's lease and report same-credential conflicts."""
    key = derive_instance_key(instance_id, host_name, workdir, device_name)
    try:
        record_instance(c, credential_uid, instance_key=key, device_name=device_name,
                        host_name=host_name, workdir=workdir, pid=pid,
                        now_epoch=now_epoch)
        instances = active_instances(c, credential_uid, now_epoch=now_epoch)
    except Exception:  # noqa: BLE001 - 调用方只降级不阻断注册，失败必须可观测
        metrics_instance("ledger_failed")
        raise
    metrics_instance("registered")
    conflict = build_conflict(credential_uid, credential_name, credential_id,
                              instances, key)
    if conflict:
        metrics_instance("conflict")
    return {"instance_key": key, "conflict": conflict, "active_instances": instances}
