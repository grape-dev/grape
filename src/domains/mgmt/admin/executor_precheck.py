"""Probe 执行器预检：全部派生读，不新增物理表。

可执行一次 Probe = 三段交集：
1. 绑定：``provider_workers`` ∪ ``provider_config.runtime_credential_id``（legacy 回退）；
2. 在线：``runtime_credentials.status='active'`` 且在 ``WORKER_HEARTBEAT_SEC`` 内
   （只经 runtime public，mgmt 不直连）；
3. 能力：credential 平台覆盖 Provider 平台；``platform`` 为空的 legacy Worker
   不参与能力否决（fail-open）。

忙闲由 mgmt 队列事实派生：同 Provider 有未过期租约的 running 作业 → ``busy``
（新 Probe 排队，不是 409）。连接状态只认 Worker 交回的 health/observe 结果：
connected / failed / stale / unknown。读路径失败 → ``executor_state='unknown'``
（count=0），不伪造结论；入队闸 unknown 放行（fail-open），由 Worker claim 兜底。
Worker 能力/版本只读 ``provider_workers`` 三列；缺失/为空/超过
2×``WORKER_HEARTBEAT_SEC`` → unknown（supported/missing 为 null）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.env_values import env_int
from src.kernel.worker_job_contract import (
    ALL_JOB_TYPES,
    CAPABILITY_JOB_TYPES,
)

EXECUTOR_NONE = "none"
EXECUTOR_BUSY = "busy"
EXECUTOR_AVAILABLE = "available"
EXECUTOR_CAPABILITY_MISMATCH = "capability_mismatch"
# 只在 runtime 域读失败时出现：读不到 ≠ 没有（绝不把失败画成 none/可用）。
EXECUTOR_UNKNOWN = "unknown"

# ── Worker / LLM / 有效可用性状态 ────────────────────────────────────────────
# 单布尔 available 无法表达「有 Worker 但没有 LLM」——那会把整台 Worker 判死
# （用户自带 LLM 仍可跑）。因此 worker / executor / llm / effective 四层分开报：
# worker_state online / offline / unknown
# executor_state available / busy / capability_mismatch / none / unknown
# llm_state configured / missing_system / missing_user / not_required / unknown

# effective_state available / blocked_no_llm / blocked_no_worker /
# capability_mismatch / unknown
# claim 资格只看 effective_state=available：其它状态任务保持 queued/blocked（不消费）。
# Worker 行另有 ``missing``（provider_workers 指向已删凭据），与 Provider 聚合行的
# worker_state 同词不同源：Provider 行只看聚合执行器，不出现 missing。
WORKER_ONLINE = "online"
WORKER_OFFLINE = "offline"
WORKER_MISSING = "missing"
WORKER_UNKNOWN = "unknown"

LLM_CONFIGURED = "configured"
LLM_MISSING_SYSTEM = "missing_system"
LLM_MISSING_USER = "missing_user"
LLM_NOT_REQUIRED = "not_required"
LLM_UNKNOWN = "unknown"

EFFECTIVE_AVAILABLE = "available"
EFFECTIVE_BLOCKED_NO_LLM = "blocked_no_llm"
EFFECTIVE_BLOCKED_NO_WORKER = "blocked_no_worker"
EFFECTIVE_CAPABILITY_MISMATCH = "capability_mismatch"
# DevBox 凭据延迟校验（文档 §10.22.0）：Provider 凭据未就绪时，任务/Probe 均不可派发。
EFFECTIVE_BLOCKED_PENDING_VALIDATION = "blocked_pending_validation"
EFFECTIVE_BLOCKED_INVALID_CREDENTIAL = "blocked_invalid_credential"
EFFECTIVE_UNKNOWN = "unknown"

REASON_LLM_NOT_CONFIGURED = "LLM_NOT_CONFIGURED"
REASON_NO_EXECUTOR = "NO_EXECUTOR"
REASON_NO_MATCHING_CAPABILITY = "NO_MATCHING_CAPABILITY"
REASON_EXECUTOR_UNKNOWN = "EXECUTOR_UNKNOWN"
REASON_CREDENTIAL_PENDING = "CREDENTIAL_VALIDATION_PENDING"
REASON_CREDENTIAL_INVALID = "CREDENTIAL_INVALID"

_REASON_TEXT = {
    REASON_LLM_NOT_CONFIGURED: ("system LLM is not configured; tasks for this provider "
                                "will queue until an admin configures a system credential"),
    REASON_NO_EXECUTOR: "no online Worker is bound to this provider",
    REASON_NO_MATCHING_CAPABILITY: "bound Worker(s) cannot handle this provider platform",
    REASON_EXECUTOR_UNKNOWN: ("executor state is unknown (runtime read failed); "
                              "the claim path stays authoritative"),
    REASON_CREDENTIAL_PENDING: ("provider credential validation is pending; a Worker "
                                "validate_credential job will run the read-only platform "
                                "probe (tasks stay queued)"),
    REASON_CREDENTIAL_INVALID: ("provider credential was rejected by the platform; the "
                                "provider stays disabled until the credential is fixed"),
}

PUBLIC_FIELDS = (
    "executor_count", "executor_state", "executor_last_seen", "executor_worker_name",
    "connection_status", "connection_checked_at", "connection_source",
)

# ── Worker 能力 / 版本（§10.23.9）───────────────────────────────────────────
# 升级文档是唯一人工操作入口；这里只返回标识，不触发任何远程命令。
WORKER_CAPABILITY_DOC = "docs/design/global-workers.md"
CAPABILITY_SOURCE_HEARTBEAT = "heartbeat"
CAPABILITY_SOURCE_UNKNOWN = "unknown"
# 值 = 2；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（能力快照陈旧判据 =
#   2 × 心跳窗口：容一次心跳丢失 + 抖动；倍数本身无业务/标准出处）；
#   实测状态：未测（待测：心跳丢失后能力快照恢复时距分布，回填 §10.22.13）。
# env WORKER_CAPABILITY_STALE_HEARTBEATS：空白/非法回落 2；<1 夹紧。
CAPABILITY_STALE_HEARTBEAT_MULTIPLIER = 2

UPGRADE_OK = "ok"
UPGRADE_STALE = "stale"
UPGRADE_REQUIRED = "upgrade_required"
UPGRADE_UNKNOWN = "unknown"

_CONNECTION_JOB_TYPES = ("health", "observe")
# 值 = 1800；来源：e) 四源未命中（不构成来源）→ <undecided: 见 docs/issue-7754/pending-values.md 对应项的测量方法>（= 连接态探测周期 +
#   一次探测往返的保守上界，非业务/标准规定）；实测状态：未测
#   （待测：health/observe 回报间隔 p95，回填 §10.22.13）。
# env PROBE_CONNECTION_FRESH_SEC：空白/非法回落 1800；<60 夹紧（沿用原下限）。
_CONNECTION_FRESH_SEC_DEFAULT = 1800


def capability_stale_heartbeat_multiplier() -> int:
    """能力快照陈旧倍数（× 心跳）：env ``WORKER_CAPABILITY_STALE_HEARTBEATS``，非法回落 2，<1 夹紧。"""
    return env_int("WORKER_CAPABILITY_STALE_HEARTBEATS",
                   CAPABILITY_STALE_HEARTBEAT_MULTIPLIER, minimum=1)


def executor_ttl_seconds() -> int:
    """Worker 心跳窗口（秒）。唯一口径见 ``src/kernel/worker_job_contract``。

    历史 120s（本文件）/ 90s（scan 在线判定）/ 600s（claim 租约）三套口径已收敛：
    在线窗口统一读 ``WORKER_HEARTBEAT_SEC``（默认 120），租约 = 5 × 心跳。
    """
    from src.kernel.worker_job_contract import worker_heartbeat_seconds
    return worker_heartbeat_seconds()


def connection_fresh_seconds() -> int:
    """连接态新鲜窗口（秒）：超过即 ``stale``（拿旧结果当现状才是伪造）。"""
    return env_int("PROBE_CONNECTION_FRESH_SEC",
                   _CONNECTION_FRESH_SEC_DEFAULT, minimum=60)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(raw: Any) -> datetime | None:
    """宽松解析 DB/JSON 时间：ISO(含 Z/偏移)、MySQL DATETIME 字符串、datetime 对象。"""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        s = str(raw).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError as _fe:  # 探测语义：逐个历史格式试配
                    log.debug(f"worker last_seen: format {fmt} mismatch: {_fe}")
                    continue
            if dt is None:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def worker_supports_platform(worker: dict, platform: str) -> bool:
    """Worker 是否支持 Provider 平台。

    ``runtime_credentials.platform`` 为空 = legacy 普通 Worker（接入时未登记平台），
    不参与否决；非空则必须与 Provider 平台一致（大小写不敏感）。
    """
    declared = str((worker or {}).get("platform") or "").strip().lower()
    if not declared:
        return True
    return declared == str(platform or "").strip().lower()


def _worker_names(worker: dict) -> set[str]:
    """Worker 可能出现在 ``claimed_by`` 里的全部写法（与 claim 侧同源）。

    cloud_worker claim 时上报 ``worker:<device>``；路由兜底用 credential.name /
    owner / ``credential-<id>``；device_name 是注册时自报的设备名。
    """
    cid = int((worker or {}).get("id") or 0)
    device = str((worker or {}).get("device_name") or "").strip()
    names = {
        str((worker or {}).get("name") or "").strip(),
        device,
        f"worker:{device}" if device else "",
        f"credential-{cid}" if cid else "",
    }
    return {n for n in names if n}


def _read_credentials() -> dict[int, dict]:
    """runtime 域凭据（唯一口）：id → {status,last_seen_at,name,device_name,platform,...}。"""
    from src.domains.contracts.runtime_credentials_contract import (
        list_runtime_credentials,
    )

    return {int(c.get("id") or 0): c for c in (list_runtime_credentials() or [])
            if int(c.get("id") or 0) > 0}


def _read_provider_rows(provider_ids: list[str], *, meta_prefetch=None,
                        bindings_prefetch=None) -> tuple[dict, dict, dict]:
    """mgmt 自有事实：provider 配置、Worker 绑定、未过期 running 作业。

    ``meta_prefetch`` / ``bindings_prefetch``：调用方（管理台列表）已一次性取得的
    Provider 元数据与 Worker 绑定；给了就跳过对应查询，避免同一请求内重复读。
    """
    from src.kernel import db_registry

    meta: dict[str, dict] = {}
    bindings: dict[str, list[int]] = {}
    running: dict[str, list[str]] = {}
    conn_jobs: dict[str, dict] = {}
    ids = [str(x) for x in provider_ids if str(x or "")]
    if not ids:
        return meta, bindings, running, conn_jobs
    if meta_prefetch is not None:
        meta = {str(_k): dict(_v or {}) for _k, _v in (meta_prefetch or {}).items()}
    if bindings_prefetch is not None:
        bindings = {str(_k): [int(_x or 0) for _x in (_v or [])]
                    for _k, _v in (bindings_prefetch or {}).items()}
    ph = ",".join("?" * len(ids))
    now = _now()
    with db_registry.cursor_for("mgmt") as c:
        if meta_prefetch is None:
            try:
                c.execute("SELECT id, platform, runtime_credential_id "
                          "FROM grape_t_sandbox_provider_config WHERE id IN (" + ph + ")", tuple(ids))
                for pid, platform, primary in (c.fetchall() or []):
                    meta[str(pid)] = {"platform": str(platform or ""),
                                      "primary_credential_id": int(primary or 0)}
            except Exception as exc:  # noqa: BLE001 - 迁移未落列也不阻断（provider 少字段）
                log.warning(f"executor precheck: provider meta read failed: {exc}")
        if bindings_prefetch is None:
            try:
                c.execute("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
                          "WHERE provider_id IN (" + ph + ")", tuple(ids))
                for pid, cid in (c.fetchall() or []):
                    bindings.setdefault(str(pid), []).append(int(cid or 0))
            except Exception as exc:
                raise RuntimeError(f"provider worker binding read failed: {exc}") from exc
        try:
            c.execute("SELECT provider_id, claimed_by, lease_until FROM grape_t_sandbox_worker_jobs "
                      "WHERE provider_id IN (" + ph + ") AND status='running'", tuple(ids))
            for pid, claimed_by, lease_until in (c.fetchall() or []):
                lease = _parse_ts(lease_until)
                if lease is not None and lease < now:
                    continue  # 租约过期 = 该 Worker 已失联；claim 时会回收，不算「忙」
                running.setdefault(str(pid), []).append(str(claimed_by or ""))
        except Exception as exc:  # noqa: BLE001 - 作业表不可读 → 未知忙闲，按不忙处理
            log.warning(f"executor precheck: running job read failed: {exc}")
        try:
            c.execute("SELECT provider_id, job_type, status, finished_at, updated_at "
                      "FROM grape_t_sandbox_worker_jobs WHERE provider_id IN (" + ph + ") "
                      "AND job_type IN ('health','observe') AND status IN ('succeeded','failed') "
                      "ORDER BY updated_at DESC", tuple(ids))
            for pid, job_type, status, finished_at, updated_at in (c.fetchall() or []):
                if str(pid) in conn_jobs:
                    continue
                conn_jobs[str(pid)] = {"job_type": str(job_type or ""),
                                       "status": str(status or ""),
                                       "finished_at": str(finished_at or ""),
                                       "updated_at": str(updated_at or "")}
        except Exception as exc:  # noqa: BLE001
            log.warning(f"executor precheck: connection job read failed: {exc}")
    return meta, bindings, running, conn_jobs


def _connection_state(job: dict | None) -> tuple[str, str]:
    """(connection_status, connection_checked_at) —— 只派生，不伪造。"""
    if not job:
        return "unknown", ""
    checked_raw = str(job.get("finished_at") or job.get("updated_at") or "")
    ts = _parse_ts(checked_raw)
    if ts is None:
        return "unknown", ""
    age = (_now() - ts).total_seconds()
    if age > connection_fresh_seconds():
        return "stale", checked_raw
    return ("connected" if str(job.get("status") or "") == "succeeded" else "failed"), checked_raw


def _unknown_snapshot(platform: str = "", reason: str = "") -> dict:
    if reason:
        log.warning(f"executor precheck degraded to unknown: {reason}")
    return {
        "executor_count": 0,
        "executor_state": EXECUTOR_UNKNOWN,
        "executor_last_seen": "",
        "executor_worker_name": "",
        "executor_platform": str(platform or ""),
        "executor_bound_count": 0,
        "connection_status": "unknown",
        "connection_checked_at": "",
        "connection_source": "worker",
    }


def provider_executor_snapshots(provider_ids, *, creds=None, meta=None,
                                bindings=None) -> dict[str, dict]:
    """批量派生执行器快照：provider_id → 快照字段（见模块 docstring）。

    ``creds`` / ``meta`` / ``bindings`` 是调用方已有的同源事实（管理台列表一次读全）：
    给了就复用，避免同一请求内再查一遍凭据、Provider 元数据与 Worker 绑定。
    """
    ids = [str(x) for x in (provider_ids or []) if str(x or "")]
    out: dict[str, dict] = {pid: _unknown_snapshot() for pid in ids}
    if not ids:
        return out
    try:
        _creds = creds if creds is not None else _read_credentials()
        _meta, _bindings, running, conn_jobs = _read_provider_rows(
            ids, meta_prefetch=meta, bindings_prefetch=bindings)
    except Exception as exc:  # noqa: BLE001 - 读失败 → unknown（不伪造 none/available）
        for pid in ids:
            out[pid] = _unknown_snapshot(reason=str(exc))
        return out
    ttl = executor_ttl_seconds()
    now = _now()
    for pid in ids:
        pinfo = _meta.get(pid) or {}
        platform = str(pinfo.get("platform") or "")
        bound: list[int] = list(_bindings.get(pid) or [])
        primary = int(pinfo.get("primary_credential_id") or 0)
        if primary and primary not in bound:
            bound.append(primary)
        active: list[dict] = []
        fresh: list[dict] = []
        for cid in bound:
            cred = _creds.get(int(cid))
            if not cred:
                continue
            if str(cred.get("status") or "active").strip().lower() not in ("active", "online"):
                continue
            active.append(cred)
            seen = _parse_ts(cred.get("last_seen_at"))
            if seen is not None and (now - seen) <= timedelta(seconds=ttl):
                fresh.append(cred)
        matched = [c for c in fresh if worker_supports_platform(c, platform)]
        running_names = {n for n in (running.get(pid) or []) if n}
        matched_busy = bool(matched) and all(
            bool(_worker_names(c) & running_names) for c in matched)
        if not fresh:
            state = EXECUTOR_NONE
        elif not matched:
            state = EXECUTOR_CAPABILITY_MISMATCH
        elif running_names or matched_busy:
            # 同 Provider 串行：已有 running 作业（或唯一匹配 Worker 正忙）→ 新 Probe 排队。
            state = EXECUTOR_BUSY
        else:
            state = EXECUTOR_AVAILABLE
        pool = matched or fresh
        if pool:
            chosen = max(pool, key=lambda c: _parse_ts(c.get("last_seen_at")) or datetime.min.replace(
                tzinfo=timezone.utc))
        else:
            chosen = {}
        conn_status, conn_at = _connection_state(conn_jobs.get(pid))
        out[pid] = {
            "executor_count": len(fresh),
            "executor_state": state,
            "executor_last_seen": str((chosen or {}).get("last_seen_at") or ""),
            "executor_worker_name": str((chosen or {}).get("name") or ""),
            "executor_platform": platform,
            "executor_bound_count": len(active),
            "connection_status": conn_status,
            "connection_checked_at": conn_at,
            "connection_source": "worker",
        }
    return out


def executor_public_fields(snap: dict | None) -> dict:
    """快照 → API 对外字段（缺省 unknown，绝不把缺字段画成可用/无执行器）。"""
    s = snap if isinstance(snap, dict) else {}
    try:
        count = int(s.get("executor_count") or 0)
    except (TypeError, ValueError):
        count = 0
    return {
        "executor_count": count,
        "executor_state": str(s.get("executor_state") or EXECUTOR_UNKNOWN),
        "executor_last_seen": str(s.get("executor_last_seen") or ""),
        "executor_worker_name": str(s.get("executor_worker_name") or ""),
        "connection_status": str(s.get("connection_status") or "unknown"),
        "connection_checked_at": str(s.get("connection_checked_at") or ""),
        # 连接证据只可能来自 Worker 作业；unknown 表示「还没有 Worker 证据」。
        "connection_source": "worker",
    }


def probe_executor_gate(provider_id: str) -> dict:
    """入队 Probe 前的执行器闸。返回快照；无执行器/无能力时抛 409（不落 job 行）。

    - count=0（无绑定 / 无 active / 心跳超 TTL）→ 409 ``NO_PROBE_EXECUTOR``；
    - 有在线 Worker 但无一台支持该平台 → 409 ``NO_MATCHING_CAPABILITY``；
    - 忙 → 放行（作业 queued，响应带 ``executor_state=busy``）；
    - 读路径失败（unknown）→ 放行，由 Worker claim 兜底（不伪造 409）。
    """
    pid = str(provider_id or "")
    snap = (provider_executor_snapshots([pid]) or {}).get(pid) or _unknown_snapshot()
    state = str(snap.get("executor_state") or EXECUTOR_UNKNOWN)
    platform = str(snap.get("executor_platform") or "")
    if state == EXECUTOR_NONE:
        raise HTTPException(status_code=409, detail={
            "code": "NO_PROBE_EXECUTOR",
            "error_code": "NO_PROBE_EXECUTOR",
            # P1-7：无在线 Worker 与 scan/check 入口同口径带错误组，前端/CLI 只需按
            # group 归类（§10.22.6）。能力不匹配（下一分支）不是离线，故不加。
            "error_group": "WORKER_OFFLINE",
            "http_status": 409,
            "executor_count": 0,
            "executor_state": state,
            "message": "no executable Worker bound to this provider "
                       "(no binding, or bound Worker not active / last_seen outside TTL)",
        })
    if state == EXECUTOR_CAPABILITY_MISMATCH:
        raise HTTPException(status_code=409, detail={
            "code": "NO_MATCHING_CAPABILITY",
            "error_code": "NO_MATCHING_CAPABILITY",
            "http_status": 409,
            "executor_count": int(snap.get("executor_count") or 0),
            "executor_state": state,
            "message": f"bound Worker(s) do not support platform '{platform or '-'}'",
        })
    return snap


# ── Worker / LLM / 有效可用性 ────────────────────────────────────────────────
def _provider_llm_inputs(provider_ids: list[str], *, prefetch=None) -> dict[str, dict]:
    """派生 LLM 判断所需输入：Provider 绑定的凭据 scope + 模板引擎 + 主凭据。

    全部是 mgmt 自有事实（provider/worker/template 三张表） + runtime public 的
    ``credential_scope_owners``（只读 scope，一条 IN 批量；不跨域直查 runtime 表）。

    ``prefetch``：调用方已按同样口径算好的 ``{pid: inputs}``；给了直接复用（管理台
    列表一次读全时不再重复查 provider_workers / templates / 凭据 scope）。
    """
    from src.kernel import db_registry

    out: dict[str, dict] = {}
    ids = [str(x) for x in (provider_ids or []) if str(x or "")]
    if not ids:
        return out
    if prefetch is not None:
        return {pid: dict(prefetch.get(pid) or {}) for pid in ids}
    ph = ",".join("?" * len(ids))
    primaries: dict[str, int] = {}
    workers: dict[str, list[int]] = {}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                  "WHERE id IN (" + ph + ")", tuple(ids))
        for pid, primary in (c.fetchall() or []):
            primaries[str(pid)] = int(primary or 0)
            out.setdefault(str(pid), {})["primary_credential_id"] = int(primary or 0)
        c.execute("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id IN (" + ph + ")", tuple(ids))
        for pid, cid in (c.fetchall() or []):
            workers.setdefault(str(pid), []).append(int(cid or 0))
        c.execute("SELECT provider_id, engines FROM grape_t_sandbox_templates "
                  "WHERE provider_id IN (" + ph + ")", tuple(ids))
        for pid, raw in (c.fetchall() or []):
            from src.domains.mgmt.admin.global_workers_support import (
                _template_engine_names,
            )
            out.setdefault(str(pid), {})["engine_types"] = _template_engine_names(raw)
    from src.domains.contracts.runtime_credentials_contract import (
        credential_scope_owners,
    )

    # 每个 Provider 取「主凭据优先、绑定 Worker 其次」的首个非空 scope：一次 IN 取全，
    # 不再逐 (provider, worker) 发 SQL（15s 刷新路径的 N+1 收敛点）。
    scope_ids = set()
    for pid in ids:
        info = out.setdefault(pid, {})
        primary = int(info.get("primary_credential_id") or primaries.get(pid, 0) or 0)
        info.setdefault("primary_credential_id", primary)
        cids = [primary] if primary else []
        cids.extend(int(x) for x in (workers.get(pid) or []) if int(x or 0) > 0)
        info["_scope_ids"] = cids[:8]
        scope_ids.update(cids[:8])
    scopes = {}
    try:
        scopes = credential_scope_owners(sorted(scope_ids)) if scope_ids else {}
    except Exception as exc:  # noqa: BLE001 - 归属读失败按未知 scope（不伪造 global）
        log.debug(f"provider llm scope read failed ids={sorted(scope_ids)[:20]}: {exc}")
    for pid in ids:
        info = out.setdefault(pid, {})
        scope = ""
        for cid in (info.pop("_scope_ids", None) or []):
            own = scopes.get(int(cid))
            if own and str(own[0] or "").strip():
                scope = str(own[0] or "").strip()
                break
        info.setdefault("primary_credential_id", primaries.get(pid, 0))
        info.setdefault("engine_types", [])
        info["scope"] = scope
    return out


def _system_llm_configured(engine_types: list[str], configured=None) -> bool:
    """系统 LLM 是否已配置：任一模板引擎有专属凭据，或存在 common 凭据。

    ``common`` 是选择器的通用兜底（``system_llm_credential_row("common")``），因此
    只要 common 在，任何引擎都能拿到系统凭据——Provider 级别报 configured 即可。
    ``configured``：调用方一次取回的全部 ``enabled=1`` 引擎集合（批量口径）；给了就
    不再按 (provider, engine) 逐条查。读失败交给调用方降级为 unknown（不伪造「未配置」）。
    """
    if configured is not None:
        _have = {str(x or "").strip() for x in configured if str(x or "").strip()}
        return bool(any(str(et or "").strip() in _have for et in (engine_types or []))
                    or "common" in _have)
    from src.domains.mgmt.public import system_llm_credential_row

    for et in (engine_types or []):
        name = str(et or "").strip()
        if name and system_llm_credential_row(name):
            return True
    return bool(system_llm_credential_row("common"))


def llm_state_for_provider(info: dict, system_ok: bool) -> str:
    """Provider 级别的 LLM 状态（按任务将使用的凭据来源分类）。

    - configured：系统凭据存在（global Provider 的唯一合法来源）；
    - missing_system：Provider 需要系统凭据（global/仓库/未登记 scope）但没有；
    - missing_user：Provider 走用户自带凭据（scope=user）且没有系统兜底；
    - not_required：该 Provider 不消费服务端 LLM env（无凭据绑定且非托管）。
    """
    scope = str((info or {}).get("scope") or "").strip()
    if system_ok:
        return LLM_CONFIGURED
    if scope == "user":
        return LLM_MISSING_USER
    if scope in ("global", "repo") or int((info or {}).get("primary_credential_id") or 0):
        return LLM_MISSING_SYSTEM
    # 没有任何凭据绑定的 Provider（尚未接入 Worker / 刚创建）：仍按系统口径提示，
    # 避免把「没配置」画成「不需要」。
    return LLM_MISSING_SYSTEM


def effective_state_for(executor_state: str, llm_state: str,
                        validation_state: str = "") -> tuple[str, str]:
    """(effective_state, reason)。claim 资格只看 available。

    优先级：unknown（读失败）> 凭据校验 pending/invalid（明确状态，优先于「无执行器」—
    pending Provider 本来就要等 Worker 校验）> blocked_no_worker > capability_mismatch >
    blocked_no_llm > available。busy 视为 available（槽位释放后即可跑）。
    """
    _vst = str(validation_state or "").strip().lower()
    # 凭据状态是明确事实：优先于「执行器未知」，否则 pending/invalid 会被读失败盖掉。
    if _vst in ("pending", "validating"):
        return EFFECTIVE_BLOCKED_PENDING_VALIDATION, REASON_CREDENTIAL_PENDING
    if _vst == "invalid":
        return EFFECTIVE_BLOCKED_INVALID_CREDENTIAL, REASON_CREDENTIAL_INVALID
    st = str(executor_state or EXECUTOR_UNKNOWN)
    if st == EXECUTOR_UNKNOWN:
        return EFFECTIVE_UNKNOWN, REASON_EXECUTOR_UNKNOWN
    if st == EXECUTOR_NONE:
        return EFFECTIVE_BLOCKED_NO_WORKER, REASON_NO_EXECUTOR
    if st == EXECUTOR_CAPABILITY_MISMATCH:
        return EFFECTIVE_CAPABILITY_MISMATCH, REASON_NO_MATCHING_CAPABILITY
    if llm_state == LLM_MISSING_SYSTEM:
        return EFFECTIVE_BLOCKED_NO_LLM, REASON_LLM_NOT_CONFIGURED
    return EFFECTIVE_AVAILABLE, ""


def _worker_state(executor_state: str, executor_count: int) -> str:
    if str(executor_state or EXECUTOR_UNKNOWN) == EXECUTOR_UNKNOWN:
        return WORKER_UNKNOWN
    return WORKER_ONLINE if int(executor_count or 0) > 0 else WORKER_OFFLINE


def worker_row_status_fields(credential: dict | None, *, platform: str = "",
                             runtime_ok: bool = True,
                             validation_status: str = "",
                             now: datetime | None = None) -> dict:
    """Worker **行**的四层状态（Worker 维度），与 Provider 聚合行分开派生。

    字段来源（评审第 4 组“状态语义/一致性”唯一口径）：

    - Worker 行：``credential`` 是该 Worker 自己的 ``runtime_credentials`` 行。
      ``worker_state`` / ``executor_state`` / ``worker_available`` 只看它自己的
      status + ``last_seen_at`` 心跳窗口（``WORKER_HEARTBEAT_SEC``）与平台能力；
      offline / 心跳过期 -> ``blocked_no_worker`` + ``NO_EXECUTOR``。
    - LLM 资格 **不参与** Worker 行判定：系统 LLM 未配置是 Provider/执行面维度，
      由 :func:`provider_status_fields` 在 Provider 行报 ``blocked_no_llm``。
    - online 时 ``effective_state`` 仍受本 Provider 凭据校验闸（pending/invalid）
      与平台能力约束，但不继承 ``blocked_no_llm``。
    - 读失败（``runtime_ok=False``）-> unknown（不把读不到画成离线/可用）；
      悬空映射（``credential is None`` 且 runtime 可读）-> missing（不伪装成正常 Worker）。

    Provider 行的同名字段来自 :func:`provider_status_fields`（聚合 + LLM）；两行
    字段同名但语义域不同，前端按行类型消费，不得互相覆盖。
    """
    def _out(worker_state: str, executor_state: str, available: bool,
             effective_state: str, reason: str) -> dict:
        return {"worker_state": worker_state, "executor_state": executor_state,
                "worker_available": bool(available), "effective_state": effective_state,
                "reason": reason, "reason_text": _REASON_TEXT.get(reason, "")}

    if not runtime_ok:
        return _out(WORKER_UNKNOWN, EXECUTOR_UNKNOWN, False,
                    EFFECTIVE_UNKNOWN, REASON_EXECUTOR_UNKNOWN)
    if credential is None:
        return _out(WORKER_MISSING, EXECUTOR_NONE, False,
                    EFFECTIVE_BLOCKED_NO_WORKER, REASON_NO_EXECUTOR)
    status = str(credential.get("status") or "active").strip().lower()
    seen = _parse_ts(credential.get("last_seen_at"))
    fresh = seen is not None and (
        (now or _now()) - seen) <= timedelta(seconds=executor_ttl_seconds())
    if status not in ("active", "online") or not fresh:
        return _out(WORKER_OFFLINE, EXECUTOR_NONE, False,
                    EFFECTIVE_BLOCKED_NO_WORKER, REASON_NO_EXECUTOR)
    if not worker_supports_platform(credential, platform):
        return _out(WORKER_ONLINE, EXECUTOR_CAPABILITY_MISMATCH, False,
                    EFFECTIVE_CAPABILITY_MISMATCH, REASON_NO_MATCHING_CAPABILITY)
    vst = str(validation_status or "").strip().lower()
    if vst in ("pending", "validating"):
        return _out(WORKER_ONLINE, EXECUTOR_AVAILABLE, True,
                    EFFECTIVE_BLOCKED_PENDING_VALIDATION, REASON_CREDENTIAL_PENDING)
    if vst == "invalid":
        return _out(WORKER_ONLINE, EXECUTOR_AVAILABLE, True,
                    EFFECTIVE_BLOCKED_INVALID_CREDENTIAL, REASON_CREDENTIAL_INVALID)
    return _out(WORKER_ONLINE, EXECUTOR_AVAILABLE, True, EFFECTIVE_AVAILABLE, "")


def _empty_status(reason: str = REASON_EXECUTOR_UNKNOWN) -> dict:
    return {
        "worker_state": WORKER_UNKNOWN,
        "executor_state": EXECUTOR_UNKNOWN,
        "llm_state": LLM_UNKNOWN,
        "llm_configured": False,
        "effective_state": EFFECTIVE_UNKNOWN,
        "worker_available": False,
        "reason": reason,
        "reason_text": _REASON_TEXT.get(reason, ""),
        "validation_status": "",
        "validation_error": "",
        "validated_at": "",
    }


def provider_status_fields(provider_ids, exec_snaps: dict | None = None, *,
                           llm_inputs: dict | None = None,
                           validations: dict | None = None,
                           system_llm_engines=None) -> dict[str, dict]:
    """Provider → worker/executor/llm/effective 状态（列表/详情/Probe 共用）。

    只派生读，不新增表。读失败 → 整体 unknown（不伪造 available / missing）。

    ``llm_inputs`` / ``validations`` / ``system_llm_engines``：调用方已批量取得的
    同源事实（管理台列表一次读全：Provider/绑定/模板引擎/凭据 scope/校验状态/
    系统 LLM 引擎集合）；给了就跳过对应查询。
    """
    ids = [str(x) for x in (provider_ids or []) if str(x or "")]
    out: dict[str, dict] = {pid: _empty_status() for pid in ids}
    if not ids:
        return out
    try:
        snaps = exec_snaps if exec_snaps is not None else provider_executor_snapshots(ids)
        inputs = (_provider_llm_inputs(ids, prefetch=llm_inputs)
                  if llm_inputs is not None else _provider_llm_inputs(ids))
        if validations is not None:
            _validations = validations
        else:
            from src.domains.mgmt.provider_validation import read_states
            _validations = read_states(ids)
        validations = _validations
    except Exception as exc:  # noqa: BLE001 - 派生失败一律 unknown
        log.warning(f"provider status derivation failed: {exc}")
        return out
    for pid in ids:
        snap = (snaps or {}).get(pid) or {}
        info = inputs.get(pid) or {}
        _val = (validations or {}).get(pid) or {}
        exec_state = str(snap.get("executor_state") or EXECUTOR_UNKNOWN)
        count = int(snap.get("executor_count") or 0)
        if exec_state == EXECUTOR_UNKNOWN:
            _vst_u = str(_val.get("validation_status") or "")
            _eff_u, _reason_u = effective_state_for(
                EXECUTOR_UNKNOWN, LLM_UNKNOWN, _vst_u)
            out[pid] = _empty_status(_reason_u)
            out[pid]["executor_state"] = EXECUTOR_UNKNOWN
            out[pid]["effective_state"] = _eff_u
            out[pid]["validation_status"] = _vst_u
            out[pid]["validation_error"] = str(_val.get("validation_error") or "")
            out[pid]["validated_at"] = str(_val.get("validated_at") or "")
            continue
        try:
            system_ok = _system_llm_configured(info.get("engine_types") or [],
                                              system_llm_engines)
        except Exception as exc:  # noqa: BLE001 - 凭据读失败 ≠ 未配置
            log.warning(f"system llm check failed provider={pid}: {exc}")
            out[pid] = _empty_status()
            out[pid]["executor_state"] = exec_state
            continue
        llm_state = llm_state_for_provider(info, system_ok)
        effective, reason = effective_state_for(
            exec_state, llm_state, str(_val.get("validation_status") or ""))
        out[pid] = {
            "worker_state": _worker_state(exec_state, count),
            "executor_state": exec_state,
            "llm_state": llm_state,
            "llm_configured": llm_state in (LLM_CONFIGURED, LLM_NOT_REQUIRED),
            "effective_state": effective,
            # worker_available 只描述执行器：有 Worker 能跑（含忙碌），与 LLM 配置解耦，
            # 用户自带 LLM 仍可跑 —— 不能因为系统 LLM 未配置就把整台 Worker 判不可用。
            "worker_available": exec_state in (EXECUTOR_AVAILABLE, EXECUTOR_BUSY),
            "reason": reason,
            "reason_text": _REASON_TEXT.get(reason, ""),
            "validation_status": str(_val.get("validation_status") or ""),
            "validation_error": str(_val.get("validation_error") or ""),
            "validated_at": str(_val.get("validated_at") or ""),
        }
    return out


# ── Worker 能力 / 版本：读 provider_workers 落库快照（§10.23.9）─────────────
def worker_expected_version() -> str:
    """控制面 Worker 包基线版本（只用于「是否最新」展示，不决定能力）。"""
    override = str(os.environ.get("WORKER_CAPABILITY_BASELINE_VERSION") or "").strip()
    if override:
        return _normalize_version(override)
    try:
        from src.kernel.worker_package import (
            normalize_worker_version,
            worker_code_version,
        )
        return normalize_worker_version(worker_code_version() or "")
    except Exception as exc:  # noqa: BLE001 - 推导失败 ≠ 没有版本；标 unknown
        log.warning(f"worker capability baseline version read failed: {exc}")
        return ""


def _normalize_version(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        from src.kernel.worker_package import normalize_worker_version
        return normalize_worker_version(text)
    except Exception:  # noqa: BLE001 - 归一化失败保留原串，避免把版本吞掉
        return text[:64]


def _ordered_job_types(types) -> list[str]:
    wanted = {str(t or "").strip().lower() for t in (types or []) if str(t or "").strip()}
    return [t for t in ALL_JOB_TYPES if t in wanted]


def _read_worker_capability_rows(credential_ids) -> dict[int, dict]:
    """一次读回绑定 Worker 的能力快照（三列，归 mgmt 自有表）。"""
    from src.kernel import db_registry

    ids = sorted({int(x) for x in (credential_ids or []) if int(x or 0) > 0})
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    try:
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT credential_id, worker_version, supported_job_types, "
                      "capabilities_updated_at FROM grape_t_sandbox_provider_workers "
                      "WHERE credential_id IN (" + ph + ")", tuple(ids))
            rows = c.fetchall() or []
    except Exception as exc:  # noqa: BLE001 - 读失败 → unknown（不阻断列表）
        log.warning(f"worker capability snapshot read failed: {exc}")
        return {}
    out: dict[int, dict] = {}
    for cid, version, raw_types, updated_at in rows:
        cid = int(cid or 0)
        if cid <= 0:
            continue
        out[cid] = {"worker_version": str(version or ""),
                    "supported_job_types": str(raw_types or ""),
                    "capabilities_updated_at": str(updated_at or "")}
    return out


def _declared_job_types(raw: Any) -> list[str] | None:
    try:
        declared = json.loads(str(raw or "").strip() or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(declared, list):
        return None
    return _ordered_job_types(declared)


def _capabilities_fresh(updated_at: Any) -> bool:
    seen = _parse_ts(updated_at)
    if seen is None:
        return False
    window = capability_stale_heartbeat_multiplier() * executor_ttl_seconds()
    return (_now() - seen) <= timedelta(seconds=window)


def _upgrade_hint(expected_version: str) -> dict:
    return {
        "expected_version": expected_version,
        "min_version": expected_version,
        "doc": WORKER_CAPABILITY_DOC,
        "reason": "capability_negotiation",
    }


def _worker_capability_row(worker: dict, snapshot: dict | None, expected_version: str) -> dict:
    snap = snapshot or {}
    version = _normalize_version(snap.get("worker_version"))
    declared = _declared_job_types(snap.get("supported_job_types"))
    stale = bool(version and expected_version and version != expected_version)
    if not version or not declared or not _capabilities_fresh(
            snap.get("capabilities_updated_at")):
        # 没上报 / 上报为空 / 声明陈旧：支持与缺失都未知（null，不是空数组）。
        supported, missing, required = None, None, None
        state = UPGRADE_UNKNOWN
        source = CAPABILITY_SOURCE_UNKNOWN
        declared_out: list[str] = []
    else:
        supported = list(declared)
        missing = [t for t in CAPABILITY_JOB_TYPES if t not in set(supported)]
        required = bool(missing)
        state = UPGRADE_REQUIRED if required else (
            UPGRADE_STALE if stale else UPGRADE_OK)
        source = CAPABILITY_SOURCE_HEARTBEAT
        declared_out = _ordered_job_types(supported)
    return {
        "worker_version": version,
        "worker_version_stale": stale,
        "supported_job_types": supported,
        "missing_job_types": missing,
        "upgrade_required": required,
        "upgrade_state": state,
        "capability_source": source,
        "capability_evidence": {
            "declared_job_types": declared_out,
            "capabilities_updated_at": str(snap.get("capabilities_updated_at") or ""),
            "expected_version": expected_version,
        },
        "upgrade_hint": _upgrade_hint(expected_version),
    }


def _empty_worker_capability_fields() -> dict:
    """派生失败时的显式 unknown（不是「全部支持」也不是「全部不支持」）。"""
    return {
        "worker_version": "",
        "worker_version_stale": False,
        "supported_job_types": None,
        "missing_job_types": None,
        "upgrade_required": None,
        "upgrade_state": UPGRADE_UNKNOWN,
        "capability_source": CAPABILITY_SOURCE_UNKNOWN,
        "capability_evidence": {
            "declared_job_types": [], "capabilities_updated_at": "", "expected_version": "",
        },
        "upgrade_hint": _upgrade_hint(""),
    }


def worker_capability_fields(workers) -> dict[int, dict]:
    """Worker 行 → 能力/版本字段（按 credential_id 索引）。只读，不写任何表。"""
    rows = [w for w in (workers or []) if isinstance(w, dict)]
    cids = [int(w.get("credential_id") or 0) for w in rows]
    snapshots = _read_worker_capability_rows(cids)
    expected = worker_expected_version()
    out: dict[int, dict] = {}
    for worker in rows:
        cid = int(worker.get("credential_id") or 0)
        if cid <= 0:
            continue
        out[cid] = _worker_capability_row(worker, snapshots.get(cid), expected)
    return out


def _no_worker_provider_capability() -> dict:
    return {
        "worker_version": "",
        "worker_versions": [],
        "worker_version_stale": False,
        "supported_job_types": [],
        "missing_job_types": [],
        "upgrade_required": False,
        "upgrade_state": "no_worker",
        "upgrade_required_count": 0,
        "capability_source": CAPABILITY_SOURCE_UNKNOWN,
        "upgrade_hint": _upgrade_hint(worker_expected_version()),
    }


def provider_capability_fields(workers) -> dict:
    """Provider 行 → 绑定 Worker 能力汇总（至少一台支持即对 Provider 可用）。

    - supported_job_types：绑定的已知 Worker 的并集（任一能执行即 Provider 可执行）；
    - missing_job_types：所有已知 Worker 都不支持的新类型；
    - upgrade_required_count / upgrade_required：存在能力缺口 Worker 的数量；
    - 全部 Worker 都 unknown → upgrade_state=unknown，不伪造 ok/none。
    """
    ws = [w for w in (workers or []) if isinstance(w, dict)]
    if not ws:
        return _no_worker_provider_capability()
    expected = worker_expected_version()
    known = [w for w in ws if w.get("supported_job_types") is not None]
    union: set[str] = set()
    for w in known:
        union |= set(w.get("supported_job_types") or [])
    all_caps_covered = all(t in union for t in CAPABILITY_JOB_TYPES)
    unknown_count = sum(1 for w in ws if w.get("upgrade_state") == UPGRADE_UNKNOWN)
    upgrade_count = sum(1 for w in ws if w.get("upgrade_required") is True)
    stale = any(bool(w.get("worker_version_stale")) for w in ws)
    primary = next((w for w in ws if str(w.get("role") or "") == "primary"), ws[0])
    versions = [{"credential_id": int(w.get("credential_id") or 0),
                 "worker_version": str(w.get("worker_version") or "")} for w in ws]
    if upgrade_count:
        state = UPGRADE_REQUIRED
    elif unknown_count and not all_caps_covered or not known:
        state = UPGRADE_UNKNOWN
    elif stale:
        state = UPGRADE_STALE
    else:
        state = UPGRADE_OK
    if all_caps_covered:
        missing: list[str] | None = []
    elif any(w.get("missing_job_types") is None for w in ws):
        missing = None  # 至少一台 Worker 的能力未知 → Provider 缺失也不冒充
    else:
        missing = [t for t in CAPABILITY_JOB_TYPES if t not in union]
    return {
        "worker_version": str((primary or {}).get("worker_version") or ""),
        "worker_versions": versions,
        "worker_version_stale": stale,
        "supported_job_types": _ordered_job_types(union) if union else None,
        "missing_job_types": missing,
        "upgrade_required": bool(upgrade_count),
        "upgrade_state": state,
        "upgrade_required_count": upgrade_count,
        "capability_source": (
            CAPABILITY_SOURCE_HEARTBEAT if known else CAPABILITY_SOURCE_UNKNOWN),
        "upgrade_hint": _upgrade_hint(expected),
    }
